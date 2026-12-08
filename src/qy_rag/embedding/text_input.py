"""Normalize each chunk to the exact semantic text sent to the embedder."""
from __future__ import annotations

from html.parser import HTMLParser
import re

from qy_rag.schemas.retrieval import select_image_bindings

_MARKDOWN_ASSET = re.compile(r"!\[[^\]]*\]\([^)]+\)")
_ASSET_LABEL = re.compile(r"\[图片引用：[^]]*\]")
_NOISE_CAD_TITLE = re.compile(r"^(?:model|layout\s*\d*|模型|布局\s*\d*)$", re.IGNORECASE)


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"tr", "td", "th", "br", "p", "div"}:
            self.parts.append(" ")

    def handle_data(self, data):
        if data.strip():
            self.parts.append(data.strip())

    def handle_endtag(self, tag):
        if tag in {"tr", "td", "th", "br", "p", "div"}:
            self.parts.append(" ")


class _HTMLTableRows(HTMLParser):
    """Read table rows and cells so fallback text retains their boundaries."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell_parts: list[str] = []
        self._in_cell = False

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"}:
            self._cell_parts = []
            self._in_cell = True
        elif tag == "br" and self._in_cell:
            self._cell_parts.append(" ")

    def handle_data(self, data):
        if self._in_cell and data.strip():
            self._cell_parts.append(data.strip())

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self._in_cell:
            if self._row is not None:
                self._row.append(" ".join(self._cell_parts).strip())
            self._cell_parts = []
            self._in_cell = False
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


def _plain_html(value: str) -> str:
    parser = _HTMLText()
    parser.feed(value)
    return " ".join(" ".join(parser.parts).split())


def _table_rows_from_html(value: str) -> str:
    parser = _HTMLTableRows()
    parser.feed(value)
    rows = [row for row in parser.rows if row]
    if not rows:
        return _plain_html(value)

    headers = rows[0]
    formatted_rows = []
    for row_number, cells in enumerate(rows[1:], start=1):
        labeled_cells = []
        for column, cell in enumerate(cells):
            if not cell:
                continue
            label = headers[column] if column < len(headers) and headers[column] else f"第{column + 1}列"
            labeled_cells.append(f"{label}：{cell}")
        if labeled_cells:
            formatted_rows.append(f"第{row_number + 1}行：" + "；".join(labeled_cells))
    return "\n".join(formatted_rows) or _plain_html(value)


def _table_content(document, metadata: dict) -> str:
    """Prefer generated row labels, then use a row-preserving HTML fallback."""
    raw_html = metadata.get("raw_table_html")
    content = str(document.page_content)
    if not raw_html:
        match = re.search(r"<table\b.*?</table>", content, flags=re.IGNORECASE | re.DOTALL)
        if match is None:
            return content
        structured_content = (content[:match.start()] + content[match.end():]).strip()
        if structured_content and re.search(r"(?:表头：|第\d+行)", structured_content):
            return structured_content
        return _table_rows_from_html(match.group())

    raw_html = str(raw_html)
    structured_content = content.replace(raw_html, "", 1).strip()
    if structured_content and re.search(r"(?:表头：|第\d+行)", structured_content):
        return structured_content
    return _table_rows_from_html(raw_html)


def _image_embedding_text(metadata: dict) -> str | None:
    semantic = metadata.get("semantic_text")
    if semantic:
        cleaned = _ASSET_LABEL.sub("", _MARKDOWN_ASSET.sub("", str(semantic))).strip()
        if cleaned:
            return cleaned
    parts: list[str] = []
    if metadata.get("source_pdf_name"):
        parts.append(f"PDF 文件名：{metadata['source_pdf_name']}")
    headings = [
        str(item).strip() for item in (metadata.get("heading_path") or [])
        if str(item).strip() and not _NOISE_CAD_TITLE.fullmatch(str(item).strip())
    ]
    if headings:
        parts.append("章节路径：" + " > ".join(headings))
    for key, label in (("figure_title", "图片说明"), ("caption", "图片说明"), ("image_text", "图片文字")):
        val = str(metadata.get(key) or "").strip()
        if val and f"{label}：{val}" not in parts:
            parts.append(f"{label}：{val}")
    text = _ASSET_LABEL.sub("", _MARKDOWN_ASSET.sub("", "\n".join(parts))).strip()
    return text or None


def embedding_text_for(document) -> str | None:
    """Return semantic text only; image markup is excluded from vector input."""
    metadata = document.metadata
    element_type = metadata.get("element_type") or metadata.get("chunk_type", "text")
    if element_type in {"image", "figure"}:
        return _image_embedding_text(metadata)

    if element_type == "table":
        content = _table_content(document, metadata)
    else:
        content = document.page_content
    content = _MARKDOWN_ASSET.sub("", str(content))
    content = _ASSET_LABEL.sub("", content)
    if element_type == "table_cell" and "<" in content:
        content = _plain_html(content)
    content = "\n".join(line.strip() for line in content.splitlines() if line.strip()).strip()
    native_texts = list(dict.fromkeys(
        text for binding in select_image_bindings(metadata)
        if (text := str(binding.evidence.get("image_text") or "").strip()) and text not in content))
    if native_texts:
        content = "\n".join([content, *(f"图片文字：{text}" for text in native_texts)]).strip()
    if not content:
        return None
    return f"Table:\n{content}" if element_type in {"table", "table_cell"} else content
