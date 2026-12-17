"""解析后数据清洗：清理页眉页脚、异常空白、可逆乱码，并统一字段。"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
import math
from pathlib import Path, PureWindowsPath
import re
import unicodedata
from typing import Any, NamedTuple

import pymupdf

from qy_rag.ingestion.paragraph_pipeline import rebuild_text_views
from qy_rag.ingestion.parser_provenance import ensure_supported_parser, file_sha256
from qy_rag.parsing.text_utils import normalize_fullwidth_alnum
from qy_rag.schemas.document import (
    DocumentRecord, LayoutBlockRecord, PageRecord, SectionRecord, TableCellRecord,
)

CLEANING_REPORT_SCHEMA_VERSION = "1.5"
SUPPORTED_CLEANING_REPORT_SCHEMA_VERSIONS = frozenset({CLEANING_REPORT_SCHEMA_VERSION})


@dataclass
class ReviewedTableCellCorrection:
    """绑定到来源 PDF、页面和原始识别值的人工复核表格修正。"""

    doc_id: str
    source_pdf_sha256: str
    page_number: int
    cell_id: str
    expected_text: str
    corrected_text: str
    evidence: str


@dataclass
class CleaningOptions:
    """清洗阈值；阅读顺序始终沿用选定解析器提供的顺序。"""

    header_ratio: float = 0.13
    footer_ratio: float = 0.13
    repeat_fraction: float = 0.60
    min_repeat_pages: int = 2
    max_furniture_chars: int = 100
    max_repeat_x_drift: float = 0.10
    max_repeat_y_drift: float = 0.04
    join_cross_page_paragraphs: bool = True
    manual_table_cell_corrections: list[ReviewedTableCellCorrection] = field(default_factory=list)


@dataclass
class CleaningReport:
    """记录为什么删除或移动文本，方便人工抽查或恢复。"""

    schema_version: str = CLEANING_REPORT_SCHEMA_VERSION
    doc_id: str = ""
    source_layout: str = ""
    source_parser: str = ""
    source_layout_sha256: str = ""
    cleaned_layout_sha256: str = ""
    config_sha256: str = ""
    removed_blocks: list[dict[str, Any]] = field(default_factory=list)
    review_candidates: list[dict[str, Any]] = field(default_factory=list)
    promoted_headings: list[dict[str, Any]] = field(default_factory=list)
    changed_text: list[dict[str, str]] = field(default_factory=list)
    recovered_texts: list[dict[str, Any]] = field(default_factory=list)
    normalized_bboxes: list[dict[str, Any]] = field(default_factory=list)
    anomalies: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """将报告转为 JSON 可保存的字典。"""
        return asdict(self)


_FURNITURE_KINDS = {"paragraph", "text", "page_header", "page_footer", "page_number"}
_EXPLICIT_FURNITURE = {"page_header", "page_footer", "page_number"}
_PAGE_LABEL = re.compile(r"(?:第\s*\d+\s*页|page\s*\d+(?:\s*(?:of|/)\s*\d+)?|\d+\s*/\s*\d+)", re.I)
_PAGE_LABEL_FULL = re.compile(
    r"^(?:第\s*\d+\s*页(?:\s*/\s*\d+)?|page\s*\d+(?:\s*(?:of|/)\s*\d+)?|\d+\s*/\s*\d+)$", re.I,
)
_MOJIBAKE_HINT = re.compile(r"(?:Ã[\x80-\xff]|Â[\x80-\xff]|â[\x80-\xff]|[åéèä][\x80-\xff]{1,2})")
_FurnitureCandidate = tuple[LayoutBlockRecord, str, str, float, float]
_CRITICAL_TOKEN_PATTERNS = {
    "numeric_value": re.compile(r"(?<![\w.])[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?![\w.])"),
    "unit": re.compile(
        r"(?<![A-Za-zμµ])(?:MPa|kPa|mbar|bar|psi|kV|mV|V|mA|A|kΩ|Ω|MW|kW|W|"
        r"kHz|Hz|mm|cm|μm|µm|um|nm|°C|℃|°F|ms|min|rpm|r/min|N·m|Nm|kg|g|mL|L|%)(?![A-Za-z])"
    ),
    "fault_code": re.compile(r"(?<![A-Za-z0-9])(?:ERR|AL|E|F|A)\s*[-_]?\s*\d{1,5}(?![A-Za-z0-9])", re.I),
    "negation": re.compile(
        r"不得|不应|不宜|不能|不可|无需|无须|严禁|禁止|未|无|不|非|"
        r"(?<![A-Za-z])(?:must\s+not|should\s+not|do\s+not|does\s+not|did\s+not|"
        r"cannot|can't|won't|never|without|no|not)(?![A-Za-z])", re.I,
    ),
}
_NUMBERED_HEADING = re.compile(r"^([一二三四五六七八九十]{1,3})、\s*([^\n]{2,34})$")
_CHINESE_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_MODEL_HEADING_LABELS = {"header", "paragraph_title", "title"}
_MODEL_IDENTIFIER = re.compile(
    r"(?<![A-Z0-9])(?:[A-Z]{1,4}\s*-?\s*\d{1,4}[A-Z0-9/-]*|\d{3,4})(?![A-Z0-9])", re.I,
)
_MODEL_TITLE_CONTEXT = re.compile(r"变频器|驱动器|伺服|用户手册|参考设定|参数设置|恢复出厂|接线|机型")
_NOISE_CAD_TITLE = re.compile(r"^(?:model|layout\s*\d*|模型|布局\s*\d*)$", re.I)
_CAD_TITLE_BLOCK_LABELS = frozenset({
    "版本", "更改描述", "版本 更改描述", "版本 更改描述 签名 年、月、日",
    "版本 更改描述 签 名 年、月、日", "设计 制图", "制图 设计", "工艺 版本", "审核", "比例",
})


class _PdfWord(NamedTuple):
    text: str
    bbox: tuple[float, float, float, float]


def _text_key(value: str, *, edge: str) -> str:
    value = _PAGE_LABEL.sub("<page>", " ".join(unicodedata.normalize("NFC", value or "").strip().casefold().split()))
    if edge == "footer" and re.fullmatch(r"[-–—]?\s*\d+\s*[-–—]?", value):
        return "<page-number>"
    return value


def _bbox_in_points(bbox: list[float] | None, width: float, height: float) -> list[float] | None:
    if not bbox or len(bbox) != 4 or width <= 0 or height <= 0:
        return None
    if all(0 <= c <= 1.001 for c in bbox) and width > 10 and height > 10:
        return [bbox[0] * width, bbox[1] * height, bbox[2] * width, bbox[3] * height]
    return list(bbox)


def _edge_candidates(record: DocumentRecord, options: CleaningOptions,
                     pages: dict[int, Any]) -> list[_FurnitureCandidate]:
    candidates: list[_FurnitureCandidate] = []
    for block in record.layout_blocks:
        page = pages.get(block.page_number)
        if page is None or block.kind not in _FURNITURE_KINDS:
            continue
        width, height = float(page.width or 0), float(page.height or 0)
        rect = _bbox_in_points(block.bbox, width, height)
        if rect is None:
            continue
        left, top, right, bottom = rect
        if not (0 <= top < bottom <= height * 1.02 and left < right):
            continue
        edge = ("header" if bottom <= height * options.header_ratio
                else "footer" if top >= height * (1 - options.footer_ratio) else None)
        normalized = " ".join(block.text.split())
        if not edge or not normalized or len(normalized) > options.max_furniture_chars or block.text.count("\n") > 1:
            continue
        key = _text_key(normalized, edge=edge)
        if key:
            candidates.append((block, edge, key, ((left + right) / 2) / width, ((top + bottom) / 2) / height))
    return candidates


def _is_confirmed_isolated_page_number(block: LayoutBlockRecord, edge: str, pages: dict[int, Any]) -> bool:
    text = block.text.strip()
    if edge != "footer" or not text.isdecimal():
        return False
    page = pages[block.page_number]
    width = page.width or 0
    rect = _bbox_in_points(block.bbox, width, page.height or 0)
    is_footer_pos = bool(rect and (rect[0] >= width * 0.70 or abs((rect[0] + rect[2]) / 2 - width / 2) <= width * 0.15))
    return is_footer_pos and (block.label == "page_number" or block.kind == "page_number" or text == str(block.page_number))


def _aligned_neighbor_pages(candidate: _FurnitureCandidate, candidates: list[_FurnitureCandidate],
                            options: CleaningOptions) -> set[int]:
    _, edge, key, xc, yc = candidate
    return {
        other.page_number for other, oe, ok, ox, oy in candidates
        if oe == edge and ok == key
        and abs(xc - ox) <= options.max_repeat_x_drift and abs(yc - oy) <= options.max_repeat_y_drift
    }


def _detect_repeated_furniture(record: DocumentRecord,
                               options: CleaningOptions) -> tuple[dict[str, str], list[dict[str, Any]]]:
    pages = {page.page_number: page for page in record.pages}
    candidates = _edge_candidates(record, options, pages)
    by_sig: dict[tuple[str, str], list[_FurnitureCandidate]] = defaultdict(list)
    for cand in candidates:
        by_sig[(cand[1], cand[2])].append(cand)
    page_count = len(record.pages)
    required = max(options.min_repeat_pages, int(page_count * options.repeat_fraction + 0.99999))
    removals: dict[str, str] = {}
    review_candidates: list[dict[str, Any]] = []
    for cand in candidates:
        block, edge, key, _, _ = cand
        if _is_confirmed_isolated_page_number(block, edge, pages):
            removals[block.block_id] = "footer_page_number_confirmed"
            continue
        if page_count <= 1:
            continue
        neighbors = _aligned_neighbor_pages(cand, by_sig[(edge, key)], options)
        if len(neighbors) < required:
            continue
        reason = f"repeated_{edge}_aligned:{len(neighbors)}/{page_count}"
        if block.kind in _EXPLICIT_FURNITURE or block.label in _EXPLICIT_FURNITURE or _PAGE_LABEL_FULL.fullmatch(block.text.strip()):
            removals[block.block_id] = reason
        else:
            review_candidates.append({
                "block_id": block.block_id, "page_number": block.page_number,
                "text": block.text, "bbox": block.bbox, "reason": reason,
                "review_reason": "repeated_edge_text_not_explicit_furniture",
            })
    return removals, review_candidates


def _repair_unambiguous_mojibake(value: str) -> tuple[str, bool]:
    if not _MOJIBAKE_HINT.search(value):
        return value, False
    try:
        from ftfy import fix_text
        fixed = fix_text(value)
        if fixed != value and fixed.count("\ufffd") <= value.count("\ufffd"):
            return fixed, True
    except ImportError:
        pass
    try:
        fixed = value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value, False
    return (fixed, True) if fixed != value else (value, False)


def _detect_text_issues(value: str) -> list[str]:
    issues = []
    if "\ufffd" in value:
        issues.append("unresolved_replacement_character")
    if any(unicodedata.category(ch) == "Co" for ch in value):
        issues.append("unresolved_private_use_character")
    if _MOJIBAKE_HINT.search(value):
        issues.append("suspected_mojibake")
    return issues


def normalize_text(value: str) -> tuple[str, list[str]]:
    """统一文字中的空白/控制字符，并报告不能确信修复的乱码。"""
    value, fixed = _repair_unambiguous_mojibake(unicodedata.normalize("NFC", value or ""))
    issues = ["repaired_mojibake"] if fixed else []
    value = normalize_fullwidth_alnum(value).replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\u00a0", " ").replace("\u3000", " ").replace("\u200b", "").replace("\ufeff", "")
    value = "".join(ch for ch in value if ch in ("\n", "\t") or unicodedata.category(ch) != "Cc")
    value = re.sub(r"\n{3,}", "\n\n", re.sub(r" *\n *", "\n", re.sub(r"[ \t\v\f]+", " ", value))).strip()
    issues.extend(_detect_text_issues(value))
    return value, issues


def normalize_verbatim_text(value: str) -> tuple[str, list[str]]:
    """规范化换行符，同时保留代码与公式中的字符和空白。"""
    value = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    issues = (["unresolved_control_character"]
              if any(unicodedata.category(ch) == "Cc" and ch not in ("\n", "\t") for ch in value) else [])
    issues.extend(_detect_text_issues(value))
    return value, issues


def _record_text_normalization(report: CleaningReport, *, source_type: str, source_id: str,
                               page_number: int | None, before: str, after: str, issues: list[str]) -> None:
    if before != after:
        report.changed_text.append({"source_type": source_type, "source_id": source_id, "before": before, "after": after})
    for issue in issues:
        if issue != "repaired_mojibake":
            report.anomalies.append({
                "source_type": source_type, "source_id": source_id,
                "page_number": str(page_number or 0), "code": issue, "sample": after[:80],
            })


def _critical_token_changes(before: str, after: str) -> list[str]:
    nb, na = normalize_fullwidth_alnum(before), normalize_fullwidth_alnum(after)
    return sorted(cat for cat, pat in _CRITICAL_TOKEN_PATTERNS.items() if pat.findall(nb) != pat.findall(na))


def _record_critical_content_change(report: CleaningReport, *, source_type: str, source_id: str,
                                    page_number: int | None, before: str, proposed_after: str,
                                    changed_categories: list[str]) -> None:
    report.review_candidates.append({
        "candidate_type": "critical_content_change", "source_type": source_type,
        "source_id": source_id, "page_number": page_number,
        "before": before, "proposed_after": proposed_after, "changed_categories": changed_categories,
    })
    report.anomalies.append({
        "source_type": source_type, "source_id": source_id,
        "page_number": str(page_number or 0), "code": "critical_content_changed", "sample": before[:80],
    })


def _normalize_text_field(value: str, report: CleaningReport, source_type: str,
                          source_id: str, page_number: int | None) -> str:
    proposed, issues = normalize_text(value)
    changed = _critical_token_changes(value, proposed)
    after = value if changed else proposed
    if changed:
        _record_critical_content_change(
            report, source_type=source_type, source_id=source_id, page_number=page_number,
            before=value, proposed_after=proposed, changed_categories=changed)
        issues = [i for i in issues if i != "repaired_mojibake"]
    _record_text_normalization(report, source_type=source_type, source_id=source_id,
                               page_number=page_number, before=value, after=after, issues=issues)
    return after


def _chinese_heading_number(value: str) -> int | None:
    if "十" not in value:
        return _CHINESE_DIGITS.get(value)
    tens, _, ones = value.partition("十")
    if (tens and tens not in _CHINESE_DIGITS) or (ones and ones not in _CHINESE_DIGITS):
        return None
    return _CHINESE_DIGITS.get(tens, 1) * 10 + _CHINESE_DIGITS.get(ones, 0)


def _promote_heading(record: DocumentRecord, block: LayoutBlockRecord,
                     report: CleaningReport, *, reason: str) -> None:
    title = block.text.strip()
    if block.heading_level:
        level = block.heading_level
    else:
        parent = next((s for s in record.sections if s.section_id == block.section_id), None)
        level = (parent.level + 1) if (parent and parent.level) else max((s.level or 1 for s in record.sections), default=1)
    record.sections.append(SectionRecord(
        section_id=f"{record.doc_id}_section_recovered_{block.block_id}", title=title, level=level,
        heading_block_id=block.block_id, page_number=block.page_number,
    ))
    block.kind = "heading"
    block.heading_level = level
    report.promoted_headings.append({
        "block_id": block.block_id, "page_number": block.page_number,
        "title": title, "level": level, "reason": reason,
    })


def _recover_numbered_headings(record: DocumentRecord, report: CleaningReport) -> None:
    confirmed = {s.heading_block_id: s for s in record.sections if _NUMBERED_HEADING.fullmatch(s.title.strip())}
    blocks = sorted(record.layout_blocks, key=lambda b: (b.reading_order, b.page_number))
    matches = [(_NUMBERED_HEADING.fullmatch(b.text.strip()), b) for b in blocks]
    if not any(m for m, _ in matches):
        return
    nums = [n for m, _ in matches if m and (n := _chinese_heading_number(m.group(1))) is not None]
    has_seq = len(nums) >= 3 and all(l < r and r - l <= 2 for l, r in zip(nums, nums[1:]))
    if len(confirmed) < 2 and not has_seq:
        return
    confirmed_levels = [s.level or 2 for s in confirmed.values()]
    level = Counter(confirmed_levels).most_common(1)[0][0] if confirmed_levels else None
    seen = {s.title.strip() for s in record.sections}
    for match, block in matches:
        title = block.text.strip()
        if (match is None or _chinese_heading_number(match.group(1)) is None or block.kind != "paragraph"
                or title in seen or len(title) > 36 or title.endswith(("。", "！", "？", "；", "："))):
            continue
        if level:
            block.heading_level = level
        _promote_heading(record, block, report, reason="confirmed_numbered_heading_series")
        seen.add(title)


def _promote_model_headings(record: DocumentRecord, report: CleaningReport) -> None:
    def _tkey(v: str) -> str:
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", v)).casefold()
    seen = {_tkey(record.title or ""), *(_tkey(s.title) for s in record.sections)}
    existing = {s.heading_block_id for s in record.sections}
    for block in record.layout_blocks:
        text = block.text.strip()
        key = _tkey(text)
        if (block.kind != "paragraph" or block.label not in _MODEL_HEADING_LABELS
                or block.block_id in existing or key in seen or len(text) > 80
                or not _MODEL_IDENTIFIER.search(text) or not _MODEL_TITLE_CONTEXT.search(text)):
            continue
        _promote_heading(record, block, report, reason="model_identifier_title")
        seen.add(key)


def _normalize_document_title(record: DocumentRecord, report: CleaningReport) -> None:
    title = (record.title or "").strip()
    if not title.lower().endswith(".dwg") and not _NOISE_CAD_TITLE.fullmatch(title):
        return
    source_name = Path(record.source_path).name or PureWindowsPath(record.source_path).name
    if not source_name.lower().endswith(".pdf"):
        return
    cleaned_title = Path(source_name).stem
    record.title = cleaned_title
    report.changed_text.append({"source_type": "document_title", "source_id": record.doc_id, "before": title, "after": cleaned_title})


def _demote_cad_noise_headings(record: DocumentRecord, report: CleaningReport) -> None:
    noise_ids = {s.section_id for s in record.sections if _NOISE_CAD_TITLE.fullmatch(s.title.strip())}
    record.sections = [s for s in record.sections if s.section_id not in noise_ids]
    for block in record.layout_blocks:
        if block.kind == "heading" and (_NOISE_CAD_TITLE.fullmatch(block.text.strip()) or block.section_id in noise_ids):
            block.kind = "paragraph"
            block.heading_level = None
            text = block.text.strip()
            report.changed_text.append({"source_type": "demoted_cad_heading", "source_id": block.block_id, "before": text, "after": text})


def _missing_text_between_headings(page_text: str, current: LayoutBlockRecord,
                                   following: LayoutBlockRecord) -> tuple[str | None, str | None]:
    cur_m = list(re.finditer(re.escape(current.text.strip()), page_text))
    if len(cur_m) != 1:
        return None, "current_heading_not_unique"
    start = cur_m[0].end()
    fol_m = list(re.finditer(re.escape(following.text.strip()), page_text[start:]))
    if len(fol_m) != 1:
        return None, "following_heading_not_unique"
    text = page_text[start:start + fol_m[0].start()].strip()
    return (text, None) if text else (None, "no_intervening_text")


def _unique_pdf_word_bbox(text: str, words: list[_PdfWord], w: float, h: float) -> tuple[list[float] | None, int, str]:
    target = [unicodedata.normalize("NFC", t) for t in text.split()]
    if not target:
        return None, 0, "empty_recovered_text"
    source = [unicodedata.normalize("NFC", wd.text) for wd in words]
    starts = [i for i in range(len(source) - len(target) + 1) if source[i:i + len(target)] == target]
    if not starts:
        return None, 0, "text_not_found_in_pdf_layer"
    if len(starts) != 1:
        return None, 0, "ambiguous_text_match"
    boxes = [wd.bbox for wd in words[starts[0]:starts[0] + len(target)]]
    bbox = [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]
    valid = all(math.isfinite(v) for v in bbox) and 0 <= bbox[0] < bbox[2] <= w and 0 <= bbox[1] < bbox[3] <= h
    return (bbox, len(target), "located_unique_word_sequence") if valid else (None, 0, "invalid_pdf_word_bbox")


def _pdf_text_bbox(text: str, pdf_doc: pymupdf.Document | None,
                   page_record: PageRecord) -> tuple[list[float] | None, int, str]:
    if pdf_doc is None:
        return None, 0, "source_pdf_unavailable"
    if page_record.page_number > pdf_doc.page_count:
        return None, 0, "source_page_not_found"
    try:
        pdf_page = pdf_doc[page_record.page_number - 1]
        w, h = pdf_page.rect.width, pdf_page.rect.height
        if (page_record.width is not None and abs(w - page_record.width) > 1
                or page_record.height is not None and abs(h - page_record.height) > 1):
            return None, 0, "pdf_page_geometry_mismatch"
        words = [_PdfWord(wd[4], tuple(float(v) for v in wd[:4])) for wd in pdf_page.get_text("words", sort=True)]
    except (IndexError, OSError, RuntimeError, TypeError, ValueError):
        return None, 0, "pdf_text_extraction_failed"
    return _unique_pdf_word_bbox(text, words, w, h)


def _recover_missing_heading_text(record: DocumentRecord, report: CleaningReport, source_pdf: Path | None) -> None:
    pdf_doc: pymupdf.Document | None = None
    if source_pdf is not None:
        try:
            pdf_doc = pymupdf.open(source_pdf)
        except (OSError, RuntimeError, ValueError) as exc:
            report.warnings.append(f"PDF text layer unavailable for recovered-text locations ({type(exc).__name__})")
    text_kinds = {"paragraph", "list_item", "code", "formula", "caption"}
    try:
        for page in record.pages:
            page_blocks = sorted(
                (b for b in record.layout_blocks if b.page_number == page.page_number),
                key=lambda b: (b.reading_order, b.page_order),
            )
            headings = [i for i, b in enumerate(page_blocks) if b.kind in {"heading", "title"} and b.text.strip()]
            if not page.clean_text or len(headings) < 2:
                continue
            proposed, _ = normalize_text(page.clean_text)
            changed = _critical_token_changes(page.clean_text, proposed)
            if changed:
                _record_critical_content_change(
                    report, source_type="page_clean_text", source_id=f"page:{page.page_number}",
                    page_number=page.page_number, before=page.clean_text,
                    proposed_after=proposed, changed_categories=changed)
                page_text = page.clean_text
            else:
                page_text = proposed
            for ci, ni in zip(headings, headings[1:]):
                cur, fol = page_blocks[ci], page_blocks[ni]
                between = page_blocks[ci + 1:ni]
                if (cur.bbox is None or fol.bbox is None
                        or any(b.kind in {"table", "picture"} or (b.kind in text_kinds and b.text.strip()) for b in between)):
                    continue
                text, reason = _missing_text_between_headings(page_text, cur, fol)
                if reason and reason != "no_intervening_text":
                    report.review_candidates.append({
                        "candidate_type": "text_recovery", "page_number": page.page_number,
                        "current_block_id": cur.block_id, "following_block_id": fol.block_id, "reason": reason,
                    })
                    continue
                if not text or text.isdigit():
                    continue
                block_id = f"{record.doc_id}_block_recovered_{cur.block_id}"
                if any(b.block_id == block_id for b in record.layout_blocks):
                    continue
                bbox, matched_cnt, status = _pdf_text_bbox(text, pdf_doc, page)
                source_ref = f"pdf_text_layer://page/{page.page_number}/between/{cur.block_id}/{fol.block_id}"
                record.layout_blocks.insert(record.layout_blocks.index(fol), LayoutBlockRecord(
                    block_id=block_id, page_number=page.page_number, reading_order=fol.reading_order,
                    page_order=fol.page_order, kind="paragraph", label="recovered_text", text=text,
                    bbox=bbox, source_ref=source_ref, section_id=cur.section_id, engine="pymupdf_text_layer",
                ))
                report.changed_text.append({"source_type": "pdf_text_layer", "source_id": block_id, "before": "", "after": text})
                report.recovered_texts.append({
                    "block_id": block_id, "page_number": page.page_number, "source_type": "pdf_text_layer",
                    "source_ref": source_ref, "bbox": bbox, "bbox_status": status, "matched_word_count": matched_cnt,
                })
                if bbox is None:
                    report.anomalies.append({
                        "source_type": "pdf_text_layer", "source_id": block_id, "page_number": str(page.page_number),
                        "code": "recovered_text_bbox_unavailable", "reason": status, "sample": text[:80],
                    })
    finally:
        if pdf_doc is not None:
            pdf_doc.close()


def _restore_sections(record: DocumentRecord) -> None:
    by_heading = {s.heading_block_id: s for s in record.sections}
    stack: list[tuple[int, SectionRecord]] = []
    ordered = sorted(record.layout_blocks, key=lambda b: (b.reading_order, b.page_order))
    for block in ordered:
        sec = by_heading.get(block.block_id)
        if sec is not None:
            level = max(1, sec.level or block.heading_level or 1)
            while stack and stack[-1][0] >= level:
                stack.pop()
            sec.level, sec.parent_section_id = level, (stack[-1][1].section_id if stack else None)
            sec.title, sec.page_number = block.text, block.page_number
            block.section_id = sec.section_id
            stack.append((level, sec))
        else:
            block.section_id = stack[-1][1].section_id if stack else None
    order = {b.block_id: i for i, b in enumerate(ordered)}
    record.sections.sort(key=lambda s: order.get(s.heading_block_id, 10**12))


def _normalize_layout_and_assets(cleaned: DocumentRecord, report: CleaningReport, removals: dict[str, str]) -> None:
    kept: list[LayoutBlockRecord] = []
    for block in cleaned.layout_blocks:
        if block.block_id in removals:
            report.removed_blocks.append({
                "block_id": block.block_id, "page_number": block.page_number,
                "text": block.text, "bbox": block.bbox, "reason": removals[block.block_id],
            })
            continue
        before = block.text
        if block.kind in {"code", "formula"}:
            block.text, issues = normalize_verbatim_text(before)
            _record_text_normalization(report, source_type="block", source_id=block.block_id,
                                       page_number=block.page_number, before=before, after=block.text, issues=issues)
        else:
            block.text = _normalize_text_field(before, report, "block", block.block_id, block.page_number)
        kept.append(block)
    cleaned.layout_blocks = kept

    page_by_num = {p.page_number: p for p in cleaned.pages}
    for block in cleaned.layout_blocks:
        page = page_by_num.get(block.page_number)
        if page is None or block.bbox is None:
            continue
        before = list(block.bbox)
        points = _bbox_in_points(before, page.width or 0, page.height or 0)
        if points is not None and points != before:
            block.bbox = points
            report.normalized_bboxes.append({
                "block_id": block.block_id, "page_number": block.page_number, "before": before, "after": points,
            })

    for table in cleaned.tables:
        if table.caption:
            table.caption = _normalize_text_field(
                table.caption, report, "table_caption", table.table_id,
                table.page_numbers[0] if table.page_numbers else None)
        for cell in table.cells:
            existing = cell.normalized_text
            changed = _critical_token_changes(cell.text, existing)
            if existing and changed:
                _record_critical_content_change(
                    report, source_type="table_cell_normalized_text", source_id=cell.cell_id,
                    page_number=cell.page_number, before=cell.text,
                    proposed_after=cell.normalized_text, changed_categories=changed)
                norm = cell.text
            else:
                norm = _normalize_text_field(cell.text, report, "table_cell_normalized_text", cell.cell_id, cell.page_number)
            if existing and existing != norm:
                report.changed_text.append({
                    "source_type": "table_cell_existing_normalized_text",
                    "source_id": cell.cell_id, "before": existing, "after": norm,
                })
            cell.normalized_text = norm
    for logical in cleaned.logical_tables:
        for cell in logical.cells:
            cell.text = _normalize_text_field(
                cell.text, report, "logical_table_cell", cell.logical_cell_id,
                cell.page_numbers[0] if cell.page_numbers else None)
    for figure in cleaned.figures:
        if figure.caption:
            figure.caption = _normalize_text_field(figure.caption, report, "figure_caption", figure.figure_id, figure.page_number)


def _apply_reviewed_table_cell_corrections(
    cleaned: DocumentRecord, report: CleaningReport,
    corrections: list[ReviewedTableCellCorrection], source_pdf: Path | None,
) -> None:
    selected = [item for item in corrections if item.doc_id == cleaned.doc_id]
    if not selected:
        return
    if source_pdf is None or not source_pdf.is_file():
        raise ValueError(f"人工表格修正缺少来源 PDF：{cleaned.doc_id}")
    source_sha256 = file_sha256(source_pdf)
    for corr in selected:
        if source_sha256 != corr.source_pdf_sha256:
            raise ValueError(f"人工表格修正的来源 PDF 摘要不匹配：{corr.cell_id}")
        phys = [c for t in cleaned.tables for c in t.cells if c.cell_id == corr.cell_id]
        if len(phys) != 1:
            raise ValueError(f"人工表格修正的物理单元格不是唯一项：{corr.cell_id}")
        if phys[0].page_number != corr.page_number or phys[0].text != corr.expected_text:
            raise ValueError(f"人工表格修正的页码或原始 OCR 文本不匹配：{corr.cell_id}")
        logi = [c for t in cleaned.logical_tables for c in t.cells if corr.cell_id in c.source_cell_ids]
        if len(logi) != 1 or logi[0].source_cell_ids != [corr.cell_id]:
            raise ValueError(f"人工表格修正的逻辑单元格映射不是一对一：{corr.cell_id}")
        phys_before, logi_before = phys[0].normalized_text, logi[0].text
        phys[0].normalized_text = logi[0].text = corr.corrected_text
        report.changed_text.append({
            "source_type": "reviewed_table_cell_correction", "source_id": corr.cell_id,
            "page_number": str(corr.page_number), "before": phys_before, "after": corr.corrected_text,
            "logical_before": logi_before, "source_pdf_sha256": source_sha256, "evidence": corr.evidence,
        })


def _should_swap_inline_floating_blocks(left: LayoutBlockRecord, right: LayoutBlockRecord) -> bool:
    if (left.kind != "paragraph" or right.kind != "paragraph"
            or not left.bbox or not right.bbox or len(left.bbox) != 4 or len(right.bbox) != 4):
        return False
    lx0, ly0, lx1, ly1 = left.bbox
    rx0, ry0, rx1, ry1 = right.bbox
    if lx0 <= rx0 or len((left.text or "").strip()) > 20 or min(ly1, ry1) - max(ly0, ry0) <= 0:
        return False
    return abs((ly0 + ly1) / 2.0 - (ry0 + ry1) / 2.0) <= 0.5 * max(ly1 - ly0, ry1 - ry0, 1.0)


def _reorder_cleaned_layout(cleaned: DocumentRecord) -> None:
    by_page: dict[int, list[LayoutBlockRecord]] = defaultdict(list)
    for block in cleaned.layout_blocks:
        by_page[block.page_number].append(block)
    reordered: list[LayoutBlockRecord] = []
    for page in cleaned.pages:
        current = list(by_page.get(page.page_number, []))
        for _ in range(len(current)):
            swapped = False
            for i in range(len(current) - 1):
                if _should_swap_inline_floating_blocks(current[i], current[i + 1]):
                    current[i], current[i + 1] = current[i + 1], current[i]
                    swapped = True
            if not swapped:
                break
        page.block_ids = [b.block_id for b in current]
        reordered.extend(current)
        for page_order, block in enumerate(current, 1):
            block.page_order = page_order
    cleaned.layout_blocks = reordered
    for index, block in enumerate(cleaned.layout_blocks, 1):
        block.reading_order = index
    table_order = {b.table_id: b.reading_order for b in cleaned.layout_blocks if b.table_id}
    figure_order = {b.figure_id: b.reading_order for b in cleaned.layout_blocks if b.figure_id}
    for t in cleaned.tables:
        if t.table_id in table_order:
            t.reading_order = table_order[t.table_id]
    for f in cleaned.figures:
        if f.figure_id in figure_order:
            f.reading_order = figure_order[f.figure_id]


def _append_sidecar_notes(cleaned: DocumentRecord) -> None:
    if not cleaned.source_path:
        return
    src = Path(cleaned.source_path)
    candidates = [src.with_name(f"{src.stem}.notes.txt")]
    if src.parent.name == "converted_pdfs":
        base_stem = src.stem.rsplit("_", 1)[0] if "_" in src.stem else src.stem
        src_docs = src.parent.parent / "source_documents"
        candidates.extend([src_docs / f"{base_stem}.notes.txt", src_docs / f"{src.stem}.notes.txt"])
    notes_path = next((p for p in candidates if p.is_file()), None)
    if notes_path is None or not (text := notes_path.read_text(encoding="utf-8").strip()):
        return
    block_id = f"{cleaned.doc_id}_manual_notes"
    if any(b.block_id == block_id for b in cleaned.layout_blocks):
        return
    next_order = max((b.reading_order for b in cleaned.layout_blocks), default=0) + 1
    page_no = cleaned.pages[0].page_number if cleaned.pages else 1
    cleaned.layout_blocks.append(LayoutBlockRecord(
        block_id=block_id, page_number=page_no, reading_order=next_order,
        page_order=next_order, kind="paragraph", label="manual_notes", text=text, engine="manual_notes",
    ))
    if cleaned.pages:
        cleaned.pages[0].block_ids.append(block_id)


def clean_layout_record(record: DocumentRecord, *, options: CleaningOptions | None = None,
                        source_layout: str = "",
                        source_pdf: str | Path | None = None) -> tuple[DocumentRecord, CleaningReport]:
    """清洗已选中的解析布局，返回新副本与审计报告。"""
    ensure_supported_parser(record.parser, source=source_layout)
    options = options or CleaningOptions()
    if not all(0 < r < 1 for r in (options.header_ratio, options.footer_ratio, options.repeat_fraction)):
        raise ValueError("Cleaning ratios must be between 0 and 1")
    if not all(0 < d < 1 for d in (options.max_repeat_x_drift, options.max_repeat_y_drift)):
        raise ValueError("Repeat-position drifts must be between 0 and 1")
    cleaned = record.model_copy(deep=True)
    report = CleaningReport(doc_id=record.doc_id, source_layout=source_layout, source_parser=record.parser)
    _normalize_document_title(cleaned, report)
    _demote_cad_noise_headings(cleaned, report)
    removals, review_candidates = _detect_repeated_furniture(cleaned, options)
    cad_removals = {
        b.block_id: "cad_title_block_label" for b in cleaned.layout_blocks
        if b.kind in {"paragraph", "text"}
        and (norm := " ".join((b.text or "").split())) and len(norm) <= 40 and norm in _CAD_TITLE_BLOCK_LABELS
    }
    if cad_removals:
        removals.update(cad_removals)
        review_candidates = [c for c in review_candidates if c.get("block_id") not in cad_removals]
    report.review_candidates = review_candidates
    _normalize_layout_and_assets(cleaned, report, removals)
    _reorder_cleaned_layout(cleaned)
    source_pdf_path = Path(source_pdf).expanduser() if source_pdf is not None else None
    _apply_reviewed_table_cell_corrections(cleaned, report, options.manual_table_cell_corrections, source_pdf_path)
    _append_sidecar_notes(cleaned)
    _recover_numbered_headings(cleaned, report)
    _promote_model_headings(cleaned, report)
    _recover_missing_heading_text(cleaned, report, source_pdf_path)
    _restore_sections(cleaned)
    page_text_before = {p.page_number: p.clean_text for p in cleaned.pages}
    rebuild_text_views(cleaned, join_cross_page=options.join_cross_page_paragraphs, overwrite_empty_pages=True)
    unresolved = {c["page_number"] for c in report.review_candidates if c.get("candidate_type") == "text_recovery"}
    for page in cleaned.pages:
        before = page_text_before[page.page_number]
        if page.page_number in unresolved:
            page.clean_text = before
        elif before != page.clean_text:
            report.changed_text.append({
                "source_type": "page_clean_text_view", "source_id": f"page:{page.page_number}",
                "before": before, "after": page.clean_text,
            })
    cleaned.warnings.extend(report.warnings)
    return cleaned, report
