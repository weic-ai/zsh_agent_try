"""结构化语义分块器 (Markdown-Aware Semantic Chunker).

设计说明：
相比简单按固定字数硬切 `text[i:i+500]`：
1. 避免将完整句子或代码块拦腰截断导致语义残缺；
2. 避免子段落脱离所属章节标题（如 `## HNSW 索引故障排查`），防止向量化后丢失上下文（Context Loss）。
实现策略：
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

    _SPLIT_PUNCT = ("\n", "。", "！", "？", "；", ". ", "! ", "? ", "; ", "，", ", ", " ")

    def _split_oversized_text(self, text: str) -> list[str]:
        """当单个自然段超出 chunk_size（如无换行的数万字日志或 PDF 长段）时，优先按句号/分号/空格安全切分并保留重叠窗口."""
        cleaned = text.strip()
        if len(cleaned) <= self.chunk_size:
            return [cleaned] if cleaned else []

        pieces: list[str] = []
        start = 0
        n = len(cleaned)
        min_cut_offset = max(self.chunk_overlap + 16, self.chunk_size // 2)

        while start < n:
            if n - start <= self.chunk_size:
                tail = cleaned[start:].strip()
                if tail:
                    pieces.append(tail)
                break

            window_end = start + self.chunk_size
            cut = -1
            search_from = start + min_cut_offset
            for sep in self._SPLIT_PUNCT:
                pos = cleaned.rfind(sep, search_from, window_end + 1)
                if pos != -1:
                    cut = pos + len(sep)
                    break
            if cut <= start:
                cut = window_end

            segment = cleaned[start:cut].strip()
            if segment:
                pieces.append(segment)

            next_start = cut - self.chunk_overlap if self.chunk_overlap > 0 else cut
            if next_start <= start:
                next_start = cut
            start = next_start

        return pieces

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

            for sub_para in self._split_oversized_text(para):
                if not buffer:
                    buffer = sub_para
                elif len(buffer) + 1 + len(sub_para) <= self.chunk_size:
                    buffer = f"{buffer}\n{sub_para}"
                else:
                    _flush(buffer)
                    overlap_tail = buffer[-self.chunk_overlap :] if self.chunk_overlap > 0 else ""
                    combined = f"{overlap_tail}\n{sub_para}".strip()
                    if len(combined) <= self.chunk_size:
                        buffer = combined
                    else:
                        for piece in self._split_oversized_text(combined):
                            if len(piece) < self.chunk_size:
                                buffer = piece
                            else:
                                _flush(piece)
                                buffer = ""

        if buffer:
            _flush(buffer)

        return chunks
