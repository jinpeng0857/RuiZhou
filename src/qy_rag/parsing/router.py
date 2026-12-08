"""OpenDataLoader + MinerU 页面路由核心。
整份 PDF 先由 OpenDataLoader 提取；发现复杂表格或内容缺失时对整份 PDF 运行 MinerU，按页选取结果。
每页只有一个解析器负责，合并后重建可追溯的逻辑表格。

原有技术备注（保留供进一步查阅）：
Page-level parser routing: OpenDataLoader first, MinerU only for weak pages.

Why page level: on this corpus most pages are plain manual text that ODL
structures well, while a minority carry tables that ODL flattens.  Sending the
whole PDF to MinerU discards good ODL output and doubles cost; mixing pages
keeps the best local result per page and records provenance.

Guarantees:
* One engine owns one page; no element is synthesised by combining parsers.
* Every escalated page records the rule that triggered it.
* Cross-page joining uses verified headers or aligned geometry with a blank
  continuation identifier, and records an audited logical view.
* MinerU failure degrades to ODL with an explicit warning, not a silent pass.
"""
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

from qy_rag.parsing.normalize import (
    ParserError, _materialize_figure_crops, _run,
    normalize_mineru, normalize_opendataloader,
)
from qy_rag.parsing.engines import EngineRun, MineruEngine, OpenDataLoaderEngine
from qy_rag.parsing.profiles import PageProfile, normalized_char_count, profile_pdf
from qy_rag.storage.stage_cache import file_sha256
from qy_rag.schemas.document import (
    DocumentRecord, FigureRecord, LayoutBlockRecord, SectionRecord,
    TableCellRecord, TableRecord,
)
from qy_rag.storage.json_store import save_record
from qy_rag.storage.stage_cache import (
    PARSE_STAGE_CACHE_VERSION, cached_outputs, save_stage_receipt, stage_fingerprint,
)
from qy_rag.parsing.table_assembly import rebuild_tables
from qy_rag.parsing.vlm_cad_extractor import (
    VlmConfig,
    apply_vlm_cad_extraction_to_record,
    extract_cad_page_with_vlm,
    try_load_vlm_config,
)

TEXT_KINDS = {"heading", "title", "paragraph", "caption", "list_item", "code", "formula"}
_CHINESE_NUMBER_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_NUMBERED_ITEM = re.compile(
    r"(?m)^[ \t]*(?:(?P<arabic>\d{1,2})[.、．)]"
    r"|[（(](?P<wrapped>\d{1,2}|[一二两三四五六七八九十]+)[）)]"
    r"|(?P<chinese>[一二两三四五六七八九十]+)[、．.]"
    r"|第(?P<step>\d{1,2}|[一二两三四五六七八九十]+)步"
    r"|步骤(?P<labelled_step>\d{1,2}|[一二两三四五六七八九十]+)[：:、．.])"
    r"[ \t]*(?=\S)"
)
_ALIGNMENT_GAP_CHARS = 40
_REVIEW_REQUIRED_REASONS = {
    "image_only_page", "table_cell_structure_missing", "table_grid_sparse",
    "table_cells_mostly_empty", "table_like_text", "potential_cross_page_table",
    "vector_only_page", "unresolved_private_use_glyph",
}


def _blocking_parser_warnings(warnings: list[str]) -> list[str]:
    """排除路由记录和已验证字形映射，只保留需要处理的解析告警。"""
    return [warning for warning in warnings
            if not warning.startswith(("Router page ", "Router: joined cross-page table "))
            and not (warning.startswith("Page ")
                     and "verified font-specific glyph mapping" in warning)]


def _parser_versions() -> dict[str, str]:
    """Record installed parser distributions without importing either parser."""
    versions = {}
    for engine, distribution in (("opendataloader", "opendataloader-pdf"), ("mineru", "mineru")):
        try:
            versions[engine] = package_version(distribution)
        except PackageNotFoundError:
            versions[engine] = "not-recorded"
    return versions


@dataclass
class PageDecision:
    """单页解析器选择记录：engine 是最终使用的引擎，reasons 和 signals 说明选择依据。
    """
    page_number: int
    engine: str
    reasons: list[str] = field(default_factory=list)
    signals: dict[str, Any] = field(default_factory=dict)
    needs_review: bool = False

    def as_dict(self) -> dict[str, Any]:
        """把单页选择结果转换为可写入 manifest 的字典。
        """
        return {"page_number": self.page_number, "engine": self.engine,
                "reasons": list(self.reasons), "signals": dict(self.signals),
                "needs_review": self.needs_review,
                "status": "REVIEW_REQUIRED" if self.needs_review else "PROCESSED"}


@dataclass
class ParseResult:
    """整份 PDF 解析的返回值：保存路径、逐页决定、MinerU 异常等。
    """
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
    """ODL 与 MinerU 逐页选择结果。"""
    base: DocumentRecord
    decisions: list[PageDecision]
    engines: dict[int, str]
    page_records: dict[int, DocumentRecord] = field(default_factory=dict)
    odl_run: EngineRun | None = None
    mineru_run: EngineRun | None = None
    mineru_record: DocumentRecord | None = None
    mineru_error: str | None = None
    trigger_reasons: dict[int, list[str]] = field(default_factory=dict)


def _backup_parse_artifacts(
        active: Path, layout_backup: Path,
        manifest: Path, manifest_backup: Path) -> list[tuple[Path, Path, bool, bool]]:
    """同时准备布局与 manifest 的回滚副本。"""
    entries = []
    for target, backup in ((active, layout_backup), (manifest, manifest_backup)):
        existed = target.is_file()
        if existed:
            shutil.copy2(target, backup)
        entries.append((target, backup, existed, False))
    return entries


def _rollback_parse_artifacts(
        artifacts: list[tuple[Path, Path, bool, bool]]) -> list[str]:
    """逐项恢复已替换文件；失败时保留错误供调用方保留备份。"""
    errors = []
    for target, backup, had_previous, was_replaced in artifacts:
        if not was_replaced:
            continue
        try:
            if had_previous:
                os.replace(backup, target)
            elif target.is_file():
                target.unlink()
        except OSError as exc:
            errors.append(f"Rollback failed ({type(exc).__name__})")
    return errors


def _remove_parse_backups(backups: tuple[Path, ...]) -> None:
    """清理已不需要的回滚副本。"""
    for backup in backups:
        try:
            backup.unlink()
        except FileNotFoundError:
            pass


def _min_occupancy(tables: list[TableRecord]) -> float | None:
    """计算本页最稀疏表格的网格占用率；不能单靠它断定文字完整。
    """
    values: list[float] = []
    for table in tables:
        if table.num_rows <= 0 or table.num_cols <= 0:
            continue
        occupied: set[tuple[int, int]] = set()
        for cell in table.cells:
            for row in range(cell.row_index, cell.row_index + max(1, cell.row_span)):
                for col in range(cell.column_index, cell.column_index + max(1, cell.col_span)):
                    occupied.add((row, col))
        values.append(len(occupied) / (table.num_rows * table.num_cols))
    return min(values) if values else None


def _page_content(record: DocumentRecord, page_number: int) -> bool:
    """检查指定页是否有解析器识别的正文、表格或图片证据。
    """
    return any(block.page_number == page_number and (block.text or block.kind in {"table", "picture"})
               for block in record.layout_blocks) or \
        any(page_number in table.page_numbers for table in record.tables)


def _alignment_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return "".join(character for character in normalized if not character.isspace())


def _numbered_item_value(match: re.Match[str]) -> int:
    """把匹配到的阿拉伯、中文或圈号步骤编号转成可比较的整数。"""
    marker = next(value for value in match.groupdict().values() if value is not None)
    if marker.isdecimal():
        return int(marker)
    total = 0
    digit = 0
    for character in marker:
        if character == "十":
            total += (digit or 1) * 10
            digit = 0
        else:
            digit = _CHINESE_NUMBER_DIGITS[character]
    return total + digit


def _page_parsed_text(record: DocumentRecord, page_number: int, *,
                      page_blocks: list | None = None,
                      page_tables: list | None = None) -> str:
    if page_tables is None:
        page_tables = [table for table in record.tables if page_number in table.page_numbers]
    tables = {table.table_id: table for table in page_tables}
    parts: list[str] = []
    represented_tables: set[str] = set()
    blocks = (page_blocks if page_blocks is not None else
              [block for block in record.layout_blocks if block.page_number == page_number])
    blocks = sorted(blocks, key=lambda block: (block.reading_order, block.page_order))
    for block in blocks:
        if block.kind == "table" and block.table_id in tables:
            table = tables[block.table_id]
            parts.extend(cell.normalized_text or cell.text for cell in sorted(
                table.cells, key=lambda cell: (cell.row_index, cell.column_index)))
            represented_tables.add(table.table_id)
        elif block.kind in TEXT_KINDS and block.text:
            parts.append(block.text)
    for table in tables.values():
        if table.table_id not in represented_tables:
            parts.extend(cell.normalized_text or cell.text for cell in sorted(
                table.cells, key=lambda cell: (cell.row_index, cell.column_index)))
    return "\n".join(parts)


def _numbered_item_texts(text: str) -> list[tuple[int, str]]:
    normalized_text = unicodedata.normalize("NFKC", text or "")
    matches = list(_NUMBERED_ITEM.finditer(normalized_text))
    sequences: list[list[re.Match[str]]] = []
    current: list[re.Match[str]] = []
    for match in matches:
        if current and _numbered_item_value(match) != _numbered_item_value(current[-1]) + 1:
            if len(current) > 1:
                sequences.append(current)
            current = []
        current.append(match)
    if len(current) > 1:
        sequences.append(current)
    items = []
    for sequence in sequences:
        for index, match in enumerate(sequence):
            end = (sequence[index + 1].start()
                   if index + 1 < len(sequence) else len(normalized_text))
            items.append((_numbered_item_value(match),
                          _alignment_text(normalized_text[match.start():end])[:28]))
    return items


def _is_garbled_source_text(text: str) -> bool:
    """检测 PDF 原生文本层是否为 CMap 损坏乱码（高比例非中英/常规符号字符）。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    chars = [ch for ch in normalized if not ch.isspace()]
    if len(chars) < 20:
        return False
    suspicious = 0
    for ch in chars:
        code = ord(ch)
        if (
            code < 128
            or 0x4E00 <= code <= 0x9FFF
            or 0x3000 <= code <= 0x303F
            or 0xFF00 <= code <= 0xFFEF
            or 0x2000 <= code <= 0x206F
            or 0x0370 <= code <= 0x03FF
            or ch in "±×÷°℃㎡μ·—–…“”‘’《》【】（）"
        ):
            continue
        suspicious += 1
    return (suspicious / len(chars)) >= 0.25


def _source_alignment(record: DocumentRecord, page_number: int,
                      source_text: str | None = None, *, page=None,
                      page_blocks: list | None = None,
                      page_tables: list | None = None) -> dict[str, Any]:
    if page is None:
        page = next((item for item in record.pages if item.page_number == page_number), None)
    source_text = source_text if source_text is not None else (page.raw_text if page else "")
    source = _alignment_text(source_text)
    parsed_text = _page_parsed_text(record, page_number,
                                    page_blocks=page_blocks, page_tables=page_tables)
    parsed = _alignment_text(parsed_text)
    if not source or _is_garbled_source_text(source_text):
        return {"available": False, "missing_source_chars": None,
                "missing_segments": [], "alignment_ratio": None,
                "missing_numbered_items": []}

    matcher = SequenceMatcher(None, source, parsed, autojunk=False)
    gaps = [source[start:end] for tag, start, end, _, _ in matcher.get_opcodes()
            if tag in {"delete", "replace"} and end > start]
    numbered_items = _numbered_item_texts(source_text)
    parsed_numbered_items = _numbered_item_texts(parsed_text)
    parsed_items = [text for _, text in parsed_numbered_items]
    missing_items = [number for number, text in numbered_items
                     if text and not any(text[:16] in item for item in parsed_items)]
    missing_chars = sum(len(gap) for gap in gaps)
    return {
        "available": True,
        "alignment_ratio": round(matcher.ratio(), 4),
        "missing_source_chars": missing_chars,
        "missing_segments": [gap[:180] for gap in gaps if len(gap) >= 8][:8],
        "missing_numbered_items": missing_items,
    }


def _resolve_relative_assets(record: DocumentRecord, folder: Path) -> None:
    """把引擎输出的图片路径限制在解析目录内；缺失或越界时标记待复核。
    """
    root = folder.resolve()
    for table in record.tables:
        for cell in table.cells:
            for image in cell.images:
                path = (root / image.image_path).resolve() if image.image_path else None
                if path and path.is_relative_to(root) and path.is_file():
                    image.image_path = str(path)
                else:
                    image.image_path = ""
                    record.warnings.append(f"Cell image unavailable: {cell.cell_id} ({image.source_ref})")

    for figure in record.figures:
        if not figure.image_path:
            continue
        source = Path(figure.image_path).expanduser()
        candidate = source.resolve() if source.is_absolute() else (root / source).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            figure.image_path = ""
            figure.needs_review = True
            record.warnings.append(
                f"Parser image path escaped parser output on page {figure.page_number}")
            continue
        if candidate.is_file():
            figure.image_path = str(candidate)
        else:
            figure.image_path = ""
            figure.needs_review = True
            record.warnings.append(
                f"Parser image path missing from parser output on page {figure.page_number}")


def _copy_table(table: TableRecord, *, new_id: str, engine: str) -> TableRecord:
    """深拷贝选中页的物理表格并重新编号单元格，避免不同引擎的 ID 冲突。
    """
    cells: list[TableCellRecord] = []
    for index, cell in enumerate(table.cells, 1):
        copy = cell.model_copy(deep=True)
        copy.cell_id = f"{new_id}_cell_{index:04d}"
        copy.table_id = new_id
        cells.append(copy)
    copied = table.model_copy(deep=True)
    copied.table_id = new_id
    copied.engine = engine
    copied.cells = cells
    return copied


def _copy_figure(figure: FigureRecord, *, new_id: str, engine: str) -> FigureRecord:
    """深拷贝选中页的图片，替换为统一 ID 并记录负责引擎。
    """
    copied = figure.model_copy(deep=True)
    copied.figure_id = new_id
    copied.engine = engine
    return copied


def _merge_records(*, doc_id: str, pdf: Path, base: DocumentRecord,
                   page_records: dict[int, DocumentRecord],
                   engines: dict[int, str]) -> DocumentRecord:
    """按页选定解析器并重建统一文档，重发 ID 并保留引擎来源。"""
    selected = set(engines.values())
    parser = "opendataloader+mineru" if len(selected) > 1 else next(iter(selected), base.parser)
    record = DocumentRecord(doc_id=doc_id, source_path=str(pdf), title=base.title, parser=parser)
    warning_records = list({id(r): r for r in (base, *page_records.values())}.values())
    record.warnings = [w for src in warning_records for w in src.warnings]
    record.pages = [page.model_copy(deep=True, update={"block_ids": []}) for page in base.pages]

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
        for table in page_tables:
            new_id = f"{doc_id}_table_{len(record.tables) + 1:04d}"
            table_map[(engine, table.table_id)] = new_id
            record.tables.append(_copy_table(table, new_id=new_id, engine=engine))
        page_figures = [f for f in source.figures if f.page_number == page_no]
        for figure in page_figures:
            new_id = f"{doc_id}_fig_{len(record.figures) + 1:04d}"
            figure_map[(engine, figure.figure_id)] = new_id
            record.figures.append(_copy_figure(figure, new_id=new_id, engine=engine))
        normalized = len(page_figures) + sum(
            len(cell.images) for table in page_tables for cell in table.cells if cell.page_number == page_no
        )
        if raw_count != normalized:
            record.warnings.append(
                f"Parser image count mismatch on page {page_no}: parser={raw_count}, normalized={normalized}"
            )

        blocks = sorted(
            (b for b in source.layout_blocks if b.page_number == page_no),
            key=lambda b: (b.reading_order, b.page_order),
        )
        for page_order, block in enumerate(blocks, start=1):
            order += 1
            copied = block.model_copy(deep=True)
            copied.block_id = f"{doc_id}_block_{order:05d}"
            copied.reading_order = order
            copied.page_order = page_order
            copied.engine = engine
            if block.kind == "heading":
                active_section = f"{doc_id}_section_{len(record.sections) + 1:04d}"
                record.sections.append(SectionRecord(
                    section_id=active_section, title=block.text,
                    level=block.heading_level or 1, page_number=page_no,
                    heading_block_id=copied.block_id))
            copied.section_id = active_section
            if block.table_id:
                copied.table_id = table_map.get((engine, block.table_id))
            if block.figure_id:
                copied.figure_id = figure_map.get((engine, block.figure_id))
            record.layout_blocks.append(copied)
            record.pages[page_no - 1].block_ids.append(copied.block_id)

    record.reading_text = "\n\n".join(
        b.text for b in record.layout_blocks if b.kind in TEXT_KINDS and b.text
    )
    return record



def _page_evidence(record: DocumentRecord, page_number: int) -> dict[str, int]:
    """比较两引擎同页的可核查证据，不把 OCR 字数当成真实准确率。

    表格占位布局和单元格可能含重复文本，因此只统计真正文字块 + 单元格；
    关键指标包含有效表格数量、非空单元格数、可读字符数、明显损坏字符。
    """
    blocks = [b for b in record.layout_blocks if b.page_number == page_number
              and b.kind in TEXT_KINDS]
    tables = [t for t in record.tables if page_number in t.page_numbers]
    texts = [b.text for b in blocks] + [c.normalized_text or c.text
                                          for t in tables for c in t.cells]
    return {
        "text_chars": sum(normalized_char_count(text) for text in texts),
        "table_count": sum(t.num_cols > 0 and t.num_rows > 0 and bool(t.cells) for t in tables),
        "nonempty_cells": sum(bool((c.normalized_text or c.text).strip())
                              for t in tables for c in t.cells),
        "all_cells": sum(len(t.cells) for t in tables),
        "invalid_glyphs": sum(ch == "\ufffd" or unicodedata.category(ch) == "Co"
                              for text in texts for ch in text),
    }


def _mineru_regression_reason(odl: dict[str, int], mineru: dict[str, int]) -> str | None:
    """仅在 MinerU **明显更差** 时保留 ODL；无法证明时不擅自裁定优劣。

    这是保守的防回退门禁，不是模型准确率打分。引擎选择记录在 page_decisions。
    """
    if odl["table_count"] > 0 and mineru["table_count"] == 0:
        return "mineru_lost_structured_tables"
    table_gain = (mineru["table_count"] > odl["table_count"]
                  or mineru["nonempty_cells"] > odl["nonempty_cells"])
    if (odl["text_chars"] >= 80 and mineru["text_chars"] < odl["text_chars"] * 0.60
            and not table_gain):
        return "mineru_severe_text_loss"
    if (odl["nonempty_cells"] >= 4
            and mineru["nonempty_cells"] < odl["nonempty_cells"] * 0.50
            and mineru["table_count"] <= odl["table_count"]):
        return "mineru_severe_table_content_loss"
    if (odl["invalid_glyphs"] == 0 and mineru["invalid_glyphs"] >= 3
            and mineru["text_chars"] <= odl["text_chars"] and not table_gain):
        return "mineru_more_invalid_glyphs"
    return None


def _source_alignment_preference(odl: dict[str, Any], mineru: dict[str, Any]) -> str:
    """Compare candidate completeness only when both alignments are available."""
    if not odl.get("available") or not mineru.get("available"):
        return "unknown"
    odl_quality = (len(odl.get("missing_numbered_items", [])),
                   odl.get("missing_source_chars", 0))
    mineru_quality = (len(mineru.get("missing_numbered_items", [])),
                      mineru.get("missing_source_chars", 0))
    if mineru_quality < odl_quality:
        return "mineru"
    if odl_quality < mineru_quality:
        return "opendataloader"
    return "tie"


def _has_source_alignment_risk(alignment: dict[str, Any]) -> bool:
    return bool(alignment.get("available") and (
        alignment.get("missing_source_chars", 0) >= _ALIGNMENT_GAP_CHARS
        or alignment.get("missing_numbered_items")))


class PageRouter:
    """页面级路由控制器：ODL 全页初筛，风险页由 MinerU 深度解析后替换。
    
    原有技术备注（保留供进一步查阅）：
    OpenDataLoader owns every page unless a page-level probe demands MinerU.
    """

    def __init__(self, data_dir: str | Path = "data", *, mineru_tier: str = "basic",
                 mineru_executable: str = "mineru-kit", timeout: int = 3600,
                 check_pdf_geometry: bool = True, join_cross_page_tables: bool = True,
                 allow_mineru_failure: bool = True,
                 runner: Callable[..., None] | None = None,
                 odl_engine: OpenDataLoaderEngine | None = None,
                 mineru_engine: MineruEngine | None = None):
        """配置解析目录、引擎、几何检测、失败回退等选项，支持测试注入假引擎。
        """
        self.data_dir = Path(data_dir)
        self.check_pdf_geometry = check_pdf_geometry
        self.join_cross_page_tables = join_cross_page_tables
        self.allow_mineru_failure = allow_mineru_failure
        self.odl_engine = odl_engine or OpenDataLoaderEngine(runner=runner, timeout=timeout)
        self.mineru_engine = mineru_engine or MineruEngine(
            executable=mineru_executable, tier=mineru_tier,
            runner=runner, timeout=timeout)
        self.timeout = timeout

    @staticmethod
    def _mark_cross_page_tables(decisions: list[PageDecision],
                                profiles: dict[int, PageProfile]) -> None:
        """基于 PDF 线条几何信息探测跨页续表风险并升级对应页至 MinerU。"""
        for a, b in zip(decisions, decisions[1:]):
            if b.page_number != a.page_number + 1:
                continue
            first, following = profiles[a.page_number], profiles[b.page_number]
            if not (first.tables and following.tables and first.width and first.height and following.width and following.height):
                continue
            prior, next_table = first.tables[-1], following.tables[0]
            if not prior.bbox or not next_table.bbox or prior.cols != next_table.cols:
                continue
            at_edges = prior.bbox[3] / first.height >= 0.86 and next_table.bbox[1] / following.height <= 0.18
            aligned = (abs(prior.bbox[0] / first.width - next_table.bbox[0] / following.width) <= 0.07
                       and abs(prior.bbox[2] / first.width - next_table.bbox[2] / following.width) <= 0.07)
            if at_edges and aligned:
                for item in (a, b):
                    if "potential_cross_page_table" not in item.reasons:
                        item.reasons.append("potential_cross_page_table")
                    item.engine = "mineru"

    # ------------------------------------------------------------------ routing
    def decide_pages(self, record: DocumentRecord, profiles: dict[int, PageProfile], *,
                     known_complex: bool = False,
                     force_mineru: bool = False) -> list[PageDecision]:
        """逐页计算正文覆盖、表格稀疏度、私有区字符与跨页风险，选择解析引擎并记录理由。"""
        decisions: list[PageDecision] = []
        blocks_by_page: dict[int, list[Any]] = {}
        for block in record.layout_blocks:
            blocks_by_page.setdefault(block.page_number, []).append(block)
        tables_by_page: dict[int, list[Any]] = {}
        for table in record.tables:
            for page_number in dict.fromkeys(table.page_numbers):
                tables_by_page.setdefault(page_number, []).append(table)
        pages_by_number = {page.page_number: page for page in record.pages}
        for page_number, profile in sorted(profiles.items()):
            page_blocks = blocks_by_page.get(page_number, [])
            tables = tables_by_page.get(page_number, [])
            blocks = [b for b in page_blocks if b.kind != "picture"]
            # 表格正文在 cells 中统计，避免与 table 占位块重复计数
            text_chars = (sum(normalized_char_count(b.text) for b in blocks if b.kind in TEXT_KINDS)
                          + sum(normalized_char_count(c.text) for t in tables for c in t.cells))
            cell_count = sum(len(t.cells) for t in tables)
            empty_cell_ratio = (sum(not c.text.strip() for t in tables for c in t.cells) / cell_count
                                if cell_count else None)
            unresolved_glyphs = sorted({
                f"U+{ord(ch):04X}"
                for val in ([b.text for b in blocks] + [c.text for t in tables for c in t.cells])
                for ch in val if unicodedata.category(ch) == "Co"
            })
            coverage = round(text_chars / profile.text_chars, 4) if profile.text_chars >= 40 else None
            occupancy = _min_occupancy(tables)
            source_alignment = _source_alignment(
                record, page_number, page=pages_by_number.get(page_number),
                page_blocks=page_blocks, page_tables=tables)
            reasons = [r for cond, r in (
                (force_mineru, "forced_mineru"),
                (bool(unresolved_glyphs), "unresolved_private_use_glyph"),
                (known_complex, "known_complex"),
                (profile.has_text_layer and not blocks and not tables, "text_layer_without_layout_blocks"),
                (profile.tables_detected and not tables, "geometric_table_without_parsed_table"),
            ) if cond]
            if any(t.num_rows < 1 or t.num_cols < 1 or not t.cells for t in tables):
                reasons.append("table_cell_structure_missing")
            elif occupancy is not None and occupancy < 0.4:
                reasons.append("table_grid_sparse")
            if coverage is not None and coverage < 0.5:
                reasons.append("low_table_text_coverage" if tables else "low_text_coverage")
            if source_alignment["available"]:
                if source_alignment["missing_source_chars"] >= _ALIGNMENT_GAP_CHARS:
                    reasons.append("source_text_alignment_gap")
                if source_alignment["missing_numbered_items"]:
                    reasons.append("missing_numbered_items")
            if (tables and cell_count >= 8 and empty_cell_ratio is not None
                    and empty_cell_ratio >= 0.45 and profile.text_chars >= 80
                    and coverage is not None and coverage < 0.8):
                reasons.append("table_cells_mostly_empty")
            if profile.looks_scanned and not tables:
                reasons.append("image_only_page")
            if not blocks and not tables and profile.vector_paths >= 20:
                reasons.append("vector_only_page")
            if any(b.text.count("|") >= 3 for b in blocks) and not tables:
                reasons.append("table_like_text")
            needs_review = (not profile.has_text_layer
                            or not source_alignment["available"]
                            or source_alignment["missing_source_chars"] >= _ALIGNMENT_GAP_CHARS
                            or bool(source_alignment["missing_numbered_items"])
                            or bool(_REVIEW_REQUIRED_REASONS.intersection(reasons)))
            decisions.append(PageDecision(
                page_number=page_number,
                engine="mineru" if reasons else "opendataloader",
                reasons=reasons,
                needs_review=needs_review,
                signals={
                    "text_chars_source": profile.text_chars,
                    "text_chars_parsed": text_chars,
                    "coverage": coverage,
                    "tables_source": profile.tables_detected,
                    "tables_parsed": len(tables),
                    "table_cell_occupancy": None if occupancy is None else round(occupancy, 4),
                    "empty_cell_ratio": None if empty_cell_ratio is None else round(empty_cell_ratio, 4),
                    "unresolved_glyphs": unresolved_glyphs,
                    "source_alignment": source_alignment,
                    "missing_numbered_items": source_alignment["missing_numbered_items"],
                    "ocr_accuracy_status": (
                        "OCR_UNVERIFIED" if not profile.has_text_layer
                        else "text_layer_available_accuracy_not_gold_verified"
                    ),
                    "image_area_ratio": profile.image_area_ratio,
                    "vector_paths": profile.vector_paths,
                    "blocks": len(blocks),
                }))
        self._mark_cross_page_tables(decisions, profiles)
        return decisions

    def _run_mineru(self, pdf: Path, workspace: Path,
                    doc_id: str) -> tuple[EngineRun, DocumentRecord]:
        run = self.mineru_engine.run(pdf, workspace)
        record = normalize_mineru(run.payload, pdf, self.data_dir, doc_id)
        _resolve_relative_assets(record, run.raw_path.parent)
        return run, record

    def _legacy_route(self, pdf: Path, workspace: Path, doc_id: str,
                      odl_run: EngineRun, odl_record: DocumentRecord,
                      profiles: dict[int, PageProfile], *, known_complex: bool,
                      force_mineru: bool) -> _RouteOutput:
        decisions = self.decide_pages(odl_record, profiles,
                                      known_complex=known_complex,
                                      force_mineru=force_mineru)
        trigger_reasons, mineru_run, mineru_record, mineru_error = self._legacy_candidate(
            pdf, workspace, doc_id, decisions, odl_record)
        engines = {item.page_number: item.engine for item in decisions}
        page_records = {page: mineru_record for page, engine in engines.items()
                        if engine == "mineru" and mineru_record is not None}
        return _RouteOutput(
            base=odl_record, decisions=decisions, engines=engines,
            page_records=page_records, odl_run=odl_run, mineru_run=mineru_run,
            mineru_record=mineru_record,
            mineru_error=mineru_error, trigger_reasons=trigger_reasons)

    def _legacy_candidate(
            self, pdf: Path, workspace: Path, doc_id: str,
            decisions: list[PageDecision], odl_record: DocumentRecord
    ) -> tuple[dict[int, list[str]], EngineRun | None,
               DocumentRecord | None, str | None]:
        triggers = {item.page_number: list(item.reasons) for item in decisions
                    if item.engine == "mineru"}
        if not triggers:
            return triggers, None, None, None
        try:
            run, record = self._run_mineru(pdf, workspace, doc_id)
        except ParserError as exc:
            if not self.allow_mineru_failure:
                raise
            for item in decisions:
                if item.engine == "mineru":
                    item.engine = "opendataloader"
                    item.reasons.append("mineru_failed_kept_opendataloader")
                    item.needs_review = True
            return triggers, None, None, type(exc).__name__
        self._select_legacy_mineru_pages(decisions, odl_record, record)
        return triggers, run, record, None

    @staticmethod
    def _select_legacy_mineru_pages(decisions: list[PageDecision],
                                    odl_record: DocumentRecord,
                                    mineru_record: DocumentRecord) -> None:
        for item in decisions:
            if item.engine != "mineru":
                continue
            PageRouter._select_candidate_page(item, odl_record, mineru_record)

    @staticmethod
    def _select_candidate_page(item: PageDecision, odl_record: DocumentRecord,
                               mineru_record: DocumentRecord) -> None:
        odl_evidence = _page_evidence(odl_record, item.page_number)
        mineru_evidence = _page_evidence(mineru_record, item.page_number)
        item.signals.update(odl_evidence=odl_evidence, mineru_evidence=mineru_evidence)
        source_text = next((page.raw_text for page in odl_record.pages
                            if page.page_number == item.page_number), "")
        odl_alignment = item.signals.get("source_alignment", {})
        mineru_alignment = _source_alignment(mineru_record, item.page_number, source_text)
        item.signals["mineru_source_alignment"] = mineru_alignment
        if not _page_content(mineru_record, item.page_number) and _page_content(
                odl_record, item.page_number):
            item.engine = "opendataloader"
            item.reasons.append("mineru_page_empty_kept_opendataloader")
        else:
            preference = _source_alignment_preference(odl_alignment, mineru_alignment)
            degradation = (None if "forced_mineru" in item.reasons else
                           _mineru_regression_reason(odl_evidence, mineru_evidence))
            PageRouter._apply_candidate_preference(
                item, preference, mineru_alignment, degradation)
        item.signals["selection_verdict"] = item.engine

    @staticmethod
    def _apply_candidate_preference(item: PageDecision, preference: str,
                                    mineru_alignment: dict[str, Any],
                                    degradation: str | None) -> None:
        if "forced_mineru" in item.reasons:
            PageRouter._review_forced_candidate(item, preference)
            return
        if degradation:
            item.engine = "opendataloader"
            item.reasons.append(degradation)
            item.needs_review = True
            return
        if preference == "mineru":
            item.reasons.append("mineru_more_source_aligned")
            item.needs_review = (
                _has_source_alignment_risk(mineru_alignment)
                or item.signals.get("ocr_accuracy_status") == "OCR_UNVERIFIED"
                or bool(_REVIEW_REQUIRED_REASONS.intersection(item.reasons))
            )
            return
        if preference == "opendataloader":
            item.engine = "opendataloader"
            item.reasons.append("opendataloader_more_source_aligned")
            item.needs_review = True
            return
        if preference == "tie" and _has_source_alignment_risk(
                item.signals.get("source_alignment", {})):
            item.engine = "opendataloader"
            item.reasons.append("source_alignment_inconclusive_kept_opendataloader")
        else:
            reason = ("parser_completeness_inconclusive" if preference == "tie"
                      else "source_alignment_unavailable_candidate_kept_mineru")
            item.reasons.append(reason)
        item.needs_review = True

    @staticmethod
    def _review_forced_candidate(item: PageDecision, preference: str) -> None:
        if preference == "mineru":
            return
        item.needs_review = True
        item.reasons.append("forced_mineru_candidate_needs_completeness_review")

    def _parse_fingerprint(self, pdf: Path, source_sha256: str, *,
                           known_complex: bool, force_mineru: bool,
                           vlm_config: Any) -> str:
        config = {
            "stage_cache_version": PARSE_STAGE_CACHE_VERSION,
            "known_complex": known_complex,
            "force_mineru": force_mineru,
            "mineru_tier": getattr(self.mineru_engine, "tier", None),
            "mineru_executable": str(getattr(self.mineru_engine, "executable", "")),
            "vlm_cad_model": vlm_config.model_id if vlm_config is not None else None,
            "vlm_routing_version": 2 if vlm_config is not None else None,
            "timeout": self.timeout,
            "check_pdf_geometry": self.check_pdf_geometry,
            "join_cross_page_tables": self.join_cross_page_tables,
            "allow_mineru_failure": self.allow_mineru_failure,
            "parser_versions": _parser_versions(),
            "opendataloader_options": {
                k: getattr(self.odl_engine, k, None)
                for k in ("binary", "hybrid", "table_method", "formats")
            },
            "source_pdf": (pdf.as_posix(), source_sha256),
        }
        return stage_fingerprint([], config)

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
            decisions=[PageDecision(**{k: v for k, v in item.items() if k != "status"})
                       for item in manifest["page_decisions"]],
            escalated_pages=manifest["routing"].get("escalated_pages", []),
            mineru_error=manifest["routing"].get("mineru_error"),
            cache_hit=True,
        )

    # -------------------------------------------------------------------- parse
    def parse(self, pdf: str | Path, *, known_complex: bool = False,
              force_mineru: bool = False,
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
        fingerprint = self._parse_fingerprint(
            pdf, source_sha256, known_complex=known_complex,
            force_mineru=force_mineru, vlm_config=vlm_config)
        cached = self._try_cached_parse(
            doc_id=doc_id, source_sha256=source_sha256, fingerprint=fingerprint,
            active=active, manifest_path=manifest_path, receipt_path=receipt_path)
        if cached is not None:
            return cached
        if active.is_file():
            shutil.copy2(active, workspace / "previous_layout.json")

        profiles = profile_pdf(pdf, detect_tables=self.check_pdf_geometry)
        odl_run = self.odl_engine.run(pdf, workspace)
        odl_record = normalize_opendataloader(odl_run.payload, pdf, self.data_dir, doc_id)
        _resolve_relative_assets(odl_record, odl_run.raw_path.parent)
        route = self._legacy_route(
            pdf, workspace, doc_id, odl_run, odl_record, profiles,
            known_complex=known_complex, force_mineru=force_mineru)
        candidate_layout = active.with_name(f".{active.name}.{uuid4().hex}.tmp")
        candidate_manifest = manifest_path.with_name(f".{manifest_path.name}.{uuid4().hex}.tmp")
        try:
            record, joined, escalated_pages = self._save_selected_record(pdf, doc_id, candidate_layout, route)
            if self._supplement_cad_pages_with_vlm(pdf, record, profiles, vlm_config):
                joined = self._rebuild_logical_tables(record)
                save_record(record, candidate_layout)
            manifest = self._build_manifest(
                pdf, doc_id, source_sha256, active, known_complex, force_mineru,
                route, record, joined, escalated_pages)
            manifest["parse_fingerprint"] = fingerprint
            candidate_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            if manifest_path.is_file():
                shutil.copy2(manifest_path, workspace / "previous_manifest.json")
            self._install_parse_artifacts(candidate_layout, active, candidate_manifest, manifest_path)
            cache_outputs = self._parse_cache_output_paths(active, manifest_path)
            if cache_outputs:
                save_stage_receipt(receipt_path, fingerprint, cache_outputs)
        finally:
            for candidate in (candidate_layout, candidate_manifest):
                candidate.unlink(missing_ok=True)
        return ParseResult(doc_id=doc_id, parser=record.parser, layout_path=active,
                           manifest_path=manifest_path, decisions=route.decisions,
                           escalated_pages=escalated_pages, mineru_error=route.mineru_error)

    def _parse_cache_output_paths(self, layout_path: Path,
                                  manifest_path: Path) -> list[Path] | None:
        try:
            record = DocumentRecord.model_validate_json(layout_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        asset_paths = [figure.image_path for figure in record.figures]
        asset_paths.extend(page.page_image for page in record.pages)
        for table in record.tables:
            for cell in table.cells:
                if cell.cell_image_path:
                    asset_paths.append(cell.cell_image_path)
                asset_paths.extend(image.image_path for image in cell.images)
        outputs = [layout_path, manifest_path]
        seen = {path.resolve() for path in outputs}
        for value in asset_paths:
            if not value:
                continue
            path = self._cached_asset_path(value)
            if not path.is_file():
                return None
            resolved = path.resolve()
            if resolved not in seen:
                outputs.append(resolved)
                seen.add(resolved)
        return outputs

    def _cached_asset_path(self, value: str) -> Path:
        path = Path(value).expanduser()
        if path.is_absolute():
            return path
        candidates = (self.data_dir.resolve() / path, Path.cwd() / path)
        return next((candidate for candidate in candidates if candidate.is_file()), candidates[0])

    @staticmethod
    def _install_parse_artifacts(candidate_layout: Path, active: Path,
                                 candidate_manifest: Path, manifest: Path) -> None:
        """安装已准备好的布局与清单；任一替换失败时恢复原活动文件。"""
        layout_backup = active.with_name(f".{active.name}.{uuid4().hex}.bak")
        manifest_backup = manifest.with_name(f".{manifest.name}.{uuid4().hex}.bak")
        backups = (layout_backup, manifest_backup)
        artifacts: list[tuple[Path, Path, bool, bool]] = []
        preserve_backups = False
        try:
            artifacts = _backup_parse_artifacts(
                active, layout_backup, manifest, manifest_backup)
            os.replace(candidate_layout, active)
            artifacts[0] = (*artifacts[0][:3], True)
            os.replace(candidate_manifest, manifest)
            artifacts[1] = (*artifacts[1][:3], True)
        except OSError as install_error:
            rollback_errors = _rollback_parse_artifacts(artifacts)
            if rollback_errors:
                preserve_backups = True
                raise OSError(
                    "Parser artifact install failed and rollback was incomplete; "
                    f"recovery files: {layout_backup}, {manifest_backup}; "
                    f"rollback errors: {rollback_errors}"
                ) from install_error
            raise
        finally:
            if not preserve_backups:
                _remove_parse_backups(backups)

    @staticmethod
    def _is_engineering_drawing(pdf: Path) -> bool:
        name = pdf.name
        return any(keyword in name for keyword in ("爆炸图", "装配图", "电路", "接线图", "原理图"))

    def _should_use_vlm_for_page(
            self, pdf: Path, page_no: int,
            profile: PageProfile, record: DocumentRecord) -> bool:
        """判定单页是否属于应由 VLM 接管的工程图纸或纯大图页。"""
        if self._is_engineering_drawing(pdf):
            return True
        page_tables = [t for t in record.tables if page_no in t.page_numbers]
        page_text_chars = sum(
            len(b.text.strip())
            for b in record.layout_blocks
            if b.page_number == page_no and b.kind in TEXT_KINDS and b.text
        )
        if profile.vector_paths >= 200 and (not page_tables or profile.text_chars < 50):
            return True
        has_picture = any(
            b.page_number == page_no and b.kind == "picture"
            for b in record.layout_blocks
        )
        return not page_tables and page_text_chars < 100 and has_picture

    def _supplement_cad_pages_with_vlm(
            self, pdf: Path, record: DocumentRecord,
            profiles: dict[int, PageProfile], vlm_config: VlmConfig | None) -> bool:
        """对工程图纸、高矢量无表页及纯大图页调用 VLM 提取，并更新 parser 标签。"""
        if vlm_config is None:
            return False
        vlm_pages: list[int] = []
        for page_no, profile in sorted(profiles.items()):
            if not self._should_use_vlm_for_page(pdf, page_no, profile, record):
                continue
            result = extract_cad_page_with_vlm(pdf, page_no=page_no, config=vlm_config)
            if apply_vlm_cad_extraction_to_record(record, page_no, result.extraction):
                record.warnings.append(
                    f"Router page {page_no}: vlm_cad_extracted ({result.model_id})"
                )
                vlm_pages.append(page_no)
        if not vlm_pages:
            return False
        total_pages = max(len(record.pages), len(profiles))
        if len(vlm_pages) >= total_pages:
            record.parser = "vlm"
        elif "vlm" not in record.parser:
            record.parser = f"{record.parser}+vlm"
        return True

    def _save_selected_record(
            self, pdf: Path, doc_id: str, active: Path,
            route: _RouteOutput) -> tuple[DocumentRecord, list[dict[str, Any]], list[int]]:
        record = _merge_records(doc_id=doc_id, pdf=pdf, base=route.base,
                                page_records=route.page_records, engines=route.engines)
        if route.mineru_record and all(
                route.mineru_record is not selected
                for selected in route.page_records.values()):
            record.warnings.extend(route.mineru_record.warnings)
        record.warnings.extend(f"Router page {item.page_number}: {', '.join(item.reasons)}"
                               for item in route.decisions if item.reasons)
        if route.mineru_error:
            record.warnings.append(
                f"Router: MinerU failed, OpenDataLoader kept: {route.mineru_error}")

        _materialize_figure_crops(record, pdf, self.data_dir)
        joined = self._rebuild_logical_tables(record)
        for entry in joined:
            record.warnings.append(
                f"Router: joined cross-page table {entry['table_id']} pages {entry['pages']}")
        save_record(record, active)
        escalated_pages = sorted(page for page, engine in route.engines.items()
                                 if engine == "mineru")
        return record, joined, escalated_pages

    def _build_manifest(
            self, pdf: Path, doc_id: str, source_sha256: str, active: Path,
            known_complex: bool, force_mineru: bool, route: _RouteOutput,
            record: DocumentRecord, joined: list[dict[str, Any]],
            escalated_pages: list[int]) -> dict[str, Any]:
        blocking_warnings = _blocking_parser_warnings(record.warnings)
        processing_status = (
            "REVIEW_REQUIRED"
            if route.mineru_error or blocking_warnings
            or any(item.needs_review for item in route.decisions)
            else "PROCESSED"
        )
        return {
            "schema_version": "2.1",
            "doc_id": doc_id,
            "source_pdf": str(pdf),
            "source_pdf_sha256": source_sha256,
            "page_count": len(record.pages),
            "parser": record.parser,
            "parser_versions": _parser_versions(),
            "processing_status": processing_status,
            "warnings": list(record.warnings),
            "blocking_warnings": blocking_warnings,
            "routing": {
                "mode": "page_level",
                "known_complex": known_complex,
                "force_mineru": force_mineru,
                "trigger_pages": sorted(route.trigger_reasons),
                "trigger_reasons": {
                    str(page): reasons
                    for page, reasons in sorted(route.trigger_reasons.items())},
                "escalated_pages": escalated_pages,
                "final_engine": record.parser,
                "cross_page_tables_joined": joined,
                "mineru_error": route.mineru_error,
            },
            "page_decisions": [item.as_dict() for item in route.decisions],
            "engines": {
                "opendataloader": self._engine_manifest(route.odl_run),
                "mineru": self._engine_manifest(route.mineru_run),
            },
            "selected_layout_json": str(active),
        }
    def _rebuild_logical_tables(self, record: DocumentRecord) -> list[dict[str, Any]]:
        joined: list[dict[str, Any]] = []
        if not self.join_cross_page_tables:
            return joined
        rebuild_tables(record)
        for group in record.logical_tables:
            if len(group.source_table_ids) > 1:
                joined.append({"table_id": group.logical_table_id,
                               "pages": group.page_numbers,
                               "source_table_ids": group.source_table_ids,
                               "logical": True})
        return joined

    @staticmethod
    def _engine_manifest(run: EngineRun | None) -> dict[str, Any] | None:
        if run is None:
            return None
        if run.engine == "mineru":
            return {"command": run.command,
                    "zip": str(run.archive_path),
                    "middle_json": str(run.raw_path)}
        return {"command": run.command, "json": str(run.raw_path)}
