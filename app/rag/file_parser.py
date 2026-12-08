"""多格式文件解析器：TXT / Markdown / PDF / Word(docx) 抽取文本，图片转 base64 Data URI 供视觉模型理解."""

from __future__ import annotations

import base64
import io
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
TEXT_EXTS = {".txt", ".md", ".markdown", ".py", ".cpp", ".c", ".h", ".java", ".js", ".json", ".csv", ".log"}
DOC_EXTS = {".pdf", ".docx"}
SUPPORTED_EXTS = IMAGE_EXTS | TEXT_EXTS | DOC_EXTS

_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}


def file_kind(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in TEXT_EXTS or ext in DOC_EXTS:
        return "document"
    return "unsupported"


def image_to_data_uri(data: bytes, filename: str, max_side: int = 1600) -> str:
    """把图片压缩到合理尺寸后编码为 data URI（避免超大图片撑爆请求体）."""
    ext = Path(filename).suffix.lower()
    mime = _MIME.get(ext, "image/png")
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(data))
        if max(img.size) > max_side:
            img.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=88)
            data, mime = buf.getvalue(), "image/jpeg"
    except Exception:
        pass
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def extract_text(data: bytes, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in TEXT_EXTS:
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
    if ext == ".pdf":
        import fitz  # PyMuPDF

        with fitz.open(stream=data, filetype="pdf") as doc:
            pages = [f"## 第 {i + 1} 页\n{page.get_text().strip()}" for i, page in enumerate(doc)]
        return "\n\n".join(p for p in pages if p.strip())
    if ext == ".docx":
        import docx

        d = docx.Document(io.BytesIO(data))
        lines: list[str] = []
        for p in d.paragraphs:
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name or "").lower() if p.style is not None else ""
            if style.startswith("heading") or style.startswith("标题"):
                lines.append(f"## {text}")
            else:
                lines.append(text)
        return "\n\n".join(lines)
    raise ValueError(f"不支持的文件格式: {ext}")
