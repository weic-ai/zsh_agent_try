"""多格式文件解析器：TXT / Markdown / PDF / Word(段落+表格) / PPTX(课件+备注) / Excel(xlsx) 抽取结构化文本，图片转 base64 Data URI."""

from __future__ import annotations

import base64
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
TEXT_EXTS = {".txt", ".md", ".markdown", ".py", ".cpp", ".c", ".h", ".java", ".js", ".json", ".csv", ".log"}
DOC_EXTS = {".pdf", ".docx", ".pptx", ".xlsx"}
SUPPORTED_EXTS = IMAGE_EXTS | TEXT_EXTS | DOC_EXTS

_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
_MAX_OOXML_UNCOMPRESSED_BYTES = 35 * 1024 * 1024  # 防御压缩炸弹撑爆 1GB 轻量服务器内存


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


def _clean_cell(val: str) -> str:
    text = re.sub(r"\s+", " ", (val or "").strip())
    return text.replace("|", "\\|")


def _rows_to_markdown_table(rows: list[list[str]]) -> str:
    cleaned_rows = [[_clean_cell(c) for c in r] for r in rows]
    cleaned_rows = [r for r in cleaned_rows if any(c for c in r)]
    if not cleaned_rows:
        return ""
    col_count = max(len(r) for r in cleaned_rows)
    if col_count == 0:
        return ""
    padded = [r + [""] * (col_count - len(r)) for r in cleaned_rows]
    header = padded[0]
    sep = ["---"] * col_count
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(sep) + " |",
    ]
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _check_zip_safety(zf: zipfile.ZipFile) -> None:
    total = sum(info.file_size for info in zf.infolist())
    if total > _MAX_OOXML_UNCOMPRESSED_BYTES:
        raise ValueError("Office 文档解压后体积过大，超过安全限制")


def _extract_docx(data: bytes) -> str:
    """按 Word 原始排版顺序同时提取段落标题与所有表格（转为标准 Markdown 表格）."""
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(io.BytesIO(data))
    blocks: list[str] = []

    for child in d.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(child, d)
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name or "").lower() if p.style is not None else ""
            if "heading 1" in style or "标题 1" in style:
                blocks.append(f"# {text}")
            elif "heading 2" in style or "标题 2" in style:
                blocks.append(f"## {text}")
            elif style.startswith("heading") or style.startswith("标题"):
                blocks.append(f"### {text}")
            else:
                blocks.append(text)
        elif tag == "tbl":
            tbl = Table(child, d)
            table_rows: list[list[str]] = []
            for row in tbl.rows:
                row_vals: list[str] = []
                prev_tc = None
                for cell in row.cells:
                    if cell._tc is prev_tc:
                        row_vals.append("")
                    else:
                        row_vals.append(cell.text.strip())
                        prev_tc = cell._tc
                table_rows.append(row_vals)
            md_tbl = _rows_to_markdown_table(table_rows)
            if md_tbl:
                blocks.append(md_tbl)

    return "\n\n".join(blocks)


def _extract_pptx(data: bytes) -> str:
    """零额外依赖解析 PowerPoint (.pptx) 课件：提取每页标题、正文要点、页内表格与演讲者备注."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        _check_zip_safety(zf)
        names = set(zf.namelist())
        slide_files = sorted(
            (n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda s: int(re.search(r"(\d+)\.xml$", s).group(1)),  # type: ignore[union-attr]
        )
        pages: list[str] = []
        for idx, s_path in enumerate(slide_files, start=1):
            slide_num = int(re.search(r"(\d+)\.xml$", s_path).group(1))  # type: ignore[union-attr]
            root = ET.fromstring(zf.read(s_path))
            title_texts: list[str] = []
            body_lines: list[str] = []
            slide_tables: list[str] = []

            for elem in root.iter():
                local = elem.tag.rsplit("}", 1)[-1]
                if local == "sp":
                    is_title = False
                    for sub in elem.iter():
                        if sub.tag.rsplit("}", 1)[-1] == "ph":
                            ph_type = (sub.attrib.get("type") or "").lower()
                            if "title" in ph_type:
                                is_title = True
                                break
                    paras: list[str] = []
                    for p_el in elem.iter():
                        if p_el.tag.rsplit("}", 1)[-1] == "p":
                            runs = [t_el.text or "" for t_el in p_el.iter() if t_el.tag.rsplit("}", 1)[-1] == "t"]
                            line = "".join(runs).strip()
                            if line:
                                paras.append(line)
                    if is_title and paras:
                        title_texts.extend(paras)
                    elif paras:
                        body_lines.extend(f"- {ln}" for ln in paras)
                elif local == "tbl":
                    t_rows: list[list[str]] = []
                    for ch in elem:
                        if ch.tag.rsplit("}", 1)[-1] == "tr":
                            cells: list[str] = []
                            for tc in ch:
                                if tc.tag.rsplit("}", 1)[-1] == "tc":
                                    runs = [t.text or "" for t in tc.iter() if t.tag.rsplit("}", 1)[-1] == "t"]
                                    cells.append(" ".join("".join(runs).split()))
                            t_rows.append(cells)
                    md_t = _rows_to_markdown_table(t_rows)
                    if md_t:
                        slide_tables.append(md_t)

            note_path = f"ppt/notesSlides/notesSlide{slide_num}.xml"
            note_lines: list[str] = []
            if note_path in names:
                n_root = ET.fromstring(zf.read(note_path))
                for p_el in n_root.iter():
                    if p_el.tag.rsplit("}", 1)[-1] == "p":
                        runs = [t.text or "" for t in p_el.iter() if t.tag.rsplit("}", 1)[-1] == "t"]
                        ln = "".join(runs).strip()
                        if ln and ln != str(slide_num):
                            note_lines.append(ln)

            heading = f"## 第 {idx} 页幻灯片" + (f"：{' / '.join(title_texts)}" if title_texts else "")
            parts = [heading]
            if body_lines:
                parts.append("\n".join(body_lines))
            if slide_tables:
                parts.extend(slide_tables)
            if note_lines:
                parts.append("> 课件备注：" + " ".join(note_lines))
            if len(parts) > 1 or title_texts:
                pages.append("\n\n".join(parts))

        return "\n\n".join(pages)


def _col_letters_to_index(cell_ref: str) -> int:
    m = re.match(r"([A-Za-z]+)", cell_ref or "")
    if not m:
        return 0
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _extract_xlsx(data: bytes, max_rows_per_sheet: int = 1500) -> str:
    """零额外依赖解析 Excel (.xlsx) 工作簿：提取所有工作表并转换为结构化 Markdown 表格."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        _check_zip_safety(zf)
        names = set(zf.namelist())

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root:
                if si.tag.rsplit("}", 1)[-1] == "si":
                    texts = [t.text or "" for t in si.iter() if t.tag.rsplit("}", 1)[-1] == "t"]
                    shared_strings.append("".join(texts))

        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rel_root:
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "").lstrip("/")
                if rid and target:
                    if not target.startswith("xl/"):
                        target = f"xl/{target}"
                    rels_map[rid] = target

        sheets: list[tuple[str, str]] = []
        if "xl/workbook.xml" in names:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            for el in wb_root.iter():
                if el.tag.rsplit("}", 1)[-1] == "sheet":
                    s_name = el.attrib.get("name") or "Sheet"
                    rid = ""
                    for k, v in el.attrib.items():
                        if k.rsplit("}", 1)[-1] == "id":
                            rid = v
                            break
                    target = rels_map.get(rid, "")
                    if target in names:
                        sheets.append((s_name, target))

        if not sheets:
            fallback_files = sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
            sheets = [(f"Sheet{i}", p) for i, p in enumerate(fallback_files, start=1)]

        sections: list[str] = []
        for s_name, s_path in sheets:
            ws_root = ET.fromstring(zf.read(s_path))
            rows_out: list[list[str]] = []
            for row_el in ws_root.iter():
                if row_el.tag.rsplit("}", 1)[-1] != "row":
                    continue
                if len(rows_out) >= max_rows_per_sheet:
                    break
                cells_by_col: dict[int, str] = {}
                next_col = 0
                for c_el in row_el:
                    if c_el.tag.rsplit("}", 1)[-1] != "c":
                        continue
                    ref = c_el.attrib.get("r", "")
                    col_idx = _col_letters_to_index(ref) if ref else next_col
                    next_col = col_idx + 1
                    c_type = c_el.attrib.get("t", "")
                    val_str = ""
                    if c_type == "inlineStr":
                        texts = [t.text or "" for t in c_el.iter() if t.tag.rsplit("}", 1)[-1] == "t"]
                        val_str = "".join(texts)
                    else:
                        v_el = next((ch for ch in c_el if ch.tag.rsplit("}", 1)[-1] == "v"), None)
                        raw_v = (v_el.text or "").strip() if v_el is not None else ""
                        if c_type == "s" and raw_v.isdigit():
                            s_idx = int(raw_v)
                            val_str = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else raw_v
                        elif c_type == "b":
                            val_str = "TRUE" if raw_v == "1" else "FALSE"
                        else:
                            val_str = raw_v
                    if val_str.strip():
                        cells_by_col[col_idx] = val_str.strip()
                if cells_by_col:
                    max_col = min(max(cells_by_col.keys()), 60)
                    rows_out.append([cells_by_col.get(i, "") for i in range(max_col + 1)])

            md_tbl = _rows_to_markdown_table(rows_out)
            if md_tbl:
                sections.append(f"## 工作表：{s_name}\n\n{md_tbl}")

        return "\n\n".join(sections)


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
        return _extract_docx(data)
    if ext == ".pptx":
        return _extract_pptx(data)
    if ext == ".xlsx":
        return _extract_xlsx(data)
    raise ValueError(f"不支持的文件格式: {ext}")
