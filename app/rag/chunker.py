"""结构化语义分块器 (Markdown-Aware Semantic Chunker).

面试考点提示：
为什么不能简单按固定 500 字强行切分 `text[i:i+500]`？
1. 暴力定长切分会把完整句子或代码块拦腰截断，导致语义残缺；
2. 子段落脱离了所属章节标题（如 `## HNSW 索引故障排查`），向量化后丢失关键上下文（即 Context Loss）。
工业级做法：
- 先识别 Markdown 章节层级并提取**标题面包屑 (Heading Breadcrumb)** 注入每个分块头部；
- 按自然段边界合并至 `chunk_size`，并保留 `chunk_overlap` 滑动重叠窗口保障跨段连贯性。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class DocumentChunk:
    chunk_id: str
    doc_id: str
    title: str
    content: str  # 注入标题上下文后的完整可检索文本
    modality: str = "text"  # "text" | "image"
    metadata: dict[str, Any] = field(default_factory=dict)


class SemanticChunker:
    """保留章节面包屑上下文与段落重叠窗口的文档分块器."""

    _HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")

    def __init__(self, chunk_size: int = 320, chunk_overlap: int = 60) -> None:
        if chunk_overlap >= chunk_size:
            raise ValueError("chunk_overlap 必须小于 chunk_size")
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def chunk_document(
        self,
        doc_id: str,
        title: str,
        raw_text: str,
        base_metadata: dict[str, Any] | None = None,
    ) -> list[DocumentChunk]:
        meta = dict(base_metadata or {})
        # 兼容真实 Markdown 习惯：无论标题后是否空行，都能精准提取章节面包屑
        blocks: list[tuple[str | None, str]] = []
        para_lines: list[str] = []
        for raw_line in raw_text.strip().splitlines():
            line = raw_line.strip()
            if not line:
                if para_lines:
                    blocks.append((None, "\n".join(para_lines)))
                    para_lines = []
                continue
            m = self._HEADING_RE.match(line)
            if m:
                if para_lines:
                    blocks.append((None, "\n".join(para_lines)))
                    para_lines = []
                blocks.append((m.group(2).strip(), ""))
            else:
                para_lines.append(line)
        if para_lines:
            blocks.append((None, "\n".join(para_lines)))

        current_section = title
        chunks: list[DocumentChunk] = []
        buffer = ""
        seq = 1

        def _flush(buf_text: str) -> None:
            nonlocal seq
            cleaned = buf_text.strip()
            if not cleaned:
                return
            contextual_text = f"【{title} | {current_section}】\n{cleaned}"
            chunks.append(
                DocumentChunk(
                    chunk_id=f"{doc_id}#C{seq:02d}",
                    doc_id=doc_id,
                    title=title,
                    content=contextual_text,
                    modality=meta.get("modality", "text"),
                    metadata={**meta, "section": current_section},
                )
            )
            seq += 1

        for new_heading, para in blocks:
            if new_heading is not None:
                if buffer:
                    _flush(buffer)
                    buffer = ""
                current_section = new_heading
                continue

            if not buffer:
                buffer = para
            elif len(buffer) + 1 + len(para) <= self.chunk_size:
                buffer = f"{buffer}\n{para}"
            else:
                _flush(buffer)
                overlap_tail = buffer[-self.chunk_overlap :] if self.chunk_overlap > 0 else ""
                buffer = f"{overlap_tail}\n{para}".strip()

        if buffer:
            _flush(buffer)

        return chunks
