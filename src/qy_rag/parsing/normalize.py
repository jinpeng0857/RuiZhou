"""双解析器结果标准化：将 OpenDataLoader 与 MinerU 输出转为统一 DocumentRecord。"""
from __future__ import annotations

from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re
import subprocess
from typing import Any
import zipfile

from qy_rag.parsing.pymupdf_pages import extract_pdf_pages
from qy_rag.schemas.document import (
    CellImageRecord, DocumentRecord, FigureRecord, LayoutBlockRecord, SectionRecord,
    TableCellRecord, TableRecord,
)
from qy_rag.storage.stage_cache import file_sha256

_WINGDINGS = {"\uf081": "①", "\uf082": "②"}
MAX_TABLE_SPAN = 256
MAX_TABLE_GRID_SLOTS = 100_000
MAX_ZIP_MEMBERS = 100_000
MAX_ZIP_MEMBER_UNCOMPRESSED_BYTES = 1024 ** 3
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 4 * 1024 ** 3
_EXPLICIT_FIGURE_REFERENCE = re.compile(r"(?:见下图|如下图|如图|见图)")


class ParserError(RuntimeError):
    """解析引擎执行、输出格式或文件操作异常时使用的统一异常类型。"""


def pdf_page_symbol_maps(pdf_path: str | Path) -> dict[int, dict[str, str]]:
    """逐页读取 PDF 字体跨度，仅对 Wingdings 私有区字符建立圈号映射。"""
    import pymupdf
    result: dict[int, dict[str, str]] = {}
    with pymupdf.open(pdf_path) as pdf:
        for number, page in enumerate(pdf, 1):
            fonts_by_char: dict[str, set[str]] = {}
            for block in page.get_text("dict").get("blocks", []):
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        font = str(span.get("font", "")).lower()
                        for ch in span.get("text", ""):
                            if ch in _WINGDINGS:
                                fonts_by_char.setdefault(ch, set()).add(font)
            verified = {c: _WINGDINGS[c] for c, f in fonts_by_char.items() if f and all("wingdings" in x for x in f)}
            if verified:
                result[number] = verified
    return result


def resolve_symbols(text: str, page_number: int, symbols: dict[int, dict[str, str]]) -> str:
    """按当前页验证映射替换字符。"""
    for orig, repl in symbols.get(page_number, {}).items():
        text = text.replace(orig, repl)
    return text


def _digest(pdf: Path) -> str:
    return file_sha256(pdf)[:16]


def _run(command: list[str], *, env: dict[str, str] | None = None, timeout: int = 3600) -> None:
    if not command:
        raise ParserError("Parser command cannot be empty")
    try:
        proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ParserError(f"Cannot execute {Path(command[0]).name} ({type(exc).__name__})") from exc
    if proc.returncode:
        raise ParserError(f"{Path(command[0]).name} returned exit code {proc.returncode}")


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ParserError(f"Cannot read parser JSON ({type(exc).__name__})") from exc
    if not isinstance(value, dict):
        raise ParserError("Expected parser JSON object")
    return value


def _bbox(value: Any) -> list[float] | None:
    if isinstance(value, dict):
        try:
            value = [value[k] for k in ("left", "top", "right", "bottom")]
        except KeyError:
            return None
    if not isinstance(value, (list, tuple)) or len(value) != 4 or any(isinstance(v, bool) for v in value):
        return None
    try:
        coords = [float(v) for v in value]
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(v) for v in coords) or coords[0] >= coords[2] or coords[1] >= coords[3]:
        return None
    return coords


def _parser_integer(value: Any, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ParserError(f"Invalid parser integer field {field}: {value!r}") from exc


def _bbox_inside_page(bbox: list[float], w: float, h: float) -> bool:
    return math.isfinite(w) and math.isfinite(h) and w > 0 and h > 0 and 0 <= bbox[0] and 0 <= bbox[1] and bbox[2] <= w and bbox[3] <= h


def _record_bbox_warning(record: DocumentRecord, engine: str, page: int, element: str,
                         raw_bbox: Any, normalized_bbox: list[float] | None) -> None:
    if raw_bbox is not None and normalized_bbox is None:
        record.warnings.append(f"{engine} {element} on page {page}: invalid bbox")


def _finalize_record(record: DocumentRecord, engine_label: str,
                     symbol_maps: dict[int, dict[str, str]], reading_kinds: set[str]) -> DocumentRecord:
    for idx, p in enumerate(record.pages, 1):
        if not p.block_ids:
            record.warnings.append(f"{engine_label} page {idx}: no layout blocks (verify blank page or parsing loss)")
    pics_by_page: dict[int, list[LayoutBlockRecord]] = {}
    for b in record.layout_blocks:
        if b.kind == "picture" and b.figure_id:
            pics_by_page.setdefault(b.page_number, []).append(b)
    for b in record.layout_blocks:
        if b.kind in {"paragraph", "list_item"} and _EXPLICIT_FIGURE_REFERENCE.search(b.text):
            following = [p for p in pics_by_page.get(b.page_number, [])
                         if 0 < p.reading_order - b.reading_order <= 2]
            if len(following) == 1:
                b.figure_id = following[0].figure_id
    for page, repls in symbol_maps.items():
        record.warnings.append(f"Page {page}: verified font-specific glyph mapping {repls!r}")
    record.reading_text = "\n\n".join(b.text for b in record.layout_blocks if b.kind in reading_kinds and b.text)
    return record


def _odl_image_nodes(node: dict, inherited_page=1):
    page = node.get("page number") or inherited_page
    if str(node.get("type", "")).lower() in {"image", "picture", "figure"}:
        yield node, page
    for key in ("kids", "rows", "cells", "list items"):
        for child in node.get(key) or []:
            if isinstance(child, dict):
                yield from _odl_image_nodes(child, page)


class _ImageTagCounter(HTMLParser):
    count = 0

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.count += 1


def _all_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return " ".join(filter(None, (_all_text(item) for item in node))).strip()
    if not isinstance(node, dict):
        return ""
    primary = next((c for k in ("content", "text", "value") if (c := _all_text(node.get(k)).strip())), "")
    parts = [primary] if primary else []
    for key, sep in (("list items", "\n"), ("kids", " ")):
        items = node.get(key)
        if not isinstance(items, list):
            continue
        extra = sep.join(filter(None, (_all_text(i) for i in items))).strip()
        if not extra:
            continue
        ne, nx = " ".join(extra.split()), " ".join("\n".join(parts).split())
        if ne not in nx:
            parts = [extra] if (nx and nx in ne) else [*parts, extra]
    return "\n".join(parts).strip()


class _HTMLPlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"br", "p", "tr", "li"}:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append("\t")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_plain_text(html: str) -> str:
    p = _HTMLPlainText()
    p.feed(html)
    return "\n".join(line.strip() for line in "".join(p.parts).splitlines() if line.strip())


def _bounded_table_span(value: str | None, name: str) -> int:
    try:
        span = int(value or 1)
    except (TypeError, ValueError) as exc:
        raise ParserError(f"Invalid table {name}: {value!r}") from exc
    if not 1 <= span <= MAX_TABLE_SPAN:
        raise ParserError(f"Table {name} exceeds span limit {MAX_TABLE_SPAN}: {span}")
    return span


class _HTMLCells(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows: list[list[tuple[str, int, int, bool, list[str]]]] = []
        self.in_cell = self.header = False
        self.current: list[str] = []
        self.image_paths: list[str] = []
        self.colspan = self.rowspan = 1
        self.table_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        d = dict(attrs)
        if tag == "table":
            self.table_depth += 1
            if self.table_depth > 1:
                raise ParserError("Nested HTML table cannot be mapped to a flat cell grid")
        if tag == "tr":
            self.rows.append([])
        if tag in {"br", "p", "li"} and self.in_cell and self.current:
            self.current.append("\n")
        if tag == "img" and self.in_cell:
            self.image_paths.append(d.get("src") or "")
        if tag in {"td", "th"}:
            self.image_paths, self.in_cell, self.current = [], True, []
            self.colspan = _bounded_table_span(d.get("colspan"), "colspan")
            self.rowspan = _bounded_table_span(d.get("rowspan"), "rowspan")
            self.header = tag == "th"

    def handle_data(self, data: str) -> None:
        if self.in_cell:
            self.current.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            self.table_depth = max(0, self.table_depth - 1)
        if tag in {"p", "li"} and self.in_cell:
            self.current.append("\n")
        if tag in {"td", "th"} and self.in_cell:
            if not self.rows:
                self.rows.append([])
            text = "\n".join(x.strip() for x in "".join(self.current).splitlines() if x.strip())
            self.rows[-1].append((text, self.rowspan, self.colspan, self.header, self.image_paths))
            self.in_cell = False


def _materialize_figure_crops(record: DocumentRecord, pdf: Path, data_dir: Path) -> None:
    if not record.figures:
        return
    import pymupdf
    output = data_dir / "assets" / "figures" / record.doc_id
    with pymupdf.open(pdf) as doc:
        for fig in record.figures:
            if fig.image_path and Path(fig.image_path).is_file():
                continue
            if not fig.bbox or not 1 <= fig.page_number <= len(doc):
                fig.needs_review = True
                continue
            page = doc[fig.page_number - 1]
            rect = pymupdf.Rect(*fig.bbox) & page.rect
            if rect.is_empty or rect.width < 2 or rect.height < 2:
                fig.needs_review = True
                continue
            try:
                output.mkdir(parents=True, exist_ok=True)
                dest = output / f"{fig.figure_id}.png"
                page.get_pixmap(clip=rect, matrix=pymupdf.Matrix(2, 2), alpha=False).save(dest)
                fig.image_path = str(dest)
            except (RuntimeError, OSError, ValueError):
                fig.needs_review = True


def _make_base(pdf: Path, data_dir: Path, doc_id: str) -> DocumentRecord:
    base = extract_pdf_pages(pdf, data_dir, scale=1.75)
    base.doc_id = doc_id
    import pymupdf
    with pymupdf.open(pdf) as src:
        if len(base.pages) != len(src):
            raise ParserError(f"Page count mismatch for {pdf}: base={len(base.pages)} pdf={len(src)}")
        for p, page in zip(base.pages, src):
            p.width, p.height = float(page.rect.width), float(page.rect.height)
    return base


def _odl_bbox(value: Any, width: float | None, height: float | None) -> list[float] | None:
    if width is None or height is None or not _bbox_inside_page([0, 0, width, height], width, height):
        return None
    if isinstance(value, dict):
        try:
            value = [value[k] for k in ("left", "bottom", "right", "top")]
        except KeyError:
            return None
    raw = _bbox(value)
    if raw is None:
        return None
    bbox = [raw[0], height - raw[3], raw[2], height - raw[1]]
    return bbox if _bbox_inside_page(bbox, width, height) else None


def normalize_opendataloader(payload: dict[str, Any], pdf: Path, data_dir: Path, doc_id: str) -> DocumentRecord:
    """将 OpenDataLoader JSON 转为统一 DocumentRecord 并修复验证过的圈号。"""
    try:
        return _normalize_opendataloader(payload, pdf, data_dir, doc_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ParserError(f"Invalid OpenDataLoader output ({type(exc).__name__})") from exc


def _build_odl_table(node: dict[str, Any], record: DocumentRecord, *, doc_id: str, page: int,
                     source_ref: str | None, reading_order: int, symbol_maps: dict[int, dict[str, str]]) -> TableRecord:
    table_id = f"{doc_id}_table_{len(record.tables) + 1:04d}"
    pr = record.pages[page - 1]
    raw_bbox = node.get("bounding box")
    tbbox = _odl_bbox(raw_bbox, pr.width, pr.height)
    _record_bbox_warning(record, "OpenDataLoader", page, "table", raw_bbox, tbbox)
    table = TableRecord(
        table_id=table_id, page_numbers=[page],
        num_rows=_parser_integer(node.get("number of rows") or 0, "OpenDataLoader number of rows"),
        num_cols=_parser_integer(node.get("number of columns") or 0, "OpenDataLoader number of columns"),
        bbox=tbbox, source_ref=source_ref, reading_order=reading_order,
    )
    for ri, row in enumerate(node.get("rows") or []):
        for ci, cell in enumerate(row.get("cells", []) if isinstance(row, dict) else []):
            if not isinstance(cell, dict):
                continue
            r = max(0, _parser_integer(cell.get("row number") or ri + 1, "OpenDataLoader row number") - 1)
            c = max(0, _parser_integer(cell.get("column number") or ci + 1, "OpenDataLoader column number") - 1)
            val = resolve_symbols(_all_text(cell), page, symbol_maps)
            raw_cb = cell.get("bounding box")
            cb = _odl_bbox(raw_cb, pr.width, pr.height)
            _record_bbox_warning(record, "OpenDataLoader", page, "table cell", raw_cb, cb)
            table.cells.append(TableCellRecord(
                cell_id=f"{table_id}_cell_{len(table.cells) + 1:04d}", table_id=table_id, page_number=page,
                row_index=r, column_index=c,
                row_span=max(1, _parser_integer(cell.get("row span") or 1, "OpenDataLoader row span")),
                col_span=max(1, _parser_integer(cell.get("column span") or 1, "OpenDataLoader column span")),
                text=val, normalized_text=" ".join(val.split()), bbox=cb,
                images=[CellImageRecord(source_ref=str(img.get("id", img.get("source") or "")),
                                        image_path=str(img.get("source") or ""),
                                        bbox=_odl_bbox(img.get("bounding box"), pr.width, pr.height))
                        for img, _ in _odl_image_nodes(cell, page)],
                column_header=(r == 0 and str(cell.get("pdfua_tag") or "").upper() == "TH" and bool(val.strip())),
            ))
    table.num_rows = max(table.num_rows, max((c.row_index + c.row_span for c in table.cells), default=0))
    table.num_cols = max(table.num_cols, max((c.column_index + c.col_span for c in table.cells), default=0))
    return table


def _normalize_opendataloader(payload: dict[str, Any], pdf: Path, data_dir: Path, doc_id: str) -> DocumentRecord:
    if not isinstance(payload, dict):
        raise ParserError("OpenDataLoader JSON root must be an object")
    if not isinstance(payload.get("kids"), list):
        raise ParserError("OpenDataLoader JSON missing root kids array")
    record = _make_base(pdf, data_dir, doc_id)
    symbol_maps = pdf_page_symbol_maps(pdf)
    record.parser, record.title = "opendataloader", payload.get("title") or pdf.stem
    sections: list[SectionRecord] = []
    active_section: str | None = None
    pending_captions: list[tuple[str, int, str]] = []
    figures_by_src: dict[str, FigureRecord] = {}
    tables_by_src: dict[str, TableRecord] = {}
    order, page_order = 0, {}

    def walk(node: dict, inherited_page: int | None = None, inherited_furniture: str | None = None) -> None:
        nonlocal order, active_section
        kind = str(node.get("type") or "").lower().replace(" ", "_")
        page = _parser_integer(node.get("page number") or inherited_page or 1, "OpenDataLoader page number")
        children = node.get("kids") or []
        dict_children = [ch for ch in children if isinstance(ch, dict)]
        if kind in {"header", "footer"}:
            inherited_furniture = "page_header" if kind == "header" else "page_footer"
            if dict_children:
                for ch in dict_children:
                    walk(ch, page, inherited_furniture)
                return
            if not _all_text(node).strip():
                return
            kind = "paragraph"
        if kind in {"page", "document", "text_block"}:
            if kind == "text_block" and not dict_children:
                if not _all_text(node).strip():
                    return
                kind = "paragraph"
            else:
                for ch in dict_children:
                    walk(ch, page, inherited_furniture)
                return
        source_ref = str(node.get("id")) if node.get("id") is not None else None
        if not 1 <= page <= len(record.pages):
            record.warnings.append(f"Element on out-of-range page {page}: {kind}")
            return
        pr = record.pages[page - 1]
        table_id = figure_id = None
        if kind == "table":
            table = _build_odl_table(node, record, doc_id=doc_id, page=page, source_ref=source_ref,
                                     reading_order=order + 1, symbol_maps=symbol_maps)
            table_id = table.table_id
            record.tables.append(table)
            if source_ref:
                tables_by_src[source_ref] = table
            block_kind, text = "table", " ".join(c.text for c in table.cells)
        elif kind in {"image", "picture", "figure"}:
            raw_b = node.get("bounding box")
            fb = _odl_bbox(raw_b, pr.width, pr.height)
            _record_bbox_warning(record, "OpenDataLoader", page, "figure", raw_b, fb)
            fig = FigureRecord(figure_id=f"{doc_id}_fig_{len(record.figures) + 1:04d}", page_number=page,
                               image_path=str(node.get("source") or ""), bbox=fb,
                               source_ref=source_ref, reading_order=order + 1)
            figure_id = fig.figure_id
            record.figures.append(fig)
            if source_ref:
                figures_by_src[source_ref] = fig
            block_kind, text = "picture", ""
        elif kind in {"heading", "title", "paragraph", "caption", "list_item", "list_item_text", "text", "code"}:
            text = resolve_symbols(_all_text(node).strip(), page, symbol_maps)
            block_kind = "heading" if kind in {"heading", "title"} else "list_item" if kind.startswith("list_") else kind
        else:
            for ch in dict_children:
                walk(ch, page, inherited_furniture)
            return
        if inherited_furniture and block_kind not in {"table", "picture"}:
            block_kind = inherited_furniture
        order += 1
        page_order[page] = page_order.get(page, 0) + 1
        block_id = f"{doc_id}_block_{order:05d}"
        raw_bb = node.get("bounding box")
        bb = _odl_bbox(raw_bb, pr.width, pr.height)
        if block_kind not in {"table", "picture"}:
            _record_bbox_warning(record, "OpenDataLoader", page, "layout element", raw_bb, bb)
        block = LayoutBlockRecord(
            block_id=block_id, page_number=page, reading_order=order, page_order=page_order[page],
            kind=block_kind, label=(inherited_furniture if block_kind == inherited_furniture else kind),
            text=text, bbox=bb, source_ref=source_ref, section_id=active_section,
            table_id=table_id, figure_id=figure_id,
        )
        if block_kind == "heading":
            sid = f"{doc_id}_section_{len(sections) + 1:04d}"
            lvl = _parser_integer(node.get("heading level") or 1, "OpenDataLoader heading level")
            sections.append(SectionRecord(section_id=sid, title=text, level=lvl, page_number=page, heading_block_id=block_id))
            active_section = block.section_id = sid
            block.heading_level = lvl
        if kind == "caption":
            pending_captions.append((str(node.get("linked content id") or ""), page, text))
        record.layout_blocks.append(block)
        pr.block_ids.append(block_id)
        if block_kind not in {"table", "picture"}:
            for ch in dict_children:
                for img, _ in _odl_image_nodes(ch, page):
                    walk(img, page, inherited_furniture)

    for _, raw_page in _odl_image_nodes(payload):
        p = _parser_integer(raw_page, "OpenDataLoader image page")
        record.parser_image_counts[p] = record.parser_image_counts.get(p, 0) + 1
    for root in payload["kids"]:
        if isinstance(root, dict):
            walk(root)
    for target, page, text in pending_captions:
        if target in figures_by_src:
            figures_by_src[target].caption = text
        elif target in tables_by_src:
            tables_by_src[target].caption = text
        elif target:
            record.warnings.append(f"Caption target {target!r} on page {page} not found")
    record.sections = sections
    return _finalize_record(record, "ODL", symbol_maps, {"heading", "paragraph", "caption", "list_item"})


def _mineru_blocks(payload: dict) -> list[tuple[int, dict]]:
    if not isinstance(payload, dict):
        raise ParserError("MinerU MiddleJson root must be an object")
    pages = payload.get("pages")
    if not isinstance(pages, list):
        raise ParserError("MinerU MiddleJson missing pages array")
    return [
        (_parser_integer(p.get("page_idx", idx), "MinerU page_idx") + 1, b)
        for idx, p in enumerate(pages) if isinstance(p, dict)
        for b in (p.get("blocks") or []) if isinstance(b, dict)
    ]


def _mineru_bbox(value: Any, width: float | None, height: float | None) -> list[float] | None:
    bbox = _bbox(value)
    if bbox is None or width is None or height is None:
        return bbox
    if not _bbox_inside_page([0, 0, width, height], width, height):
        return None
    if all(0 <= n <= 1 for n in bbox):
        bbox = [bbox[0] * width, bbox[1] * height, bbox[2] * width, bbox[3] * height]
    return bbox if _bbox_inside_page(bbox, width, height) else None


def _mineru_table_html(block: dict[str, Any]) -> str | None:
    items = block.get("content") if isinstance(block.get("content"), list) else []
    cands = [i.get("content") for i in items
             if isinstance(i, dict) and i.get("type") in {"html", "table_html", "table_body"} and isinstance(i.get("content"), str)]
    if isinstance(block.get("html"), str):
        cands.append(block["html"])
    return next((c for c in cands if c and "<table" in c.lower()), next((c for c in cands if c), None))


def _parse_mineru_table_grid(table: TableRecord, html: str, page: int, symbol_maps: dict) -> None:
    parser = _HTMLCells()
    parser.feed(html)
    occupied: set[tuple[int, int]] = set()
    for r_idx, row in enumerate(parser.rows):
        col = 0
        for val, rspan, cspan, header, img_paths in row:
            while any((r, c) in occupied for r in range(r_idx, r_idx + rspan) for c in range(col, col + cspan)):
                col += 1
                if col + cspan > MAX_TABLE_GRID_SLOTS:
                    raise ParserError(f"MinerU table at page {page}: no valid column slot")
            if len(occupied) + rspan * cspan > MAX_TABLE_GRID_SLOTS:
                raise ParserError(f"MinerU table at page {page}: occupied grid exceeds limit {MAX_TABLE_GRID_SLOTS}")
            text = resolve_symbols(val, page, symbol_maps)
            table.cells.append(TableCellRecord(
                cell_id=f"{table.table_id}_cell_{len(table.cells) + 1:04d}", table_id=table.table_id,
                page_number=page, row_index=r_idx, column_index=col, row_span=rspan, col_span=cspan,
                text=text, normalized_text=" ".join(text.split()), column_header=header,
                images=[CellImageRecord(source_ref=p, image_path=p) for p in img_paths],
            ))
            occupied.update((r, c) for r in range(r_idx, r_idx + rspan) for c in range(col, col + cspan))
            col += cspan
    table.num_rows = max((c.row_index + c.row_span for c in table.cells), default=0)
    table.num_cols = max((c.column_index + c.col_span for c in table.cells), default=0)


def normalize_mineru(payload: dict[str, Any], pdf: Path, data_dir: Path, doc_id: str) -> DocumentRecord:
    """将 MinerU MiddleJson 转为与 ODL 相同的 DocumentRecord。"""
    try:
        return _normalize_mineru(payload, pdf, data_dir, doc_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ParserError(f"Invalid MinerU output ({type(exc).__name__})") from exc


def _normalize_mineru(payload: dict[str, Any], pdf: Path, data_dir: Path, doc_id: str) -> DocumentRecord:
    if not isinstance(payload, dict) or payload.get("schema") != "docvortex.middle":
        raise ParserError("MinerU output is not MiddleJson 2.x (schema=docvortex.middle)")
    record = _make_base(pdf, data_dir, doc_id)
    symbol_maps = pdf_page_symbol_maps(pdf)
    record.parser, record.title = "mineru", pdf.stem
    order, per_page, active_section = 0, {}, None
    for page, block in _mineru_blocks(payload):
        kind_label = str(block.get("type") or "unknown").lower()
        img_cnt = int(kind_label in {"image", "figure", "chart"})
        if "table" in kind_label:
            cnt = _ImageTagCounter()
            cnt.feed(_mineru_table_html(block) or "")
            img_cnt += cnt.count
        if img_cnt:
            record.parser_image_counts[page] = record.parser_image_counts.get(page, 0) + img_cnt
        if not 1 <= page <= len(record.pages):
            record.warnings.append(f"MinerU invalid page {page}")
            continue
        order += 1
        per_page[page] = per_page.get(page, 0) + 1
        pr = record.pages[page - 1]
        text = resolve_symbols(_all_text(block.get("content", [])).strip(), page, symbol_maps)
        raw_bb = block.get("bbox")
        bb = _mineru_bbox(raw_bb, pr.width, pr.height)
        _record_bbox_warning(record, "MinerU", page, "layout element", raw_bb, bb)
        kind = ("heading" if kind_label in {"title", "chapter", "heading", "section_title"}
                else "table" if "table" in kind_label
                else "picture" if kind_label in {"image", "figure", "chart"} else "paragraph")
        bid = f"{doc_id}_block_{order:05d}"
        lb = LayoutBlockRecord(
            block_id=bid, page_number=page, reading_order=order, page_order=per_page[page],
            kind=kind, label=kind_label, text=text, bbox=bb, section_id=active_section,
            source_ref=f"mineru://page/{page}/block/{block.get('index', order)}",
        )
        if kind == "heading":
            try:
                lvl = max(1, int(block.get("heading_level", block.get("level", 1))))
            except (TypeError, ValueError):
                lvl = 1
            active_section = f"{doc_id}_section_{len(record.sections) + 1:04d}"
            record.sections.append(SectionRecord(section_id=active_section, title=lb.text, level=lvl,
                                                 page_number=page, heading_block_id=bid))
            lb.heading_level, lb.section_id = lvl, active_section
        elif kind == "table":
            tid = f"{doc_id}_table_{len(record.tables) + 1:04d}"
            table = TableRecord(table_id=tid, page_numbers=[page], num_rows=0, num_cols=0, reading_order=order,
                                bbox=bb, continues_previous=bool(block.get("continues_prev")))
            html = table.raw_html = _mineru_table_html(block)
            if html and "<table" in html.lower():
                try:
                    _parse_mineru_table_grid(table, html, page, symbol_maps)
                except ParserError as exc:
                    if "Nested HTML table" not in str(exc):
                        raise
                    record.warnings.append(f"MinerU table at page {page}: nested HTML table is unsupported")
            else:
                record.warnings.append(f"MinerU table at page {page}: cell grid unavailable; preserve raw output")
            record.tables.append(table)
            cell_text = " ".join(c.text for c in table.cells).strip()
            if cell_text:
                lb.text = cell_text
            else:
                lb.text = (_html_plain_text(html) if html else lb.text).strip()
                if lb.text:
                    record.warnings.append(f"MinerU table at page {page}: preserved text without cell grid")
            lb.table_id = tid
        elif kind == "picture":
            fig = FigureRecord(
                figure_id=f"{doc_id}_fig_{len(record.figures) + 1:04d}", page_number=page,
                image_path=next((i["image_path"] for i in (block.get("content") or [])
                                 if isinstance(i, dict) and isinstance(i.get("image_path"), str)),
                                str(block.get("image_path") or "")),
                source_ref=lb.source_ref, bbox=bb, reading_order=order,
            )
            record.figures.append(fig)
            lb.figure_id = fig.figure_id
        record.layout_blocks.append(lb)
        pr.block_ids.append(bid)
    return _finalize_record(record, "MinerU", symbol_maps, {"heading", "paragraph"})


def safe_extract(zip_file: Path, root: Path, *, max_members: int | None = None,
                 max_member_uncompressed_bytes: int | None = None,
                 max_total_uncompressed_bytes: int | None = None) -> None:
    """校验所有成员路径与大小上限后安全解压 MinerU ZIP。"""
    root = root.resolve()
    mlim = MAX_ZIP_MEMBERS if max_members is None else max_members
    flim = MAX_ZIP_MEMBER_UNCOMPRESSED_BYTES if max_member_uncompressed_bytes is None else max_member_uncompressed_bytes
    tlim = MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES if max_total_uncompressed_bytes is None else max_total_uncompressed_bytes
    with zipfile.ZipFile(zip_file) as z:
        infos = z.infolist()
        if len(infos) > mlim:
            raise ParserError(f"ZIP member-count limit exceeded: {len(infos)} > {mlim}")
        if sum(i.file_size for i in infos) > tlim:
            raise ParserError("ZIP total uncompressed-size limit exceeded")
        for info in infos:
            if info.file_size > flim:
                raise ParserError(f"ZIP member uncompressed-size limit exceeded: {info.filename}")
            if not (root / info.filename).resolve().is_relative_to(root):
                raise ParserError(f"Unsafe ZIP entry: {info.filename}")
        z.extractall(root)
