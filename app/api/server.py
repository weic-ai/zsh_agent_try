"""Lumina Stage 5：FastAPI + SSE 多租户企业共享知识库与智能路由后端服务.

支持五级身份与严格 RBAC 数据隔离：
1. super_admin（平台超级管理员）：拥有个人私有知识库 (`admin_private`) + 全局切换查看管理所有企业知识库 + 用户/企业/邀请码/模型/访客日志管理；
2. org_admin  （企业管理员）    ：个人私密跨端对话 + 所属企业共享知识库完整读写权（上传/重命名/建文件夹/删除） + 查看与移除本企业普通成员；
3. org_member （企业普通成员）  ：个人私密跨端对话 + 所属企业共享知识库只读检索与原件预览权（禁止一切增删改）；
4. personal   （个人注册用户）  ：个人私密跨端对话 + 联网/深度思考 + 单次临时附件问答（无长期知识库权限）；
5. guest      （临时访客）      ：同设备刷新不丢记录，超过 30 分钟无操作自动清空会话与沙箱（后台同步归档至超管 3 天访客日志）。
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import time
from typing import Any, AsyncIterator, Coroutine
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent.chat_agent import GeneralChatAgent, IntentRouter
from app.agent.deep_research import DeepResearchAgent
from app.api.assets import SVG_ASSETS
from app.core.config import LLMConfig
from app.core.database import (
    AppSettingsStore,
    EmbeddingCacheStore,
    GuestLogStore,
    SessionStore,
    UserOrgStore,
    generate_invite_code,
)
from app.core.llm_client import AsyncLLMClient
from app.core.trace import TraceCollector
from app.rag.chunker import DocumentChunk, SemanticChunker
from app.rag.file_parser import SUPPORTED_EXTS, extract_text, file_kind, image_to_data_uri
from app.rag.hybrid_retriever import HybridMultimodalRetriever
from app.rag.knowledge_seed import build_seed_chunks

ROOT_DIR = Path(__file__).resolve().parents[2]
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
DATA_DIR = ROOT_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
KB_STATE_PATH = DATA_DIR / "kb_state.json"
SESSION_DB_PATH = DATA_DIR / "lumina.db"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
ADMIN_PRIVATE_SCOPE = "admin_private"
ACCESS_TOKEN_ENV = "LUMINA_ACCESS_TOKEN"
SESSION_COOKIE = "lumina_session"
GUEST_CTX_COOKIE = "lumina_guest_ctx"
LEGACY_SESSION_COOKIE = "deepsight_session"
logger = logging.getLogger("lumina.api")


def _env(suffix: str, default: str = "") -> str:
    """优先读取 LUMINA_* 环境变量，兼容历史 DEEPSIGHT_* 配置."""
    val = os.getenv(f"LUMINA_{suffix}")
    if val is not None:
        return val
    legacy = os.getenv(f"DEEPSIGHT_{suffix}")
    if legacy is not None:
        return legacy
    return default


# file_id -> {"filename", "kind", "path", "data_uri"(图片), "doc_id", "chunk_id"(图片), "kb_scope"}
UPLOAD_REGISTRY: dict[str, dict[str, Any]] = {}


@dataclass
class Principal:
    """当前请求的已认证身份上下文."""

    user_id: str
    username: str
    role: str  # "super_admin" | "org_admin" | "org_member" | "personal" | "guest"
    org_id: str = ""
    org_name: str = ""
    daily_quota: int = 0
    quota_used: int = 0

    @property
    def is_super_admin(self) -> bool:
        return self.role == "super_admin"

    @property
    def is_guest(self) -> bool:
        return self.role == "guest"

    @property
    def can_read_kb(self) -> bool:
        return self.role in ("super_admin", "org_admin", "org_member")

    @property
    def can_write_kb(self) -> bool:
        return self.role in ("super_admin", "org_admin")

    @property
    def can_manage_org(self) -> bool:
        return self.role in ("super_admin", "org_admin")

    @property
    def default_kb_scope(self) -> str | None:
        if self.role == "super_admin":
            return ADMIN_PRIVATE_SCOPE
        if self.role in ("org_admin", "org_member") and self.org_id:
            return self.org_id
        return None


# ---------------- Pydantic 请求模型 ----------------


class ChatTurnItem(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., max_length=30000)


class AgentStreamRequest(BaseModel):
    query: str = Field(default="", max_length=4000, description="用户输入消息（有附件时允许为空）")
    session_id: str = Field(default="", max_length=120, description="客户端当前会话 ID")
    kb_scope: str = Field(default="", max_length=64, description="可选：平台超管切换查看目标企业知识库")
    agent_mode: str = Field(default="auto", pattern="^(auto|chat|research)$")
    retrieval_mode: str = Field(default="hybrid", pattern="^(hybrid|bm25|vector)$")
    report_style: str = Field(default="concise", pattern="^(concise|audit|full)$")
    folder: str = Field(default="", max_length=60, description="可选：仅在指定文件夹内检索")
    web_search: bool = Field(default=False, description="是否开启互联网实时搜索增强")
    deep_thinking: bool = Field(default=False, description="是否开启深度思考推理链")
    max_iterations: int = Field(default=2, ge=1, le=4)
    history: list[ChatTurnItem] = Field(default_factory=list)
    attachments: list[str] = Field(default_factory=list, max_length=6, description="已上传附件的 file_id 列表")


class SessionMessageItem(BaseModel):
    id: str = Field(default="", max_length=120)
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., max_length=60000)
    quoteExcerpt: str = Field(default="", max_length=300)
    reasoning: str = Field(default="", max_length=40000)
    reasoningMs: int = Field(default=0, ge=0)


class SessionSaveRequest(BaseModel):
    title: str = Field(default="", max_length=120)
    updatedAt: int | None = Field(default=None)
    baseRev: int | None = Field(default=None, ge=0)
    messages: list[SessionMessageItem] = Field(default_factory=list, max_length=300)


class SessionSyncCandidate(BaseModel):
    id: str = Field(..., min_length=1, max_length=120)
    title: str = Field(default="", max_length=120)
    updatedAt: int | None = Field(default=None)
    messages: list[SessionMessageItem] = Field(default_factory=list, max_length=300)


class SessionSyncRequest(BaseModel):
    sessions: list[SessionSyncCandidate] = Field(default_factory=list, max_length=100)


class DocumentIngestRequest(BaseModel):
    title: str = Field(..., min_length=2, max_length=120)
    category: str = Field(default="未分类", max_length=60)
    content: str = Field(..., min_length=10, max_length=30000)
    kb_scope: str = Field(default="", max_length=64)


class DocumentMetaUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    folder: str | None = Field(default=None, max_length=60)
    kb_scope: str = Field(default="", max_length=64)


class BatchFolderRequest(BaseModel):
    doc_ids: list[str] = Field(..., min_length=1, max_length=200)
    folder: str = Field(default="未分类", max_length=60)
    kb_scope: str = Field(default="", max_length=64)


class FolderCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    kb_scope: str = Field(default="", max_length=64)


class FolderRenameRequest(BaseModel):
    old_name: str = Field(..., min_length=1, max_length=60)
    new_name: str = Field(..., min_length=1, max_length=60)
    kb_scope: str = Field(default="", max_length=64)


class FolderDeleteRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    delete_docs: bool = Field(default=False)
    kb_scope: str = Field(default="", max_length=64)


class ApiKeyUpdateRequest(BaseModel):
    api_key: str = Field(default="", max_length=256)


class GuestTokenUpdateRequest(BaseModel):
    guest_token: str = Field(default="", max_length=256)


class AuthLoginRequest(BaseModel):
    role: str = Field(default="account", pattern="^(account|admin|guest)$")
    username: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=512)
    token: str = Field(default="", max_length=512)


class AuthRegisterRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=4, max_length=128)
    invite_code: str = Field(..., min_length=3, max_length=64)


class AdminRegistrationConfigRequest(BaseModel):
    registration_enabled: bool | None = None
    rotate_personal_code: bool = False
    default_daily_quota: int | None = Field(default=None, ge=5, le=5000)


class AdminCreateOrgRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=40)
    max_docs: int = Field(default=120, ge=10, le=1000)


class AdminRotateOrgCodeRequest(BaseModel):
    kind: str = Field(default="member", pattern="^(member|admin)$")


class AdminUpdateUserRequest(BaseModel):
    role: str | None = Field(default=None, pattern="^(personal|org_member|org_admin)$")
    org_id: str | None = Field(default=None, max_length=64)
    disabled: bool | None = None
    new_password: str | None = Field(default=None, max_length=128)
    daily_quota: int | None = Field(default=None, ge=1, le=5000)


# ---------------- 多租户知识库运行时 ----------------


def _chunk_scope(chunk: DocumentChunk) -> str:
    return str((chunk.metadata or {}).get("kb_scope") or ADMIN_PRIVATE_SCOPE)


def _entry_scope(entry: dict[str, Any]) -> str:
    return str(entry.get("kb_scope") or ADMIN_PRIVATE_SCOPE)


class LuminaRuntime:
    """管理全局检索引擎、多租户持久化知识库、日常对话 Agent 与深度研究状态机实例."""

    def __init__(self) -> None:
        self.chunker = SemanticChunker(chunk_size=260, chunk_overlap=50)
        self.custom_chunks: list[DocumentChunk] = []
        self.deleted_seed_doc_ids: set[str] = {c.doc_id for c in build_seed_chunks(self.chunker)}
        self.scoped_folders: dict[str, list[str]] = {ADMIN_PRIVATE_SCOPE: []}
        self.seed_overrides: dict[str, dict[str, str]] = {}
        self.llm_client = AsyncLLMClient()
        self.retriever = HybridMultimodalRetriever(llm_client=self.llm_client, rrf_k=60)
        self.agent = DeepResearchAgent(llm_client=self.llm_client, retriever=self.retriever)
        self.chat_agent = GeneralChatAgent(llm_client=self.llm_client, retriever=self.retriever)
        self._rebuild_lock = asyncio.Lock()
        self._initialized = False

    def _folder_list_for(self, kb_scope: str) -> list[str]:
        scope = (kb_scope or ADMIN_PRIVATE_SCOPE).strip() or ADMIN_PRIVATE_SCOPE
        return self.scoped_folders.setdefault(scope, [])

    def load_persisted_state(self) -> None:
        """从 data/kb_state.json 恢复多租户上传文档、导入文本、文件夹及超管示例记录（无缝兼容旧版单租户结构）."""
        if not KB_STATE_PATH.is_file():
            return
        try:
            raw = json.loads(KB_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return

        self.deleted_seed_doc_ids = set(raw.get("deleted_seed_doc_ids") or [])
        self.scoped_folders = {ADMIN_PRIVATE_SCOPE: []}

        raw_scoped = raw.get("scoped_folders")
        if isinstance(raw_scoped, dict):
            for sc_key, flist in raw_scoped.items():
                if isinstance(flist, list):
                    self.scoped_folders[str(sc_key)] = [
                        str(f).strip() for f in flist if isinstance(f, str) and f.strip()
                    ]
        legacy_folders = raw.get("folders")
        if isinstance(legacy_folders, list):
            adm_flist = self._folder_list_for(ADMIN_PRIVATE_SCOPE)
            for f in legacy_folders:
                if isinstance(f, str) and f.strip() and f.strip() not in adm_flist:
                    adm_flist.append(f.strip())

        self.seed_overrides = {
            str(k): dict(v)
            for k, v in (raw.get("seed_overrides") or {}).items()
            if isinstance(v, dict)
        }
        loaded_chunks: list[DocumentChunk] = []
        for c in (raw.get("custom_chunks") or []):
            if not isinstance(c, dict) or not c.get("chunk_id") or not c.get("doc_id"):
                continue
            meta = dict(c.get("metadata") or {})
            meta.setdefault("kb_scope", ADMIN_PRIVATE_SCOPE)
            loaded_chunks.append(
                DocumentChunk(
                    chunk_id=c["chunk_id"],
                    doc_id=c["doc_id"],
                    title=c["title"],
                    content=c["content"],
                    modality=c.get("modality", "text"),
                    metadata=meta,
                )
            )
        self.custom_chunks = loaded_chunks

        UPLOAD_REGISTRY.clear()
        for fid, entry in (raw.get("uploads") or {}).items():
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            item.setdefault("kb_scope", ADMIN_PRIVATE_SCOPE)
            if item.get("kind") == "image" and item.get("path", "").startswith("/uploads/"):
                disk_file = UPLOAD_DIR / item["path"][len("/uploads/") :]
                if disk_file.is_file():
                    item["data_uri"] = image_to_data_uri(disk_file.read_bytes(), item.get("filename") or disk_file.name)
            UPLOAD_REGISTRY[fid] = item

    def save_persisted_state(self) -> None:
        """将多租户知识库状态持久化到 data/kb_state.json（不保存体积较大的 base64 data_uri）."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        serializable_uploads = {
            fid: {k: v for k, v in entry.items() if k != "data_uri"}
            for fid, entry in UPLOAD_REGISTRY.items()
        }
        clean_scoped_folders = {
            sc: sorted({f.strip() for f in flist if f.strip()})
            for sc, flist in self.scoped_folders.items()
        }
        payload = {
            "deleted_seed_doc_ids": sorted(self.deleted_seed_doc_ids),
            "folders": clean_scoped_folders.get(ADMIN_PRIVATE_SCOPE, []),
            "scoped_folders": clean_scoped_folders,
            "seed_overrides": self.seed_overrides,
            "uploads": serializable_uploads,
            "custom_chunks": [
                {
                    "chunk_id": c.chunk_id,
                    "doc_id": c.doc_id,
                    "title": c.title,
                    "content": c.content,
                    "modality": c.modality,
                    "metadata": c.metadata,
                }
                for c in self.custom_chunks
            ],
        }
        KB_STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def active_seed_chunks(self) -> list[DocumentChunk]:
        """内置示例仅归属于超管私有知识库 (admin_private)，绝不混入任何企业空间."""
        chunks: list[DocumentChunk] = []
        for c in build_seed_chunks(self.chunker):
            if c.doc_id in self.deleted_seed_doc_ids:
                continue
            c.metadata["kb_scope"] = ADMIN_PRIVATE_SCOPE
            ov = self.seed_overrides.get(c.doc_id)
            if ov:
                if ov.get("title"):
                    c.title = ov["title"]
                if ov.get("folder"):
                    c.metadata["category"] = ov["folder"]
            chunks.append(c)
        return chunks

    def chunks_for_scope(self, kb_scope: str | None) -> list[DocumentChunk]:
        if not kb_scope:
            return []
        all_cks = (self.active_seed_chunks() if kb_scope == ADMIN_PRIVATE_SCOPE else []) + self.custom_chunks
        return [c for c in all_cks if _chunk_scope(c) == kb_scope]

    def count_scope_docs(self, kb_scope: str) -> int:
        doc_ids: set[str] = set()
        for entry in UPLOAD_REGISTRY.values():
            if _entry_scope(entry) == kb_scope and entry.get("doc_id"):
                doc_ids.add(str(entry["doc_id"]))
        for c in self.custom_chunks:
            if _chunk_scope(c) == kb_scope:
                doc_ids.add(c.doc_id)
        if kb_scope == ADMIN_PRIVATE_SCOPE:
            for sc in self.active_seed_chunks():
                doc_ids.add(sc.doc_id)
        return len(doc_ids)

    def all_folders(self, kb_scope: str = ADMIN_PRIVATE_SCOPE) -> list[str]:
        """汇总指定租户空间内的所有文件夹列表."""
        if not kb_scope:
            return []
        found: set[str] = {f.strip() for f in self._folder_list_for(kb_scope) if f.strip()}
        for entry in UPLOAD_REGISTRY.values():
            if _entry_scope(entry) != kb_scope:
                continue
            cat = (entry.get("category") or "upload").strip() or "未分类"
            found.add(cat)
        for c in self.chunks_for_scope(kb_scope):
            cat = str((c.metadata or {}).get("category") or "未分类").strip() or "未分类"
            found.add(cat)
        return sorted(found)

    def sync_metadata_fast(self) -> None:
        all_chunks = self.active_seed_chunks() + self.custom_chunks
        if len(all_chunks) == len(self.retriever.chunks):
            self.retriever.chunks = list(all_chunks)
        self.save_persisted_state()

    async def ensure_ready(self) -> None:
        if self._initialized:
            return
        async with self._rebuild_lock:
            if not self._initialized:
                self.load_persisted_state()
                await self._rebuild_unlocked()
                self._initialized = True

    async def _rebuild_unlocked(self) -> None:
        new_llm = AsyncLLMClient(
            LLMConfig.from_env(),
            embedding_cache=_embedding_cache(),
        )
        new_retriever = HybridMultimodalRetriever(llm_client=new_llm, rrf_k=60)
        all_chunks = self.active_seed_chunks() + list(self.custom_chunks)
        await new_retriever.index_chunks(all_chunks)
        new_agent = DeepResearchAgent(llm_client=new_llm, retriever=new_retriever)
        new_chat_agent = GeneralChatAgent(llm_client=new_llm, retriever=new_retriever)

        self.llm_client = new_llm
        self.retriever = new_retriever
        self.agent = new_agent
        self.chat_agent = new_chat_agent
        self.save_persisted_state()
        self._initialized = True

    async def rebuild_index(self) -> None:
        async with self._rebuild_lock:
            await self._rebuild_unlocked()


# ---------------- 存储单例池 ----------------

LLMConfig._load_local_dotenv()
_SESSION_STORE_CACHE: dict[Path, SessionStore] = {}
_EMBED_CACHE_POOL: dict[Path, EmbeddingCacheStore] = {}
_SETTINGS_STORE_CACHE: dict[Path, AppSettingsStore] = {}
_GUEST_LOG_STORE_CACHE: dict[Path, GuestLogStore] = {}
_USER_ORG_STORE_CACHE: dict[Path, UserOrgStore] = {}


def _embedding_cache() -> EmbeddingCacheStore:
    db_path = Path(SESSION_DB_PATH)
    cache = _EMBED_CACHE_POOL.get(db_path)
    if cache is None:
        cache = EmbeddingCacheStore(db_path=db_path)
        _EMBED_CACHE_POOL[db_path] = cache
    return cache


def _settings_store() -> AppSettingsStore:
    db_path = Path(SESSION_DB_PATH)
    store = _SETTINGS_STORE_CACHE.get(db_path)
    if store is None:
        store = AppSettingsStore(db_path=db_path)
        _SETTINGS_STORE_CACHE[db_path] = store
    return store


def _guest_log_store() -> GuestLogStore:
    db_path = Path(SESSION_DB_PATH)
    store = _GUEST_LOG_STORE_CACHE.get(db_path)
    if store is None:
        store = GuestLogStore(db_path=db_path, retention_days=3)
        _GUEST_LOG_STORE_CACHE[db_path] = store
    return store


def _session_store() -> SessionStore:
    db_path = Path(SESSION_DB_PATH)
    store = _SESSION_STORE_CACHE.get(db_path)
    if store is None:
        store = SessionStore(db_path=db_path, max_sessions=60)
        _SESSION_STORE_CACHE[db_path] = store
    return store


def _user_org_store() -> UserOrgStore:
    db_path = Path(SESSION_DB_PATH)
    store = _USER_ORG_STORE_CACHE.get(db_path)
    if store is None:
        store = UserOrgStore(db_path=db_path)
        _USER_ORG_STORE_CACHE[db_path] = store
    return store


runtime = LuminaRuntime()


# ---------------- 30 分钟无操作自动清除的临时沙箱（访客 & 无写权限用户的单次附件） ----------------


class _EphemeralSandbox:
    """同设备 30 分钟无操作自动销毁的内存隔离沙箱（刷新页面不丢失，超时自动清零，绝不写磁盘）."""

    def __init__(self, llm_client: AsyncLLMClient) -> None:
        self.touched_at = time.monotonic()
        self.sessions: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, dict[str, Any]] = {}
        self.chunks: list[DocumentChunk] = []
        self._lock = asyncio.Lock()
        self.retriever = HybridMultimodalRetriever(llm_client=llm_client, rrf_k=60)
        self.agent = DeepResearchAgent(llm_client=llm_client, retriever=self.retriever)
        self.chat_agent = GeneralChatAgent(llm_client=llm_client, retriever=self.retriever)

    def touch(self) -> None:
        self.touched_at = time.monotonic()

    async def rebuild(self, llm_client: AsyncLLMClient) -> None:
        async with self._lock:
            self.touched_at = time.monotonic()
            new_retriever = HybridMultimodalRetriever(llm_client=llm_client, rrf_k=60)
            await new_retriever.index_chunks(list(self.chunks))
            new_agent = DeepResearchAgent(llm_client=llm_client, retriever=new_retriever)
            new_chat_agent = GeneralChatAgent(llm_client=llm_client, retriever=new_retriever)
            self.retriever = new_retriever
            self.agent = new_agent
            self.chat_agent = new_chat_agent


_GUEST_SANDBOXES: dict[str, _EphemeralSandbox] = {}
_USER_TEMP_BOXES: dict[str, _EphemeralSandbox] = {}
_GUEST_MAX_SANDBOXES = 24
_GUEST_TTL_SECONDS = 1800.0  # 30 分钟无操作自动清除
_GUEST_MAX_FILES_PER_VISIT = 5
_GUEST_MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def _prune_expired_sandboxes() -> None:
    now = time.monotonic()
    for gid, sb in list(_GUEST_SANDBOXES.items()):
        if now - sb.touched_at > _GUEST_TTL_SECONDS:
            _GUEST_SANDBOXES.pop(gid, None)
    for uid, usb in list(_USER_TEMP_BOXES.items()):
        if now - usb.touched_at > _GUEST_TTL_SECONDS:
            _USER_TEMP_BOXES.pop(uid, None)


def _issue_guest_ctx_cookie(guest_tok: str) -> str:
    nonce = secrets.token_hex(12)
    sig = hmac.new(guest_tok.encode("utf-8"), f"gctx:{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return f"{nonce}.{sig}"


def _verify_guest_ctx_cookie(raw_cookie: str, guest_tok: str) -> str:
    if not raw_cookie or "." not in raw_cookie or not guest_tok:
        return ""
    nonce, sig = raw_cookie.split(".", 1)
    if not nonce or len(nonce) > 40:
        return ""
    expected = hmac.new(guest_tok.encode("utf-8"), f"gctx:{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return nonce if _secure_compare(sig, expected) else ""


def _resolve_guest_device_key(request: Request) -> str:
    """按服务端签发的设备级 HttpOnly Cookie 绑定访客沙箱：刷新网页不丢失，超过 30 分钟未活动自动销毁."""
    guest_tok = _guest_token()
    ctx_nonce = _verify_guest_ctx_cookie(request.cookies.get(GUEST_CTX_COOKIE, ""), guest_tok)
    if not ctx_nonce:
        host = (request.client.host if request.client else "") or "unknown"
        ua = request.headers.get("user-agent", "")[:80]
        eph = "".join(
            ch for ch in (request.headers.get("x-guest-ephemeral-id") or "").strip()[:32]
            if ch.isalnum() or ch in ("-", "_")
        )
        ctx_nonce = hashlib.sha256(f"{host}|{ua}|{eph}".encode("utf-8")).hexdigest()[:18]
    return f"gdev:{ctx_nonce}"


def _get_guest_sandbox(request: Request, create: bool = False, touch: bool = False) -> _EphemeralSandbox:
    """获取当前设备访客的 30 分钟内存沙箱；后台轮询 status 时 touch=False 不会续期，确保闲置满 30 分钟准时清空."""
    _prune_expired_sandboxes()
    gid = _resolve_guest_device_key(request)
    existing = _GUEST_SANDBOXES.get(gid)
    if existing is not None:
        if touch:
            existing.touch()
        return existing
    if not create:
        return _EphemeralSandbox(runtime.llm_client)

    if len(_GUEST_SANDBOXES) >= _GUEST_MAX_SANDBOXES:
        oldest_key = min(_GUEST_SANDBOXES, key=lambda k: _GUEST_SANDBOXES[k].touched_at)
        _GUEST_SANDBOXES.pop(oldest_key, None)
    sb = _EphemeralSandbox(runtime.llm_client)
    _GUEST_SANDBOXES[gid] = sb
    return sb


def _get_user_temp_box(user_id: str, create: bool = False, touch: bool = False) -> _EphemeralSandbox:
    """供无知识库写权限的注册用户（personal / org_member）在聊天框发送单次临时图片或附件问答."""
    _prune_expired_sandboxes()
    existing = _USER_TEMP_BOXES.get(user_id)
    if existing is not None:
        if touch:
            existing.touch()
        return existing
    if not create:
        return _EphemeralSandbox(runtime.llm_client)
    if len(_USER_TEMP_BOXES) >= 40:
        oldest_key = min(_USER_TEMP_BOXES, key=lambda k: _USER_TEMP_BOXES[k].touched_at)
        _USER_TEMP_BOXES.pop(oldest_key, None)
    box = _EphemeralSandbox(runtime.llm_client)
    _USER_TEMP_BOXES[user_id] = box
    return box


# ---------------- 鉴权、签名 Cookie 与 RBAC 权限校验 ----------------


def _access_token() -> str:
    return _env("ACCESS_TOKEN").strip()


def _guest_token() -> str:
    stored = _settings_store().get("guest_token")
    if stored is not None:
        if stored == "__DISABLED__":
            return ""
        return stored.strip()
    return _env("GUEST_TOKEN").strip()


def _is_registration_enabled() -> bool:
    return _settings_store().get("registration_enabled", "1") != "0"


def _personal_invite_code() -> str:
    code = _settings_store().get("personal_invite_code")
    if not code:
        code = generate_invite_code("PER")
        _settings_store().set("personal_invite_code", code)
    return code


def _default_daily_quota() -> int:
    try:
        return max(5, min(int(_settings_store().get("default_daily_quota", "80") or 80), 5000))
    except ValueError:
        return 80


def _signing_secret() -> bytes:
    adm = _access_token()
    if adm:
        return hmac.new(adm.encode("utf-8"), b"lumina-cookie-secret-v3", hashlib.sha256).digest()
    local_sec = _settings_store().get("local_cookie_secret")
    if not local_sec:
        local_sec = secrets.token_hex(32)
        _settings_store().set("local_cookie_secret", local_sec)
    return local_sec.encode("utf-8")


def _session_token(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"lumina-session-v1", hashlib.sha256).hexdigest()


def _admin_cookie_token(token: str) -> str:
    digest = hmac.new(token.encode("utf-8"), b"lumina-admin-v2", hashlib.sha256).hexdigest()
    return f"admin.{digest}"


def _guest_cookie_token(token: str) -> str:
    digest = hmac.new(token.encode("utf-8"), b"lumina-guest-v2", hashlib.sha256).hexdigest()
    return f"guest.{digest}"


def _user_cookie_token(user_id: str, session_ver: int) -> str:
    payload = f"{user_id}.{int(session_ver)}"
    sig = hmac.new(_signing_secret(), f"user:{payload}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"user.{payload}.{sig}"


def _verify_user_cookie_token(cookie_val: str) -> Principal | None:
    if not cookie_val.startswith("user."):
        return None
    parts = cookie_val.split(".")
    if len(parts) != 4:
        return None
    _, uid, ver_str, sig = parts
    try:
        ver_num = int(ver_str)
    except ValueError:
        return None
    expected_sig = hmac.new(
        _signing_secret(),
        f"user:{uid}.{ver_num}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not _secure_compare(sig, expected_sig):
        return None
    u = _user_org_store().get_user(uid)
    if u is None or u.get("disabled") or int(u.get("sessionVer") or 1) != ver_num:
        return None
    return Principal(
        user_id=u["id"],
        username=u["username"],
        role=u["role"],
        org_id=u["orgId"],
        org_name=u["orgName"],
        daily_quota=u["dailyQuota"],
        quota_used=u["quotaUsedToday"],
    )


def _legacy_session_token(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"deepsight-session-v1", hashlib.sha256).hexdigest()


def _secure_compare(value: str, expected: str) -> bool:
    return hmac.compare_digest(value.encode("utf-8"), expected.encode("utf-8"))


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if _trust_proxy():
        proto = request.headers.get("x-forwarded-proto", "").split(",")[-1].strip().lower()
        return proto == "https"
    return False


def _trust_proxy() -> bool:
    return _env("TRUST_PROXY").strip() == "1"


def _is_loopback(request: Request) -> bool:
    if any(h in request.headers for h in ("x-forwarded-for", "x-real-ip", "forwarded")):
        return False
    host = (request.client.host if request.client else "") or ""
    return host in {"127.0.0.1", "::1", "localhost"}


def _resolve_principal(request: Request) -> Principal | None:
    """解析当前请求的完整身份上下文：super_admin | org_admin | org_member | personal | guest | None."""
    admin_tok = _access_token()
    guest_tok = _guest_token()

    auth = request.headers.get("authorization", "").strip()
    bearer_val = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    header_val = request.headers.get("x-access-token", "").strip()
    candidate_tok = bearer_val or header_val

    if candidate_tok:
        if admin_tok and _secure_compare(candidate_tok, admin_tok):
            return Principal(user_id="super_admin", username="admin", role="super_admin")
        if guest_tok and _secure_compare(candidate_tok, guest_tok):
            return Principal(user_id="guest", username="临时访客", role="guest")
        if candidate_tok.startswith("user."):
            p_hdr = _verify_user_cookie_token(candidate_tok)
            if p_hdr is not None:
                return p_hdr

    cookie = request.cookies.get(SESSION_COOKIE, "")
    if cookie:
        if cookie.startswith("user."):
            p_user = _verify_user_cookie_token(cookie)
            if p_user is not None:
                return p_user
        if admin_tok and (
            _secure_compare(cookie, _admin_cookie_token(admin_tok))
            or _secure_compare(cookie, _session_token(admin_tok))
        ):
            return Principal(user_id="super_admin", username="admin", role="super_admin")
        if guest_tok and _secure_compare(cookie, _guest_cookie_token(guest_tok)):
            return Principal(user_id="guest", username="临时访客", role="guest")

    legacy_cookie = request.cookies.get(LEGACY_SESSION_COOKIE, "")
    if legacy_cookie and admin_tok and _secure_compare(legacy_cookie, _legacy_session_token(admin_tok)):
        return Principal(user_id="super_admin", username="admin", role="super_admin")

    if not admin_tok and _is_loopback(request):
        return Principal(user_id="super_admin", username="admin", role="super_admin")
    return None


def _current_principal(request: Request) -> Principal:
    p = getattr(request.state, "principal", None) or _resolve_principal(request)
    if p is None:
        raise HTTPException(status_code=401, detail="未授权：请先登录")
    return p


def _is_guest(request: Request) -> bool:
    return _current_principal(request).is_guest


def _require_super_admin(request: Request) -> Principal:
    p = _current_principal(request)
    if not p.is_super_admin:
        raise HTTPException(status_code=403, detail="权限不足：仅平台超级管理员可执行该操作")
    return p


def _resolve_authorized_kb_scope(
    request: Request,
    requested_scope: str = "",
    require_write: bool = False,
) -> str:
    """严格校验并返回当前身份被授权读/写的知识库租户空间 ID (`admin_private` 或 `org_xxxx`)."""
    p = _current_principal(request)
    req_s = (requested_scope or "").strip()

    if p.is_super_admin:
        if not req_s or req_s == ADMIN_PRIVATE_SCOPE:
            return ADMIN_PRIVATE_SCOPE
        org = _user_org_store().get_org(req_s)
        if org is None:
            raise HTTPException(status_code=404, detail="目标企业空间不存在或已被删除")
        return req_s

    if p.role == "org_admin" and p.org_id:
        if req_s and req_s != p.org_id:
            raise HTTPException(status_code=403, detail="权限不足：无权访问其他企业或超管的知识库")
        return p.org_id

    if p.role == "org_member" and p.org_id:
        if require_write:
            raise HTTPException(
                status_code=403,
                detail="权限不足：企业普通成员仅拥有共享知识库只读检索权限，只有企业管理员可修改知识库内容",
            )
        if req_s and req_s != p.org_id:
            raise HTTPException(status_code=403, detail="权限不足：无权访问其他企业或超管的知识库")
        return p.org_id

    raise HTTPException(status_code=403, detail="权限不足：当前账号类型无长期知识库权限")


def _allow_key_update() -> bool:
    explicit = _env("ALLOW_KEY_UPDATE", "")
    if explicit != "":
        return explicit.strip() == "1"
    return _env("PUBLIC_DEMO") != "1"


def _client_ip(request: Request) -> str:
    if _trust_proxy():
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[-1].strip() or "unknown"
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
    elif any(h in request.headers for h in ("x-forwarded-for", "x-real-ip", "forwarded")):
        return "untrusted-proxy"
    return (request.client.host if request.client else "") or "unknown"


_RATE_BUCKETS: dict[str, deque[float]] = {}


def _rate_limit_response(request: Request) -> JSONResponse | None:
    method = request.method.upper()
    path = request.url.path
    policy: tuple[int, int] | None = None
    if path in ("/api/auth/login", "/api/auth/register", "/api/auth/logout"):
        policy = (10, 60)
    elif path in ("/api/agent/stream", "/api/research/stream"):
        policy = (int(_env("LLM_RATE_LIMIT", "24")), 60)
    elif path == "/api/upload" and method in ("POST", "PUT"):
        policy = (int(_env("UPLOAD_RATE_LIMIT", "12")), 60)
    elif method in ("POST", "PUT", "PATCH", "DELETE") and path.startswith("/api/"):
        policy = (int(_env("WRITE_RATE_LIMIT", "50")), 60)
    if policy is None:
        return None

    max_calls, window = policy
    now = time.monotonic()
    key = f"{path}:{_client_ip(request)}"
    bucket = _RATE_BUCKETS.setdefault(key, deque())
    while bucket and now - bucket[0] > window:
        bucket.popleft()
    if len(bucket) >= max_calls:
        retry_after = max(1, int(window - (now - bucket[0])))
        return JSONResponse(
            {"detail": f"请求过于频繁，请 {retry_after} 秒后重试"},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    bucket.append(now)
    if len(_RATE_BUCKETS) > 4096:
        stale_before = now - 120
        for stale_key, stamps in list(_RATE_BUCKETS.items()):
            if not stamps or stamps[-1] < stale_before:
                _RATE_BUCKETS.pop(stale_key, None)
    return None


def _apply_security_headers(response: Response, path: str, https: bool = False) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
    )
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    if https:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")


async def _read_upload_limited(file: UploadFile) -> bytes:
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过 15MB 上限")
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过 15MB 上限")
    return data


def _remove_upload_chunks(file_id: str, entry: dict[str, Any]) -> int:
    doc_ids = {
        entry.get("doc_id") or "",
        f"USR-{file_id[:8].upper()}",
        f"USR-{file_id[:4].upper()}",
    } - {""}
    chunk_ids = {
        entry.get("chunk_id") or "",
        f"IMG-U{file_id[:8].upper()}",
        f"IMG-U{file_id[:4].upper()}",
    } - {""}
    before = len(runtime.custom_chunks)
    runtime.custom_chunks = [
        c for c in runtime.custom_chunks if c.doc_id not in doc_ids and c.chunk_id not in chunk_ids
    ]
    return before - len(runtime.custom_chunks)


def _delete_upload_file(entry: dict[str, Any]) -> None:
    public_path = entry.get("path", "")
    if not public_path.startswith("/uploads/"):
        return
    target = (UPLOAD_DIR / public_path[len("/uploads/") :]).resolve()
    if UPLOAD_DIR.resolve() not in target.parents:
        return
    try:
        if target.is_file():
            target.unlink()
    except OSError:
        pass


async def _purge_scope_knowledge(kb_scope: str) -> int:
    """清理指定租户空间下的全部上传文件与知识分块（删除企业或清空指定空间时调用，绝不波及其他租户）."""
    removed = 0
    for fid, entry in list(UPLOAD_REGISTRY.items()):
        if _entry_scope(entry) == kb_scope:
            UPLOAD_REGISTRY.pop(fid, None)
            _remove_upload_chunks(fid, entry)
            _delete_upload_file(entry)
            removed += 1
    before_ck = len(runtime.custom_chunks)
    runtime.custom_chunks = [c for c in runtime.custom_chunks if _chunk_scope(c) != kb_scope]
    removed += max(0, before_ck - len(runtime.custom_chunks))
    runtime.scoped_folders.pop(kb_scope, None)
    if kb_scope == ADMIN_PRIVATE_SCOPE:
        all_seed_ids = {c.doc_id for c in build_seed_chunks(runtime.chunker)}
        runtime.deleted_seed_doc_ids = set(all_seed_ids)
        runtime.scoped_folders[ADMIN_PRIVATE_SCOPE] = []
    await runtime.rebuild_index()
    return removed


_docs_enabled = _env(
    "ENABLE_DOCS",
    "0" if _env("PUBLIC_DEMO") == "1" else "1",
).strip() == "1"
app = FastAPI(
    title="Lumina Multi-Tenant Conversational & Shared Knowledge Agent",
    version="2.0.0",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

_PUBLIC_API_PATHS = {
    "/api/health",
    "/api/auth/config",
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/logout",
}


def _body_too_large(request: Request, path: str) -> bool:
    if request.method.upper() not in ("POST", "PUT", "PATCH") or not path.startswith("/api/"):
        return False
    limit = 17 * 1024 * 1024 if path.startswith("/api/upload") else 2 * 1024 * 1024
    try:
        length = int(request.headers.get("content-length", "0"))
    except ValueError:
        return True
    return length > limit


@app.middleware("http")
async def _security_middleware(request: Request, call_next):
    path = request.url.path
    https = _is_https(request)

    if _body_too_large(request, path):
        denied = JSONResponse({"detail": "请求体过大"}, status_code=413)
        _apply_security_headers(denied, path, https)
        return denied

    if path in _PUBLIC_API_PATHS:
        limited = _rate_limit_response(request)
        if limited is not None:
            _apply_security_headers(limited, path, https)
            return limited
        response = await call_next(request)
        _apply_security_headers(response, path, https)
        return response

    protected = (
        path.startswith("/api/")
        or path == "/uploads"
        or path.startswith("/uploads/")
        or path in {"/docs", "/redoc", "/openapi.json"}
    )
    if protected:
        admin_tok = _access_token()
        principal = _resolve_principal(request)
        if admin_tok:
            if principal is None:
                denied = JSONResponse({"detail": "未授权：请先登录"}, status_code=401)
                _apply_security_headers(denied, path, https)
                return denied
        elif principal is None:
            denied = JSONResponse(
                {"detail": "服务端未配置 LUMINA_ACCESS_TOKEN，已拒绝远程请求"},
                status_code=403,
            )
            _apply_security_headers(denied, path, https)
            return denied

        request.state.principal = principal
        request.state.role = principal.role

        if path in {"/docs", "/redoc", "/openapi.json"} and not principal.is_super_admin:
            denied = JSONResponse({"detail": "权限不足：仅平台超级管理员可查看接口文档"}, status_code=403)
            _apply_security_headers(denied, path, https)
            return denied

        limited = _rate_limit_response(request)
        if limited is not None:
            _apply_security_headers(limited, path, https)
            return limited

    response = await call_next(request)
    _apply_security_headers(response, path, https)
    return response


@app.on_event("startup")
async def _on_startup() -> None:
    token = _access_token()
    if token and len(token) < 16:
        logger.warning("LUMINA_ACCESS_TOKEN 过短，建议使用至少 32 位随机字符串")
    await runtime.ensure_ready()


# ---------------- 认证、注册与管理接口 ----------------


@app.get("/api/health")
async def health() -> dict:
    return {"ok": True}


@app.get("/api/auth/config")
async def auth_config() -> dict:
    admin_configured = bool(_access_token())
    guest_configured = bool(_guest_token())
    reg_enabled = await asyncio.to_thread(_is_registration_enabled)
    return {
        "auth_required": admin_configured,
        "token_configured": admin_configured,
        "admin_configured": admin_configured,
        "guest_configured": guest_configured,
        "registration_enabled": reg_enabled,
        "guest_idle_minutes": int(_GUEST_TTL_SECONDS // 60),
    }


@app.post("/api/auth/login")
async def auth_login(req: AuthLoginRequest, request: Request) -> Response:
    selected_role = req.role
    raw_pwd = (req.password or req.token or "").strip()
    raw_user = (req.username or "").strip()

    if selected_role == "guest":
        guest_tok = _guest_token()
        if not guest_tok:
            raise HTTPException(status_code=400, detail="管理员尚未开启或设置临时访客通道")
        if not raw_pwd or not _secure_compare(raw_pwd, guest_tok):
            await asyncio.sleep(0.35)
            raise HTTPException(status_code=401, detail="访客口令错误")
        response = JSONResponse({"ok": True, "role": "guest", "username": "临时访客"})
        response.set_cookie(
            SESSION_COOKIE,
            _guest_cookie_token(guest_tok),
            max_age=7 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=_is_https(request),
            path="/",
        )
        existing_gctx = _verify_guest_ctx_cookie(request.cookies.get(GUEST_CTX_COOKIE, ""), guest_tok)
        gctx_val = request.cookies.get(GUEST_CTX_COOKIE, "") if existing_gctx else _issue_guest_ctx_cookie(guest_tok)
        response.set_cookie(
            GUEST_CTX_COOKIE,
            gctx_val,
            max_age=7 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=_is_https(request),
            path="/",
        )
        return response

    if not raw_pwd:
        raise HTTPException(status_code=400, detail="请输入登录密码")

    # 1. 平台超管认证：用户名留空或输入 admin/super_admin 且密码匹配 LUMINA_ACCESS_TOKEN
    admin_tok = _access_token()
    if raw_user.lower() in ("", "admin", "super_admin", "管理员"):
        if admin_tok and _secure_compare(raw_pwd, admin_tok):
            response = JSONResponse({"ok": True, "role": "super_admin", "username": "admin"})
            response.set_cookie(
                SESSION_COOKIE,
                _admin_cookie_token(admin_tok),
                max_age=7 * 24 * 3600,
                httponly=True,
                samesite="lax",
                secure=_is_https(request),
                path="/",
            )
            return response
        if not raw_user:
            await asyncio.sleep(0.35)
            raise HTTPException(status_code=401, detail="用户名或密码错误")

    # 2. 注册用户认证（个人用户 / 企业成员 / 企业管理员）
    try:
        user = await asyncio.to_thread(_user_org_store().authenticate_user, raw_user, raw_pwd)
    except PermissionError as exc:
        await asyncio.sleep(0.35)
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        await asyncio.sleep(0.35)
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    response = JSONResponse(
        {
            "ok": True,
            "role": user["role"],
            "username": user["username"],
            "org_id": user["orgId"],
            "org_name": user["orgName"],
        }
    )
    response.set_cookie(
        SESSION_COOKIE,
        _user_cookie_token(user["id"], user["sessionVer"]),
        max_age=7 * 24 * 3600,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path="/",
    )
    return response


@app.post("/api/auth/register")
async def auth_register(req: AuthRegisterRequest, request: Request) -> Response:
    """使用邀请码注册个人账号或企业成员/企业管理员账号，并自动完成首次登录."""
    enabled = await asyncio.to_thread(_is_registration_enabled)
    if not enabled:
        raise HTTPException(status_code=403, detail="管理员已暂停新用户注册")

    personal_code = await asyncio.to_thread(_personal_invite_code)
    quota = await asyncio.to_thread(_default_daily_quota)
    try:
        user = await asyncio.to_thread(
            _user_org_store().register_user,
            req.username,
            req.password,
            req.invite_code,
            personal_code,
            quota,
        )
    except ValueError as exc:
        await asyncio.sleep(0.25)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    response = JSONResponse(
        {
            "ok": True,
            "role": user["role"],
            "username": user["username"],
            "org_id": user["orgId"],
            "org_name": user["orgName"],
        }
    )
    response.set_cookie(
        SESSION_COOKIE,
        _user_cookie_token(user["id"], user["sessionVer"]),
        max_age=7 * 24 * 3600,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path="/",
    )
    return response


@app.post("/api/auth/logout")
async def auth_logout() -> Response:
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(LEGACY_SESSION_COOKIE, path="/")
    return response


@app.get("/api/admin/overview")
async def admin_users_and_orgs_overview(request: Request) -> dict:
    """平台超管全局用户、企业与注册邀请码管理总览."""
    _require_super_admin(request)
    await runtime.ensure_ready()
    reg_enabled = await asyncio.to_thread(_is_registration_enabled)
    p_code = await asyncio.to_thread(_personal_invite_code)
    def_quota = await asyncio.to_thread(_default_daily_quota)
    orgs = await asyncio.to_thread(_user_org_store().list_orgs)
    for o in orgs:
        o["docCount"] = runtime.count_scope_docs(o["id"])
    users = await asyncio.to_thread(_user_org_store().list_users)
    return {
        "ok": True,
        "registration_enabled": reg_enabled,
        "personal_invite_code": p_code,
        "default_daily_quota": def_quota,
        "organizations": orgs,
        "users": users,
    }


@app.post("/api/admin/registration-config")
async def admin_update_registration_config(req: AdminRegistrationConfigRequest, request: Request) -> dict:
    _require_super_admin(request)
    if req.registration_enabled is not None:
        await asyncio.to_thread(
            _settings_store().set,
            "registration_enabled",
            "1" if req.registration_enabled else "0",
        )
    if req.rotate_personal_code:
        new_code = generate_invite_code("PER")
        await asyncio.to_thread(_settings_store().set, "personal_invite_code", new_code)
    if req.default_daily_quota is not None:
        await asyncio.to_thread(_settings_store().set, "default_daily_quota", str(int(req.default_daily_quota)))
    return {
        "ok": True,
        "registration_enabled": await asyncio.to_thread(_is_registration_enabled),
        "personal_invite_code": await asyncio.to_thread(_personal_invite_code),
        "default_daily_quota": await asyncio.to_thread(_default_daily_quota),
    }


@app.post("/api/admin/orgs")
async def admin_create_org(req: AdminCreateOrgRequest, request: Request) -> dict:
    _require_super_admin(request)
    try:
        org = await asyncio.to_thread(_user_org_store().create_org, req.name, req.max_docs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    org["docCount"] = 0
    return {"ok": True, "organization": org}


@app.post("/api/admin/orgs/{org_id}/rotate-code")
async def admin_rotate_org_code(org_id: str, req: AdminRotateOrgCodeRequest, request: Request) -> dict:
    _require_super_admin(request)
    try:
        org = await asyncio.to_thread(_user_org_store().rotate_org_code, org_id, req.kind)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    org["docCount"] = runtime.count_scope_docs(org["id"])
    return {"ok": True, "organization": org}


@app.delete("/api/admin/orgs/{org_id}")
async def admin_delete_org(org_id: str, request: Request) -> dict:
    """删除企业空间：清理该企业名下的全部知识库文档并将原成员降为普通个人用户."""
    _require_super_admin(request)
    await runtime.ensure_ready()
    deleted = await asyncio.to_thread(_user_org_store().delete_org, org_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="企业不存在或已被删除")
    removed_docs = await _purge_scope_knowledge(org_id)
    return {"ok": True, "deleted": True, "removed_kb_items": removed_docs}


@app.patch("/api/admin/users/{user_id}")
async def admin_update_user(user_id: str, req: AdminUpdateUserRequest, request: Request) -> dict:
    _require_super_admin(request)
    try:
        updated = await asyncio.to_thread(
            _user_org_store().update_user,
            user_id,
            req.role,
            req.org_id,
            req.disabled,
            req.new_password,
            req.daily_quota,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "user": updated}


@app.delete("/api/admin/users/{user_id}")
async def admin_delete_user(user_id: str, request: Request) -> dict:
    _require_super_admin(request)
    deleted = await asyncio.to_thread(_user_org_store().delete_user, user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="该用户不存在")
    await asyncio.to_thread(_session_store().delete_owner_sessions, user_id)
    _USER_TEMP_BOXES.pop(user_id, None)
    return {"ok": True, "deleted": True}


@app.get("/api/org/info")
async def get_current_org_info(request: Request, org_id: str = "") -> dict:
    """企业管理员（或平台超管）查看本企业成员名单与成员邀请码."""
    p = _current_principal(request)
    await runtime.ensure_ready()
    target_oid = (org_id.strip() if p.is_super_admin and org_id.strip() else p.org_id)
    if not p.can_manage_org or not target_oid:
        raise HTTPException(status_code=403, detail="权限不足：仅企业管理员或平台超管可查看企业成员管理")
    org = await asyncio.to_thread(_user_org_store().get_org, target_oid)
    if org is None:
        raise HTTPException(status_code=404, detail="企业空间不存在")
    members = await asyncio.to_thread(_user_org_store().list_org_members, target_oid)
    info = {
        "id": org["id"],
        "name": org["name"],
        "memberInviteCode": org["memberInviteCode"],
        "maxDocs": org["maxDocs"],
        "docCount": runtime.count_scope_docs(target_oid),
        "memberCount": len(members),
    }
    if p.is_super_admin:
        info["adminInviteCode"] = org["adminInviteCode"]
    return {"ok": True, "organization": info, "members": members}


@app.delete("/api/org/members/{target_user_id}")
async def remove_member_from_org(target_user_id: str, request: Request, org_id: str = "") -> dict:
    p = _current_principal(request)
    target_oid = (org_id.strip() if p.is_super_admin and org_id.strip() else p.org_id)
    if not p.can_manage_org or not target_oid:
        raise HTTPException(status_code=403, detail="权限不足：仅企业管理员可移除本企业成员")
    if target_user_id == p.user_id:
        raise HTTPException(status_code=400, detail="不能移除当前登录的管理员自身")
    try:
        await asyncio.to_thread(
            _user_org_store().remove_org_member,
            target_oid,
            target_user_id,
            p.is_super_admin,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"ok": True, "removed": True}


@app.get("/api/config/guest-token")
async def get_guest_token_status(request: Request) -> dict:
    _require_super_admin(request)
    return {"ok": True, "guest_configured": bool(_guest_token())}


@app.post("/api/config/guest-token")
async def update_guest_token(req: GuestTokenUpdateRequest, request: Request) -> dict:
    _require_super_admin(request)
    cleaned = req.guest_token.strip()
    if any(ch in cleaned for ch in "\r\n"):
        raise HTTPException(status_code=400, detail="密码格式包含非法换行符")
    if not cleaned or cleaned.lower() == "clear":
        await asyncio.to_thread(_settings_store().set, "guest_token", "__DISABLED__")
        _GUEST_SANDBOXES.clear()
        return {"ok": True, "guest_configured": False}
    if len(cleaned) < 4:
        raise HTTPException(status_code=400, detail="访客口令至少需要 4 位字符")
    admin_tok = _access_token()
    if admin_tok and _secure_compare(cleaned, admin_tok):
        raise HTTPException(status_code=400, detail="安全限制：访客口令不能与平台超管密码相同")
    await asyncio.to_thread(_settings_store().set, "guest_token", cleaned)
    _GUEST_SANDBOXES.clear()
    return {"ok": True, "guest_configured": True}


# ---------------- 多用户隔离会话同步 + 访客同设备 30 分钟空闲清除 ----------------


@app.get("/api/sessions")
async def list_chat_sessions(request: Request) -> dict:
    p = _current_principal(request)
    if p.is_guest:
        sb = _get_guest_sandbox(request, create=False, touch=False)
        ordered = sorted(sb.sessions.values(), key=lambda x: x.get("updatedAt") or 0, reverse=True)
        return {"ok": True, "sessions": ordered, "ephemeral": True}
    sessions = await asyncio.to_thread(_session_store().list_sessions, True, None, p.user_id)
    return {"ok": True, "sessions": sessions}


@app.post("/api/sessions/sync")
async def sync_chat_sessions(req: SessionSyncRequest, request: Request) -> dict:
    p = _current_principal(request)
    if p.is_guest:
        sb = _get_guest_sandbox(request, create=False, touch=False)
        ordered = sorted(sb.sessions.values(), key=lambda x: x.get("updatedAt") or 0, reverse=True)
        return {"ok": True, "sessions": ordered, "ephemeral": True}
    raw_list = [s.model_dump() for s in req.sessions]
    merged = await asyncio.to_thread(_session_store().merge_sessions, raw_list, p.user_id)
    return {"ok": True, "sessions": merged}


@app.get("/api/sessions/{session_id}")
async def get_chat_session(session_id: str, request: Request) -> dict:
    p = _current_principal(request)
    if p.is_guest:
        sb = _get_guest_sandbox(request, create=False, touch=False)
        item_g = sb.sessions.get(session_id)
        if item_g is None:
            raise HTTPException(status_code=404, detail="临时会话已超过 30 分钟未活动被自动清除")
        return {"ok": True, "session": item_g}
    item = await asyncio.to_thread(_session_store().get_session, session_id, p.user_id)
    if item is None:
        raise HTTPException(status_code=404, detail="会话不存在或已被删除")
    return {"ok": True, "session": item}


@app.put("/api/sessions/{session_id}")
async def put_chat_session(session_id: str, req: SessionSaveRequest, request: Request) -> dict:
    p = _current_principal(request)
    raw_msgs = [m.model_dump() for m in req.messages]
    if p.is_guest:
        sb = _get_guest_sandbox(request, create=True, touch=True)
        norm_msgs = SessionStore._normalize_messages(raw_msgs)
        if not norm_msgs:
            sb.sessions.pop(session_id, None)
            return {"ok": True, "session": None, "ephemeral": True}
        now_ms = req.updatedAt if (req.updatedAt and req.updatedAt > 0) else int(time.time() * 1000)
        prev = sb.sessions.get(session_id)
        rec = {
            "id": session_id,
            "title": SessionStore._derive_title(req.title, norm_msgs),
            "createdAt": prev["createdAt"] if prev else now_ms,
            "updatedAt": now_ms,
            "rev": int((prev.get("rev") if prev else 0) or 0) + 1,
            "messages": norm_msgs,
        }
        sb.sessions[session_id] = rec
        if len(sb.sessions) > 30:
            oldest_sid = min(sb.sessions, key=lambda k: sb.sessions[k].get("updatedAt") or 0)
            sb.sessions.pop(oldest_sid, None)
        return {"ok": True, "session": rec, "ephemeral": True}

    saved = await asyncio.to_thread(
        _session_store().save_session,
        session_id,
        raw_msgs,
        req.title,
        req.updatedAt,
        req.baseRev,
        p.user_id,
    )
    return {"ok": True, "session": saved}


@app.delete("/api/sessions/{session_id}")
async def remove_chat_session(session_id: str, request: Request) -> dict:
    p = _current_principal(request)
    if p.is_guest:
        sb = _get_guest_sandbox(request, create=False, touch=True)
        existed = sb.sessions.pop(session_id, None) is not None
        return {"ok": True, "deleted": existed, "ephemeral": True}
    deleted = await asyncio.to_thread(_session_store().delete_session, session_id, p.user_id)
    return {"ok": True, "deleted": deleted}


# ---------------- 超管专享访客 3 天审计记录 ----------------


def _mask_ip_for_audit(raw_ip: str) -> str:
    ip = (raw_ip or "").strip()
    if not ip or ip in {"unknown", "untrusted-proxy"}:
        return ""
    if ip in {"127.0.0.1", "::1", "localhost"}:
        return "本机"
    if "." in ip:
        parts = ip.split(".")
        if len(parts) == 4:
            return f"{parts[0]}.{parts[1]}.*.*"
    if ":" in ip:
        parts = [p for p in ip.split(":") if p]
        if len(parts) >= 2:
            return f"{parts[0]}:{parts[1]}:*"
    return ip[:16]


def _resolve_guest_audit_ids(request: Request, client_session_id: str = "") -> tuple[str, str, str]:
    dev_key = _resolve_guest_device_key(request)
    raw_ip = _client_ip(request)
    visitor_code = hashlib.sha256(f"vtag:{dev_key}".encode("utf-8")).hexdigest()[:4]
    visitor_tag = f"访客 #{visitor_code}"
    clean_csid = "".join(ch for ch in (client_session_id or "")[:64] if ch.isalnum() or ch in ("-", "_"))
    sid_seed = f"{dev_key}:{clean_csid or 'main'}"
    guest_sid = "gs-" + hashlib.sha256(sid_seed.encode("utf-8")).hexdigest()[:16]
    return guest_sid, visitor_tag, _mask_ip_for_audit(raw_ip)


@app.get("/api/guest-logs")
async def list_guest_chat_logs(request: Request, owner_id: str = "") -> dict:
    _require_super_admin(request)
    g_store = _guest_log_store()
    guest_sessions = await asyncio.to_thread(g_store.list_sessions, 100)
    raw_user_sessions = await asyncio.to_thread(_session_store().list_non_super_admin_sessions, 200, owner_id)
    users = await asyncio.to_thread(_user_org_store().list_users)
    user_map = {u["id"]: u for u in users}

    enriched_user_sessions: list[dict[str, Any]] = []
    for s in raw_user_sessions:
        uid = s.get("ownerId", "")
        uinfo = user_map.get(uid)
        enriched_user_sessions.append(
            {
                **s,
                "username": uinfo["username"] if uinfo else f"已删除用户({uid[:6]})",
                "role": uinfo["role"] if uinfo else "personal",
                "orgId": uinfo["orgId"] if uinfo else "",
                "orgName": uinfo["orgName"] if uinfo else "",
            }
        )

    return {
        "ok": True,
        "retention_days": g_store.retention_days,
        "sessions": guest_sessions,
        "guest_sessions": guest_sessions,
        "user_sessions": enriched_user_sessions,
        "users": [
            {
                "id": u["id"],
                "username": u["username"],
                "role": u["role"],
                "orgId": u["orgId"],
                "orgName": u["orgName"],
            }
            for u in users
        ],
    }


@app.delete("/api/admin/user-sessions/{owner_id}/{client_session_id}")
async def admin_delete_registered_user_session(owner_id: str, client_session_id: str, request: Request) -> dict:
    _require_super_admin(request)
    clean_owner = (owner_id or "").strip()
    if not clean_owner or clean_owner == "super_admin":
        raise HTTPException(status_code=400, detail="无效的目标用户")
    deleted = await asyncio.to_thread(_session_store().delete_session, client_session_id, clean_owner)
    if not deleted:
        raise HTTPException(status_code=404, detail="该对话记录不存在或已被删除")
    return {"ok": True, "deleted": True}


@app.delete("/api/guest-logs")
async def clear_all_guest_chat_logs(request: Request) -> dict:
    _require_super_admin(request)
    cleared = await asyncio.to_thread(_guest_log_store().clear_all)
    return {"ok": True, "cleared": cleared}


@app.delete("/api/guest-logs/{guest_session_id}")
async def delete_single_guest_chat_log(guest_session_id: str, request: Request) -> dict:
    _require_super_admin(request)
    deleted = await asyncio.to_thread(_guest_log_store().delete_session, guest_session_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="该访客对话不存在或已过期清除")
    return {"ok": True, "deleted": True}


# ---------------- 系统状态与租户知识库空间视图 ----------------


@app.get("/api/status")
async def get_status(request: Request, kb_scope: str = "") -> dict:
    await runtime.ensure_ready()
    p = _current_principal(request)
    cfg = runtime.llm_client.config
    auth_req = bool(_access_token() or _guest_token())

    if p.is_guest:
        _prune_expired_sandboxes()
        gid = _resolve_guest_device_key(request)
        sb = _GUEST_SANDBOXES.get(gid)
        remain_sec = int(max(0.0, _GUEST_TTL_SECONDS - (time.monotonic() - sb.touched_at))) if sb else int(_GUEST_TTL_SECONDS)
        g_chunks = sb.chunks if sb else []
        g_text = [c for c in g_chunks if c.modality == "text"]
        g_img = [c for c in g_chunks if c.modality == "image"]
        return {
            "role": "guest",
            "username": p.username,
            "is_super_admin": False,
            "can_read_kb": False,
            "can_write_kb": False,
            "can_manage_org": False,
            "org_id": "",
            "org_name": "",
            "active_kb_scope": "",
            "available_kb_scopes": [],
            "guest_idle_ttl_seconds": int(_GUEST_TTL_SECONDS),
            "guest_idle_remaining_seconds": remain_sec,
            "guest_has_active_sandbox": bool(sb and (sb.sessions or sb.uploads)),
            "provider": cfg.provider,
            "model": cfg.model,
            "embedding_model": cfg.embedding_model,
            "is_live_llm": cfg.provider != "mock",
            "public_demo_locked": True,
            "allow_key_update": False,
            "auth_required": auth_req,
            "guest_configured": bool(_guest_token()),
            "total_chunks": len(g_chunks),
            "text_chunk_count": len(g_text),
            "image_chunk_count": len(g_img),
            "folders": [],
            "knowledge_items_truncated": False,
            "knowledge_items": [],
        }

    # 个人用户：无任何长期知识库权限
    if p.role == "personal":
        return {
            "role": "personal",
            "username": p.username,
            "is_super_admin": False,
            "can_read_kb": False,
            "can_write_kb": False,
            "can_manage_org": False,
            "org_id": "",
            "org_name": "",
            "daily_quota": p.daily_quota,
            "quota_used_today": p.quota_used,
            "active_kb_scope": "",
            "available_kb_scopes": [],
            "provider": cfg.provider,
            "model": cfg.model,
            "embedding_model": cfg.embedding_model,
            "is_live_llm": cfg.provider != "mock",
            "public_demo_locked": True,
            "allow_key_update": False,
            "auth_required": auth_req,
            "guest_configured": bool(_guest_token()),
            "total_chunks": 0,
            "text_chunk_count": 0,
            "image_chunk_count": 0,
            "folders": [],
            "knowledge_items_truncated": False,
            "knowledge_items": [],
        }

    # 企业成员 / 企业管理员 / 平台超管
    if p.is_super_admin:
        orgs = await asyncio.to_thread(_user_org_store().list_orgs)
        valid_org_ids = {o["id"] for o in orgs}
        active_scope = kb_scope.strip() if (kb_scope.strip() in valid_org_ids) else ADMIN_PRIVATE_SCOPE
        available_scopes = [
            {"id": ADMIN_PRIVATE_SCOPE, "name": "我的私有知识库"},
            *[{"id": o["id"], "name": f"企业：{o['name']}"} for o in orgs],
        ]
        guest_only_count = await asyncio.to_thread(_guest_log_store().count_sessions)
        reg_user_chat_count = await asyncio.to_thread(_session_store().count_non_super_admin_sessions)
        guest_log_count = guest_only_count + reg_user_chat_count
    else:
        active_scope = p.org_id
        available_scopes = [{"id": p.org_id, "name": f"企业：{p.org_name}"}]
        guest_log_count = 0

    scoped_chunks = runtime.chunks_for_scope(active_scope)
    text_chunks = [c for c in scoped_chunks if c.modality == "text"]
    img_chunks = [c for c in scoped_chunks if c.modality == "image"]

    payload: dict[str, Any] = {
        "role": p.role,
        "username": p.username,
        "is_super_admin": p.is_super_admin,
        "can_read_kb": p.can_read_kb,
        "can_write_kb": p.can_write_kb,
        "can_manage_org": p.can_manage_org,
        "org_id": p.org_id,
        "org_name": p.org_name,
        "daily_quota": p.daily_quota,
        "quota_used_today": p.quota_used,
        "active_kb_scope": active_scope,
        "available_kb_scopes": available_scopes,
        "provider": cfg.provider,
        "model": cfg.model,
        "embedding_model": cfg.embedding_model,
        "is_live_llm": cfg.provider != "mock",
        "public_demo_locked": False if p.is_super_admin else True,
        "allow_key_update": _allow_key_update() if p.is_super_admin else False,
        "auth_required": auth_req,
        "guest_configured": bool(_guest_token()),
        "total_chunks": len(scoped_chunks),
        "text_chunk_count": len(text_chunks),
        "image_chunk_count": len(img_chunks),
        "folders": runtime.all_folders(active_scope),
        "knowledge_items_truncated": len(scoped_chunks) > 50,
        "knowledge_items": [
            {
                "chunk_id": c.chunk_id,
                "doc_id": c.doc_id,
                "title": c.title,
                "modality": c.modality,
                "category": c.metadata.get("category", "general"),
                "section": c.metadata.get("section", c.title),
                "path": c.metadata.get("path", ""),
                "preview": c.content[:140],
            }
            for c in scoped_chunks[:50]
        ],
    }
    if p.is_super_admin:
        payload["guest_log_count"] = guest_log_count
    return payload


# ---------------- 知识库读写与按租户鉴权原文件下载 ----------------


async def _check_org_doc_cap(kb_scope: str) -> None:
    if kb_scope == ADMIN_PRIVATE_SCOPE:
        return
    org = await asyncio.to_thread(_user_org_store().get_org, kb_scope)
    if org is None:
        raise HTTPException(status_code=404, detail="所属企业空间不存在")
    max_docs = int(org.get("maxDocs") or 120)
    if runtime.count_scope_docs(kb_scope) >= max_docs:
        raise HTTPException(
            status_code=429,
            detail=f"该企业共享知识库已达容量上限（{max_docs} 份资料），请先由企业管理员清理旧资料",
        )


@app.get("/uploads/{saved_name}")
async def serve_scoped_upload_file(saved_name: str, request: Request) -> FileResponse:
    """按租户归属校验上传原文件访问权限：企业成员仅能查看本企业知识库文件，严禁通过猜文件名跨租户下载."""
    await runtime.ensure_ready()
    p = _current_principal(request)
    if not p.can_read_kb:
        raise HTTPException(status_code=403, detail="权限不足：当前账号无权访问云端知识库原文件")

    clean_name = Path(saved_name).name
    target = (UPLOAD_DIR / clean_name).resolve()
    if UPLOAD_DIR.resolve() not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    if not p.is_super_admin:
        public_path = f"/uploads/{clean_name}"
        matched = next((e for e in UPLOAD_REGISTRY.values() if e.get("path") == public_path), None)
        if matched is None or _entry_scope(matched) != p.org_id:
            raise HTTPException(status_code=403, detail="权限不足：无权访问其他企业或超管的私有文件")

    return FileResponse(str(target))


@app.post("/api/documents")
async def ingest_document(req: DocumentIngestRequest, request: Request) -> dict:
    scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=True)
    await runtime.ensure_ready()
    await _check_org_doc_cap(scope)
    doc_id = f"USR-{uuid.uuid4().hex[:8].upper()}"
    new_chunks = runtime.chunker.chunk_document(
        doc_id=doc_id,
        title=req.title.strip(),
        raw_text=req.content.strip(),
        base_metadata={"category": req.category.strip() or "未分类", "kb_scope": scope},
    )
    if not new_chunks:
        raise HTTPException(status_code=400, detail="文档内容为空，无法切分知识块")
    runtime.custom_chunks.extend(new_chunks)
    await runtime.rebuild_index()
    return {
        "ok": True,
        "doc_id": doc_id,
        "kb_scope": scope,
        "added_chunks": len(new_chunks),
        "total_chunks": len(runtime.chunks_for_scope(scope)),
    }


async def _handle_ephemeral_upload(
    box: _EphemeralSandbox,
    data: bytes,
    filename: str,
    kind: str,
    ingest: bool,
    limit_label: str,
) -> dict[str, Any]:
    if len(data) > _GUEST_MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"{limit_label}临时上传单个文件限制为 5MB")
    if len(box.uploads) >= _GUEST_MAX_FILES_PER_VISIT:
        box.uploads.pop(next(iter(box.uploads)), None)
    file_id = f"g{uuid.uuid4().hex[:11]}"
    result_g: dict[str, Any] = {
        "ok": True,
        "file_id": file_id,
        "filename": filename,
        "kind": kind,
        "url": "",
        "added_chunks": 0,
        "ephemeral": True,
    }
    if kind == "image":
        data_uri = image_to_data_uri(data, filename)
        img_id = f"IMG-G{file_id[1:9].upper()}"
        result_g["url"] = data_uri
        box.uploads[file_id] = {
            "filename": filename,
            "kind": kind,
            "path": data_uri,
            "data_uri": data_uri,
            "doc_id": img_id,
            "chunk_id": img_id,
            "category": "临时会话",
            "created_at": int(time.time() * 1000),
        }
        if ingest:
            desc_resp = await runtime.llm_client.vision_chat(
                "请用中文详细描述这张图片：主体内容、图中所有可读文字(OCR)、图表/架构含义，200字以内。",
                [data_uri],
            )
            caption = desc_resp.content.strip() or filename
            box.chunks.append(
                DocumentChunk(
                    chunk_id=img_id,
                    doc_id=img_id,
                    title=f"临时图片：{filename}",
                    content=f"【临时图像 | {filename}】{caption}",
                    modality="image",
                    metadata={"category": "临时会话", "path": data_uri, "kb_scope": "__ephemeral__"},
                )
            )
            await box.rebuild(runtime.llm_client)
            result_g.update({"added_chunks": 1, "chunk_id": img_id, "caption": caption})
        return result_g

    try:
        text = extract_text(data, filename).strip()
    except Exception as exc:
        detail = f"文件解析失败: {exc}" if _env("DEBUG") == "1" else "文件解析失败，请检查文件格式后重试"
        raise HTTPException(status_code=400, detail=detail) from exc
    if len(text) < 5:
        raise HTTPException(status_code=400, detail="未能从文件中抽取到有效文字")
    doc_id = f"USR-G{file_id[1:9].upper()}"
    box.uploads[file_id] = {
        "filename": filename,
        "kind": kind,
        "path": "",
        "doc_id": doc_id,
        "category": "临时会话",
        "created_at": int(time.time() * 1000),
    }
    new_chunks = runtime.chunker.chunk_document(
        doc_id=doc_id,
        title=Path(filename).stem,
        raw_text=text[:100000],
        base_metadata={"category": "临时会话", "source_file": filename, "kb_scope": "__ephemeral__"},
    )
    box.chunks.extend(new_chunks)
    await box.rebuild(runtime.llm_client)
    result_g.update(
        {
            "doc_id": doc_id,
            "added_chunks": len(new_chunks),
            "chars": len(text),
            "total_chunks": len(box.chunks),
        }
    )
    return result_g


@app.post("/api/upload")
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    ingest: bool = Form(default=True),
    category: str = Form(default="upload"),
    kb_scope: str = Form(default=""),
    target: str = Form(default="auto"),
) -> dict:
    """统一文件上传接口：
    - 平台超管 / 企业管理员：落盘持久化到对应私有库或企业共享知识库；
    - 企业普通成员 / 个人用户 / 临时访客：若尝试写入持久化知识库 (target='kb') 直接 403 拒绝；
      在聊天框发送临时图片/文档时仅存入 30 分钟内存沙箱供当次问答解读，绝不修改企业知识库或写磁盘。
    """
    await runtime.ensure_ready()
    p = _current_principal(request)
    filename = Path(file.filename or "upload.bin").name
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型 {ext}，支持: {', '.join(sorted(SUPPORTED_EXTS))}")
    data = await _read_upload_limited(file)
    kind = file_kind(filename)

    if not p.can_write_kb:
        if target == "kb":
            raise HTTPException(status_code=403, detail="权限不足：当前身份无权向知识库上传持久化文件")
        if p.is_guest:
            sb = _get_guest_sandbox(request, create=True, touch=True)
            return await _handle_ephemeral_upload(sb, data, filename, kind, ingest, "访客")
        ubox = _get_user_temp_box(p.user_id, create=True, touch=True)
        return await _handle_ephemeral_upload(ubox, data, filename, kind, False if kind == "image" else True, "当前账号")

    scope = _resolve_authorized_kb_scope(request, kb_scope, require_write=True)
    await _check_org_doc_cap(scope)

    file_id = uuid.uuid4().hex[:12]
    saved_name = f"{file_id}{ext}"
    (UPLOAD_DIR / saved_name).write_bytes(data)
    public_path = f"/uploads/{saved_name}"
    clean_cat = (category or "upload").strip() or "未分类"
    result: dict[str, Any] = {
        "ok": True,
        "file_id": file_id,
        "filename": filename,
        "kind": kind,
        "url": public_path,
        "kb_scope": scope,
        "added_chunks": 0,
    }

    if kind == "image":
        data_uri = image_to_data_uri(data, filename)
        img_id = f"IMG-U{file_id[:8].upper()}"
        UPLOAD_REGISTRY[file_id] = {
            "filename": filename,
            "kind": kind,
            "path": public_path,
            "data_uri": data_uri,
            "doc_id": img_id,
            "chunk_id": img_id,
            "category": clean_cat,
            "kb_scope": scope,
            "created_at": int(time.time() * 1000),
        }
        if ingest:
            desc_resp = await runtime.llm_client.vision_chat(
                "请用中文详细描述这张图片：主体内容、图中所有可读文字(OCR)、图表/架构含义，200字以内。",
                [data_uri],
            )
            caption = desc_resp.content.strip() or filename
            runtime.custom_chunks.append(
                DocumentChunk(
                    chunk_id=img_id,
                    doc_id=img_id,
                    title=f"上传图片：{filename}",
                    content=f"【图像资产 | {clean_cat} | {filename}】{caption}",
                    modality="image",
                    metadata={"category": clean_cat, "path": public_path, "kb_scope": scope},
                )
            )
            await runtime.rebuild_index()
            result.update({"added_chunks": 1, "chunk_id": img_id, "caption": caption})
        return result

    try:
        text = extract_text(data, filename).strip()
    except Exception as exc:
        logger.exception("file parse failed filename=%s", filename)
        detail = f"文件解析失败: {exc}" if _env("DEBUG") == "1" else "文件解析失败，请检查文件格式后重试"
        raise HTTPException(status_code=400, detail=detail) from exc
    if len(text) < 5:
        raise HTTPException(status_code=400, detail="未能从文件中抽取到有效文字（扫描版 PDF 请转为图片上传）")
    doc_id = f"USR-{file_id[:8].upper()}"
    UPLOAD_REGISTRY[file_id] = {
        "filename": filename,
        "kind": kind,
        "path": public_path,
        "doc_id": doc_id,
        "category": clean_cat,
        "kb_scope": scope,
        "created_at": int(time.time() * 1000),
    }
    new_chunks = runtime.chunker.chunk_document(
        doc_id=doc_id,
        title=Path(filename).stem,
        raw_text=text[:200000],
        base_metadata={"category": clean_cat, "source_file": filename, "kb_scope": scope},
    )
    runtime.custom_chunks.extend(new_chunks)
    await runtime.rebuild_index()
    result.update(
        {
            "doc_id": doc_id,
            "added_chunks": len(new_chunks),
            "chars": len(text),
            "total_chunks": len(runtime.chunks_for_scope(scope)),
        }
    )
    return result


@app.put("/api/upload/{file_id}")
async def update_uploaded_file(
    file_id: str,
    request: Request,
    file: UploadFile = File(...),
    ingest: bool = Form(default=True),
    category: str = Form(default="upload"),
    kb_scope: str = Form(default=""),
) -> dict:
    await runtime.ensure_ready()
    entry = UPLOAD_REGISTRY.get(file_id)
    if not entry:
        raise HTTPException(status_code=404, detail="文件不存在或已被删除")
    entry_sc = _entry_scope(entry)
    scope = _resolve_authorized_kb_scope(request, kb_scope or entry_sc, require_write=True)
    if entry_sc != scope:
        raise HTTPException(status_code=403, detail="权限不足：无法修改其他知识库空间的文件")

    filename = Path(file.filename or entry.get("filename") or "upload.bin").name
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型 {ext}，支持: {', '.join(sorted(SUPPORTED_EXTS))}")
    data = await _read_upload_limited(file)
    clean_cat = (category or entry.get("category") or "upload").strip() or "未分类"

    kind = file_kind(filename)
    new_chunks: list[DocumentChunk] = []
    data_uri = ""
    caption = ""
    if kind == "image":
        data_uri = image_to_data_uri(data, filename)
        if ingest:
            desc_resp = await runtime.llm_client.vision_chat(
                "请用中文详细描述这张图片：主体内容、图中所有可读文字(OCR)、图表/架构含义，200字以内。",
                [data_uri],
            )
            caption = desc_resp.content.strip() or filename
            img_id = entry.get("chunk_id") or entry.get("doc_id") or f"IMG-U{file_id[:8].upper()}"
            new_chunks.append(
                DocumentChunk(
                    chunk_id=img_id,
                    doc_id=img_id,
                    title=f"上传图片：{filename}",
                    content=f"【图像资产 | {clean_cat} | {filename}】{caption}",
                    modality="image",
                    metadata={"category": clean_cat, "path": f"/uploads/{file_id}{ext}", "kb_scope": scope},
                )
            )
    else:
        try:
            text = extract_text(data, filename).strip()
        except Exception as exc:
            detail = f"文件解析失败: {exc}" if _env("DEBUG") == "1" else "文件解析失败，请检查文件格式后重试"
            raise HTTPException(status_code=400, detail=detail) from exc
        if len(text) < 5:
            raise HTTPException(status_code=400, detail="未能从文件中抽取到有效文字")
        doc_id = entry.get("doc_id") or f"USR-{file_id[:8].upper()}"
        new_chunks = runtime.chunker.chunk_document(
            doc_id=doc_id,
            title=Path(filename).stem,
            raw_text=text[:200000],
            base_metadata={"category": clean_cat, "source_file": filename, "kb_scope": scope},
        )
        if not new_chunks:
            raise HTTPException(status_code=400, detail="文档内容为空，无法切分知识块")

    _remove_upload_chunks(file_id, entry)
    _delete_upload_file(entry)
    saved_name = f"{file_id}{ext}"
    (UPLOAD_DIR / saved_name).write_bytes(data)
    public_path = f"/uploads/{saved_name}"

    now_ms = int(time.time() * 1000)
    new_entry: dict[str, Any] = {
        "filename": filename,
        "kind": kind,
        "path": public_path,
        "category": clean_cat,
        "kb_scope": scope,
        "created_at": entry.get("created_at") or now_ms,
        "updated_at": now_ms,
    }
    if kind == "image":
        img_id = entry.get("chunk_id") or entry.get("doc_id") or f"IMG-U{file_id[:8].upper()}"
        new_entry.update({"data_uri": data_uri, "doc_id": img_id, "chunk_id": img_id})
    else:
        new_entry["doc_id"] = entry.get("doc_id") or f"USR-{file_id[:8].upper()}"
    UPLOAD_REGISTRY[file_id] = new_entry
    runtime.custom_chunks.extend(new_chunks)
    await runtime.rebuild_index()

    result: dict[str, Any] = {
        "ok": True,
        "file_id": file_id,
        "filename": filename,
        "kind": kind,
        "url": public_path,
        "added_chunks": len(new_chunks),
        "total_chunks": len(runtime.chunks_for_scope(scope)),
    }
    if kind == "image":
        result["chunk_id"] = new_entry["chunk_id"]
        if caption:
            result["caption"] = caption
    else:
        result["doc_id"] = new_entry["doc_id"]
        result["chars"] = len(text)
    return result


@app.post("/api/upload/{file_id}/ingest")
async def toggle_image_ingest(file_id: str, request: Request, enable: bool = True) -> dict:
    p = _current_principal(request)
    if not p.can_write_kb:
        box = _get_guest_sandbox(request, create=False, touch=True) if p.is_guest else _get_user_temp_box(p.user_id, create=False, touch=True)
        entry = box.uploads.get(file_id)
        if not entry or entry.get("kind") != "image":
            raise HTTPException(status_code=404, detail="临时图片附件不存在")
        return {"ok": True, "ingested": False, "ephemeral": True}

    await runtime.ensure_ready()
    entry = UPLOAD_REGISTRY.get(file_id)
    if not entry or entry.get("kind") != "image":
        raise HTTPException(status_code=404, detail="图片附件不存在")
    scope = _resolve_authorized_kb_scope(request, _entry_scope(entry), require_write=True)
    if _entry_scope(entry) != scope:
        raise HTTPException(status_code=403, detail="权限不足")

    _remove_upload_chunks(file_id, entry)
    img_id = entry.get("chunk_id") or f"IMG-U{file_id[:8].upper()}"
    if enable:
        data_uri = entry.get("data_uri", "")
        desc_resp = await runtime.llm_client.vision_chat(
            "请用中文详细描述这张图片：主体内容、图中所有可读文字(OCR)、图表/架构含义，200字以内。",
            [data_uri],
        )
        caption = desc_resp.content.strip() or entry.get("filename", img_id)
        category = entry.get("category", "upload")
        runtime.custom_chunks.append(
            DocumentChunk(
                chunk_id=img_id,
                doc_id=img_id,
                title=f"上传图片：{entry.get('filename', img_id)}",
                content=f"【图像资产 | {category}】{caption}",
                modality="image",
                metadata={"category": category, "path": entry.get("path", ""), "kb_scope": scope},
            )
        )
    await runtime.rebuild_index()
    return {"ok": True, "ingested": enable, "chunk_id": img_id, "total_chunks": len(runtime.chunks_for_scope(scope))}


@app.delete("/api/upload/{file_id}")
async def delete_uploaded_file(file_id: str, request: Request, kb_scope: str = "") -> dict:
    p = _current_principal(request)
    if file_id.startswith("g") and not p.can_write_kb:
        box = _get_guest_sandbox(request, create=False, touch=True) if p.is_guest else _get_user_temp_box(p.user_id, create=False, touch=True)
        entry = box.uploads.pop(file_id, None)
        if not entry:
            raise HTTPException(status_code=404, detail="临时附件不存在或已过期")
        doc_id = entry.get("doc_id", "")
        chunk_id = entry.get("chunk_id", "")
        before = len(box.chunks)
        box.chunks = [c for c in box.chunks if c.doc_id != doc_id and c.chunk_id != chunk_id]
        await box.rebuild(runtime.llm_client)
        return {"ok": True, "file_id": file_id, "removed_chunks": before - len(box.chunks), "total_chunks": len(box.chunks)}

    await runtime.ensure_ready()
    existing = UPLOAD_REGISTRY.get(file_id)
    if not existing:
        raise HTTPException(status_code=404, detail="文件不存在或已被删除")
    entry_sc = _entry_scope(existing)
    scope = _resolve_authorized_kb_scope(request, kb_scope or entry_sc, require_write=True)
    if entry_sc != scope:
        raise HTTPException(status_code=403, detail="权限不足：无法删除其他知识库空间的文件")

    UPLOAD_REGISTRY.pop(file_id, None)
    removed_chunks = _remove_upload_chunks(file_id, existing)
    _delete_upload_file(existing)
    await runtime.rebuild_index()
    return {
        "ok": True,
        "file_id": file_id,
        "removed_chunks": removed_chunks,
        "total_chunks": len(runtime.chunks_for_scope(scope)),
    }


@app.get("/api/uploads")
async def list_uploads(request: Request, kb_scope: str = "") -> dict:
    """列出当前身份有权访问的知识库文档列表（企业普通成员以只读模式查看，个人用户与访客禁止访问持久化知识库）."""
    await runtime.ensure_ready()
    p = _current_principal(request)
    if not p.can_read_kb:
        return {"items": [], "total": 0, "folders": [], "read_only": True, "kb_scope": "", "has_deleted_seeds": False}

    scope = _resolve_authorized_kb_scope(request, kb_scope, require_write=False)
    scoped_custom = [c for c in runtime.custom_chunks if _chunk_scope(c) == scope]
    chunk_counts: dict[str, int] = {}
    for chunk in scoped_custom:
        chunk_counts[chunk.doc_id] = chunk_counts.get(chunk.doc_id, 0) + 1

    scoped_uploads = {fid: e for fid, e in UPLOAD_REGISTRY.items() if _entry_scope(e) == scope}
    file_doc_ids = {e.get("doc_id") for e in scoped_uploads.values() if e.get("doc_id")}
    items: list[dict[str, Any]] = []
    for file_id, entry in scoped_uploads.items():
        doc_id = entry.get("doc_id", "")
        items.append(
            {
                "type": "file",
                "file_id": file_id,
                "doc_id": doc_id,
                "filename": entry.get("filename", ""),
                "kind": entry.get("kind", "document"),
                "url": entry.get("path", ""),
                "category": entry.get("category", "upload"),
                "chunks": chunk_counts.get(doc_id, 0),
                "created_at": entry.get("created_at"),
                "updated_at": entry.get("updated_at") or entry.get("created_at"),
            }
        )

    grouped: dict[str, list[DocumentChunk]] = {}
    for chunk in scoped_custom:
        if chunk.doc_id in file_doc_ids:
            continue
        grouped.setdefault(chunk.doc_id, []).append(chunk)
    for doc_id, chunks in grouped.items():
        first = chunks[0]
        meta = first.metadata or {}
        items.append(
            {
                "type": "text",
                "file_id": None,
                "doc_id": doc_id,
                "filename": first.title,
                "kind": first.modality,
                "url": "",
                "category": meta.get("category", "未分类"),
                "chunks": len(chunks),
                "created_at": None,
                "updated_at": None,
            }
        )

    items.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or 0, reverse=True)

    if scope == ADMIN_PRIVATE_SCOPE:
        seed_grouped: dict[str, list[DocumentChunk]] = {}
        for sc in runtime.active_seed_chunks():
            seed_grouped.setdefault(sc.doc_id, []).append(sc)
        for doc_id, schunks in seed_grouped.items():
            first = schunks[0]
            meta = first.metadata or {}
            items.append(
                {
                    "type": "seed",
                    "file_id": None,
                    "doc_id": doc_id,
                    "filename": first.title,
                    "kind": first.modality,
                    "url": meta.get("path", ""),
                    "category": meta.get("category", "seed"),
                    "chunks": len(schunks),
                    "created_at": 0,
                    "updated_at": 0,
                }
            )

    return {
        "items": items,
        "total": len(items),
        "folders": runtime.all_folders(scope),
        "kb_scope": scope,
        "read_only": not p.can_write_kb,
        "has_deleted_seeds": len(runtime.deleted_seed_doc_ids) > 0 if scope == ADMIN_PRIVATE_SCOPE else False,
    }


def _apply_doc_meta_update(kb_scope: str, doc_id: str, new_title: str | None, new_folder: str | None) -> bool:
    found = False
    clean_title = new_title.strip() if new_title is not None else None
    clean_folder = (new_folder.strip() or "未分类") if new_folder is not None else None

    matched_doc_id = doc_id
    matched_chunk_id: str | None = None
    for fid, entry in UPLOAD_REGISTRY.items():
        if _entry_scope(entry) != kb_scope:
            continue
        if doc_id in (entry.get("doc_id"), entry.get("chunk_id"), fid):
            found = True
            matched_doc_id = entry.get("doc_id") or doc_id
            matched_chunk_id = entry.get("chunk_id")
            if clean_title:
                entry["filename"] = clean_title
            if clean_folder is not None:
                entry["category"] = clean_folder
            entry["updated_at"] = time.time()
            break

    for c in runtime.custom_chunks:
        if _chunk_scope(c) != kb_scope:
            continue
        if c.doc_id == matched_doc_id or c.chunk_id == doc_id or (matched_chunk_id and c.chunk_id == matched_chunk_id):
            found = True
            if clean_title:
                c.title = clean_title
            if clean_folder is not None:
                c.metadata["category"] = clean_folder

    if kb_scope == ADMIN_PRIVATE_SCOPE:
        seed_ids = {c.doc_id for c in build_seed_chunks(runtime.chunker) if c.doc_id not in runtime.deleted_seed_doc_ids}
        if matched_doc_id in seed_ids:
            found = True
            ov = runtime.seed_overrides.setdefault(matched_doc_id, {})
            if clean_title:
                ov["title"] = clean_title
            if clean_folder is not None:
                ov["folder"] = clean_folder

    scope_flist = runtime._folder_list_for(kb_scope)
    if found and clean_folder and clean_folder not in scope_flist:
        scope_flist.append(clean_folder)
    return found


@app.patch("/api/documents/{doc_id}")
async def update_document_meta(doc_id: str, req: DocumentMetaUpdateRequest, request: Request) -> dict:
    scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=True)
    await runtime.ensure_ready()
    if req.title is None and req.folder is None:
        raise HTTPException(status_code=400, detail="请至少提供新名称或目标文件夹")
    if not _apply_doc_meta_update(scope, doc_id, req.title, req.folder):
        raise HTTPException(status_code=404, detail="当前知识库空间内未找到该文档")
    runtime.sync_metadata_fast()
    return {"ok": True, "doc_id": doc_id, "kb_scope": scope, "folders": runtime.all_folders(scope)}


@app.post("/api/documents/batch-folder")
async def batch_assign_folder(req: BatchFolderRequest, request: Request) -> dict:
    scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=True)
    await runtime.ensure_ready()
    folder = req.folder.strip() or "未分类"
    updated = 0
    for did in req.doc_ids:
        if _apply_doc_meta_update(scope, did, None, folder):
            updated += 1
    if updated == 0:
        raise HTTPException(status_code=404, detail="未找到任何可更新的文档")
    scope_flist = runtime._folder_list_for(scope)
    if folder not in scope_flist:
        scope_flist.append(folder)
    runtime.sync_metadata_fast()
    return {"ok": True, "updated": updated, "folder": folder, "folders": runtime.all_folders(scope)}


@app.post("/api/folders")
async def create_folder(req: FolderCreateRequest, request: Request) -> dict:
    scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=True)
    await runtime.ensure_ready()
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="文件夹名称不能为空")
    scope_flist = runtime._folder_list_for(scope)
    if name not in scope_flist:
        scope_flist.append(name)
        runtime.save_persisted_state()
    return {"ok": True, "folder": name, "kb_scope": scope, "folders": runtime.all_folders(scope)}


def _rename_folder_impl(kb_scope: str, old_name: str, new_name: str) -> dict:
    old_clean = old_name.strip()
    new_clean = new_name.strip()
    if not old_clean or old_clean == "未分类":
        raise HTTPException(status_code=400, detail="无法重命名默认分组「未分类」")
    if not new_clean:
        raise HTTPException(status_code=400, detail="新文件夹名称不能为空")
    if old_clean == new_clean:
        return {"ok": True, "old_name": old_clean, "new_name": new_clean, "updated": 0, "folders": runtime.all_folders(kb_scope)}

    updated = 0
    scope_flist = runtime._folder_list_for(kb_scope)
    runtime.scoped_folders[kb_scope] = [new_clean if f == old_clean else f for f in scope_flist]
    if new_clean not in runtime.scoped_folders[kb_scope]:
        runtime.scoped_folders[kb_scope].append(new_clean)

    for entry in UPLOAD_REGISTRY.values():
        if _entry_scope(entry) != kb_scope:
            continue
        cat = (entry.get("category") or "upload").strip() or "未分类"
        if cat == old_clean:
            entry["category"] = new_clean
            entry["updated_at"] = time.time()
            updated += 1

    for c in runtime.custom_chunks:
        if _chunk_scope(c) != kb_scope:
            continue
        cat = str((c.metadata or {}).get("category") or "未分类").strip() or "未分类"
        if cat == old_clean:
            c.metadata["category"] = new_clean
            updated += 1

    if kb_scope == ADMIN_PRIVATE_SCOPE:
        for sc in runtime.active_seed_chunks():
            cat = str((sc.metadata or {}).get("category") or "未分类").strip() or "未分类"
            if cat == old_clean:
                runtime.seed_overrides.setdefault(sc.doc_id, {})["folder"] = new_clean
                updated += 1
        for ov in runtime.seed_overrides.values():
            if (ov.get("folder") or "").strip() == old_clean:
                ov["folder"] = new_clean

    runtime.sync_metadata_fast()
    return {
        "ok": True,
        "old_name": old_clean,
        "new_name": new_clean,
        "updated": updated,
        "folders": runtime.all_folders(kb_scope),
    }


async def _delete_folder_impl(kb_scope: str, target_name: str, delete_docs: bool = False) -> dict:
    target = target_name.strip()
    if not target or target == "未分类":
        raise HTTPException(status_code=400, detail="无法删除默认分组「未分类」")

    runtime.scoped_folders[kb_scope] = [f for f in runtime._folder_list_for(kb_scope) if f != target]
    removed_docs = 0

    if delete_docs:
        for fid, entry in list(UPLOAD_REGISTRY.items()):
            if _entry_scope(entry) != kb_scope:
                continue
            cat = (entry.get("category") or "upload").strip() or "未分类"
            if cat == target:
                UPLOAD_REGISTRY.pop(fid, None)
                _remove_upload_chunks(fid, entry)
                _delete_upload_file(entry)
                removed_docs += 1

        before_custom = len(runtime.custom_chunks)
        runtime.custom_chunks = [
            c
            for c in runtime.custom_chunks
            if _chunk_scope(c) != kb_scope
            or (str((c.metadata or {}).get("category") or "未分类").strip() or "未分类") != target
        ]
        if len(runtime.custom_chunks) < before_custom:
            removed_docs += before_custom - len(runtime.custom_chunks)

        if kb_scope == ADMIN_PRIVATE_SCOPE:
            for sc in runtime.active_seed_chunks():
                cat = str((sc.metadata or {}).get("category") or "未分类").strip() or "未分类"
                if cat == target:
                    runtime.deleted_seed_doc_ids.add(sc.doc_id)
                    runtime.seed_overrides.pop(sc.doc_id, None)
                    removed_docs += 1

        await runtime.rebuild_index()
        return {"ok": True, "deleted_docs": removed_docs, "folders": runtime.all_folders(kb_scope)}

    for entry in UPLOAD_REGISTRY.values():
        if _entry_scope(entry) != kb_scope:
            continue
        cat = (entry.get("category") or "upload").strip() or "未分类"
        if cat == target:
            entry["category"] = "未分类"
            entry["updated_at"] = time.time()

    for c in runtime.custom_chunks:
        if _chunk_scope(c) != kb_scope:
            continue
        cat = str((c.metadata or {}).get("category") or "未分类").strip() or "未分类"
        if cat == target:
            c.metadata["category"] = "未分类"

    if kb_scope == ADMIN_PRIVATE_SCOPE:
        for sc in runtime.active_seed_chunks():
            cat = str((sc.metadata or {}).get("category") or "未分类").strip() or "未分类"
            if cat == target:
                runtime.seed_overrides.setdefault(sc.doc_id, {})["folder"] = "未分类"
        for ov in runtime.seed_overrides.values():
            if (ov.get("folder") or "").strip() == target:
                ov["folder"] = "未分类"

    runtime.sync_metadata_fast()
    return {"ok": True, "deleted_docs": 0, "folders": runtime.all_folders(kb_scope)}


@app.post("/api/folders/rename")
async def rename_folder_post(req: FolderRenameRequest, request: Request) -> dict:
    scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=True)
    await runtime.ensure_ready()
    return _rename_folder_impl(scope, req.old_name, req.new_name)


@app.post("/api/folders/delete")
async def delete_folder_post(req: FolderDeleteRequest, request: Request) -> dict:
    scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=True)
    await runtime.ensure_ready()
    return await _delete_folder_impl(scope, req.name, delete_docs=req.delete_docs)


@app.patch("/api/folders/{folder_name}")
async def rename_folder(folder_name: str, req: FolderCreateRequest, request: Request) -> dict:
    scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=True)
    await runtime.ensure_ready()
    return _rename_folder_impl(scope, folder_name, req.name)


@app.delete("/api/folders/{folder_name}")
async def delete_folder(
    folder_name: str,
    request: Request,
    delete_docs: bool = False,
    kb_scope: str = Query(default=""),
) -> dict:
    scope = _resolve_authorized_kb_scope(request, kb_scope, require_write=True)
    await runtime.ensure_ready()
    return await _delete_folder_impl(scope, folder_name, delete_docs=delete_docs)


@app.get("/api/documents/{doc_id}")
async def get_document_detail(doc_id: str, request: Request, kb_scope: str = "") -> dict:
    """查看知识库中单个文档或图像的详情（企业普通成员拥有本企业知识库只读预览权，越权必拦）."""
    scope = _resolve_authorized_kb_scope(request, kb_scope, require_write=False)
    await runtime.ensure_ready()

    matched_entry: dict[str, Any] | None = None
    matched_file_id: str | None = None
    for fid, entry in UPLOAD_REGISTRY.items():
        if _entry_scope(entry) != scope:
            continue
        if doc_id in (entry.get("doc_id"), entry.get("chunk_id"), fid):
            matched_entry = entry
            matched_file_id = fid
            break

    target_doc_id = (matched_entry.get("doc_id") if matched_entry else None) or doc_id
    target_chunk_id = matched_entry.get("chunk_id") if matched_entry else None

    chunks = [
        c
        for c in runtime.chunks_for_scope(scope)
        if c.doc_id == target_doc_id or c.chunk_id == doc_id or (target_chunk_id and c.chunk_id == target_chunk_id)
    ]

    if not chunks and not matched_entry:
        raise HTTPException(status_code=404, detail="文档不存在或无权查看")

    first = chunks[0] if chunks else None
    meta = (first.metadata or {}) if first else {}
    seed_ids = {c.doc_id for c in build_seed_chunks(runtime.chunker)} if scope == ADMIN_PRIVATE_SCOPE else set()

    if matched_entry is not None:
        item_type = "file"
        title = matched_entry.get("filename") or (first.title if first else doc_id)
        kind = matched_entry.get("kind") or (first.modality if first else "document")
        url = matched_entry.get("path", "")
        category = matched_entry.get("category") or meta.get("category", "upload")
    elif first is not None and first.doc_id in seed_ids:
        item_type = "seed"
        title = first.title
        kind = first.modality
        url = meta.get("path", "")
        category = meta.get("category", "seed")
    else:
        item_type = "text"
        title = first.title if first else doc_id
        kind = first.modality if first else "text"
        url = meta.get("path", "")
        category = meta.get("category", "custom")

    return {
        "doc_id": target_doc_id,
        "file_id": matched_file_id,
        "title": title,
        "kind": kind,
        "type": item_type,
        "category": category,
        "kb_scope": scope,
        "url": url,
        "chunk_count": len(chunks),
        "chunks": [
            {
                "chunk_id": c.chunk_id,
                "modality": c.modality,
                "section": (c.metadata or {}).get("section", c.title),
                "content": c.content,
            }
            for c in chunks
        ],
    }


@app.delete("/api/documents/{doc_id}")
async def delete_custom_document(doc_id: str, request: Request, kb_scope: str = "") -> dict:
    scope = _resolve_authorized_kb_scope(request, kb_scope, require_write=True)
    await runtime.ensure_ready()

    for file_id, entry in list(UPLOAD_REGISTRY.items()):
        if _entry_scope(entry) == scope and entry.get("doc_id") == doc_id:
            return await delete_uploaded_file(file_id, request, kb_scope=scope)

    before = len(runtime.custom_chunks)
    runtime.custom_chunks = [
        c for c in runtime.custom_chunks if not (_chunk_scope(c) == scope and c.doc_id == doc_id)
    ]
    removed = before - len(runtime.custom_chunks)
    if removed > 0:
        await runtime.rebuild_index()
        return {
            "ok": True,
            "doc_id": doc_id,
            "removed_chunks": removed,
            "total_chunks": len(runtime.chunks_for_scope(scope)),
        }

    if scope == ADMIN_PRIVATE_SCOPE:
        seed_matches = [c for c in runtime.active_seed_chunks() if c.doc_id == doc_id]
        if seed_matches:
            runtime.deleted_seed_doc_ids.add(doc_id)
            await runtime.rebuild_index()
            return {
                "ok": True,
                "doc_id": doc_id,
                "removed_chunks": len(seed_matches),
                "total_chunks": len(runtime.chunks_for_scope(scope)),
            }

    raise HTTPException(status_code=404, detail="文档不存在或无权删除")


@app.post("/api/kb/clear")
async def clear_all_knowledge(request: Request, kb_scope: str = "") -> dict:
    """清空当前目标知识库空间（仅清空所选企业或私有空间，绝不影响其他企业或超管库）."""
    scope = _resolve_authorized_kb_scope(request, kb_scope, require_write=True)
    await runtime.ensure_ready()
    await _purge_scope_knowledge(scope)
    return {"ok": True, "kb_scope": scope, "total_chunks": 0}


@app.post("/api/kb/restore-seeds")
async def restore_seed_knowledge(request: Request) -> dict:
    _require_super_admin(request)
    await runtime.ensure_ready()
    runtime.deleted_seed_doc_ids.clear()
    await runtime.rebuild_index()
    return {"ok": True, "total_chunks": len(runtime.chunks_for_scope(ADMIN_PRIVATE_SCOPE))}


# ---------------- 模型密钥配置 ----------------

_ALL_PROVIDER_KEY_ENVS = ("DASHSCOPE_API_KEY", "DEEPSEEK_API_KEY", "LLM_API_KEY")


def _write_api_key_to_env(key: str | None) -> None:
    env_path = ROOT_DIR / ".env"
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    except OSError:
        lines = []
    drop_keys = set(_ALL_PROVIDER_KEY_ENVS) if key is None else {"DASHSCOPE_API_KEY"}
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k_name = stripped.split("=", 1)[0].strip()
            if k_name in drop_keys:
                continue
        kept.append(line)
    if key:
        kept.append(f"DASHSCOPE_API_KEY={key}")
    payload = "\n".join(kept).rstrip()
    if payload:
        payload += "\n"
    if not payload and not env_path.exists():
        return
    tmp_path = env_path.with_name(".env.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, env_path)
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass


@app.post("/api/config/apikey")
async def update_api_key(req: ApiKeyUpdateRequest, request: Request) -> dict:
    _require_super_admin(request)
    if not _allow_key_update():
        raise HTTPException(status_code=403, detail="服务端已锁定密钥修改（LUMINA_ALLOW_KEY_UPDATE=0）")

    cleaned = req.api_key.strip()
    if any(ch in cleaned for ch in "\r\n"):
        raise HTTPException(status_code=400, detail="API Key 格式非法")
    if not cleaned or cleaned.lower() == "clear":
        _write_api_key_to_env(None)
        for env_k in _ALL_PROVIDER_KEY_ENVS:
            os.environ.pop(env_k, None)
    else:
        _write_api_key_to_env(cleaned)
        os.environ["DASHSCOPE_API_KEY"] = cleaned

    await runtime.rebuild_index()
    cfg = runtime.llm_client.config
    return {
        "ok": True,
        "provider": cfg.provider,
        "model": cfg.model,
        "is_live_llm": cfg.provider != "mock",
    }


def _infer_folder_from_query(query: str, folders: list[str]) -> str | None:
    q = query.strip().lower()
    if not q:
        return None
    candidates = [f for f in folders if f and f != "未分类" and len(f) >= 2]
    candidates.sort(key=len, reverse=True)
    matched = [f for f in candidates if f.lower() in q]
    if len(matched) == 1:
        return matched[0]
    for f in matched:
        if f"{f.lower()}文件夹" in q or f"{f.lower()} 文件夹" in q:
            return f
    return None


async def _drain_task_events(
    coro: Coroutine[Any, Any, Any],
    event_queue: asyncio.Queue[dict[str, Any]],
    result_box: dict[str, Any],
) -> AsyncIterator[str]:
    task = asyncio.create_task(coro)
    try:
        while not task.done() or not event_queue.empty():
            if task.done() and event_queue.empty():
                break
            wait_ev = asyncio.create_task(event_queue.get())
            done_set, _ = await asyncio.wait(
                {task, wait_ev}, return_when=asyncio.FIRST_COMPLETED
            )
            if wait_ev in done_set:
                ev_obj = wait_ev.result()
                yield f"data: {json.dumps(ev_obj, ensure_ascii=False)}\n\n"
            else:
                wait_ev.cancel()
                while not event_queue.empty():
                    ev_obj = event_queue.get_nowait()
                    yield f"data: {json.dumps(ev_obj, ensure_ascii=False)}\n\n"
                break
        result_box["value"] = await task
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


# ---------------- 统一多租户 SSE 流式对话与知识库研究引擎 ----------------


@app.post("/api/agent/stream")
@app.post("/api/research/stream")
async def stream_agent(req: AgentStreamRequest, request: Request) -> StreamingResponse:
    """统一 SSE 流式入口：按当前认证身份自动强制限定知识库租户作用域 (kb_scope) 与每日防盗刷配额."""
    await runtime.ensure_ready()
    p = _current_principal(request)
    is_guest = p.is_guest

    if is_guest:
        if (req.kb_scope or "").strip():
            raise HTTPException(status_code=403, detail="权限不足：临时访客无权指定知识库空间")
        sb = _get_guest_sandbox(request, create=True, touch=True)
        active_uploads = sb.uploads
        active_retriever = sb.retriever
        active_chat_agent = sb.chat_agent
        active_research_agent = sb.agent
        active_kb_scope: str | None = "__ephemeral__" if sb.chunks else None
        active_folders: list[str] = []
        guest_audit_sid, guest_visitor_tag, guest_ip_masked = _resolve_guest_audit_ids(request, req.session_id)
    elif p.role == "personal":
        if (req.kb_scope or "").strip():
            raise HTTPException(status_code=403, detail="权限不足：个人用户无权访问知识库空间")
        ubox = _get_user_temp_box(p.user_id, create=False, touch=True)
        active_uploads = ubox.uploads
        has_temp_chunks = bool(ubox.chunks)
        active_retriever = ubox.retriever if has_temp_chunks else runtime.retriever
        active_chat_agent = ubox.chat_agent if has_temp_chunks else runtime.chat_agent
        active_research_agent = ubox.agent if has_temp_chunks else runtime.agent
        active_kb_scope = "__ephemeral__" if has_temp_chunks else None
        active_folders = []
        guest_audit_sid, guest_visitor_tag, guest_ip_masked = "", "", ""
    elif p.role == "org_member":
        scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=False)
        ubox = _get_user_temp_box(p.user_id, create=False, touch=True)
        active_uploads = ubox.uploads
        use_temp_doc = any(fid in ubox.uploads and ubox.uploads[fid].get("kind") == "document" for fid in req.attachments)
        active_retriever = ubox.retriever if use_temp_doc else runtime.retriever
        active_chat_agent = ubox.chat_agent if use_temp_doc else runtime.chat_agent
        active_research_agent = ubox.agent if use_temp_doc else runtime.agent
        active_kb_scope = "__ephemeral__" if use_temp_doc else scope
        active_folders = [] if use_temp_doc else runtime.all_folders(scope)
        guest_audit_sid, guest_visitor_tag, guest_ip_masked = "", "", ""
    else:
        # super_admin 或 org_admin
        scope = _resolve_authorized_kb_scope(request, req.kb_scope, require_write=False)
        active_uploads = (
            UPLOAD_REGISTRY
            if p.is_super_admin
            else {fid: e for fid, e in UPLOAD_REGISTRY.items() if _entry_scope(e) == scope}
        )
        active_retriever = runtime.retriever
        active_chat_agent = runtime.chat_agent
        active_research_agent = runtime.agent
        active_kb_scope = scope
        active_folders = runtime.all_folders(scope)
        guest_audit_sid, guest_visitor_tag, guest_ip_masked = "", "", ""

    # 普通注册用户每日配额前置校验（超额直接返回 HTTP 429，防止个人 API 余额被异常滥用；超管不受限）
    has_valid_input = bool(req.query.strip()) or any(fid in active_uploads for fid in req.attachments)
    if has_valid_input and not p.is_super_admin and not p.is_guest:
        allowed, used_now, cap_limit = await asyncio.to_thread(_user_org_store().consume_daily_quota, p.user_id)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"今日提问次数已达上限（{used_now}/{cap_limit} 次），明日自动恢复或联系管理员调高额度。",
            )

    async def _event_gen() -> AsyncIterator[str]:
        tracer = TraceCollector()
        event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        think_t0: float | None = None
        think_t1: float | None = None
        guest_user_logged = False
        guest_stream_parts: list[str] = []
        guest_final_reply = ""
        guest_final_route = "chat"
        guest_completed = False

        def push_reasoning(piece: str) -> None:
            nonlocal think_t0, think_t1
            if piece:
                now_p = time.perf_counter()
                if think_t0 is None:
                    think_t0 = now_p
                think_t1 = now_p
                event_queue.put_nowait({"type": "reasoning_delta", "delta": piece})

        def push_token(piece: str) -> None:
            nonlocal think_t1
            if piece:
                if think_t0 is not None and think_t1 is None:
                    think_t1 = time.perf_counter()
                if is_guest:
                    guest_stream_parts.append(piece)
                event_queue.put_nowait({"type": "token_delta", "delta": piece})

        def calc_reasoning_ms() -> int:
            if think_t0 is None:
                return 0
            end_p = think_t1 if think_t1 is not None else time.perf_counter()
            return max(100, int((end_p - think_t0) * 1000))

        try:
            raw_q = req.query.strip()
            image_uris = [
                active_uploads[fid]["data_uri"]
                for fid in req.attachments
                if fid in active_uploads and active_uploads[fid].get("data_uri")
            ]
            doc_entries = [
                active_uploads[fid]
                for fid in req.attachments
                if fid in active_uploads and active_uploads[fid].get("kind") == "document"
            ]

            if not raw_q and not image_uris and not doc_entries:
                yield f"data: {json.dumps({'type': 'error', 'message': '请输入消息或添加附件后再发送'}, ensure_ascii=False)}\n\n"
                return

            if is_guest:
                att_names = [
                    str(active_uploads[fid].get("filename") or fid)
                    for fid in req.attachments
                    if fid in active_uploads
                ]
                att_prefix = f"[上传附件: {', '.join(att_names)}] " if att_names else ""
                user_audit_text = f"{att_prefix}{raw_q}".strip() or "[发送附件]"
                await asyncio.to_thread(
                    _guest_log_store().append_message,
                    guest_audit_sid,
                    guest_visitor_tag,
                    guest_ip_masked,
                    "user",
                    user_audit_text,
                    "chat",
                )
                guest_user_logged = True

            if image_uris:
                guest_final_route = "vision"
                reason = f"检测到 {len(image_uris)} 张图片附件 -> 多模态视觉模型 ({runtime.llm_client.config.vision_model})"
                yield f"data: {json.dumps({'type': 'route_decision', 'route': 'chat', 'reason': reason}, ensure_ascii=False)}\n\n"
                hist = [{"role": h.role, "content": h.content} for h in req.history[-8:]]
                vision_prompt = raw_q or "请查看这张图片，识别图中内容与文字并作清晰解读。"
                box: dict[str, Any] = {}
                async for sse_chunk in _drain_task_events(
                    runtime.llm_client.vision_chat_stream(
                        vision_prompt,
                        image_uris,
                        history=hist,
                        on_token=push_token,
                        tracer=tracer,
                    ),
                    event_queue,
                    box,
                ):
                    yield sse_chunk
                vresp = box["value"]
                guest_final_reply = vresp.content.strip()
                guest_completed = True
                done_vision = {
                    "type": "chat_reply",
                    "route": "vision",
                    "route_reason": reason,
                    "reply_markdown": guest_final_reply,
                    "reasoning_content": "",
                    "reasoning_ms": 0,
                    "used_tools": [{"name": "vision_understanding", "arguments": "", "output": ""}],
                    "trace": tracer.summary(),
                }
                yield f"data: {json.dumps(done_vision, ensure_ascii=False)}\n\n"
                return

            effective_query = raw_q
            if not effective_query and doc_entries:
                names = "、".join(e.get("filename", "上传文档") for e in doc_entries)
                effective_query = f"{names} 核心内容要点"

            can_filter_folder = bool(active_kb_scope and active_kb_scope != "__ephemeral__")
            explicit_folder = (req.folder.strip() or None) if can_filter_folder else None
            inferred_folder = (
                _infer_folder_from_query(effective_query, active_folders)
                if (can_filter_folder and not explicit_folder)
                else None
            )
            target_folder = explicit_folder or inferred_folder

            with tracer.start_span("router:intent_classify", kind="node", requested_mode=req.agent_mode):
                route, route_reason = IntentRouter.decide_route(
                    query=effective_query,
                    retriever=active_retriever,
                    requested_mode="research" if (doc_entries and req.agent_mode == "auto") else req.agent_mode,
                    kb_scope=active_kb_scope,
                )
            guest_final_route = route
            if route == "research" and target_folder:
                tag = "已选定" if explicit_folder else "已自动识别并锁定"
                route_reason = f"{route_reason} · {tag}文件夹「{target_folder}」"
            if req.web_search:
                route_reason = f"{route_reason} · 🌐 联网已开启"
            if req.deep_thinking:
                route_reason = f"{route_reason} · 💭 深度思考已开启"

            yield f"data: {json.dumps({'type': 'route_decision', 'route': route, 'reason': route_reason, 'web_search': req.web_search, 'deep_thinking': req.deep_thinking}, ensure_ascii=False)}\n\n"

            if route == "chat":
                hist_dicts = [{"role": h.role, "content": h.content} for h in req.history]
                box = {}
                async for sse_chunk in _drain_task_events(
                    active_chat_agent.chat_turn(
                        user_message=effective_query,
                        history=hist_dicts,
                        report_style=req.report_style,
                        enable_web_search=req.web_search,
                        enable_thinking=req.deep_thinking,
                        kb_scope=active_kb_scope,
                        on_token=push_token,
                        on_reasoning=push_reasoning,
                        tracer=tracer,
                    ),
                    event_queue,
                    box,
                ):
                    yield sse_chunk
                chat_res = box["value"]
                guest_final_reply = chat_res["reply"]
                guest_completed = True
                done_chat = {
                    "type": "chat_reply",
                    "route": "chat",
                    "web_search": req.web_search,
                    "deep_thinking": req.deep_thinking,
                    "route_reason": route_reason,
                    "reply_markdown": chat_res["reply"],
                    "reasoning_content": chat_res.get("reasoning") or "",
                    "reasoning_ms": calc_reasoning_ms() if chat_res.get("reasoning") else 0,
                    "used_tools": chat_res["used_tools"],
                    "trace": tracer.summary(),
                }
                yield f"data: {json.dumps(done_chat, ensure_ascii=False)}\n\n"
                return

            hist_dicts = [{"role": h.role, "content": h.content} for h in req.history]

            async def _collect_research():
                last_state = None
                async for ev, state in active_research_agent.research_stream(
                    query=effective_query,
                    retrieval_mode=req.retrieval_mode,
                    report_style=req.report_style,
                    folder=target_folder,
                    kb_scope=active_kb_scope,
                    enable_web_search=req.web_search,
                    enable_thinking=req.deep_thinking,
                    max_iterations=req.max_iterations,
                    history=hist_dicts,
                    on_token=push_token,
                    on_reasoning=push_reasoning,
                    tracer=tracer,
                ):
                    last_state = state
                    frame = {
                        "type": ev.event,
                        "node": ev.node,
                        "step_index": ev.step_index,
                        "duration_ms": ev.duration_ms,
                        "detail": ev.detail,
                        "sub_queries": state.sub_queries,
                        "critic_notes": state.critic_notes,
                        "text_evidences": sorted(
                            state.text_evidences.values(), key=lambda x: x["score"], reverse=True
                        ),
                        "image_evidences": sorted(
                            state.image_evidences.values(), key=lambda x: x["score"], reverse=True
                        ),
                    }
                    event_queue.put_nowait(frame)
                return last_state

            box = {}
            async for sse_chunk in _drain_task_events(_collect_research(), event_queue, box):
                yield sse_chunk
            final_state = box.get("value")

            if final_state is not None:
                guest_final_reply = final_state.report_markdown
                guest_completed = True
                done_payload = {
                    "type": "final_report",
                    "route": "research",
                    "web_search": req.web_search,
                    "deep_thinking": req.deep_thinking,
                    "route_reason": route_reason,
                    "report_markdown": final_state.report_markdown,
                    "reasoning_content": final_state.reasoning_content or "",
                    "reasoning_ms": calc_reasoning_ms() if final_state.reasoning_content else 0,
                    "verified_citations": final_state.verified_citations,
                    "hallucinated_citations": final_state.hallucinated_citations,
                    "sub_queries": final_state.sub_queries,
                    "executed_queries": final_state.executed_queries,
                    "critic_notes": final_state.critic_notes,
                    "text_evidences": sorted(
                        final_state.text_evidences.values(), key=lambda x: x["score"], reverse=True
                    ),
                    "image_evidences": sorted(
                        final_state.image_evidences.values(), key=lambda x: x["score"], reverse=True
                    ),
                    "trace": tracer.summary(),
                }
                yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except Exception as exc:
            request_id = uuid.uuid4().hex[:8]
            logger.exception("stream failed request_id=%s", request_id)
            message = "服务处理失败，请稍后重试"
            if _env("DEBUG") == "1":
                message = f"{type(exc).__name__}: {exc}"
            err_payload = {"type": "error", "message": message, "request_id": request_id}
            yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
        finally:
            if is_guest and guest_user_logged:
                reply_to_save = (guest_final_reply or "".join(guest_stream_parts)).strip()
                if reply_to_save:
                    if not guest_completed:
                        reply_to_save = f"{reply_to_save}\n\n*(访客中途停止或关闭页面)*"
                    try:
                        _guest_log_store().append_message(
                            guest_audit_sid,
                            guest_visitor_tag,
                            guest_ip_masked,
                            "assistant",
                            reply_to_save,
                            guest_final_route,
                        )
                    except Exception:
                        logger.debug("guest reply audit save skipped", exc_info=True)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/assets/{asset_name}")
async def serve_diagram_asset(asset_name: str) -> Response:
    stem = Path(asset_name).stem
    alias_map = {
        "rag_rrf_pipeline": "hybrid_rag_rrf",
        "clip_embedding_space": "hybrid_rag_rrf",
    }
    key = alias_map.get(stem, stem)
    svg = SVG_ASSETS.get(key)
    if svg is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return Response(content=svg, media_type="image/svg+xml")


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"), headers={"Cache-Control": "no-cache"})
