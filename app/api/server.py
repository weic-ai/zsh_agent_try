"""DeepSight Stage 5：FastAPI + SSE 实时流式后端服务（支持智能意图路由：日常多轮对话 + 知识库深度研究）.

支持本地一键启动与云端容器化公网部署（Hugging Face Spaces / Render / Docker 通用）。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent.chat_agent import GeneralChatAgent, IntentRouter
from app.agent.deep_research import DeepResearchAgent
from app.api.assets import SVG_ASSETS
from app.core.config import LLMConfig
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
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
# file_id -> {"filename", "kind", "path", "data_uri"(图片), "doc_id", "chunk_id"(图片)}
UPLOAD_REGISTRY: dict[str, dict] = {}


class ChatTurnItem(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., max_length=12000)


class AgentStreamRequest(BaseModel):
    query: str = Field(default="", max_length=2000, description="用户输入消息（有附件时允许为空）")
    agent_mode: str = Field(default="auto", pattern="^(auto|chat|research)$")
    retrieval_mode: str = Field(default="hybrid", pattern="^(hybrid|bm25|vector)$")
    report_style: str = Field(default="concise", pattern="^(concise|audit|full)$")
    max_iterations: int = Field(default=2, ge=1, le=4)
    history: list[ChatTurnItem] = Field(default_factory=list)
    attachments: list[str] = Field(default_factory=list, max_length=6, description="已上传附件的 file_id 列表")


class DocumentIngestRequest(BaseModel):
    title: str = Field(..., min_length=2, max_length=120)
    category: str = Field(default="custom", max_length=40)
    content: str = Field(..., min_length=10, max_length=30000)


class ApiKeyUpdateRequest(BaseModel):
    api_key: str = Field(default="", max_length=256)


class DeepSightRuntime:
    """管理全局检索引擎、持久化知识库、日常对话 Agent 与深度研究状态机实例."""

    def __init__(self) -> None:
        self.chunker = SemanticChunker(chunk_size=260, chunk_overlap=50)
        self.custom_chunks: list[DocumentChunk] = []
        # 默认初始为空库（0 文本 · 0 图像），仅在用户手动点击「加载示例」时载入内置示例
        self.deleted_seed_doc_ids: set[str] = {c.doc_id for c in build_seed_chunks(self.chunker)}
        self.llm_client = AsyncLLMClient()
        self.retriever = HybridMultimodalRetriever(llm_client=self.llm_client, rrf_k=60)
        self.agent = DeepResearchAgent(llm_client=self.llm_client, retriever=self.retriever)
        self.chat_agent = GeneralChatAgent(llm_client=self.llm_client, retriever=self.retriever)
        self._initialized = False

    def load_persisted_state(self) -> None:
        """从 data/kb_state.json 恢复用户上传文档、导入文本及已删除的内置示例记录."""
        if not KB_STATE_PATH.is_file():
            return
        try:
            raw = json.loads(KB_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return

        self.deleted_seed_doc_ids = set(raw.get("deleted_seed_doc_ids") or [])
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
        return [c for c in build_seed_chunks(self.chunker) if c.doc_id not in self.deleted_seed_doc_ids]

    async def ensure_ready(self) -> None:
        if not self._initialized:
            self.load_persisted_state()
            await self.rebuild_index()
            self._initialized = True

    async def rebuild_index(self) -> None:
        self.llm_client = AsyncLLMClient(LLMConfig.from_env())
        self.retriever = HybridMultimodalRetriever(llm_client=self.llm_client, rrf_k=60)
        all_chunks = self.active_seed_chunks() + self.custom_chunks
        await self.retriever.index_chunks(all_chunks)
        self.agent = DeepResearchAgent(llm_client=self.llm_client, retriever=self.retriever)
        self.chat_agent = GeneralChatAgent(llm_client=self.llm_client, retriever=self.retriever)
        self.save_persisted_state()
        self._initialized = True


runtime = DeepSightRuntime()


def _remove_upload_chunks(file_id: str, entry: dict) -> int:
    """移除某个上传文件在全局索引中的切块，返回移除数量."""
    doc_id = entry.get("doc_id") or f"USR-{file_id[:4].upper()}"
    chunk_id = entry.get("chunk_id") or f"IMG-U{file_id[:4].upper()}"
    before = len(runtime.custom_chunks)
    runtime.custom_chunks = [
        c for c in runtime.custom_chunks if c.doc_id != doc_id and c.chunk_id != chunk_id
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


app = FastAPI(title="DeepSight Multimodal Conversational & Deep Research Agent", version="1.2.0")


@app.on_event("startup")
async def _on_startup() -> None:
    await runtime.ensure_ready()


@app.get("/api/status")
async def get_status() -> dict:
    await runtime.ensure_ready()
    cfg = runtime.llm_client.config
    text_chunks = [c for c in runtime.retriever.chunks if c.modality == "text"]
    img_chunks = [c for c in runtime.retriever.chunks if c.modality == "image"]
    return {
        "provider": cfg.provider,
        "model": cfg.model,
        "embedding_model": cfg.embedding_model,
        "is_live_llm": cfg.provider != "mock",
        "public_demo_locked": os.getenv("DEEPSIGHT_PUBLIC_DEMO") == "1",
        "total_chunks": len(runtime.retriever.chunks),
        "text_chunk_count": len(text_chunks),
        "image_chunk_count": len(img_chunks),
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
            for c in runtime.retriever.chunks
        ],
    }


@app.post("/api/documents")
async def ingest_document(req: DocumentIngestRequest) -> dict:
    await runtime.ensure_ready()
    doc_id = f"USR-{uuid.uuid4().hex[:4].upper()}"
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
    file: UploadFile = File(...),
    ingest: bool = Form(default=True),
    category: str = Form(default="upload"),
) -> dict:
    """统一文件上传接口：
    - 图片 (png/jpg/webp...)：保存并返回 file_id，可作为对话附件交给视觉模型识别；ingest=true 时同时由视觉模型生成描述写入多模态知识库；
    - 文档 (pdf/docx/txt/md/代码)：抽取文本 -> SemanticChunker 切分 -> 重建 BM25 + 向量双索引.
    """
    await runtime.ensure_ready()
    filename = Path(file.filename or "upload.bin").name
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型 {ext}，支持: {', '.join(sorted(SUPPORTED_EXTS))}")
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过 15MB 上限")

    file_id = uuid.uuid4().hex[:10]
    saved_name = f"{file_id}{ext}"
    (UPLOAD_DIR / saved_name).write_bytes(data)
    kind = file_kind(filename)
    public_path = f"/uploads/{saved_name}"
    result: dict = {"ok": True, "file_id": file_id, "filename": filename, "kind": kind, "url": public_path, "added_chunks": 0}

    if kind == "image":
        data_uri = image_to_data_uri(data, filename)
        img_id = f"IMG-U{file_id[:4].upper()}"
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
                    content=f"【图像资产 | {category}】{caption}",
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
        raise HTTPException(status_code=400, detail=f"文件解析失败: {exc}") from exc
    if len(text) < 5:
        raise HTTPException(status_code=400, detail="未能从文件中抽取到有效文字（扫描版 PDF 请转为图片上传）")
    doc_id = f"USR-{file_id[:4].upper()}"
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
    file: UploadFile = File(...),
    ingest: bool = Form(default=True),
    category: str = Form(default="upload"),
) -> dict:
    """替换已上传文件的内容（file_id 不变）：重新解析、切分并重建索引.

    新文件校验或解析失败时，旧文件与旧切块保持不变。
    """
    await runtime.ensure_ready()
    entry = UPLOAD_REGISTRY.get(file_id)
    if not entry:
        raise HTTPException(status_code=404, detail="文件不存在或服务重启后已失效")

    filename = Path(file.filename or entry.get("filename") or "upload.bin").name
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型 {ext}，支持: {', '.join(sorted(SUPPORTED_EXTS))}")
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过 15MB 上限")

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
            img_id = f"IMG-U{file_id[:4].upper()}"
            new_chunks.append(
                DocumentChunk(
                    chunk_id=img_id,
                    doc_id=img_id,
                    title=f"用户上传图片：{filename}",
                    content=f"【图像资产 | {category}】{caption}",
                    modality="image",
                    metadata={"category": category, "path": f"/uploads/{file_id}{ext}"},
                )
            )
    else:
        try:
            text = extract_text(data, filename).strip()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"文件解析失败: {exc}") from exc
        if len(text) < 5:
            raise HTTPException(status_code=400, detail="未能从文件中抽取到有效文字（扫描版 PDF 请转为图片上传）")
        doc_id = f"USR-{file_id[:4].upper()}"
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
        img_id = f"IMG-U{file_id[:4].upper()}"
        new_entry.update({"data_uri": data_uri, "doc_id": img_id, "chunk_id": img_id})
    else:
        new_entry["doc_id"] = f"USR-{file_id[:4].upper()}"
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
        result["chunk_id"] = f"IMG-U{file_id[:4].upper()}"
        if caption:
            result["caption"] = caption
    else:
        result["doc_id"] = f"USR-{file_id[:4].upper()}"
        result["chars"] = len(text)
    return result


@app.post("/api/upload/{file_id}/ingest")
async def toggle_image_ingest(file_id: str, enable: bool = True) -> dict:
    """将已上传的聊天图片加入或移出知识库索引."""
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
async def delete_uploaded_file(file_id: str) -> dict:
    """删除已上传文件：移除知识库切块、删除磁盘原文件并重建索引."""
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
async def list_uploads() -> dict:
    """列出知识库中全部生效文档：文件上传、文本导入与内置示例（与右上角块数完全对齐）."""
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
        "has_deleted_seeds": len(runtime.deleted_seed_doc_ids) > 0,
    }


@app.delete("/api/documents/{doc_id}")
async def delete_custom_document(doc_id: str) -> dict:
    """删除任意知识库文档（支持上传文件、文本导入与内置示例文档）."""
    await runtime.ensure_ready()
    for file_id, entry in list(UPLOAD_REGISTRY.items()):
        if entry.get("doc_id") == doc_id:
            return await delete_uploaded_file(file_id)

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
async def clear_all_knowledge() -> dict:
    """一键清空全部知识库（移除所有上传文件、导入文本及内置示例，归零为纯净空白库）."""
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
async def restore_seed_knowledge() -> dict:
    """一键恢复默认内置示例文档与架构图."""
    await runtime.ensure_ready()
    runtime.deleted_seed_doc_ids.clear()
    await runtime.rebuild_index()
    return {"ok": True, "total_chunks": len(runtime.retriever.chunks)}


@app.post("/api/config/apikey")
async def update_api_key(req: ApiKeyUpdateRequest) -> dict:
    if os.getenv("DEEPSIGHT_PUBLIC_DEMO") == "1":
        raise HTTPException(status_code=403, detail="公网演示环境已锁定服务端密钥修改权限")

    env_path = ROOT_DIR / ".env"
    cleaned = req.api_key.strip()
    if not cleaned or cleaned.lower() == "clear":
        if env_path.exists():
            env_path.unlink()
        os.environ.pop("DASHSCOPE_API_KEY", None)
    else:
        env_path.write_text(f"DASHSCOPE_API_KEY={cleaned}\n", encoding="utf-8")
        os.environ["DASHSCOPE_API_KEY"] = cleaned

    await runtime.rebuild_index()
    cfg = runtime.llm_client.config
    return {
        "ok": True,
        "provider": cfg.provider,
        "model": cfg.model,
        "is_live_llm": cfg.provider != "mock",
    }


@app.post("/api/agent/stream")
@app.post("/api/research/stream")
async def stream_agent(req: AgentStreamRequest) -> StreamingResponse:
    """统一 SSE 流式入口：根据意图自动路由至『日常多轮对话 Agent』或『StateGraph 深度研究引擎』."""
    await runtime.ensure_ready()

    async def _event_gen() -> AsyncIterator[str]:
        tracer = TraceCollector()
        try:
            raw_q = req.query.strip()
            image_uris = [
                UPLOAD_REGISTRY[fid]["data_uri"]
                for fid in req.attachments
                if fid in UPLOAD_REGISTRY and UPLOAD_REGISTRY[fid].get("data_uri")
            ]
            doc_entries = [
                UPLOAD_REGISTRY[fid]
                for fid in req.attachments
                if fid in UPLOAD_REGISTRY and UPLOAD_REGISTRY[fid].get("kind") == "document"
            ]

            if not raw_q and not image_uris and not doc_entries:
                yield f"data: {json.dumps({'type': 'error', 'message': '请输入消息或添加附件后再发送'}, ensure_ascii=False)}\n\n"
                return

            if image_uris:
                reason = f"检测到 {len(image_uris)} 张图片附件 -> 多模态视觉模型 ({runtime.llm_client.config.vision_model})"
                yield f"data: {json.dumps({'type': 'route_decision', 'route': 'chat', 'reason': reason}, ensure_ascii=False)}\n\n"
                hist = [{"role": h.role, "content": h.content} for h in req.history[-8:]]
                vision_prompt = raw_q or "请查看这张图片，识别图中内容与文字并作清晰解读。"
                vresp = await runtime.llm_client.vision_chat(vision_prompt, image_uris, history=hist, tracer=tracer)
                done_vision = {
                    "type": "chat_reply",
                    "route": "vision",
                    "route_reason": reason,
                    "reply_markdown": vresp.content.strip(),
                    "used_tools": [{"name": "vision_understanding", "arguments": "", "output": ""}],
                    "trace": tracer.summary(),
                }
                yield f"data: {json.dumps(done_vision, ensure_ascii=False)}\n\n"
                return

            effective_query = raw_q
            if not effective_query and doc_entries:
                names = "、".join(e.get("filename", "上传文档") for e in doc_entries)
                effective_query = f"{names} 核心内容要点"

            with tracer.start_span("router:intent_classify", kind="node", requested_mode=req.agent_mode):
                route, route_reason = IntentRouter.decide_route(
                    query=effective_query,
                    retriever=runtime.retriever,
                    requested_mode="research" if (doc_entries and req.agent_mode == "auto") else req.agent_mode,
                )

            yield f"data: {json.dumps({'type': 'route_decision', 'route': route, 'reason': route_reason}, ensure_ascii=False)}\n\n"

            if route == "chat":
                hist_dicts = [{"role": h.role, "content": h.content} for h in req.history]
                chat_res = await runtime.chat_agent.chat_turn(
                    user_message=effective_query,
                    history=hist_dicts,
                    report_style=req.report_style,
                    tracer=tracer,
                )
                done_chat = {
                    "type": "chat_reply",
                    "route": "chat",
                    "route_reason": route_reason,
                    "reply_markdown": chat_res["reply"],
                    "used_tools": chat_res["used_tools"],
                    "trace": tracer.summary(),
                }
                yield f"data: {json.dumps(done_chat, ensure_ascii=False)}\n\n"
                return

            # route == "research"：走四节点 StateGraph 深度知识库研究流
            runtime.agent.max_iterations = req.max_iterations
            final_state = None
            async for ev, state in runtime.agent.research_stream(
                query=effective_query,
                retrieval_mode=req.retrieval_mode,
                report_style=req.report_style,
                tracer=tracer,
            ):
                final_state = state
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
                yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"

            if final_state is not None:
                done_payload = {
                    "type": "final_report",
                    "route": "research",
                    "route_reason": route_reason,
                    "report_markdown": final_state.report_markdown,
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
        except Exception as exc:
            err_payload = {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
            yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"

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
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))
