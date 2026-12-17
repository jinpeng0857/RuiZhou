"""OpenDataLoader + MinerU 页面路由核心。"""
from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from importlib.metadata import PackageNotFoundError, version as package_version
import json
import os
from pathlib import Path
import re
import shutil
import unicodedata
from typing import Any, Callable
from uuid import uuid4

from qy_rag.parsing.engines import EngineRun, MineruEngine, OpenDataLoaderEngine
from qy_rag.parsing.normalize import ParserError, _materialize_figure_crops, normalize_mineru, normalize_opendataloader
from qy_rag.parsing.profiles import PageProfile, normalized_char_count, profile_pdf
from qy_rag.parsing.table_assembly import rebuild_tables
from qy_rag.parsing.vlm_cad_extractor import (
    VlmConfig, apply_vlm_cad_extraction_to_record, extract_cad_page_with_vlm, page_has_bom, try_load_vlm_config,
)
from qy_rag.schemas.document import DocumentRecord, SectionRecord, TableRecord
from qy_rag.storage.json_store import save_record
from qy_rag.storage.stage_cache import (
    PARSE_STAGE_CACHE_VERSION, cached_outputs, file_sha256, save_stage_receipt, stage_fingerprint,
)

TEXT_KINDS = {"heading", "title", "paragraph", "caption", "list_item", "code", "formula"}
_CHINESE_NUMBER_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_NUMBERED_ITEM = re.compile(
    r"(?m)^[ \t]*(?:(?P<arabic>\d{1,2})[.、．)]"
    r"|[（(](?P<wrapped>\d{1,2}|[一二两三四五六七八九十]+)[）)]"
    r"|(?P<chinese>[一二两三四五六七八九十]+)[、．.]"
    r"|第(?P<step>\d{1,2}|[一二两三四五六七八九十]+)步"
    r"|步骤(?P<labelled_step>\d{1,2}|[一二两三四五六七八九十]+)[：:、．.])[ \t]*(?=\S)"
)
_ALIGNMENT_GAP_CHARS = 40
_CAD_LABELS = ("爆炸图", "装配图", "电路", "接线图", "原理图")
_REVIEW_REQUIRED_REASONS = {
    "image_only_page", "table_cell_structure_missing", "table_grid_sparse",
    "table_cells_mostly_empty", "table_like_text", "potential_cross_page_table",
    "vector_only_page", "unresolved_private_use_glyph", "page_profile_detection_failed",
}


def _blocking_parser_warnings(warnings: list[str]) -> list[str]:
    return [
        w for w in warnings
        if not w.startswith(("Router page ", "Router: joined cross-page table "))
        and not (w.startswith("Page ") and "verified font-specific glyph mapping" in w)
    ]


def _parser_versions() -> dict[str, str]:
    versions = {}
    for engine, dist in (("opendataloader", "opendataloader-pdf"), ("mineru", "mineru")):
        try:
            versions[engine] = package_version(dist)
        except PackageNotFoundError:
            versions[engine] = "not-recorded"
    return versions


@dataclass
class PageDecision:
    """单页解析器选择记录。"""

    page_number: int
    engine: str
    reasons: list[str] = field(default_factory=list)
    signals: dict[str, Any] = field(default_factory=dict)
    needs_review: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "page_number": self.page_number, "engine": self.engine,
            "reasons": list(self.reasons), "signals": dict(self.signals),
            "needs_review": self.needs_review,
            "status": "REVIEW_REQUIRED" if self.needs_review else "PROCESSED",
        }


@dataclass
class ParseResult:
    """整份 PDF 解析的返回值。"""

    doc_id: str
    parser: str
    layout_path: Path
    manifest_path: Path
    decisions: list[PageDecision] = field(default_factory=list)
    escalated_pages: list[int] = field(default_factory=list)
    mineru_error: str | None = None
    cache_hit: bool = False


@dataclass
class _RouteOutput:
    base: DocumentRecord
    decisions: list[PageDecision]
    engines: dict[int, str]
    page_records: dict[int, DocumentRecord] = field(default_factory=dict)
    odl_run: EngineRun | None = None
    mineru_run: EngineRun | None = None
    mineru_record: DocumentRecord | None = None
    mineru_error: str | None = None
    trigger_reasons: dict[int, list[str]] = field(default_factory=dict)


def _min_occupancy(tables: list[TableRecord]) -> float | None:
    values = [
        len({
            (r, c)
            for cell in t.cells
            for r in range(cell.row_index, cell.row_index + max(1, cell.row_span))
            for c in range(cell.column_index, cell.column_index + max(1, cell.col_span))
        }) / (t.num_rows * t.num_cols)
        for t in tables if t.num_rows > 0 and t.num_cols > 0
    ]
    return min(values) if values else None


def _page_content(record: DocumentRecord, page_number: int) -> bool:
    return (any(b.page_number == page_number and (b.text or b.kind in {"table", "picture"}) for b in record.layout_blocks)
            or any(page_number in t.page_numbers for t in record.tables))


def _alignment_text(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", text or "") if not ch.isspace())


def _numbered_item_value(match: re.Match[str]) -> int:
    marker = next(v for v in match.groupdict().values() if v is not None)
    if marker.isdecimal():
        return int(marker)
    total = digit = 0
    for ch in marker:
        if ch == "十":
            total += (digit or 1) * 10
            digit = 0
        else:
            digit = _CHINESE_NUMBER_DIGITS[ch]
    return total + digit


def _table_cell_texts(table: TableRecord) -> list[str]:
    return [c.normalized_text or c.text for c in sorted(table.cells, key=lambda c: (c.row_index, c.column_index))]


def _page_parsed_text(record: DocumentRecord, page_number: int, *,
                      page_blocks: list | None = None, page_tables: list | None = None) -> str:
    tables = {t.table_id: t for t in (page_tables if page_tables is not None else [t for t in record.tables if page_number in t.page_numbers])}
    parts: list[str] = []
    seen_tables: set[str] = set()
    blocks = sorted(
        page_blocks if page_blocks is not None else [b for b in record.layout_blocks if b.page_number == page_number],
        key=lambda b: (b.reading_order, b.page_order),
    )
    for b in blocks:
        if b.kind == "table" and b.table_id in tables:
            parts.extend(_table_cell_texts(tables[b.table_id]))
            seen_tables.add(b.table_id)
        elif b.kind in TEXT_KINDS and b.text:
            parts.append(b.text)
    for tid, t in tables.items():
        if tid not in seen_tables:
            parts.extend(_table_cell_texts(t))
    return "\n".join(parts)


def _numbered_item_texts(text: str) -> list[tuple[int, str]]:
    norm = unicodedata.normalize("NFKC", text or "")
    seqs: list[list[re.Match[str]]] = []
    cur: list[re.Match[str]] = []
    for m in _NUMBERED_ITEM.finditer(norm):
        if cur and _numbered_item_value(m) != _numbered_item_value(cur[-1]) + 1:
            if len(cur) > 1:
                seqs.append(cur)
            cur = []
        cur.append(m)
    if len(cur) > 1:
        seqs.append(cur)
    return [
        (_numbered_item_value(m), _alignment_text(norm[m.start():(seq[i + 1].start() if i + 1 < len(seq) else len(norm))])[:28])
        for seq in seqs for i, m in enumerate(seq)
    ]


def _is_garbled_source_text(text: str) -> bool:
    chars = [ch for ch in unicodedata.normalize("NFKC", text or "") if not ch.isspace()]
    if len(chars) < 20:
        return False
    suspicious = sum(
        1 for ch in chars
        if not (
            ord(ch) < 128 or 0x4E00 <= ord(ch) <= 0x9FFF or 0x3000 <= ord(ch) <= 0x303F
            or 0xFF00 <= ord(ch) <= 0xFFEF or 0x2000 <= ord(ch) <= 0x206F or 0x0370 <= ord(ch) <= 0x03FF
            or ch in "±×÷°℃㎡μ·—–…“”‘’《》【】（）"
        )
    )
    return (suspicious / len(chars)) >= 0.25


def _source_alignment(record: DocumentRecord, page_number: int, source_text: str | None = None, *,
                      page=None, page_blocks: list | None = None, page_tables: list | None = None) -> dict[str, Any]:
    if page is None:
        page = next((p for p in record.pages if p.page_number == page_number), None)
    source_text = source_text if source_text is not None else (page.raw_text if page else "")
    source = _alignment_text(source_text)
    parsed_text = _page_parsed_text(record, page_number, page_blocks=page_blocks, page_tables=page_tables)
    parsed = _alignment_text(parsed_text)
    if not source or _is_garbled_source_text(source_text):
        return {"available": False, "missing_source_chars": None, "missing_segments": [],
                "alignment_ratio": None, "missing_numbered_items": []}
    matcher = SequenceMatcher(None, source, parsed, autojunk=False)
    gaps = [source[s:e] for tag, s, e, _, _ in matcher.get_opcodes() if tag in {"delete", "replace"} and e > s]
    parsed_items = [t for _, t in _numbered_item_texts(parsed_text)]
    missing_items = [n for n, t in _numbered_item_texts(source_text) if t and not any(t[:16] in pi for pi in parsed_items)]
    return {
        "available": True, "alignment_ratio": round(matcher.ratio(), 4),
        "missing_source_chars": sum(len(g) for g in gaps),
        "missing_segments": [g[:180] for g in gaps if len(g) >= 8][:8],
        "missing_numbered_items": missing_items,
    }


def _resolve_relative_assets(record: DocumentRecord, folder: Path) -> None:
    root = folder.resolve()
    for table in record.tables:
        for cell in table.cells:
            for img in cell.images:
                path = (root / img.image_path).resolve() if img.image_path else None
                if path and path.is_relative_to(root) and path.is_file():
                    img.image_path = str(path)
                else:
                    img.image_path = ""
                    record.warnings.append(f"Cell image unavailable: {cell.cell_id} ({img.source_ref})")
    for fig in record.figures:
        if not fig.image_path:
            continue
        src = Path(fig.image_path).expanduser()
        cand = src.resolve() if src.is_absolute() else (root / src).resolve()
        if not cand.is_relative_to(root):
            fig.image_path, fig.needs_review = "", True
            record.warnings.append(f"Parser image path escaped parser output on page {fig.page_number}")
        elif cand.is_file():
            fig.image_path = str(cand)
        else:
            fig.image_path, fig.needs_review = "", True
            record.warnings.append(f"Parser image path missing from parser output on page {fig.page_number}")


def _merge_records(*, doc_id: str, pdf: Path, base: DocumentRecord,
                   page_records: dict[int, DocumentRecord], engines: dict[int, str]) -> DocumentRecord:
    selected = set(engines.values())
    parser = "opendataloader+mineru" if len(selected) > 1 else next(iter(selected), base.parser)
    record = DocumentRecord(doc_id=doc_id, source_path=str(pdf), title=base.title, parser=parser)
    record.warnings = [w for src in {id(r): r for r in (base, *page_records.values())}.values() for w in src.warnings]
    record.pages = [p.model_copy(deep=True, update={"block_ids": []}) for p in base.pages]
    active_section: str | None = None
    order = 0
    table_map: dict[tuple[str, str], str] = {}
    figure_map: dict[tuple[str, str], str] = {}
    for page_no in range(1, len(record.pages) + 1):
        source = page_records.get(page_no) or base
        engine = engines.get(page_no, base.parser)
        raw_count = source.parser_image_counts.get(page_no, 0)
        if raw_count:
            record.parser_image_counts[page_no] = raw_count
        page_tables = [t for t in source.tables if page_no in t.page_numbers]
        for t in page_tables:
            new_id = f"{doc_id}_table_{len(record.tables) + 1:04d}"
            table_map[(engine, t.table_id)] = new_id
            cells = [c.model_copy(deep=True, update={"cell_id": f"{new_id}_cell_{i:04d}", "table_id": new_id})
                     for i, c in enumerate(t.cells, 1)]
            record.tables.append(t.model_copy(deep=True, update={"table_id": new_id, "engine": engine, "cells": cells}))
        page_figures = [f for f in source.figures if f.page_number == page_no]
        for f in page_figures:
            new_id = f"{doc_id}_fig_{len(record.figures) + 1:04d}"
            figure_map[(engine, f.figure_id)] = new_id
            record.figures.append(f.model_copy(deep=True, update={"figure_id": new_id, "engine": engine}))
        norm_cnt = len(page_figures) + sum(len(c.images) for t in page_tables for c in t.cells if c.page_number == page_no)
        if raw_count != norm_cnt:
            record.warnings.append(f"Parser image count mismatch on page {page_no}: parser={raw_count}, normalized={norm_cnt}")
        blocks = sorted((b for b in source.layout_blocks if b.page_number == page_no),
                        key=lambda b: (b.reading_order, b.page_order))
        for page_order, block in enumerate(blocks, 1):
            order += 1
            copied = block.model_copy(deep=True, update={
                "block_id": f"{doc_id}_block_{order:05d}", "reading_order": order,
                "page_order": page_order, "engine": engine,
            })
            if block.kind == "heading":
                active_section = f"{doc_id}_section_{len(record.sections) + 1:04d}"
                record.sections.append(SectionRecord(
                    section_id=active_section, title=block.text, level=block.heading_level or 1,
                    page_number=page_no, heading_block_id=copied.block_id,
                ))
            copied.section_id = active_section
            if block.table_id:
                copied.table_id = table_map.get((engine, block.table_id))
            if block.figure_id:
                copied.figure_id = figure_map.get((engine, block.figure_id))
            record.layout_blocks.append(copied)
            record.pages[page_no - 1].block_ids.append(copied.block_id)
    record.reading_text = "\n\n".join(b.text for b in record.layout_blocks if b.kind in TEXT_KINDS and b.text)
    return record


def _page_evidence(record: DocumentRecord, page_number: int) -> dict[str, int]:
    blocks = [b for b in record.layout_blocks if b.page_number == page_number and b.kind in TEXT_KINDS]
    tables = [t for t in record.tables if page_number in t.page_numbers]
    texts = [b.text for b in blocks] + [c.normalized_text or c.text for t in tables for c in t.cells]
    return {
        "text_chars": sum(normalized_char_count(t) for t in texts),
        "table_count": sum(t.num_cols > 0 and t.num_rows > 0 and bool(t.cells) for t in tables),
        "nonempty_cells": sum(bool((c.normalized_text or c.text).strip()) for t in tables for c in t.cells),
        "all_cells": sum(len(t.cells) for t in tables),
        "invalid_glyphs": sum(ch == "\ufffd" or unicodedata.category(ch) == "Co" for t in texts for ch in t),
    }


def _mineru_regression_reason(odl: dict[str, int], mineru: dict[str, int]) -> str | None:
    if odl["table_count"] > 0 and mineru["table_count"] == 0:
        return "mineru_lost_structured_tables"
    table_gain = mineru["table_count"] > odl["table_count"] or mineru["nonempty_cells"] > odl["nonempty_cells"]
    if odl["text_chars"] >= 80 and mineru["text_chars"] < odl["text_chars"] * 0.60 and not table_gain:
        return "mineru_severe_text_loss"
    if odl["nonempty_cells"] >= 4 and mineru["nonempty_cells"] < odl["nonempty_cells"] * 0.50 and mineru["table_count"] <= odl["table_count"]:
        return "mineru_severe_table_content_loss"
    if odl["invalid_glyphs"] == 0 and mineru["invalid_glyphs"] >= 3 and mineru["text_chars"] <= odl["text_chars"] and not table_gain:
        return "mineru_more_invalid_glyphs"
    return None


def _source_alignment_preference(odl: dict[str, Any], mineru: dict[str, Any]) -> str:
    if not odl.get("available") or not mineru.get("available"):
        return "unknown"
    oq = (len(odl.get("missing_numbered_items", [])), odl.get("missing_source_chars", 0))
    mq = (len(mineru.get("missing_numbered_items", [])), mineru.get("missing_source_chars", 0))
    return "mineru" if mq < oq else "opendataloader" if oq < mq else "tie"


def _has_source_alignment_risk(alignment: dict[str, Any]) -> bool:
    return bool(alignment.get("available") and (
        alignment.get("missing_source_chars", 0) >= _ALIGNMENT_GAP_CHARS or alignment.get("missing_numbered_items")
    ))


class PageRouter:
    """页面级路由控制器：ODL 全页初筛，风险页由 MinerU 深度解析后替换。"""

    def __init__(self, data_dir: str | Path = "data", *, mineru_tier: str = "basic",
                 mineru_executable: str = "mineru-kit", timeout: int = 3600,
                 check_pdf_geometry: bool = True, join_cross_page_tables: bool = True,
                 allow_mineru_failure: bool = True, runner: Callable[..., None] | None = None,
                 odl_engine: OpenDataLoaderEngine | None = None, mineru_engine: MineruEngine | None = None):
        """配置解析目录、引擎、几何检测与失败回退选项。"""
        self.data_dir = Path(data_dir)
        self.check_pdf_geometry = check_pdf_geometry
        self.join_cross_page_tables = join_cross_page_tables
        self.allow_mineru_failure = allow_mineru_failure
        self.odl_engine = odl_engine or OpenDataLoaderEngine(runner=runner, timeout=timeout)
        self.mineru_engine = mineru_engine or MineruEngine(
            executable=mineru_executable, tier=mineru_tier, runner=runner, timeout=timeout)
        self.timeout = timeout

    @staticmethod
    def _mark_cross_page_tables(decisions: list[PageDecision], profiles: dict[int, PageProfile]) -> None:
        for a, b in zip(decisions, decisions[1:]):
            if b.page_number != a.page_number + 1:
                continue
            p1, p2 = profiles[a.page_number], profiles[b.page_number]
            if not (p1.tables and p2.tables and p1.width and p1.height and p2.width and p2.height):
                continue
            t1, t2 = p1.tables[-1], p2.tables[0]
            if not t1.bbox or not t2.bbox or t1.cols != t2.cols:
                continue
            if (t1.bbox[3] / p1.height >= 0.86 and t2.bbox[1] / p2.height <= 0.18
                    and abs(t1.bbox[0] / p1.width - t2.bbox[0] / p2.width) <= 0.07
                    and abs(t1.bbox[2] / p1.width - t2.bbox[2] / p2.width) <= 0.07):
                for item in (a, b):
                    if "potential_cross_page_table" not in item.reasons:
                        item.reasons.append("potential_cross_page_table")
                    item.engine = "mineru"

    def decide_pages(self, record: DocumentRecord, profiles: dict[int, PageProfile], *,
                     known_complex: bool = False, force_mineru: bool = False) -> list[PageDecision]:
        """逐页计算正文覆盖、表格稀疏度、私有区字符与跨页风险，选择解析引擎并记录理由。"""
        blocks_by_page: dict[int, list[Any]] = {}
        for b in record.layout_blocks:
            blocks_by_page.setdefault(b.page_number, []).append(b)
        tables_by_page: dict[int, list[Any]] = {}
        for t in record.tables:
            for pno in dict.fromkeys(t.page_numbers):
                tables_by_page.setdefault(pno, []).append(t)
        pages_by_num = {p.page_number: p for p in record.pages}
        decisions: list[PageDecision] = []
        for pno, prof in sorted(profiles.items()):
            pblocks = blocks_by_page.get(pno, [])
            tables = tables_by_page.get(pno, [])
            blocks = [b for b in pblocks if b.kind != "picture"]
            text_chars = (sum(normalized_char_count(b.text) for b in blocks if b.kind in TEXT_KINDS)
                          + sum(normalized_char_count(c.text) for t in tables for c in t.cells))
            cell_count = sum(len(t.cells) for t in tables)
            empty_ratio = (sum(not c.text.strip() for t in tables for c in t.cells) / cell_count) if cell_count else None
            unresolved = sorted({
                f"U+{ord(ch):04X}"
                for val in ([b.text for b in blocks] + [c.text for t in tables for c in t.cells])
                for ch in val if unicodedata.category(ch) == "Co"
            })
            coverage = round(text_chars / prof.text_chars, 4) if prof.text_chars >= 40 else None
            occupancy = _min_occupancy(tables)
            align = _source_alignment(record, pno, page=pages_by_num.get(pno), page_blocks=pblocks, page_tables=tables)
            reasons = [r for cond, r in (
                (force_mineru, "forced_mineru"),
                (bool(unresolved), "unresolved_private_use_glyph"),
                (known_complex, "known_complex"),
                (bool(prof.detection_errors), "page_profile_detection_failed"),
                (prof.has_text_layer and not blocks and not tables, "text_layer_without_layout_blocks"),
                (prof.tables_detected and not tables, "geometric_table_without_parsed_table"),
            ) if cond]
            if any(t.num_rows < 1 or t.num_cols < 1 or not t.cells for t in tables):
                reasons.append("table_cell_structure_missing")
            elif occupancy is not None and occupancy < 0.4:
                reasons.append("table_grid_sparse")
            if coverage is not None and coverage < 0.5:
                reasons.append("low_table_text_coverage" if tables else "low_text_coverage")
            if align["available"]:
                if align["missing_source_chars"] >= _ALIGNMENT_GAP_CHARS:
                    reasons.append("source_text_alignment_gap")
                if align["missing_numbered_items"]:
                    reasons.append("missing_numbered_items")
            if (tables and cell_count >= 8 and empty_ratio is not None and empty_ratio >= 0.45
                    and prof.text_chars >= 80 and coverage is not None and coverage < 0.8):
                reasons.append("table_cells_mostly_empty")
            if prof.looks_scanned and not tables:
                reasons.append("image_only_page")
            if not blocks and not tables and prof.vector_paths is not None and prof.vector_paths >= 20:
                reasons.append("vector_only_page")
            if any(b.text.count("|") >= 3 for b in blocks) and not tables:
                reasons.append("table_like_text")
            needs_review = (not prof.has_text_layer or not align["available"]
                            or align["missing_source_chars"] >= _ALIGNMENT_GAP_CHARS
                            or bool(align["missing_numbered_items"])
                            or bool(_REVIEW_REQUIRED_REASONS.intersection(reasons)))
            decisions.append(PageDecision(
                page_number=pno, engine="mineru" if reasons else "opendataloader",
                reasons=reasons, needs_review=needs_review,
                signals={
                    "text_chars_source": prof.text_chars, "text_chars_parsed": text_chars, "coverage": coverage,
                    "tables_source": prof.tables_detected, "tables_parsed": len(tables),
                    "table_cell_occupancy": None if occupancy is None else round(occupancy, 4),
                    "empty_cell_ratio": None if empty_ratio is None else round(empty_ratio, 4),
                    "unresolved_glyphs": unresolved, "source_alignment": align,
                    "missing_numbered_items": align["missing_numbered_items"],
                    "ocr_accuracy_status": "OCR_UNVERIFIED" if not prof.has_text_layer else "text_layer_available_accuracy_not_gold_verified",
                    "image_area_ratio": prof.image_area_ratio, "vector_paths": prof.vector_paths,
                    "profile_detection_errors": dict(prof.detection_errors), "blocks": len(blocks),
                },
            ))
        self._mark_cross_page_tables(decisions, profiles)
        return decisions

    def _run_mineru(self, pdf: Path, workspace: Path, doc_id: str) -> tuple[EngineRun, DocumentRecord]:
        run = self.mineru_engine.run(pdf, workspace)
        record = normalize_mineru(run.payload, pdf, self.data_dir, doc_id)
        _resolve_relative_assets(record, run.raw_path.parent)
        return run, record

    def _route_pages(self, pdf: Path, workspace: Path, doc_id: str, odl_run: EngineRun, odl_record: DocumentRecord,
                     profiles: dict[int, PageProfile], *, known_complex: bool, force_mineru: bool) -> _RouteOutput:
        decisions = self.decide_pages(odl_record, profiles, known_complex=known_complex, force_mineru=force_mineru)
        triggers = {d.page_number: list(d.reasons) for d in decisions if d.engine == "mineru"}
        mineru_run: EngineRun | None = None
        mineru_record: DocumentRecord | None = None
        mineru_error: str | None = None
        if triggers:
            try:
                mineru_run, mineru_record = self._run_mineru(pdf, workspace, doc_id)
                self._select_mineru_pages(decisions, odl_record, mineru_record)
            except ParserError as exc:
                if not self.allow_mineru_failure:
                    raise
                for item in decisions:
                    if item.engine == "mineru":
                        item.engine = "opendataloader"
                        item.reasons.append("mineru_failed_kept_opendataloader")
                        item.needs_review = True
                mineru_error = type(exc).__name__
        engines = {d.page_number: d.engine for d in decisions}
        page_records = {p: mineru_record for p, e in engines.items() if e == "mineru" and mineru_record is not None}
        return _RouteOutput(
            base=odl_record, decisions=decisions, engines=engines, page_records=page_records,
            odl_run=odl_run, mineru_run=mineru_run, mineru_record=mineru_record,
            mineru_error=mineru_error, trigger_reasons=triggers,
        )

    @staticmethod
    def _select_mineru_pages(decisions: list[PageDecision], odl_record: DocumentRecord,
                             mineru_record: DocumentRecord) -> None:
        for item in decisions:
            if item.engine == "mineru":
                PageRouter._select_candidate_page(item, odl_record, mineru_record)

    @staticmethod
    def _select_candidate_page(item: PageDecision, odl_record: DocumentRecord, mineru_record: DocumentRecord) -> None:
        odl_ev, mineru_ev = _page_evidence(odl_record, item.page_number), _page_evidence(mineru_record, item.page_number)
        item.signals.update(odl_evidence=odl_ev, mineru_evidence=mineru_ev)
        src_text = next((p.raw_text for p in odl_record.pages if p.page_number == item.page_number), "")
        odl_align = item.signals.get("source_alignment", {})
        mineru_align = _source_alignment(mineru_record, item.page_number, src_text)
        item.signals["mineru_source_alignment"] = mineru_align
        if not _page_content(mineru_record, item.page_number) and _page_content(odl_record, item.page_number):
            item.engine = "opendataloader"
            item.reasons.append("mineru_page_empty_kept_opendataloader")
        else:
            pref = _source_alignment_preference(odl_align, mineru_align)
            deg = None if "forced_mineru" in item.reasons else _mineru_regression_reason(odl_ev, mineru_ev)
            if "forced_mineru" in item.reasons:
                if pref != "mineru":
                    item.needs_review = True
                    item.reasons.append("forced_mineru_candidate_needs_completeness_review")
            elif deg:
                item.engine, item.needs_review = "opendataloader", True
                item.reasons.append(deg)
            elif pref == "mineru":
                item.reasons.append("mineru_more_source_aligned")
                item.needs_review = (
                    _has_source_alignment_risk(mineru_align)
                    or item.signals.get("ocr_accuracy_status") == "OCR_UNVERIFIED"
                    or bool(_REVIEW_REQUIRED_REASONS.intersection(item.reasons))
                )
            elif pref == "opendataloader":
                item.engine, item.needs_review = "opendataloader", True
                item.reasons.append("opendataloader_more_source_aligned")
            elif pref == "tie" and _has_source_alignment_risk(odl_align):
                item.engine, item.needs_review = "opendataloader", True
                item.reasons.append("source_alignment_inconclusive_kept_opendataloader")
            else:
                item.reasons.append("parser_completeness_inconclusive" if pref == "tie"
                                    else "source_alignment_unavailable_candidate_kept_mineru")
                item.needs_review = True
        item.signals["selection_verdict"] = item.engine

    def _parse_fingerprint(self, pdf: Path, source_sha256: str, *, known_complex: bool,
                           force_mineru: bool, vlm_config: VlmConfig | None) -> str:
        return stage_fingerprint([], {
            "stage_cache_version": PARSE_STAGE_CACHE_VERSION, "known_complex": known_complex,
            "force_mineru": force_mineru, "mineru_tier": getattr(self.mineru_engine, "tier", None),
            "mineru_executable": str(getattr(self.mineru_engine, "executable", "")),
            "vlm_cad_model": vlm_config.model_id if vlm_config else None, "page_routing_version": 3,
            "vlm_cad_endpoint": vlm_config.api_url if vlm_config else None,
            "vlm_cad_response_format": vlm_config.response_format if vlm_config else None,
            "timeout": self.timeout, "check_pdf_geometry": self.check_pdf_geometry,
            "join_cross_page_tables": self.join_cross_page_tables, "allow_mineru_failure": self.allow_mineru_failure,
            "parser_versions": _parser_versions(),
            "opendataloader_options": {k: getattr(self.odl_engine, k, None) for k in ("binary", "hybrid", "table_method", "formats")},
            "source_pdf": (pdf.as_posix(), source_sha256),
        })

    def _try_cached_parse(self, *, doc_id: str, source_sha256: str, fingerprint: str,
                          active: Path, manifest_path: Path, receipt_path: Path) -> ParseResult | None:
        cache_outputs = self._parse_cache_output_paths(active, manifest_path)
        if not (cache_outputs and cached_outputs(receipt_path, fingerprint, cache_outputs)):
            return None
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("source_pdf_sha256") != source_sha256 or manifest.get("parse_fingerprint") != fingerprint:
            return None
        return ParseResult(
            doc_id=doc_id, parser=manifest["parser"], layout_path=active, manifest_path=manifest_path,
            decisions=[PageDecision(**{k: v for k, v in item.items() if k != "status"}) for item in manifest["page_decisions"]],
            escalated_pages=manifest["routing"].get("escalated_pages", []),
            mineru_error=manifest["routing"].get("mineru_error"), cache_hit=True,
        )

    def parse(self, pdf: str | Path, *, known_complex: bool = False, force_mineru: bool = False,
              source_sha256: str | None = None) -> ParseResult:
        """先用 ODL Java 解析全篇，再按页面风险选择性使用 MinerU。"""
        pdf = Path(pdf).expanduser().resolve()
        if not pdf.is_file():
            raise FileNotFoundError(pdf)
        source_sha256 = source_sha256 or file_sha256(pdf)
        doc_id = source_sha256[:16]
        workspace = self.data_dir / "parser_runs" / doc_id
        workspace.mkdir(parents=True, exist_ok=True)
        active = self.data_dir / "interim" / f"{doc_id}_layout.json"
        active.parent.mkdir(parents=True, exist_ok=True)
        manifest_path, receipt_path = workspace / "manifest.json", workspace / "parse_cache.json"
        vlm_config = try_load_vlm_config()
        fingerprint = self._parse_fingerprint(pdf, source_sha256, known_complex=known_complex,
                                              force_mineru=force_mineru, vlm_config=vlm_config)
        cached = self._try_cached_parse(doc_id=doc_id, source_sha256=source_sha256, fingerprint=fingerprint,
                                        active=active, manifest_path=manifest_path, receipt_path=receipt_path)
        if cached is not None:
            return cached
        if active.is_file():
            shutil.copy2(active, workspace / "previous_layout.json")
        profiles = profile_pdf(pdf, detect_tables=self.check_pdf_geometry)
        odl_run = self.odl_engine.run(pdf, workspace)
        odl_record = normalize_opendataloader(odl_run.payload, pdf, self.data_dir, doc_id)
        _resolve_relative_assets(odl_record, odl_run.raw_path.parent)
        route = self._route_pages(pdf, workspace, doc_id, odl_run, odl_record, profiles,
                                  known_complex=known_complex, force_mineru=force_mineru)
        cand_layout = active.with_name(f".{active.name}.{uuid4().hex}.tmp")
        cand_manifest = manifest_path.with_name(f".{manifest_path.name}.{uuid4().hex}.tmp")
        try:
            record, joined, escalated = self._save_selected_record(pdf, doc_id, cand_layout, route)
            if self._supplement_cad_pages_with_vlm(pdf, record, profiles, vlm_config):
                joined = self._rebuild_logical_tables(record)
                save_record(record, cand_layout)
            manifest = self._build_manifest(pdf, doc_id, source_sha256, active, known_complex,
                                            force_mineru, route, record, joined, escalated)
            manifest["parse_fingerprint"] = fingerprint
            cand_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            if manifest_path.is_file():
                shutil.copy2(manifest_path, workspace / "previous_manifest.json")
            self._install_parse_artifacts(cand_layout, active, cand_manifest, manifest_path)
            cache_outputs = self._parse_cache_output_paths(active, manifest_path)
            if cache_outputs and not any(p.detection_errors for p in profiles.values()):
                save_stage_receipt(receipt_path, fingerprint, cache_outputs)
        finally:
            cand_layout.unlink(missing_ok=True)
            cand_manifest.unlink(missing_ok=True)
        return ParseResult(doc_id=doc_id, parser=record.parser, layout_path=active, manifest_path=manifest_path,
                           decisions=route.decisions, escalated_pages=escalated, mineru_error=route.mineru_error)

    def _parse_cache_output_paths(self, layout_path: Path, manifest_path: Path) -> list[Path] | None:
        try:
            record = DocumentRecord.model_validate_json(layout_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        asset_paths = [f.image_path for f in record.figures] + [p.page_image for p in record.pages]
        for t in record.tables:
            for c in t.cells:
                if c.cell_image_path:
                    asset_paths.append(c.cell_image_path)
                asset_paths.extend(img.image_path for img in c.images)
        outputs = [layout_path, manifest_path]
        seen = {p.resolve() for p in outputs}
        for val in asset_paths:
            if not val:
                continue
            p = self._cached_asset_path(val)
            if not p.is_file():
                return None
            res = p.resolve()
            if res not in seen:
                outputs.append(res)
                seen.add(res)
        return outputs

    def _cached_asset_path(self, value: str) -> Path:
        p = Path(value).expanduser()
        if p.is_absolute():
            return p
        cands = (self.data_dir.resolve() / p, Path.cwd() / p)
        return next((c for c in cands if c.is_file()), cands[0])

    @staticmethod
    def _install_parse_artifacts(cand_layout: Path, active: Path, cand_manifest: Path, manifest: Path) -> None:
        layout_bak = active.with_name(f".{active.name}.{uuid4().hex}.bak")
        manifest_bak = manifest.with_name(f".{manifest.name}.{uuid4().hex}.bak")
        pairs = ((cand_layout, active, layout_bak), (cand_manifest, manifest, manifest_bak))
        artifacts: list[tuple[Path, Path, bool, bool]] = []
        preserve = False
        try:
            for _, target, bak in pairs:
                existed = target.is_file()
                if existed:
                    shutil.copy2(target, bak)
                artifacts.append((target, bak, existed, False))
            for i, (cand, target, _) in enumerate(pairs):
                os.replace(cand, target)
                artifacts[i] = (*artifacts[i][:3], True)
        except OSError as err:
            rb_errors: list[str] = []
            for target, bak, had_prev, replaced in artifacts:
                if not replaced:
                    continue
                try:
                    if had_prev:
                        os.replace(bak, target)
                    elif target.is_file():
                        target.unlink()
                except OSError as exc:
                    rb_errors.append(f"Rollback failed ({type(exc).__name__})")
            if rb_errors:
                preserve = True
                raise OSError(f"Parser artifact install failed and rollback was incomplete; "
                              f"recovery files: {layout_bak}, {manifest_bak}; rollback errors: {rb_errors}") from err
            raise
        finally:
            if not preserve:
                layout_bak.unlink(missing_ok=True)
                manifest_bak.unlink(missing_ok=True)

    def _should_use_vlm_for_page(self, pdf: Path, page_no: int, profile: PageProfile, record: DocumentRecord) -> bool:
        if page_has_bom(record, page_no):
            return False
        blocks = [b for b in record.layout_blocks if b.page_number == page_no]
        headings = [b.text.strip().casefold() for b in blocks if b.kind in {"title", "heading", "caption"}]
        if any(h in {"封面", "目录", "contents", "table of contents"} for h in headings):
            return False
        file_hint = any(lbl in pdf.name for lbl in _CAD_LABELS)
        page_hint = any(lbl in h for h in headings for lbl in _CAD_LABELS)
        sparse = max(profile.text_chars, sum(len(b.text.strip()) for b in blocks if b.kind in TEXT_KINDS)) < 100
        if profile.vector_paths is not None and profile.vector_paths >= (100 if file_hint else 200) and (sparse or page_hint):
            return True
        drawing_cap = any(lbl in b.text for b in blocks if b.kind == "caption" for lbl in _CAD_LABELS)
        return (drawing_cap and sparse and any(b.kind == "picture" for b in blocks)
                and profile.image_area_ratio is not None and profile.image_area_ratio >= (0.45 if file_hint else 0.65))

    def _supplement_cad_pages_with_vlm(self, pdf: Path, record: DocumentRecord,
                                       profiles: dict[int, PageProfile], vlm_config: VlmConfig | None) -> bool:
        if vlm_config is None:
            return False
        vlm_pages = []
        for pno, prof in sorted(profiles.items()):
            if not self._should_use_vlm_for_page(pdf, pno, prof, record):
                continue
            res = extract_cad_page_with_vlm(pdf, page_no=pno, config=vlm_config)
            if apply_vlm_cad_extraction_to_record(record, pno, res.extraction):
                record.warnings.append(f"Router page {pno}: vlm_cad_extracted ({res.model_id})")
                vlm_pages.append(pno)
        if not vlm_pages:
            return False
        if len(vlm_pages) >= max(len(record.pages), len(profiles)):
            record.parser = "vlm"
        elif "vlm" not in record.parser:
            record.parser = f"{record.parser}+vlm"
        return True

    def _save_selected_record(self, pdf: Path, doc_id: str, active: Path,
                              route: _RouteOutput) -> tuple[DocumentRecord, list[dict[str, Any]], list[int]]:
        record = _merge_records(doc_id=doc_id, pdf=pdf, base=route.base,
                                page_records=route.page_records, engines=route.engines)
        if route.mineru_record and all(route.mineru_record is not s for s in route.page_records.values()):
            record.warnings.extend(route.mineru_record.warnings)
        record.warnings.extend(f"Router page {d.page_number}: {', '.join(d.reasons)}" for d in route.decisions if d.reasons)
        if route.mineru_error:
            record.warnings.append(f"Router: MinerU failed, OpenDataLoader kept: {route.mineru_error}")
        _materialize_figure_crops(record, pdf, self.data_dir)
        joined = self._rebuild_logical_tables(record)
        record.warnings.extend(f"Router: joined cross-page table {e['table_id']} pages {e['pages']}" for e in joined)
        save_record(record, active)
        return record, joined, sorted(p for p, e in route.engines.items() if e == "mineru")

    def _build_manifest(self, pdf: Path, doc_id: str, source_sha256: str, active: Path,
                        known_complex: bool, force_mineru: bool, route: _RouteOutput,
                        record: DocumentRecord, joined: list[dict[str, Any]], escalated: list[int]) -> dict[str, Any]:
        blocking = _blocking_parser_warnings(record.warnings)
        status = ("REVIEW_REQUIRED" if route.mineru_error or blocking or any(d.needs_review for d in route.decisions)
                  else "PROCESSED")
        return {
            "schema_version": "2.1", "doc_id": doc_id, "source_pdf": str(pdf),
            "source_pdf_sha256": source_sha256, "page_count": len(record.pages),
            "parser": record.parser, "parser_versions": _parser_versions(),
            "processing_status": status, "warnings": list(record.warnings), "blocking_warnings": blocking,
            "routing": {
                "mode": "page_level", "known_complex": known_complex, "force_mineru": force_mineru,
                "trigger_pages": sorted(route.trigger_reasons),
                "trigger_reasons": {str(p): r for p, r in sorted(route.trigger_reasons.items())},
                "escalated_pages": escalated, "final_engine": record.parser,
                "cross_page_tables_joined": joined, "mineru_error": route.mineru_error,
            },
            "page_decisions": [d.as_dict() for d in route.decisions],
            "engines": {
                "opendataloader": self._engine_manifest(route.odl_run),
                "mineru": self._engine_manifest(route.mineru_run),
            },
            "selected_layout_json": str(active),
        }

    def _rebuild_logical_tables(self, record: DocumentRecord) -> list[dict[str, Any]]:
        if not self.join_cross_page_tables:
            return []
        rebuild_tables(record)
        return [
            {"table_id": g.logical_table_id, "pages": g.page_numbers, "source_table_ids": g.source_table_ids, "logical": True}
            for g in record.logical_tables if len(g.source_table_ids) > 1
        ]

    @staticmethod
    def _engine_manifest(run: EngineRun | None) -> dict[str, Any] | None:
        if run is None:
            return None
        if run.engine == "mineru":
            return {"command": run.command, "zip": str(run.archive_path), "middle_json": str(run.raw_path)}
        return {"command": run.command, "json": str(run.raw_path)}
