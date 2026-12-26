"""Lumina Stage 5：FastAPI + SSE 实时流式后端服务（支持智能意图路由：日常多轮对话 + 知识库深度研究）.

支持本地一键启动与云端容器化公网部署（Hugging Face Spaces / Render / Docker 通用）。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, AsyncIterator, Coroutine

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent.chat_agent import GeneralChatAgent, IntentRouter
from app.agent.deep_research import DeepResearchAgent
from app.api.assets import SVG_ASSETS
from app.core.config import LLMConfig
from app.core.database import AppSettingsStore, EmbeddingCacheStore, SessionStore
from app.core.llm_client import AsyncLLMClient
from app.core.trace import TraceCollector
from app.evolution.engine import EvolutionStore, SelfEvolutionEngine, render_organ_iframe_html
from app.evolution.sandbox import SkillSandboxError
from app.rag.chunker import DocumentChunk, SemanticChunker
from app.rag.file_parser import SUPPORTED_EXTS, extract_text, file_kind, image_to_data_uri
from app.rag.hybrid_retriever import HybridMultimodalRetriever
from app.rag.knowledge_seed import build_seed_chunks

ROOT_DIR = Path(__file__).resolve().parents[2]
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
DATA_DIR = ROOT_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
EVOLUTION_DIR = DATA_DIR / "evolution"
KB_STATE_PATH = DATA_DIR / "kb_state.json"
SESSION_DB_PATH = DATA_DIR / "lumina.db"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
EVOLUTION_DIR.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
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
# file_id -> {"filename", "kind", "path", "data_uri"(图片), "doc_id", "chunk_id"(图片)}
UPLOAD_REGISTRY: dict[str, dict] = {}


class ChatTurnItem(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., max_length=30000)


class AgentStreamRequest(BaseModel):
    query: str = Field(default="", max_length=4000, description="用户输入消息（有附件时允许为空）")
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


class DocumentMetaUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    folder: str | None = Field(default=None, max_length=60)


class BatchFolderRequest(BaseModel):
    doc_ids: list[str] = Field(..., min_length=1, max_length=200)
    folder: str = Field(default="未分类", max_length=60)


class FolderCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


class FolderRenameRequest(BaseModel):
    old_name: str = Field(..., min_length=1, max_length=60)
    new_name: str = Field(..., min_length=1, max_length=60)


class FolderDeleteRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    delete_docs: bool = Field(default=False)


class ApiKeyUpdateRequest(BaseModel):
    api_key: str = Field(default="", max_length=256)


class GuestTokenUpdateRequest(BaseModel):
    guest_token: str = Field(default="", max_length=256)


class EvolutionProposeRequest(BaseModel):
    hint: str = Field(default="", max_length=600, description="想找哪方面的灵感（留空自动推荐网页美化+日常实用组合）")
    sources: list[str] = Field(default_factory=lambda: ["github", "bilibili"], max_length=4)
    mode_origin: str = Field(default="manual", pattern="^(manual|auto)$")
    replace_pending: bool = Field(default=True)


class EvolutionCreateRequest(BaseModel):
    goal: str = Field(default="", max_length=1200, description="直接进化需求描述")
    proposal_id: str = Field(default="", max_length=80, description="管理员确认感兴趣的提案 ID")
    sources: list[str] = Field(default_factory=lambda: ["github", "bilibili"], max_length=4)
    forage_online: bool = Field(default=False, description="是否额外联网采集")
    mode_origin: str = Field(default="manual", pattern="^(manual|auto)$")


class EvolutionOrganPatchRequest(BaseModel):
    status: str | None = Field(default=None, pattern="^(active|draft|disabled)$")
    pinned: bool | None = Field(default=None)


class EvolutionSkillInvokeRequest(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)


class EvolutionStateSaveRequest(BaseModel):
    state: dict[str, Any] = Field(default_factory=dict)


class EvolutionThemeSaveRequest(BaseModel):
    theme: dict[str, Any] = Field(default_factory=dict)


class EvolutionAutoConfigRequest(BaseModel):
    auto_enabled: bool | None = Field(default=None)
    interval_hours: int | None = Field(default=None, ge=6, le=168)
    sources: list[str] | None = Field(default=None, max_length=4)
    daily_token_budget: int | None = Field(default=None, ge=3000, le=100000)


class LuminaRuntime:
    """管理全局检索引擎、持久化知识库、日常对话 Agent 与深度研究状态机实例."""

    def __init__(self) -> None:
        self.chunker = SemanticChunker(chunk_size=260, chunk_overlap=50)
        self.custom_chunks: list[DocumentChunk] = []
        # 默认初始为空库（0 文本 · 0 图像），仅在用户手动点击「加载示例」时载入内置示例
        self.deleted_seed_doc_ids: set[str] = {c.doc_id for c in build_seed_chunks(self.chunker)}
        self.folders: list[str] = []
        self.seed_overrides: dict[str, dict[str, str]] = {}
        self.llm_client = AsyncLLMClient()
        self.retriever = HybridMultimodalRetriever(llm_client=self.llm_client, rrf_k=60)
        self.agent = DeepResearchAgent(llm_client=self.llm_client, retriever=self.retriever)
        self.chat_agent = GeneralChatAgent(llm_client=self.llm_client, retriever=self.retriever)
        self._rebuild_lock = asyncio.Lock()
        self._initialized = False

    def load_persisted_state(self) -> None:
        """从 data/kb_state.json 恢复用户上传文档、导入文本、文件夹及已删除的内置示例记录."""
        if not KB_STATE_PATH.is_file():
            return
        try:
            raw = json.loads(KB_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return

        self.deleted_seed_doc_ids = set(raw.get("deleted_seed_doc_ids") or [])
        self.folders = [
            str(f).strip()
            for f in (raw.get("folders") or [])
            if isinstance(f, str) and f.strip()
        ]
        self.seed_overrides = {
            str(k): dict(v)
            for k, v in (raw.get("seed_overrides") or {}).items()
            if isinstance(v, dict)
        }
        self.custom_chunks = [
            DocumentChunk(
                chunk_id=c["chunk_id"],
                doc_id=c["doc_id"],
                title=c["title"],
                content=c["content"],
                modality=c.get("modality", "text"),
                metadata=dict(c.get("metadata") or {}),
            )
            for c in (raw.get("custom_chunks") or [])
            if isinstance(c, dict) and c.get("chunk_id") and c.get("doc_id")
        ]

        UPLOAD_REGISTRY.clear()
        for fid, entry in (raw.get("uploads") or {}).items():
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            if item.get("kind") == "image" and item.get("path", "").startswith("/uploads/"):
                disk_file = UPLOAD_DIR / item["path"][len("/uploads/") :]
                if disk_file.is_file():
                    item["data_uri"] = image_to_data_uri(disk_file.read_bytes(), item.get("filename") or disk_file.name)
            UPLOAD_REGISTRY[fid] = item

    def save_persisted_state(self) -> None:
        """将当前知识库状态持久化到 data/kb_state.json（不保存体积较大的 base64 data_uri）."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        serializable_uploads = {
            fid: {k: v for k, v in entry.items() if k != "data_uri"}
            for fid, entry in UPLOAD_REGISTRY.items()
        }
        payload = {
            "deleted_seed_doc_ids": sorted(self.deleted_seed_doc_ids),
            "folders": sorted(set(self.folders)),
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
        chunks: list[DocumentChunk] = []
        for c in build_seed_chunks(self.chunker):
            if c.doc_id in self.deleted_seed_doc_ids:
                continue
            ov = self.seed_overrides.get(c.doc_id)
            if ov:
                if ov.get("title"):
                    c.title = ov["title"]
                if ov.get("folder"):
                    c.metadata["category"] = ov["folder"]
            chunks.append(c)
        return chunks

    def all_folders(self) -> list[str]:
        """汇总所有手动创建的文件夹与生效文档所在的文件夹列表."""
        found: set[str] = {f.strip() for f in self.folders if f.strip()}
        for entry in UPLOAD_REGISTRY.values():
            cat = (entry.get("category") or "upload").strip() or "未分类"
            found.add(cat)
        for c in self.active_seed_chunks() + self.custom_chunks:
            cat = str((c.metadata or {}).get("category") or "未分类").strip() or "未分类"
            found.add(cat)
        return sorted(found)

    def sync_metadata_fast(self) -> None:
        """在不重新请求 Embedding 的前提下，立即同步标题与文件夹元数据到内存索引并落盘."""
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
        """在锁保护下先完整构建新索引与新 Agent 快照，再一次性原子替换引用，确保旧并发请求不受干扰."""
        new_llm = AsyncLLMClient(
            LLMConfig.from_env(),
            embedding_cache=_embedding_cache(),
        )
        new_retriever = HybridMultimodalRetriever(llm_client=new_llm, rrf_k=60)
        all_chunks = self.active_seed_chunks() + list(self.custom_chunks)
        await new_retriever.index_chunks(all_chunks)
        new_agent = DeepResearchAgent(llm_client=new_llm, retriever=new_retriever)
        new_chat_agent = GeneralChatAgent(
            llm_client=new_llm,
            retriever=new_retriever,
            evolution_engine=_evolution_engine(),
        )

        self.llm_client = new_llm
        self.retriever = new_retriever
        self.agent = new_agent
        self.chat_agent = new_chat_agent
        self.save_persisted_state()
        self._initialized = True

    async def rebuild_index(self) -> None:
        async with self._rebuild_lock:
            await self._rebuild_unlocked()


# 确保 .env 中的访问令牌/限流配置在读取前已加载（不覆盖已有环境变量）
LLMConfig._load_local_dotenv()
_SESSION_STORE_CACHE: dict[Path, SessionStore] = {}
_EMBED_CACHE_POOL: dict[Path, EmbeddingCacheStore] = {}
_SETTINGS_STORE_CACHE: dict[Path, AppSettingsStore] = {}
_EVO_ENGINE_CACHE: dict[Path, SelfEvolutionEngine] = {}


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


def _evolution_engine() -> SelfEvolutionEngine:
    db_path = Path(SESSION_DB_PATH)
    eng = _EVO_ENGINE_CACHE.get(db_path)
    if eng is None:
        store = EvolutionStore(db_path=db_path, skills_dir=Path(EVOLUTION_DIR) / "skills")
        eng = SelfEvolutionEngine(store=store, settings=_settings_store())
        _EVO_ENGINE_CACHE[db_path] = eng
    return eng


runtime = LuminaRuntime()


class _GuestEphemeralSandbox:
    """访客单次页面生命周期的内存隔离沙箱（刷新即销毁，绝不触碰管理员磁盘知识库或数据库）."""

    def __init__(self, llm_client: AsyncLLMClient) -> None:
        self.touched_at = time.monotonic()
        self.uploads: dict[str, dict[str, Any]] = {}
        self.chunks: list[DocumentChunk] = []
        self._lock = asyncio.Lock()
        self.retriever = HybridMultimodalRetriever(llm_client=llm_client, rrf_k=60)
        self.agent = DeepResearchAgent(llm_client=llm_client, retriever=self.retriever)
        self.chat_agent = GeneralChatAgent(llm_client=llm_client, retriever=self.retriever)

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


_GUEST_SANDBOXES: dict[str, _GuestEphemeralSandbox] = {}
_GUEST_MAX_SANDBOXES = 12
_GUEST_TTL_SECONDS = 1500.0
_GUEST_MAX_FILES_PER_VISIT = 5
_GUEST_MAX_UPLOAD_BYTES = 5 * 1024 * 1024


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


def _resolve_guest_sandbox_key(request: Request) -> str:
    """将服务端签发的 HttpOnly 访客绑定凭证与前端单页生命周期 ID 组合，既保证刷新即清空，又防止跨访客伪造碰撞."""
    guest_tok = _guest_token()
    ctx_nonce = _verify_guest_ctx_cookie(request.cookies.get(GUEST_CTX_COOKIE, ""), guest_tok)
    if not ctx_nonce:
        host = (request.client.host if request.client else "") or "unknown"
        ua = request.headers.get("user-agent", "")[:80]
        ctx_nonce = hashlib.sha256(f"{host}|{ua}".encode("utf-8")).hexdigest()[:16]
    tab_id = "".join(
        ch for ch in (request.headers.get("x-guest-ephemeral-id") or "").strip()[:48]
        if ch.isalnum() or ch in ("-", "_")
    )
    return f"{ctx_nonce}:{tab_id}" if tab_id else ""


def _get_guest_sandbox(request: Request, create: bool = False) -> _GuestEphemeralSandbox:
    now = time.monotonic()
    for gid, sb in list(_GUEST_SANDBOXES.items()):
        if now - sb.touched_at > _GUEST_TTL_SECONDS:
            _GUEST_SANDBOXES.pop(gid, None)

    gid = _resolve_guest_sandbox_key(request)
    if not gid or not create:
        existing = _GUEST_SANDBOXES.get(gid) if gid else None
        if existing is not None:
            existing.touched_at = now
            return existing
        if not create:
            return _GuestEphemeralSandbox(runtime.llm_client)

    if not gid:
        gid = f"ephemeral-{uuid.uuid4().hex[:12]}"
    sb = _GUEST_SANDBOXES.get(gid)
    if sb is None:
        if len(_GUEST_SANDBOXES) >= _GUEST_MAX_SANDBOXES:
            oldest_key = min(_GUEST_SANDBOXES, key=lambda k: _GUEST_SANDBOXES[k].touched_at)
            _GUEST_SANDBOXES.pop(oldest_key, None)
        sb = _GuestEphemeralSandbox(runtime.llm_client)
        _GUEST_SANDBOXES[gid] = sb
    else:
        sb.touched_at = now
    return sb


def _session_store() -> SessionStore:
    db_path = Path(SESSION_DB_PATH)
    store = _SESSION_STORE_CACHE.get(db_path)
    if store is None:
        store = SessionStore(db_path=db_path, max_sessions=60)
        _SESSION_STORE_CACHE[db_path] = store
    return store


def _access_token() -> str:
    return _env("ACCESS_TOKEN").strip()


def _guest_token() -> str:
    stored = _settings_store().get("guest_token")
    if stored is not None:
        if stored == "__DISABLED__":
            return ""
        return stored.strip()
    return _env("GUEST_TOKEN").strip()


def _session_token(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"lumina-session-v1", hashlib.sha256).hexdigest()


def _admin_cookie_token(token: str) -> str:
    digest = hmac.new(token.encode("utf-8"), b"lumina-admin-v2", hashlib.sha256).hexdigest()
    return f"admin.{digest}"


def _guest_cookie_token(token: str) -> str:
    digest = hmac.new(token.encode("utf-8"), b"lumina-guest-v2", hashlib.sha256).hexdigest()
    return f"guest.{digest}"


def _legacy_session_token(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"deepsight-session-v1", hashlib.sha256).hexdigest()


def _secure_compare(value: str, expected: str) -> bool:
    # compare_digest 对非 ASCII str 会抛异常，统一按 UTF-8 字节比较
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
    # 只要请求带有代理头，就说明可能来自公网入口，不能按本机请求放行
    if any(h in request.headers for h in ("x-forwarded-for", "x-real-ip", "forwarded")):
        return False
    host = (request.client.host if request.client else "") or ""
    return host in {"127.0.0.1", "::1", "localhost"}


def _resolve_request_role(request: Request) -> str | None:
    """解析当前请求的真实角色：'admin' | 'guest' | None."""
    admin_tok = _access_token()
    guest_tok = _guest_token()

    auth = request.headers.get("authorization", "").strip()
    bearer_val = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    header_val = request.headers.get("x-access-token", "").strip()
    candidate_tok = bearer_val or header_val

    if candidate_tok:
        if admin_tok and _secure_compare(candidate_tok, admin_tok):
            return "admin"
        if guest_tok and _secure_compare(candidate_tok, guest_tok):
            return "guest"

    cookie = request.cookies.get(SESSION_COOKIE, "")
    if cookie:
        if admin_tok and (
            _secure_compare(cookie, _admin_cookie_token(admin_tok))
            or _secure_compare(cookie, _session_token(admin_tok))
        ):
            return "admin"
        if guest_tok and _secure_compare(cookie, _guest_cookie_token(guest_tok)):
            return "guest"

    legacy_cookie = request.cookies.get(LEGACY_SESSION_COOKIE, "")
    if legacy_cookie and admin_tok and _secure_compare(legacy_cookie, _legacy_session_token(admin_tok)):
        return "admin"

    if not admin_tok and _is_loopback(request):
        return "admin"
    return None


def _request_role(request: Request) -> str:
    role = getattr(request.state, "role", None) or _resolve_request_role(request)
    if role not in ("admin", "guest"):
        raise HTTPException(status_code=401, detail="未授权：请先登录")
    return role


def _is_guest(request: Request) -> bool:
    return _request_role(request) == "guest"


def _require_admin(request: Request) -> None:
    if _request_role(request) != "admin":
        raise HTTPException(status_code=403, detail="权限不足：访客模式无权访问或修改管理员数据与系统配置")


def _allow_key_update() -> bool:
    explicit = _env("ALLOW_KEY_UPDATE", "")
    if explicit != "":
        return explicit.strip() == "1"
    return _env("PUBLIC_DEMO") != "1"


def _client_ip(request: Request) -> str:
    # 仅当显式声明位于可信反向代理之后才读取代理头；
    # 取最后一跳，避免客户端伪造 X-Forwarded-For 绕过限流。
    if _trust_proxy():
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[-1].strip() or "unknown"
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
    elif any(h in request.headers for h in ("x-forwarded-for", "x-real-ip", "forwarded")):
        # 未声明可信代理却收到代理头：归入同一桶，避免伪造头绕过限流
        return "untrusted-proxy"
    return (request.client.host if request.client else "") or "unknown"


_RATE_BUCKETS: dict[str, deque[float]] = {}


def _rate_limit_response(request: Request) -> JSONResponse | None:
    method = request.method.upper()
    path = request.url.path
    policy: tuple[int, int] | None = None
    if path in ("/api/auth/login", "/api/auth/logout"):
        policy = (6, 60)
    elif path in ("/api/agent/stream", "/api/research/stream"):
        policy = (int(_env("LLM_RATE_LIMIT", "20")), 60)
    elif path == "/api/upload" and method in ("POST", "PUT"):
        policy = (int(_env("UPLOAD_RATE_LIMIT", "10")), 60)
    elif method in ("POST", "PUT", "PATCH", "DELETE") and path.startswith("/api/"):
        policy = (int(_env("WRITE_RATE_LIMIT", "40")), 60)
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
        "script-src 'self'; frame-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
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


def _remove_upload_chunks(file_id: str, entry: dict) -> int:
    """移除某个上传文件在全局索引中的切块，返回移除数量."""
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


def _delete_upload_file(entry: dict) -> None:
    """删除上传目录中的原始文件；路径越界或磁盘异常时静默跳过."""
    public_path = entry.get("path", "")
    if not public_path.startswith("/uploads/"):
        return
    target = (UPLOAD_DIR / public_path[len("/uploads/"):]).resolve()
    if UPLOAD_DIR.resolve() not in target.parents:
        return
    try:
        if target.is_file():
            target.unlink()
    except OSError:
        pass


_docs_enabled = _env(
    "ENABLE_DOCS",
    "0" if _env("PUBLIC_DEMO") == "1" else "1",
).strip() == "1"
app = FastAPI(
    title="Lumina Multimodal Conversational & Deep Research Agent",
    version="1.2.0",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)


_PUBLIC_API_PATHS = {"/api/health", "/api/auth/config", "/api/auth/login", "/api/auth/logout"}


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
        role = _resolve_request_role(request)
        if admin_tok:
            if role is None:
                denied = JSONResponse({"detail": "未授权：请选择身份并输入密码登录"}, status_code=401)
                _apply_security_headers(denied, path, https)
                return denied
        elif role is None:
            denied = JSONResponse(
                {"detail": "服务端未配置 LUMINA_ACCESS_TOKEN，已拒绝远程请求"},
                status_code=403,
            )
            _apply_security_headers(denied, path, https)
            return denied

        request.state.role = role
        if (path == "/uploads" or path.startswith("/uploads/") or path in {"/docs", "/redoc", "/openapi.json"}) and role != "admin":
            denied = JSONResponse(
                {"detail": "权限不足：访客模式无法访问管理员云端文件或内部文档"},
                status_code=403,
            )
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
    _evolution_engine().start_background_loop(lambda: runtime.llm_client)


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    for eng in list(_EVO_ENGINE_CACHE.values()):
        eng.stop_background_loop()


class AuthLoginRequest(BaseModel):
    role: str = Field(default="admin", pattern="^(admin|guest)$")
    token: str = Field(..., min_length=1, max_length=512)


@app.get("/api/health")
async def health() -> dict:
    return {"ok": True}


@app.get("/api/auth/config")
async def auth_config() -> dict:
    admin_configured = bool(_access_token())
    guest_configured = bool(_guest_token())
    return {
        "auth_required": admin_configured,
        "token_configured": admin_configured,
        "admin_configured": admin_configured,
        "guest_configured": guest_configured,
    }


@app.post("/api/auth/login")
async def auth_login(req: AuthLoginRequest, request: Request) -> Response:
    selected_role = req.role
    submitted = req.token.strip()

    if selected_role == "guest":
        guest_tok = _guest_token()
        if not guest_tok:
            raise HTTPException(status_code=400, detail="管理员尚未开启或设置访客密码")
        if not _secure_compare(submitted, guest_tok):
            await asyncio.sleep(0.35)
            raise HTTPException(status_code=401, detail="访客密码错误")
        response = JSONResponse({"ok": True, "role": "guest"})
        # 访客仅使用当前浏览器会话级 Cookie，不设 7 天持久化保留
        response.set_cookie(
            SESSION_COOKIE,
            _guest_cookie_token(guest_tok),
            httponly=True,
            samesite="lax",
            secure=_is_https(request),
            path="/",
        )
        response.set_cookie(
            GUEST_CTX_COOKIE,
            _issue_guest_ctx_cookie(guest_tok),
            httponly=True,
            samesite="lax",
            secure=_is_https(request),
            path="/",
        )
        return response

    admin_tok = _access_token()
    if not admin_tok:
        raise HTTPException(status_code=400, detail="服务端未配置管理员密码 (LUMINA_ACCESS_TOKEN)")
    if not _secure_compare(submitted, admin_tok):
        await asyncio.sleep(0.35)
        raise HTTPException(status_code=401, detail="管理员密码错误")
    response = JSONResponse({"ok": True, "role": "admin"})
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


@app.post("/api/auth/logout")
async def auth_logout() -> Response:
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(GUEST_CTX_COOKIE, path="/")
    response.delete_cookie(LEGACY_SESSION_COOKIE, path="/")
    return response


@app.get("/api/config/guest-token")
async def get_guest_token_status(request: Request) -> dict:
    _require_admin(request)
    return {"ok": True, "guest_configured": bool(_guest_token())}


@app.post("/api/config/guest-token")
async def update_guest_token(req: GuestTokenUpdateRequest, request: Request) -> dict:
    _require_admin(request)
    cleaned = req.guest_token.strip()
    if any(ch in cleaned for ch in "\r\n"):
        raise HTTPException(status_code=400, detail="密码格式包含非法换行符")
    if not cleaned or cleaned.lower() == "clear":
        await asyncio.to_thread(_settings_store().set, "guest_token", "__DISABLED__")
        _GUEST_SANDBOXES.clear()
        return {"ok": True, "guest_configured": False}
    if len(cleaned) < 4:
        raise HTTPException(status_code=400, detail="访客密码至少需要 4 位字符")
    admin_tok = _access_token()
    if admin_tok and _secure_compare(cleaned, admin_tok):
        raise HTTPException(status_code=400, detail="安全限制：访客密码不能与管理员密码相同")
    await asyncio.to_thread(_settings_store().set, "guest_token", cleaned)
    _GUEST_SANDBOXES.clear()
    return {"ok": True, "guest_configured": True}


@app.get("/api/sessions")
async def list_chat_sessions(request: Request) -> dict:
    if _is_guest(request):
        return {"ok": True, "sessions": [], "ephemeral": True}
    sessions = await asyncio.to_thread(_session_store().list_sessions, True)
    return {"ok": True, "sessions": sessions}


@app.post("/api/sessions/sync")
async def sync_chat_sessions(req: SessionSyncRequest, request: Request) -> dict:
    if _is_guest(request):
        return {"ok": True, "sessions": [], "ephemeral": True}
    raw_list = [s.model_dump() for s in req.sessions]
    merged = await asyncio.to_thread(_session_store().merge_sessions, raw_list)
    return {"ok": True, "sessions": merged}


@app.get("/api/sessions/{session_id}")
async def get_chat_session(session_id: str, request: Request) -> dict:
    if _is_guest(request):
        raise HTTPException(status_code=403, detail="访客模式不保留云端会话记录")
    item = await asyncio.to_thread(_session_store().get_session, session_id)
    if item is None:
        raise HTTPException(status_code=404, detail="会话不存在或已被删除")
    return {"ok": True, "session": item}


@app.put("/api/sessions/{session_id}")
async def put_chat_session(session_id: str, req: SessionSaveRequest, request: Request) -> dict:
    if _is_guest(request):
        return {"ok": True, "session": None, "ephemeral": True}
    raw_msgs = [m.model_dump() for m in req.messages]
    saved = await asyncio.to_thread(
        _session_store().save_session,
        session_id,
        raw_msgs,
        req.title,
        req.updatedAt,
        req.baseRev,
    )
    return {"ok": True, "session": saved}


@app.delete("/api/sessions/{session_id}")
async def remove_chat_session(session_id: str, request: Request) -> dict:
    if _is_guest(request):
        return {"ok": True, "deleted": False, "ephemeral": True}
    deleted = await asyncio.to_thread(_session_store().delete_session, session_id)
    return {"ok": True, "deleted": deleted}


@app.get("/api/status")
async def get_status(request: Request) -> dict:
    await runtime.ensure_ready()
    role = _request_role(request)
    cfg = runtime.llm_client.config

    if role == "guest":
        sb = _get_guest_sandbox(request, create=False)
        g_text = [c for c in sb.chunks if c.modality == "text"]
        g_img = [c for c in sb.chunks if c.modality == "image"]
        return {
            "role": "guest",
            "provider": cfg.provider,
            "model": cfg.model,
            "embedding_model": cfg.embedding_model,
            "is_live_llm": cfg.provider != "mock",
            "public_demo_locked": True,
            "allow_key_update": False,
            "auth_required": bool(_access_token() or _guest_token()),
            "guest_configured": bool(_guest_token()),
            "total_chunks": len(sb.chunks),
            "text_chunk_count": len(g_text),
            "image_chunk_count": len(g_img),
            "folders": [],
            "knowledge_items_truncated": False,
            "knowledge_items": [],
        }

    text_chunks = [c for c in runtime.retriever.chunks if c.modality == "text"]
    img_chunks = [c for c in runtime.retriever.chunks if c.modality == "image"]
    evo_eng = _evolution_engine()
    all_organs = await asyncio.to_thread(evo_eng.store.list_organs, None, False)
    pending_proposals = await asyncio.to_thread(evo_eng.store.list_proposals, "pending")
    active_organs = [o for o in all_organs if o["status"] == "active"]
    draft_organs = [o for o in all_organs if o["status"] == "draft"]
    active_theme = next((o["theme"] for o in active_organs if o.get("has_theme") and o.get("theme")), {})
    return {
        "role": "admin",
        "provider": cfg.provider,
        "model": cfg.model,
        "embedding_model": cfg.embedding_model,
        "is_live_llm": cfg.provider != "mock",
        "public_demo_locked": _env("PUBLIC_DEMO") == "1",
        "allow_key_update": _allow_key_update(),
        "auth_required": bool(_access_token() or _guest_token()),
        "guest_configured": bool(_guest_token()),
        "total_chunks": len(runtime.retriever.chunks),
        "text_chunk_count": len(text_chunks),
        "image_chunk_count": len(img_chunks),
        "evolved_active_count": len(active_organs),
        "evolved_draft_count": len(pending_proposals) + len(draft_organs),
        "pinned_organs": [o for o in active_organs if o.get("pinned")][:10],
        "active_theme": active_theme,
        "folders": runtime.all_folders(),
        "knowledge_items_truncated": len(runtime.retriever.chunks) > 50,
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
            for c in runtime.retriever.chunks[:50]
        ],
    }


@app.post("/api/documents")
async def ingest_document(req: DocumentIngestRequest, request: Request) -> dict:
    _require_admin(request)
    await runtime.ensure_ready()
    doc_id = f"USR-{uuid.uuid4().hex[:8].upper()}"
    new_chunks = runtime.chunker.chunk_document(
        doc_id=doc_id,
        title=req.title.strip(),
        raw_text=req.content.strip(),
        base_metadata={"category": req.category.strip() or "custom"},
    )
    if not new_chunks:
        raise HTTPException(status_code=400, detail="文档内容为空，无法切分知识块")
    runtime.custom_chunks.extend(new_chunks)
    await runtime.rebuild_index()
    return {
        "ok": True,
        "doc_id": doc_id,
        "added_chunks": len(new_chunks),
        "total_chunks": len(runtime.retriever.chunks),
    }


@app.post("/api/upload")
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    ingest: bool = Form(default=True),
    category: str = Form(default="upload"),
) -> dict:
    """统一文件上传接口：
    - 管理员：落盘持久化到云端知识库 (data/uploads/ + data/kb_state.json)；
    - 访客：仅存入当前单次页面内存沙箱，刷新即自动清空，绝不写入磁盘或污染管理员知识库。
    """
    await runtime.ensure_ready()
    filename = Path(file.filename or "upload.bin").name
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型 {ext}，支持: {', '.join(sorted(SUPPORTED_EXTS))}")
    data = await _read_upload_limited(file)
    kind = file_kind(filename)

    if _is_guest(request):
        if len(data) > _GUEST_MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="访客临时上传单个文件限制为 5MB")
        sb = _get_guest_sandbox(request, create=True)
        if len(sb.uploads) >= _GUEST_MAX_FILES_PER_VISIT:
            raise HTTPException(status_code=429, detail="访客单次会话最多可临时上传 5 个文件，刷新页面即可重置")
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
            sb.uploads[file_id] = {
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
                sb.chunks.append(
                    DocumentChunk(
                        chunk_id=img_id,
                        doc_id=img_id,
                        title=f"临时图片：{filename}",
                        content=f"【临时图像 | {filename}】{caption}",
                        modality="image",
                        metadata={"category": "临时会话", "path": data_uri},
                    )
                )
                await sb.rebuild(runtime.llm_client)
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
        sb.uploads[file_id] = {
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
            base_metadata={"category": "临时会话", "source_file": filename},
        )
        sb.chunks.extend(new_chunks)
        await sb.rebuild(runtime.llm_client)
        result_g.update(
            {
                "doc_id": doc_id,
                "added_chunks": len(new_chunks),
                "chars": len(text),
                "total_chunks": len(sb.chunks),
            }
        )
        return result_g

    file_id = uuid.uuid4().hex[:12]
    saved_name = f"{file_id}{ext}"
    (UPLOAD_DIR / saved_name).write_bytes(data)
    public_path = f"/uploads/{saved_name}"
    result: dict = {"ok": True, "file_id": file_id, "filename": filename, "kind": kind, "url": public_path, "added_chunks": 0}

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
            "category": category,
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
                    title=f"用户上传图片：{filename}",
                    content=f"【图像资产 | {category} | {filename}】{caption}",
                    modality="image",
                    metadata={"category": category, "path": public_path},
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
        "category": category,
        "created_at": int(time.time() * 1000),
    }
    new_chunks = runtime.chunker.chunk_document(
        doc_id=doc_id,
        title=Path(filename).stem,
        raw_text=text[:200000],
        base_metadata={"category": category, "source_file": filename},
    )
    runtime.custom_chunks.extend(new_chunks)
    await runtime.rebuild_index()
    result.update({"doc_id": doc_id, "added_chunks": len(new_chunks), "chars": len(text), "total_chunks": len(runtime.retriever.chunks)})
    return result


@app.put("/api/upload/{file_id}")
async def update_uploaded_file(
    file_id: str,
    request: Request,
    file: UploadFile = File(...),
    ingest: bool = Form(default=True),
    category: str = Form(default="upload"),
) -> dict:
    """替换已上传文件的内容（file_id 不变）：重新解析、切分并重建索引.

    新文件校验或解析失败时，旧文件与旧切块保持不变。
    """
    _require_admin(request)
    await runtime.ensure_ready()
    entry = UPLOAD_REGISTRY.get(file_id)
    if not entry:
        raise HTTPException(status_code=404, detail="文件不存在或服务重启后已失效")

    filename = Path(file.filename or entry.get("filename") or "upload.bin").name
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型 {ext}，支持: {', '.join(sorted(SUPPORTED_EXTS))}")
    data = await _read_upload_limited(file)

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
                    title=f"用户上传图片：{filename}",
                    content=f"【图像资产 | {category} | {filename}】{caption}",
                    modality="image",
                    metadata={"category": category, "path": f"/uploads/{file_id}{ext}"},
                )
            )
    else:
        try:
            text = extract_text(data, filename).strip()
        except Exception as exc:
            logger.exception("file parse failed filename=%s", filename)
            detail = f"文件解析失败: {exc}" if _env("DEBUG") == "1" else "文件解析失败，请检查文件格式后重试"
            raise HTTPException(status_code=400, detail=detail) from exc
        if len(text) < 5:
            raise HTTPException(status_code=400, detail="未能从文件中抽取到有效文字（扫描版 PDF 请转为图片上传）")
        doc_id = entry.get("doc_id") or f"USR-{file_id[:8].upper()}"
        new_chunks = runtime.chunker.chunk_document(
            doc_id=doc_id,
            title=Path(filename).stem,
            raw_text=text[:200000],
            base_metadata={"category": category, "source_file": filename},
        )
        if not new_chunks:
            raise HTTPException(status_code=400, detail="文档内容为空，无法切分知识块")

    _remove_upload_chunks(file_id, entry)
    _delete_upload_file(entry)
    saved_name = f"{file_id}{ext}"
    (UPLOAD_DIR / saved_name).write_bytes(data)
    public_path = f"/uploads/{saved_name}"

    now_ms = int(time.time() * 1000)
    new_entry: dict = {
        "filename": filename,
        "kind": kind,
        "path": public_path,
        "category": category,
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

    result: dict = {
        "ok": True,
        "file_id": file_id,
        "filename": filename,
        "kind": kind,
        "url": public_path,
        "added_chunks": len(new_chunks),
        "total_chunks": len(runtime.retriever.chunks),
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
    """将已上传的聊天图片加入或移出知识库索引."""
    if _is_guest(request):
        sb = _get_guest_sandbox(request, create=False)
        entry = sb.uploads.get(file_id)
        if not entry or entry.get("kind") != "image":
            raise HTTPException(status_code=404, detail="临时图片附件不存在")
        img_id = entry.get("chunk_id") or entry.get("doc_id") or file_id
        sb.chunks = [c for c in sb.chunks if c.doc_id != img_id and c.chunk_id != img_id]
        if enable:
            data_uri = entry.get("data_uri", "")
            desc_resp = await runtime.llm_client.vision_chat(
                "请用中文详细描述这张图片：主体内容、图中所有可读文字(OCR)、图表/架构含义，200字以内。",
                [data_uri],
            )
            caption = desc_resp.content.strip() or entry.get("filename", img_id)
            sb.chunks.append(
                DocumentChunk(
                    chunk_id=img_id,
                    doc_id=img_id,
                    title=f"临时图片：{entry.get('filename', img_id)}",
                    content=f"【临时图像】{caption}",
                    modality="image",
                    metadata={"category": "临时会话", "path": data_uri},
                )
            )
        await sb.rebuild(runtime.llm_client)
        return {"ok": True, "ingested": enable, "chunk_id": img_id, "total_chunks": len(sb.chunks)}
    await runtime.ensure_ready()
    entry = UPLOAD_REGISTRY.get(file_id)
    if not entry or entry.get("kind") != "image":
        raise HTTPException(status_code=404, detail="图片附件不存在")
    _remove_upload_chunks(file_id, entry)
    img_id = entry.get("chunk_id") or f"IMG-U{file_id[:4].upper()}"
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
                title=f"用户上传图片：{entry.get('filename', img_id)}",
                content=f"【图像资产 | {category}】{caption}",
                modality="image",
                metadata={"category": category, "path": entry.get("path", "")},
            )
        )
    await runtime.rebuild_index()
    return {"ok": True, "ingested": enable, "chunk_id": img_id, "total_chunks": len(runtime.retriever.chunks)}


@app.delete("/api/upload/{file_id}")
async def delete_uploaded_file(file_id: str, request: Request) -> dict:
    """删除已上传文件：移除知识库切块、删除磁盘原文件并重建索引."""
    if _is_guest(request):
        sb = _get_guest_sandbox(request, create=False)
        entry = sb.uploads.pop(file_id, None)
        if not entry:
            raise HTTPException(status_code=404, detail="临时文件不存在或已随刷新销毁")
        doc_id = entry.get("doc_id", "")
        chunk_id = entry.get("chunk_id", "")
        before = len(sb.chunks)
        sb.chunks = [c for c in sb.chunks if c.doc_id != doc_id and c.chunk_id != chunk_id]
        await sb.rebuild(runtime.llm_client)
        return {
            "ok": True,
            "file_id": file_id,
            "removed_chunks": before - len(sb.chunks),
            "total_chunks": len(sb.chunks),
        }
    await runtime.ensure_ready()
    entry = UPLOAD_REGISTRY.pop(file_id, None)
    if not entry:
        raise HTTPException(status_code=404, detail="文件不存在或服务重启后已失效")
    removed_chunks = _remove_upload_chunks(file_id, entry)
    _delete_upload_file(entry)
    await runtime.rebuild_index()
    return {
        "ok": True,
        "file_id": file_id,
        "removed_chunks": removed_chunks,
        "total_chunks": len(runtime.retriever.chunks),
    }


@app.get("/api/uploads")
async def list_uploads(request: Request) -> dict:
    """列出知识库中全部生效文档（访客模式下严格隔离，仅返回空或当前单页临时文件，绝不暴露管理员资料）."""
    if _is_guest(request):
        sb = _get_guest_sandbox(request, create=False)
        g_counts: dict[str, int] = {}
        for ck in sb.chunks:
            g_counts[ck.doc_id] = g_counts.get(ck.doc_id, 0) + 1
        g_items = [
            {
                "type": "file",
                "file_id": fid,
                "doc_id": e.get("doc_id", ""),
                "filename": e.get("filename", ""),
                "kind": e.get("kind", "document"),
                "url": e.get("path", ""),
                "category": "临时会话",
                "chunks": g_counts.get(e.get("doc_id", ""), 0),
                "created_at": e.get("created_at"),
                "updated_at": e.get("created_at"),
            }
            for fid, e in sb.uploads.items()
        ]
        return {"items": g_items, "total": len(g_items), "folders": [], "has_deleted_seeds": False}
    await runtime.ensure_ready()
    chunk_counts: dict[str, int] = {}
    for chunk in runtime.custom_chunks:
        chunk_counts[chunk.doc_id] = chunk_counts.get(chunk.doc_id, 0) + 1

    file_doc_ids = {e.get("doc_id") for e in UPLOAD_REGISTRY.values() if e.get("doc_id")}
    items: list[dict] = []
    for file_id, entry in UPLOAD_REGISTRY.items():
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
    for chunk in runtime.custom_chunks:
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
                "category": meta.get("category", "custom"),
                "chunks": len(chunks),
                "created_at": None,
                "updated_at": None,
            }
        )

    items.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or 0, reverse=True)

    # 追加当前仍处于启用状态的内置示例文档/图像，确保与右上角统计完全一致且允许用户删除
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
        "folders": runtime.all_folders(),
        "has_deleted_seeds": len(runtime.deleted_seed_doc_ids) > 0,
    }


def _apply_doc_meta_update(doc_id: str, new_title: str | None, new_folder: str | None) -> bool:
    """内部工具：更新单个文档/图像的标题与所属文件夹，返回是否找到目标."""
    found = False
    clean_title = new_title.strip() if new_title is not None else None
    clean_folder = (new_folder.strip() or "未分类") if new_folder is not None else None

    matched_doc_id = doc_id
    matched_chunk_id: str | None = None
    for fid, entry in UPLOAD_REGISTRY.items():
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
        if c.doc_id == matched_doc_id or c.chunk_id == doc_id or (matched_chunk_id and c.chunk_id == matched_chunk_id):
            found = True
            if clean_title:
                c.title = clean_title
            if clean_folder is not None:
                c.metadata["category"] = clean_folder

    seed_ids = {c.doc_id for c in build_seed_chunks(runtime.chunker) if c.doc_id not in runtime.deleted_seed_doc_ids}
    if matched_doc_id in seed_ids:
        found = True
        ov = runtime.seed_overrides.setdefault(matched_doc_id, {})
        if clean_title:
            ov["title"] = clean_title
        if clean_folder is not None:
            ov["folder"] = clean_folder

    if found and clean_folder and clean_folder not in runtime.folders:
        runtime.folders.append(clean_folder)
    return found


@app.patch("/api/documents/{doc_id}")
async def update_document_meta(doc_id: str, req: DocumentMetaUpdateRequest, request: Request) -> dict:
    """重命名知识库文档/图像，或将其划分到指定文件夹."""
    _require_admin(request)
    await runtime.ensure_ready()
    if req.title is None and req.folder is None:
        raise HTTPException(status_code=400, detail="请至少提供新名称或目标文件夹")
    if not _apply_doc_meta_update(doc_id, req.title, req.folder):
        raise HTTPException(status_code=404, detail="文档不存在或已被删除")
    runtime.sync_metadata_fast()
    return {"ok": True, "doc_id": doc_id, "folders": runtime.all_folders()}


@app.post("/api/documents/batch-folder")
async def batch_assign_folder(req: BatchFolderRequest, request: Request) -> dict:
    """将多条知识库数据一键划分到同一个文件夹."""
    _require_admin(request)
    await runtime.ensure_ready()
    folder = req.folder.strip() or "未分类"
    updated = 0
    for did in req.doc_ids:
        if _apply_doc_meta_update(did, None, folder):
            updated += 1
    if updated == 0:
        raise HTTPException(status_code=404, detail="未找到任何可更新的文档")
    if folder not in runtime.folders:
        runtime.folders.append(folder)
    runtime.sync_metadata_fast()
    return {"ok": True, "updated": updated, "folder": folder, "folders": runtime.all_folders()}


@app.post("/api/folders")
async def create_folder(req: FolderCreateRequest, request: Request) -> dict:
    """新建一个知识库文件夹."""
    _require_admin(request)
    await runtime.ensure_ready()
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="文件夹名称不能为空")
    if name not in runtime.folders:
        runtime.folders.append(name)
        runtime.save_persisted_state()
    return {"ok": True, "folder": name, "folders": runtime.all_folders()}


def _rename_folder_impl(old_name: str, new_name: str) -> dict:
    old_clean = old_name.strip()
    new_clean = new_name.strip()
    if not old_clean or old_clean == "未分类":
        raise HTTPException(status_code=400, detail="无法重命名默认分组「未分类」")
    if not new_clean:
        raise HTTPException(status_code=400, detail="新文件夹名称不能为空")
    if old_clean == new_clean:
        return {"ok": True, "old_name": old_clean, "new_name": new_clean, "updated": 0, "folders": runtime.all_folders()}

    updated = 0
    runtime.folders = [new_clean if f == old_clean else f for f in runtime.folders]
    if new_clean not in runtime.folders:
        runtime.folders.append(new_clean)

    for entry in UPLOAD_REGISTRY.values():
        cat = (entry.get("category") or "upload").strip() or "未分类"
        if cat == old_clean:
            entry["category"] = new_clean
            entry["updated_at"] = time.time()
            updated += 1

    for c in runtime.custom_chunks:
        cat = str((c.metadata or {}).get("category") or "未分类").strip() or "未分类"
        if cat == old_clean:
            c.metadata["category"] = new_clean
            updated += 1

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
        "folders": runtime.all_folders(),
    }


async def _delete_folder_impl(target_name: str, delete_docs: bool = False) -> dict:
    target = target_name.strip()
    if not target or target == "未分类":
        raise HTTPException(status_code=400, detail="无法删除默认分组「未分类」")

    runtime.folders = [f for f in runtime.folders if f != target]
    removed_docs = 0

    if delete_docs:
        # 连同文件夹内的所有文档/图像一起彻底删除
        for fid, entry in list(UPLOAD_REGISTRY.items()):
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
            if (str((c.metadata or {}).get("category") or "未分类").strip() or "未分类") != target
        ]
        if len(runtime.custom_chunks) < before_custom:
            removed_docs += before_custom - len(runtime.custom_chunks)

        for sc in runtime.active_seed_chunks():
            cat = str((sc.metadata or {}).get("category") or "未分类").strip() or "未分类"
            if cat == target:
                runtime.deleted_seed_doc_ids.add(sc.doc_id)
                runtime.seed_overrides.pop(sc.doc_id, None)
                removed_docs += 1

        await runtime.rebuild_index()
        return {"ok": True, "deleted_docs": removed_docs, "folders": runtime.all_folders()}

    # 仅取消文件夹分组，将其中所有文件（含上传文件、文本导入与示例文档）安全移入「未分类」
    for entry in UPLOAD_REGISTRY.values():
        cat = (entry.get("category") or "upload").strip() or "未分类"
        if cat == target:
            entry["category"] = "未分类"
            entry["updated_at"] = time.time()

    for c in runtime.custom_chunks:
        cat = str((c.metadata or {}).get("category") or "未分类").strip() or "未分类"
        if cat == target:
            c.metadata["category"] = "未分类"

    for sc in runtime.active_seed_chunks():
        cat = str((sc.metadata or {}).get("category") or "未分类").strip() or "未分类"
        if cat == target:
            runtime.seed_overrides.setdefault(sc.doc_id, {})["folder"] = "未分类"

    for ov in runtime.seed_overrides.values():
        if (ov.get("folder") or "").strip() == target:
            ov["folder"] = "未分类"

    runtime.sync_metadata_fast()
    return {"ok": True, "deleted_docs": 0, "folders": runtime.all_folders()}


@app.post("/api/folders/rename")
async def rename_folder_post(req: FolderRenameRequest, request: Request) -> dict:
    """通过 JSON 请求体重命名知识库文件夹（兼容含特殊字符或中文的文件夹名）."""
    _require_admin(request)
    await runtime.ensure_ready()
    return _rename_folder_impl(req.old_name, req.new_name)


@app.post("/api/folders/delete")
async def delete_folder_post(req: FolderDeleteRequest, request: Request) -> dict:
    """通过 JSON 请求体删除文件夹（支持仅取消分组或连同内部文件一起删除）."""
    _require_admin(request)
    await runtime.ensure_ready()
    return await _delete_folder_impl(req.name, delete_docs=req.delete_docs)


@app.patch("/api/folders/{folder_name}")
async def rename_folder(folder_name: str, req: FolderCreateRequest, request: Request) -> dict:
    """重命名知识库文件夹，并同步更新该文件夹下所有文档/图像的分组归属."""
    _require_admin(request)
    await runtime.ensure_ready()
    return _rename_folder_impl(folder_name, req.name)


@app.delete("/api/folders/{folder_name}")
async def delete_folder(folder_name: str, request: Request, delete_docs: bool = False) -> dict:
    """删除文件夹（默认仅取消分组、原文档归入「未分类」；delete_docs=true 时一并删除其中文件）."""
    _require_admin(request)
    await runtime.ensure_ready()
    return await _delete_folder_impl(folder_name, delete_docs=delete_docs)


@app.get("/api/documents/{doc_id}")
async def get_document_detail(doc_id: str, request: Request) -> dict:
    """获取知识库中任意文档或图像的详情、原文件链接及全部分块正文，供前端打开预览."""
    _require_admin(request)
    await runtime.ensure_ready()

    matched_entry: dict | None = None
    matched_file_id: str | None = None
    for fid, entry in UPLOAD_REGISTRY.items():
        if doc_id in (entry.get("doc_id"), entry.get("chunk_id"), fid):
            matched_entry = entry
            matched_file_id = fid
            break

    target_doc_id = (matched_entry.get("doc_id") if matched_entry else None) or doc_id
    target_chunk_id = matched_entry.get("chunk_id") if matched_entry else None

    chunks = [
        c
        for c in runtime.retriever.chunks
        if c.doc_id == target_doc_id or c.chunk_id == doc_id or (target_chunk_id and c.chunk_id == target_chunk_id)
    ]

    if not chunks and not matched_entry:
        raise HTTPException(status_code=404, detail="文档不存在或已被删除")

    first = chunks[0] if chunks else None
    meta = (first.metadata or {}) if first else {}
    seed_ids = {c.doc_id for c in build_seed_chunks(runtime.chunker)}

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
async def delete_custom_document(doc_id: str, request: Request) -> dict:
    """删除任意知识库文档（支持上传文件、文本导入与内置示例文档）."""
    _require_admin(request)
    await runtime.ensure_ready()
    for file_id, entry in list(UPLOAD_REGISTRY.items()):
        if entry.get("doc_id") == doc_id:
            return await delete_uploaded_file(file_id, request)

    before = len(runtime.custom_chunks)
    runtime.custom_chunks = [c for c in runtime.custom_chunks if c.doc_id != doc_id]
    removed = before - len(runtime.custom_chunks)
    if removed > 0:
        await runtime.rebuild_index()
        return {
            "ok": True,
            "doc_id": doc_id,
            "removed_chunks": removed,
            "total_chunks": len(runtime.retriever.chunks),
        }

    seed_matches = [c for c in runtime.active_seed_chunks() if c.doc_id == doc_id]
    if seed_matches:
        runtime.deleted_seed_doc_ids.add(doc_id)
        await runtime.rebuild_index()
        return {
            "ok": True,
            "doc_id": doc_id,
            "removed_chunks": len(seed_matches),
            "total_chunks": len(runtime.retriever.chunks),
        }

    raise HTTPException(status_code=404, detail="文档不存在或已被删除")


@app.post("/api/kb/clear")
async def clear_all_knowledge(request: Request) -> dict:
    """一键清空全部知识库（移除所有上传文件、导入文本及内置示例，归零为纯净空白库）."""
    _require_admin(request)
    await runtime.ensure_ready()
    for entry in list(UPLOAD_REGISTRY.values()):
        _delete_upload_file(entry)
    UPLOAD_REGISTRY.clear()
    # 同时清理磁盘 uploads 目录下可能遗留的无主旧文件
    for f in UPLOAD_DIR.glob("*"):
        if f.is_file():
            try:
                f.unlink()
            except OSError:
                pass
    runtime.custom_chunks.clear()
    all_seed_ids = {c.doc_id for c in build_seed_chunks(runtime.chunker)}
    runtime.deleted_seed_doc_ids = set(all_seed_ids)
    await runtime.rebuild_index()
    return {"ok": True, "total_chunks": len(runtime.retriever.chunks)}


@app.post("/api/kb/restore-seeds")
async def restore_seed_knowledge(request: Request) -> dict:
    """一键恢复默认内置示例文档与架构图."""
    _require_admin(request)
    await runtime.ensure_ready()
    runtime.deleted_seed_doc_ids.clear()
    await runtime.rebuild_index()
    return {"ok": True, "total_chunks": len(runtime.retriever.chunks)}


_ALL_PROVIDER_KEY_ENVS = ("DASHSCOPE_API_KEY", "DEEPSEEK_API_KEY", "LLM_API_KEY")


def _write_api_key_to_env(key: str | None) -> None:
    """更新 DASHSCOPE_API_KEY（清空时一并移除所有备用模型 Key 以确保可靠切回离线 Mock），保留其余配置并原子写入."""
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
    _require_admin(request)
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
    """当未手动选定文件夹但提问明确提及某个文件夹名时，自动锁定该文件夹检索."""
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
    """后台运行 Agent 协程并实时把队列中的 token_delta / 节点事件按 SSE 帧推送给客户端."""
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


@app.post("/api/agent/stream")
@app.post("/api/research/stream")
async def stream_agent(req: AgentStreamRequest, request: Request) -> StreamingResponse:
    """统一 SSE 流式入口：根据意图自动路由至『日常多轮对话 Agent』或『StateGraph 深度研究引擎』，支持管理员与访客严格数据隔离、深度思考链与逐 Token 流式输出."""
    await runtime.ensure_ready()
    is_guest = _is_guest(request)
    if is_guest:
        sb = _get_guest_sandbox(request, create=False)
        active_uploads = sb.uploads
        active_retriever = sb.retriever
        active_chat_agent = sb.chat_agent
        active_research_agent = sb.agent
        active_folders: list[str] = []
    else:
        active_uploads = UPLOAD_REGISTRY
        active_retriever = runtime.retriever
        active_chat_agent = runtime.chat_agent
        active_research_agent = runtime.agent
        active_folders = runtime.all_folders()

    async def _event_gen() -> AsyncIterator[str]:
        tracer = TraceCollector()
        event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        think_t0: float | None = None
        think_t1: float | None = None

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
                for _ in (0,)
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

            # 管理员在对话输入框以 /evolve 或 /进化 开头时：先去 GitHub/B站找灵感汇报“这是干嘛的”并给原网址，不自作主张写代码
            if not is_guest and (raw_q.lower().startswith("/evolve") or raw_q.startswith("/进化")):
                evo_hint = re.sub(r"^(?:/evolve|/进化)\s*", "", raw_q, flags=re.IGNORECASE).strip()
                yield f"data: {json.dumps({'type': 'route_decision', 'route': 'chat', 'reason': '🧬 灵感觅食：先汇报用途与真实原网址 -> 你感兴趣再制作'}, ensure_ascii=False)}\n\n"
                prop_out = await _evolution_engine().propose_inspirations(
                    llm_client=runtime.llm_client,
                    hint=evo_hint,
                    sources=("github", "bilibili"),
                    mode_origin="manual",
                    replace_manual_pending=True,
                )
                props = prop_out.get("proposals") or []
                cat_labels = {"aesthetic": "✨ 网页美化", "utility": "🛠️ 日常实用", "interactive": "⚡ 创意交互"}
                lines_md = ["### 🧬 为你从 GitHub / B站挑了这几个进化灵感（先看看感不感兴趣）：\n"]
                for idx_p, p in enumerate(props, start=1):
                    c_tag = cat_labels.get(p.get("category", ""), "✨ 灵感")
                    lines_md.append(f"#### {idx_p}. {p['icon']} {p['title']}（{c_tag}）\n")
                    lines_md.append(f"- **这是干什么的**：{p['what_it_does']}\n")
                    if p.get("effect_preview"):
                        lines_md.append(f"- **装上后的效果**：{p['effect_preview']}\n")
                    if p.get("source_url"):
                        s_name = p.get("source_title") or p["source_url"]
                        lines_md.append(f"- **🔗 原灵感网址（点击自己看看）**：[{s_name}]({p['source_url']})\n")
                    lines_md.append("\n")
                lines_md.append("> 已同步放入左侧 **「进化舱 → 发现灵感」**，看中哪一个点一下 **「感兴趣，开始制作」** 我再动手写代码装上去！")
                full_md = "".join(lines_md)
                yield f"data: {json.dumps({'type': 'token_delta', 'delta': full_md}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'proposals_ready', 'proposals': props}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'chat_reply', 'route': 'chat', 'route_reason': '灵感提案已就绪', 'reply_markdown': full_md, 'reasoning_content': '', 'reasoning_ms': 0, 'used_tools': [{'name': 'propose_inspirations', 'arguments': evo_hint, 'output': ''}], 'trace': tracer.summary()}, ensure_ascii=False)}\n\n"
                return

            if image_uris:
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
                done_vision = {
                    "type": "chat_reply",
                    "route": "vision",
                    "route_reason": reason,
                    "reply_markdown": vresp.content.strip(),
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

            explicit_folder = None if is_guest else (req.folder.strip() or None)
            inferred_folder = None if (is_guest or explicit_folder) else _infer_folder_from_query(effective_query, active_folders)
            target_folder = explicit_folder or inferred_folder

            with tracer.start_span("router:intent_classify", kind="node", requested_mode=req.agent_mode):
                route, route_reason = IntentRouter.decide_route(
                    query=effective_query,
                    retriever=active_retriever,
                    requested_mode="research" if (doc_entries and req.agent_mode == "auto") else req.agent_mode,
                )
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
                        on_token=push_token,
                        on_reasoning=push_reasoning,
                        tracer=tracer,
                    ),
                    event_queue,
                    box,
                ):
                    yield sse_chunk
                chat_res = box["value"]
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

            # route == "research"：走四节点 StateGraph 深度知识库研究流（请求级独立参数与多轮上下文，无全局可变状态污染）
            hist_dicts = [{"role": h.role, "content": h.content} for h in req.history]

            async def _collect_research():
                last_state = None
                async for ev, state in active_research_agent.research_stream(
                    query=effective_query,
                    retrieval_mode=req.retrieval_mode,
                    report_style=req.report_style,
                    folder=target_folder,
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

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ==============================================================================
# 自进化引擎 API (Self-Evolution Engine: Mode A 主动造器官 + Mode B 夜间低功耗自主提案)
# 严格仅限管理员访问，访客角色 100% 物理拦截
# ==============================================================================


@app.get("/api/evolution/overview")
async def evolution_overview(request: Request) -> dict:
    _require_admin(request)
    await runtime.ensure_ready()
    eng = _evolution_engine()
    organs = await asyncio.to_thread(eng.store.list_organs, None, False)
    proposals = await asyncio.to_thread(eng.store.list_proposals, "pending")
    auto_cfg = await asyncio.to_thread(eng.get_auto_config)
    return {
        "ok": True,
        "organs": organs,
        "proposals": proposals,
        "auto_config": auto_cfg,
    }


@app.post("/api/evolution/propose")
async def evolution_propose(req: EvolutionProposeRequest, request: Request) -> dict:
    """Stage 1：去 GitHub / B站采集灵感，返回带真实原网址与通俗说明的提案卡片（未确认前绝不写代码）."""
    _require_admin(request)
    await runtime.ensure_ready()
    valid_sources = tuple(s for s in req.sources if s in ("github", "bilibili")) or ("github", "bilibili")
    try:
        out = await _evolution_engine().propose_inspirations(
            llm_client=runtime.llm_client,
            hint=req.hint,
            sources=valid_sources,
            mode_origin=req.mode_origin,
            replace_manual_pending=req.replace_pending,
        )
    except Exception as exc:
        logger.exception("evolution propose failed")
        raise HTTPException(status_code=500, detail=f"采集灵感提案失败: {exc}") from exc
    return {
        "ok": True,
        "proposals": out["proposals"],
        "token_cost": out["token_cost"],
        "auto_config": await asyncio.to_thread(_evolution_engine().get_auto_config),
    }


@app.delete("/api/evolution/proposals/{proposal_id}")
async def evolution_dismiss_proposal(proposal_id: str, request: Request) -> dict:
    _require_admin(request)
    removed = await asyncio.to_thread(_evolution_engine().store.mark_proposal_status, proposal_id, "dismissed")
    if not removed:
        raise HTTPException(status_code=404, detail="该提案不存在或已移除")
    return {"ok": True}


@app.get("/api/evolution/organs/{organ_id}")
async def evolution_get_organ(organ_id: str, request: Request) -> dict:
    _require_admin(request)
    item = await asyncio.to_thread(_evolution_engine().store.get_organ, organ_id, True)
    if item is None:
        raise HTTPException(status_code=404, detail="该进化器官不存在或已被卸载")
    return {"ok": True, "organ": item}


@app.post("/api/evolution/evolve/stream")
async def evolution_create_stream(req: EvolutionCreateRequest, request: Request) -> StreamingResponse:
    """Stage 2：对管理员确认感兴趣的 proposal_id（或明确自定义需求）流式编码、沙箱自测并热挂载."""
    _require_admin(request)
    await runtime.ensure_ready()
    eng = _evolution_engine()
    valid_sources = tuple(s for s in req.sources if s in ("github", "bilibili")) or ("github", "bilibili")

    async def _evo_gen() -> AsyncIterator[str]:
        try:
            async for ev in eng.evolve_stream(
                llm_client=runtime.llm_client,
                goal=req.goal,
                proposal_id=req.proposal_id,
                sources=valid_sources,
                mode_origin=req.mode_origin,
                forage_online=req.forage_online,
            ):
                if ev.get("type") == "evo_complete" and isinstance(ev.get("organ"), dict):
                    slim = {
                        k: v
                        for k, v in ev["organ"].items()
                        if k not in ("skill_code", "ui_html", "ui_css", "ui_js")
                    }
                    ev = {**ev, "organ": slim}
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except SkillSandboxError as exc:
            yield f"data: {json.dumps({'type': 'evo_error', 'message': str(exc)}, ensure_ascii=False)}\n\n"
        except Exception as exc:
            logger.exception("evolution stream error")
            msg = f"进化生成失败：{exc}"
            yield f"data: {json.dumps({'type': 'evo_error', 'message': msg[:260]}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _evo_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/evolution/auto/config")
async def evolution_update_auto_config(req: EvolutionAutoConfigRequest, request: Request) -> dict:
    _require_admin(request)
    updated = await asyncio.to_thread(
        _evolution_engine().update_auto_config,
        req.auto_enabled,
        req.interval_hours,
        req.sources,
        req.daily_token_budget,
    )
    return {"ok": True, "auto_config": updated}


@app.post("/api/evolution/auto/run-now")
async def evolution_auto_run_now(request: Request) -> dict:
    """手动触发一次自主觅食：仅生成带真实原网址的灵感提案卡供管理员挑选."""
    _require_admin(request)
    await runtime.ensure_ready()
    try:
        res = await _evolution_engine().run_auto_forage_once(runtime.llm_client, force=True)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"自主觅食异常: {exc}") from exc
    return {
        "ok": True,
        "proposals": res.get("proposals") or [],
        "token_cost": res.get("token_cost") or 0,
        "auto_config": res.get("auto_config"),
    }


@app.patch("/api/evolution/organs/{organ_id}")
async def evolution_patch_organ(organ_id: str, req: EvolutionOrganPatchRequest, request: Request) -> dict:
    _require_admin(request)
    updated = await asyncio.to_thread(
        _evolution_engine().store.update_status,
        organ_id,
        req.status,
        req.pinned,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="该进化器官不存在")
    return {"ok": True, "organ": updated}


@app.delete("/api/evolution/organs/{organ_id}")
async def evolution_delete_organ(organ_id: str, request: Request) -> dict:
    _require_admin(request)
    deleted = await asyncio.to_thread(_evolution_engine().store.delete_organ, organ_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="该进化器官不存在")
    return {"ok": True, "deleted": True}


@app.post("/api/evolution/organs/{organ_id}/invoke")
async def evolution_invoke_skill(organ_id: str, req: EvolutionSkillInvokeRequest, request: Request) -> dict:
    _require_admin(request)
    try:
        out = await _evolution_engine().invoke_organ_skill(organ_id, req.params)
        return {"ok": True, "result": out}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SkillSandboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/evolution/organs/{organ_id}/state")
async def evolution_save_widget_state(organ_id: str, req: EvolutionStateSaveRequest, request: Request) -> dict:
    _require_admin(request)
    try:
        ok = await asyncio.to_thread(_evolution_engine().store.update_widget_state, organ_id, req.state)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="该进化器官不存在")
    return {"ok": True}


@app.put("/api/evolution/organs/{organ_id}/theme")
async def evolution_save_organ_theme(organ_id: str, req: EvolutionThemeSaveRequest, request: Request) -> dict:
    _require_admin(request)
    try:
        ok = await asyncio.to_thread(_evolution_engine().store.update_theme, organ_id, req.theme)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="该进化器官不存在")
    return {"ok": True}


@app.get("/api/evolution/organs/{organ_id}/frame")
async def evolution_organ_iframe(organ_id: str, request: Request, nonce: str = "") -> HTMLResponse:
    """返回供 `<iframe sandbox='allow-scripts'>` 挂载的无源隔离微组件页面."""
    _require_admin(request)
    organ = await asyncio.to_thread(_evolution_engine().store.get_organ, organ_id, True)
    if organ is None:
        raise HTTPException(status_code=404, detail="该进化器官不存在")
    safe_nonce = "".join(ch for ch in (nonce or "")[:40] if ch.isalnum() or ch in ("-", "_"))
    doc_html = render_organ_iframe_html(organ, safe_nonce)
    resp = HTMLResponse(content=doc_html)
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; img-src 'self' data: https:; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; media-src data: blob:; connect-src 'none'; frame-ancestors 'self'"
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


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
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))
