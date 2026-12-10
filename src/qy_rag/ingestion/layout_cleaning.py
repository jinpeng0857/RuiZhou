"""解析后数据清洗：清理页眉页脚、异常空白、可逆乱码，并统一字段。

数据流：
1. 输入 data/interim/*_layout.json，来自 OpenDataLoader/MinerU。
2. 深拷贝 DocumentRecord，不修改 interim 中的原始解析证据。
3. 基于页面位置与跨页重复率删除可信的页眉、页脚、页码。
4. 规范化正文、表格检索文字、图片标题及坐标；未知乱码仅记录审计。
5. **保持解析器提供的页面内阅读顺序**，重建章节、逻辑段落和全文。
6. 保存 data/cleaned/*_layout.json 和对应 clean_report.json。

注意：不在清洗阶段推断双栏阅读顺序，也不拆分或重排表格单元格。
物理单元格 text 保留原文，normalized_text 用于检索，来源 ID 可回溯。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
import math
from pathlib import Path, PureWindowsPath
import re
import unicodedata
from typing import Any, NamedTuple

import pymupdf

from qy_rag.ingestion.cleaner import normalize_fullwidth_alnum
from qy_rag.ingestion.paragraph_pipeline import rebuild_text_views
from qy_rag.schemas.cleaning_report import CLEANING_REPORT_SCHEMA_VERSION
from qy_rag.schemas.document import (
    DocumentRecord, LayoutBlockRecord, PageRecord, SectionRecord, TableCellRecord,
)
from qy_rag.ingestion.parser_provenance import ensure_supported_parser, file_sha256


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

    header_ratio: float = 0.13         # 页首 13% 为候选页眉区
    footer_ratio: float = 0.13         # 页末 13% 为候选页脚区
    repeat_fraction: float = 0.60      # 至少占文档页面的 60%
    min_repeat_pages: int = 2         # 同一文字至少出现 2 页，单页不凭相似性删除
    max_furniture_chars: int = 100    # 长段正文不会被误当页眉/页脚
    max_repeat_x_drift: float = 0.10  # 同一页边文字横向中心漂移不得超过页面宽度的 10%
    max_repeat_y_drift: float = 0.04  # 纵向中心漂移不得超过页面高度的 4%
    join_cross_page_paragraphs: bool = True
    manual_table_cell_corrections: list[ReviewedTableCellCorrection] = field(default_factory=list)


@dataclass
class CleaningReport:
    """记录为什么删除或移动文本，方便人工抽查或恢复。"""

    schema_version: str = CLEANING_REPORT_SCHEMA_VERSION
    doc_id: str = ""
    source_layout: str = ""
    source_parser: str = ""  # 输入布局的真实解析器，不允许根据清洗模式猜测
    source_layout_sha256: str = ""  # 清洗前原文件摘要
    cleaned_layout_sha256: str = ""  # 清洗结果摘要；阻断过期报告
    config_sha256: str = ""  # 清洗配置摘要
    removed_blocks: list[dict[str, Any]] = field(default_factory=list)
    review_candidates: list[dict[str, Any]] = field(default_factory=list)
    promoted_headings: list[dict[str, Any]] = field(default_factory=list)  # 保留原始 parser 标签的可审计标题恢复
    changed_text: list[dict[str, str]] = field(default_factory=list)
    recovered_texts: list[dict[str, Any]] = field(default_factory=list)
    normalized_bboxes: list[dict[str, Any]] = field(default_factory=list)
    anomalies: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """将报告转为 JSON 可保存的字典。"""
        return asdict(self)


# 仅有这些文本类型可以作为“重复页边装饰文字”自动移除的候选。
# 特意排除 heading/list_item/caption/table/picture，防止误删步骤、标题与表格。
_FURNITURE_KINDS = {"paragraph", "text", "page_header", "page_footer", "page_number"}
_EXPLICIT_FURNITURE = {"page_header", "page_footer", "page_number"}
# 对“第 2 页 / 11 页、Page 2 of 11”等页码进行模板化处理。
_PAGE_LABEL = re.compile(r"(?:第\s*\d+\s*页|page\s*\d+(?:\s*(?:of|/)\s*\d+)?|\d+\s*/\s*\d+)", re.I)
_PAGE_LABEL_FULL = re.compile(
    r"^(?:第\s*\d+\s*页(?:\s*/\s*\d+)?|page\s*\d+(?:\s*(?:of|/)\s*\d+)?|\d+\s*/\s*\d+)$",
    re.I,
)
_MOJIBAKE_HINT = re.compile(r"(?:Ã[\x80-\xff]|Â[\x80-\xff]|â[\x80-\xff]|[åéèä][\x80-\xff]{1,2})")
_FurnitureCandidate = tuple[LayoutBlockRecord, str, str, float, float]
_CRITICAL_TOKEN_PATTERNS = {
    "numeric_value": re.compile(
        r"(?<![\w.])[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?![\w.])"
    ),
    "unit": re.compile(
        r"(?<![A-Za-zμµ])(?:MPa|kPa|mbar|bar|psi|kV|mV|V|mA|A|kΩ|Ω|MW|kW|W|"
        r"kHz|Hz|mm|cm|μm|µm|um|nm|°C|℃|°F|ms|min|rpm|r/min|N·m|Nm|kg|g|mL|L|%)"
        r"(?![A-Za-z])"
    ),
    "fault_code": re.compile(r"(?<![A-Za-z0-9])(?:ERR|AL|E|F|A)\s*[-_]?\s*\d{1,5}(?![A-Za-z0-9])", re.I),
    "negation": re.compile(
        r"不得|不应|不宜|不能|不可|无需|无须|严禁|禁止|未|无|不|非|"
        r"(?<![A-Za-z])(?:must\s+not|should\s+not|do\s+not|does\s+not|did\s+not|"
        r"cannot|can't|won't|never|without|no|not)(?![A-Za-z])",
        re.I,
    ),
}


class _PdfWord(NamedTuple):
    text: str
    bbox: tuple[float, float, float, float]


def _text_key(value: str, *, edge: str) -> str:
    """生成页边重复项的比较键，允许页码变化，不允许其它数字随意变化。"""
    value = unicodedata.normalize("NFC", value or "")
    value = " ".join(value.strip().casefold().split())
    value = _PAGE_LABEL.sub("<page>", value)
    # “1”、“2”是常见的纯页码，只允许发生在页脚区域。
    if edge == "footer" and re.fullmatch(r"[-–—]?\s*\d+\s*[-–—]?", value):
        return "<page-number>"
    return value


def _bbox_in_points(bbox: list[float] | None, width: float, height: float) -> list[float] | None:
    """把 MinerU 归一化 0~1 坐标统一转为 PDF points；保留其他解析器坐标。"""
    if not bbox or len(bbox) != 4 or width <= 0 or height <= 0:
        return None
    x0, y0, x1, y1 = bbox
    # 少数 MinerU 页 bbox 为 [0.1,0.2,0.9,0.8]，而页面大小仍为 595×842。
    # 不能把 0.9 误当成 0.9pt，否则页脚会被当成页眉。
    if all(0 <= coordinate <= 1.001 for coordinate in bbox) and width > 10 and height > 10:
        return [x0 * width, y0 * height, x1 * width, y1 * height]
    return list(bbox)


def _edge_name(block: LayoutBlockRecord, width: float, height: float,
               options: CleaningOptions) -> str | None:
    """判断整个短块是否落在上/下页边；没有可信坐标时不猜测。"""
    if block.kind not in _FURNITURE_KINDS:
        return None
    bbox = _bbox_in_points(block.bbox, width, height)
    if bbox is None:
        return None
    left, top, right, bottom = bbox
    if not (0 <= top < bottom <= height * 1.02 and left < right):
        return None
    if bottom <= height * options.header_ratio:
        return "header"
    if top >= height * (1 - options.footer_ratio):
        return "footer"
    return None


def _candidate(block: LayoutBlockRecord, edge: str, options: CleaningOptions) -> bool:
    """只允许短文字块删除；结构化业务内容默认永远不删除。"""
    normalized = " ".join(block.text.split())
    if not normalized or len(normalized) > options.max_furniture_chars:
        return False
    if block.text.count("\n") > 1:
        return False
    if block.kind not in _FURNITURE_KINDS:
        return False
    # 短页面正文有时正好位于页尾，因此必须再通过跨页统计确认。
    return bool(_text_key(normalized, edge=edge))


def _edge_candidates(record: DocumentRecord, options: CleaningOptions,
                     pages: dict[int, Any]) -> list[_FurnitureCandidate]:
    candidates = []
    for block in record.layout_blocks:
        page = pages.get(block.page_number)
        if page is None:
            continue
        width, height = float(page.width or 0), float(page.height or 0)
        edge = _edge_name(block, width, height, options)
        if not edge or not _candidate(block, edge, options):
            continue
        rect = _bbox_in_points(block.bbox, width, height)
        if rect is None:
            continue
        # 使用相对中心坐标，可以兼容 A4/A3 等大小不同的页面。
        xc = ((rect[0] + rect[2]) / 2) / width
        yc = ((rect[1] + rect[3]) / 2) / height
        candidates.append((block, edge, _text_key(block.text, edge=edge), xc, yc))
    return candidates


def _aligned_neighbor_pages(candidate: _FurnitureCandidate,
                            candidates: list[_FurnitureCandidate],
                            options: CleaningOptions) -> set[int]:
    _, edge, key, xc, yc = candidate
    return {other.page_number for other, other_edge, other_key, ox, oy in candidates
            if other_edge == edge and other_key == key
            and abs(xc - ox) <= options.max_repeat_x_drift
            and abs(yc - oy) <= options.max_repeat_y_drift}


def _is_confirmed_isolated_page_number(block: LayoutBlockRecord, edge: str,
                                       pages: dict[int, Any]) -> bool:
    text = block.text.strip()
    if edge != "footer" or not text.isdecimal():
        return False
    page = pages[block.page_number]
    rect = _bbox_in_points(block.bbox, page.width or 0, page.height or 0)
    is_footer_position = bool(rect and (
        rect[0] >= (page.width or 0) * 0.70
        or abs((rect[0] + rect[2]) / 2 - (page.width or 0) / 2)
        <= (page.width or 0) * 0.15
    ))
    is_parser_labeled = block.label == "page_number" or block.kind == "page_number"
    is_physical_page_number = text == str(block.page_number)
    return is_footer_position and (is_parser_labeled or is_physical_page_number)


def _classify_repeated_candidate(block: LayoutBlockRecord, edge: str,
                                 neighbor_pages: set[int], page_count: int,
                                 required: int, removals: dict[str, str],
                                 review_candidates: list[dict[str, Any]]) -> None:
    if len(neighbor_pages) < required:
        return
    reason = f"repeated_{edge}_aligned:{len(neighbor_pages)}/{page_count}"
    is_explicit = block.kind in _EXPLICIT_FURNITURE or block.label in _EXPLICIT_FURNITURE
    if is_explicit or _PAGE_LABEL_FULL.fullmatch(block.text.strip()):
        removals[block.block_id] = reason
        return
    review_candidates.append({
        "block_id": block.block_id,
        "page_number": block.page_number,
        "text": block.text,
        "bbox": block.bbox,
        "reason": reason,
        "review_reason": "repeated_edge_text_not_explicit_furniture",
    })


def _detect_repeated_furniture(record: DocumentRecord,
                               options: CleaningOptions) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """只自动移除明确装饰项，并返回重复正文候选供人工复核。"""
    pages = {page.page_number: page for page in record.pages}
    candidates = _edge_candidates(record, options, pages)
    candidates_by_signature: dict[tuple[str, str], list[_FurnitureCandidate]] = {}
    for candidate in candidates:
        _, edge, key, _, _ = candidate
        candidates_by_signature.setdefault((edge, key), []).append(candidate)
    page_count = len(record.pages)
    required = max(options.min_repeat_pages, int(page_count * options.repeat_fraction + 0.99999))
    removals: dict[str, str] = {}
    review_candidates: list[dict[str, Any]] = []
    for candidate in candidates:
        block, edge, key, _, _ = candidate
        if _is_confirmed_isolated_page_number(block, edge, pages):
            removals[block.block_id] = "footer_page_number_confirmed"
            continue
        if page_count <= 1:
            continue
        neighbor_pages = _aligned_neighbor_pages(
            candidate, candidates_by_signature[(edge, key)], options)
        _classify_repeated_candidate(block, edge, neighbor_pages, page_count, required,
                                     removals, review_candidates)
    return removals, review_candidates


def _repair_unambiguous_mojibake(value: str) -> tuple[str, bool]:
    """修复可以确认的 UTF-8 被误按 Latin-1 解码；失败时保持原字。"""
    if not _MOJIBAKE_HINT.search(value):
        return value, False
    # ftfy 只在有明显乱码特征时才调用，防止无故调整普通 UI 字符。
    try:
        from ftfy import fix_text
    except ImportError:
        fix_text = None
    if fix_text is not None:
        fixed = fix_text(value)
        if fixed != value and fixed.count("�") <= value.count("�"):
            return fixed, True
    # 无 ftfy 的纯 Python 退化：整段明确是 Latin-1 错解 UTF-8 时可逆还原。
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
    """统一文字中的空白/控制字符，并报告**不能确信修复**的乱码。"""
    value = unicodedata.normalize("NFC", value or "")
    value, fixed = _repair_unambiguous_mojibake(value)
    issues = ["repaired_mojibake"] if fixed else []
    value = normalize_fullwidth_alnum(value)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\u00a0", " ").replace("\u3000", " ").replace("\u200b", "").replace("\ufeff", "")
    # 清除无显示作用的 C0/C1 控制字符；保留换行和制表符稍后归一。
    value = "".join(ch for ch in value if ch in ("\n", "\t") or unicodedata.category(ch) != "Cc")
    value = re.sub(r"[ \t\v\f]+", " ", value)
    value = re.sub(r" *\n *", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value).strip()
    issues.extend(_detect_text_issues(value))
    return value, issues


def normalize_verbatim_text(value: str) -> tuple[str, list[str]]:
    """Normalize line endings while preserving code characters and spacing."""
    value = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    issues = (["unresolved_control_character"]
              if any(unicodedata.category(ch) == "Cc" and ch not in ("\n", "\t") for ch in value)
              else [])
    issues.extend(_detect_text_issues(value))
    return value, issues


def _record_text_normalization(report: CleaningReport, *, source_type: str,
                               source_id: str, page_number: int | None,
                               before: str, after: str, issues: list[str]) -> None:
    if before != after:
        report.changed_text.append({"source_type": source_type, "source_id": source_id,
                                    "before": before, "after": after})
    for issue in issues:
        if issue != "repaired_mojibake":
            report.anomalies.append({"source_type": source_type, "source_id": source_id,
                                     "page_number": str(page_number or 0), "code": issue,
                                     "sample": after[:80]})


def _critical_token_changes(before: str, after: str) -> list[str]:
    normalized_before = normalize_fullwidth_alnum(before)
    normalized_after = normalize_fullwidth_alnum(after)
    return sorted(category for category, pattern in _CRITICAL_TOKEN_PATTERNS.items()
                  if pattern.findall(normalized_before) != pattern.findall(normalized_after))


def _record_critical_content_change(
        report: CleaningReport, *, source_type: str, source_id: str,
        page_number: int | None, before: str, proposed_after: str,
        changed_categories: list[str]) -> None:
    report.review_candidates.append({
        "candidate_type": "critical_content_change", "source_type": source_type,
        "source_id": source_id, "page_number": page_number,
        "before": before, "proposed_after": proposed_after,
        "changed_categories": changed_categories,
    })
    report.anomalies.append({
        "source_type": source_type, "source_id": source_id,
        "page_number": str(page_number or 0), "code": "critical_content_changed",
        "sample": before[:80],
    })


def _normalize_text_field(value: str, report: CleaningReport, source_type: str,
                          source_id: str, page_number: int | None) -> str:
    proposed, issues = normalize_text(value)
    changed_categories = _critical_token_changes(value, proposed)
    after = value if changed_categories else proposed
    if changed_categories:
        _record_critical_content_change(
            report, source_type=source_type, source_id=source_id,
            page_number=page_number, before=value, proposed_after=proposed,
            changed_categories=changed_categories)
        issues = [issue for issue in issues if issue != "repaired_mojibake"]
    _record_text_normalization(report, source_type=source_type, source_id=source_id,
                               page_number=page_number, before=value, after=after,
                               issues=issues)
    return after


def _normalize_recovery_source(page: PageRecord, report: CleaningReport) -> str:
    proposed, _ = normalize_text(page.clean_text)
    changed_categories = _critical_token_changes(page.clean_text, proposed)
    if not changed_categories:
        return proposed
    _record_critical_content_change(
        report, source_type="page_clean_text", source_id=f"page:{page.page_number}",
        page_number=page.page_number, before=page.clean_text,
        proposed_after=proposed, changed_categories=changed_categories)
    return page.clean_text


_NUMBERED_HEADING = re.compile(r"^([一二三四五六七八九十]{1,3})、\s*([^\n]{2,34})$")
_CHINESE_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9,
}
_MODEL_HEADING_LABELS = {"header", "paragraph_title", "title"}
_MODEL_IDENTIFIER = re.compile(
    r"(?<![A-Z0-9])(?:[A-Z]{1,4}\s*-?\s*\d{1,4}[A-Z0-9/-]*|\d{3,4})(?![A-Z0-9])",
    re.IGNORECASE,
)
_MODEL_TITLE_CONTEXT = re.compile(
    r"变频器|驱动器|伺服|用户手册|参考设定|参数设置|恢复出厂|接线|机型",
)


def _heading_title_key(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).casefold()


def _chinese_heading_number(value: str) -> int | None:
    if "十" not in value:
        return _CHINESE_DIGITS.get(value)
    tens, _, ones = value.partition("十")
    if tens and tens not in _CHINESE_DIGITS:
        return None
    if ones and ones not in _CHINESE_DIGITS:
        return None
    return (_CHINESE_DIGITS.get(tens, 1) * 10) + _CHINESE_DIGITS.get(ones, 0)


def _has_numbered_heading_sequence(values: list[int | None]) -> bool:
    numbers = [value for value in values if value is not None]
    return (len(numbers) >= 3
            and all(left < right and right - left <= 2
                    for left, right in zip(numbers, numbers[1:])))


def _heading_level(record: DocumentRecord, block: LayoutBlockRecord) -> int:
    if block.heading_level:
        return block.heading_level
    parent_section = next((section for section in record.sections
                           if section.section_id == block.section_id), None)
    if parent_section and parent_section.level:
        return parent_section.level + 1
    return max((section.level or 1 for section in record.sections), default=1)


def _promote_heading(record: DocumentRecord, block: LayoutBlockRecord,
                     report: CleaningReport, *, reason: str) -> None:
    title = block.text.strip()
    level = _heading_level(record, block)
    section_id = f"{record.doc_id}_section_recovered_{block.block_id}"
    record.sections.append(SectionRecord(
        section_id=section_id, title=title, level=level,
        heading_block_id=block.block_id, page_number=block.page_number,
    ))
    block.kind = "heading"
    block.heading_level = level
    report.promoted_headings.append({
        "block_id": block.block_id, "page_number": block.page_number,
        "title": title, "level": level, "reason": reason,
    })


def _recover_numbered_headings(record: DocumentRecord, report: CleaningReport) -> None:
    """从连贯的中文编号标题序列中恢复解析器漏标的章节标题。"""
    confirmed = {section.heading_block_id: section for section in record.sections
                 if _NUMBERED_HEADING.fullmatch(section.title.strip())}
    blocks = sorted(record.layout_blocks, key=lambda item: (item.reading_order, item.page_number))
    matches = [(_NUMBERED_HEADING.fullmatch(block.text.strip()), block) for block in blocks]
    if not any(match for match, _ in matches):
        return
    numbers = [_chinese_heading_number(match.group(1)) for match, _ in matches if match]
    if len(confirmed) < 2 and not _has_numbered_heading_sequence(numbers):
        return
    confirmed_levels = [section.level or 2 for section in confirmed.values()]
    level = Counter(confirmed_levels).most_common(1)[0][0] if confirmed_levels else None
    seen_titles = {section.title.strip() for section in record.sections}
    for match, block in matches:
        title = block.text.strip()
        if (match is None or _chinese_heading_number(match.group(1)) is None
                or block.kind != "paragraph" or title in seen_titles
                or len(title) > 36
                or title.endswith(("。", "！", "？", "；", "："))):
            continue
        if level:
            block.heading_level = level
        _promote_heading(record, block, report, reason="confirmed_numbered_heading_series")
        seen_titles.add(title)


def _promote_model_headings(record: DocumentRecord, report: CleaningReport) -> None:
    seen_titles = {_heading_title_key(record.title or "")}
    seen_titles.update(_heading_title_key(section.title) for section in record.sections)
    existing_heading_ids = {section.heading_block_id for section in record.sections}
    for block in record.layout_blocks:
        text = block.text.strip()
        title_key = _heading_title_key(text)
        if (block.kind != "paragraph" or block.label not in _MODEL_HEADING_LABELS
                or block.block_id in existing_heading_ids or title_key in seen_titles
                or len(text) > 80
                or not _MODEL_IDENTIFIER.search(text)
                or not _MODEL_TITLE_CONTEXT.search(text)):
            continue
        _promote_heading(record, block, report, reason="model_identifier_title")
        seen_titles.add(title_key)


_NOISE_CAD_TITLE = re.compile(r"^(?:model|layout\s*\d*|模型|布局\s*\d*)$", re.IGNORECASE)
_CAD_TITLE_BLOCK_LABELS = frozenset({
    "版本",
    "更改描述",
    "版本 更改描述",
    "版本 更改描述 签名 年、月、日",
    "版本 更改描述 签 名 年、月、日",
    "设计 制图",
    "制图 设计",
    "工艺 版本",
    "审核",
    "比例",
})


def _detect_cad_title_block_furniture(record: DocumentRecord) -> dict[str, str]:
    """识别单页或多页 CAD 工程图纸中的纯签审图框标签，避免污染正文块。"""
    return {
        b.block_id: "cad_title_block_label"
        for b in record.layout_blocks
        if b.kind in {"paragraph", "text"}
        and (norm := " ".join((b.text or "").split()))
        and len(norm) <= 40 and norm in _CAD_TITLE_BLOCK_LABELS
    }


def _normalize_document_title(record: DocumentRecord, report: CleaningReport) -> None:
    title = (record.title or "").strip()
    if not title.lower().endswith(".dwg") and not _NOISE_CAD_TITLE.fullmatch(title):
        return
    source_name = Path(record.source_path).name or PureWindowsPath(record.source_path).name
    if not source_name.lower().endswith(".pdf"):
        return
    cleaned_title = Path(source_name).stem
    record.title = cleaned_title
    report.changed_text.append({
        "source_type": "document_title", "source_id": record.doc_id,
        "before": title, "after": cleaned_title,
    })


def _demote_cad_noise_headings(record: DocumentRecord, report: CleaningReport) -> None:
    noise_section_ids: set[str] = set()
    kept_sections: list[SectionRecord] = []
    for section in record.sections:
        if _NOISE_CAD_TITLE.fullmatch(section.title.strip()):
            noise_section_ids.add(section.section_id)
        else:
            kept_sections.append(section)
    record.sections = kept_sections
    for block in record.layout_blocks:
        if block.kind == "heading" and (
            _NOISE_CAD_TITLE.fullmatch(block.text.strip())
            or block.section_id in noise_section_ids
        ):
            block.kind = "paragraph"
            block.heading_level = None
            report.changed_text.append({
                "source_type": "demoted_cad_heading", "source_id": block.block_id,
                "before": block.text.strip(), "after": block.text.strip(),
            })


def _missing_text_between_headings(page_text: str, current: LayoutBlockRecord,
                                   following: LayoutBlockRecord) -> tuple[str | None, str | None]:
    current_matches = list(re.finditer(re.escape(current.text.strip()), page_text))
    if len(current_matches) != 1:
        return None, "current_heading_not_unique"
    start = current_matches[0].end()
    following_matches = list(re.finditer(re.escape(following.text.strip()), page_text[start:]))
    if len(following_matches) != 1:
        return None, "following_heading_not_unique"
    end = start + following_matches[0].start()
    text = page_text[start:end].strip()
    return (text, None) if text else (None, "no_intervening_text")


def _unique_pdf_word_bbox(text: str, words: list[_PdfWord], page_width: float,
                          page_height: float) -> tuple[list[float] | None, int, str]:
    target = [unicodedata.normalize("NFC", token) for token in text.split()]
    source = [unicodedata.normalize("NFC", word.text) for word in words]
    if not target:
        return None, 0, "empty_recovered_text"
    starts = [index for index in range(len(source) - len(target) + 1)
              if source[index:index + len(target)] == target]
    if not starts:
        return None, 0, "text_not_found_in_pdf_layer"
    if len(starts) != 1:
        return None, 0, "ambiguous_text_match"
    boxes = [word.bbox for word in words[starts[0]:starts[0] + len(target)]]
    bbox = [min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes)]
    is_valid = (all(math.isfinite(value) for value in bbox)
                and 0 <= bbox[0] < bbox[2] <= page_width
                and 0 <= bbox[1] < bbox[3] <= page_height)
    return (bbox, len(target), "located_unique_word_sequence") if is_valid else (
        None, 0, "invalid_pdf_word_bbox")


def _pdf_text_bbox(text: str, pdf_document: pymupdf.Document | None,
                   page_record: PageRecord) -> tuple[list[float] | None, int, str]:
    if pdf_document is None:
        return None, 0, "source_pdf_unavailable"
    if page_record.page_number > pdf_document.page_count:
        return None, 0, "source_page_not_found"
    try:
        pdf_page = pdf_document[page_record.page_number - 1]
        width, height = pdf_page.rect.width, pdf_page.rect.height
        if (page_record.width is not None and abs(width - page_record.width) > 1
                or page_record.height is not None and abs(height - page_record.height) > 1):
            return None, 0, "pdf_page_geometry_mismatch"
        words = [
            _PdfWord(word[4], tuple(float(value) for value in word[:4]))
            for word in pdf_page.get_text("words", sort=True)
        ]
    except (IndexError, OSError, RuntimeError, TypeError, ValueError):
        return None, 0, "pdf_text_extraction_failed"
    return _unique_pdf_word_bbox(text, words, width, height)


def _open_pdf_text_layer(source_pdf: Path | None,
                         report: CleaningReport) -> pymupdf.Document | None:
    if source_pdf is None:
        return None
    try:
        return pymupdf.open(source_pdf)
    except (OSError, RuntimeError, ValueError) as exc:
        report.warnings.append(
            "PDF text layer unavailable for recovered-text locations "
            f"({type(exc).__name__})")
        return None


def _has_intervening_content(page_blocks: list[LayoutBlockRecord],
                             current_index: int, next_index: int) -> bool:
    text_kinds = {"paragraph", "list_item", "code", "formula", "caption"}
    between = page_blocks[current_index + 1:next_index]
    return (any(block.kind in {"table", "picture"} for block in between)
            or any(block.kind in text_kinds and block.text.strip() for block in between))


def _insert_recovered_text(record: DocumentRecord, page: PageRecord,
                           current: LayoutBlockRecord, following: LayoutBlockRecord,
                           text: str, pdf_document: pymupdf.Document | None,
                           report: CleaningReport) -> None:
    block_id = f"{record.doc_id}_block_recovered_{current.block_id}"
    if any(block.block_id == block_id for block in record.layout_blocks):
        return
    bbox, matched_word_count, bbox_status = _pdf_text_bbox(text, pdf_document, page)
    source_ref = (f"pdf_text_layer://page/{page.page_number}/between/"
                  f"{current.block_id}/{following.block_id}")
    recovered = LayoutBlockRecord(
        block_id=block_id, page_number=page.page_number,
        reading_order=following.reading_order, page_order=following.page_order,
        kind="paragraph", label="recovered_text", text=text, bbox=bbox,
        source_ref=source_ref, section_id=current.section_id,
        engine="pymupdf_text_layer",
    )
    record.layout_blocks.insert(record.layout_blocks.index(following), recovered)
    report.changed_text.append({
        "source_type": "pdf_text_layer", "source_id": block_id,
        "before": "", "after": text,
    })
    report.recovered_texts.append({
        "block_id": block_id, "page_number": page.page_number,
        "source_type": "pdf_text_layer", "source_ref": source_ref,
        "bbox": bbox, "bbox_status": bbox_status,
        "matched_word_count": matched_word_count,
    })
    if bbox is None:
        report.anomalies.append({
            "source_type": "pdf_text_layer", "source_id": block_id,
            "page_number": str(page.page_number),
            "code": "recovered_text_bbox_unavailable",
            "reason": bbox_status, "sample": text[:80],
        })


def _recover_page_missing_heading_text(record: DocumentRecord, page: PageRecord,
                                       pdf_document: pymupdf.Document | None,
                                       report: CleaningReport) -> None:
    page_blocks = sorted((block for block in record.layout_blocks
                          if block.page_number == page.page_number),
                         key=lambda block: (block.reading_order, block.page_order))
    headings = [index for index, block in enumerate(page_blocks)
                if block.kind in {"heading", "title"} and block.text.strip()]
    if not page.clean_text or len(headings) < 2:
        return
    page_text = _normalize_recovery_source(page, report)
    for current_index, next_index in zip(headings, headings[1:]):
        current, following = page_blocks[current_index], page_blocks[next_index]
        if (current.bbox is None or following.bbox is None
                or _has_intervening_content(page_blocks, current_index, next_index)):
            continue
        text, reason = _missing_text_between_headings(page_text, current, following)
        if reason and reason != "no_intervening_text":
            report.review_candidates.append({
                "candidate_type": "text_recovery",
                "page_number": page.page_number,
                "current_block_id": current.block_id,
                "following_block_id": following.block_id,
                "reason": reason,
            })
            continue
        if not text or text.isdigit():
            continue
        _insert_recovered_text(record, page, current, following, text, pdf_document, report)


def _recover_missing_heading_text(record: DocumentRecord, report: CleaningReport,
                                  source_pdf: Path | None) -> None:
    """Restore parser text omitted from layout blocks between two recognized headings."""
    pdf_document = _open_pdf_text_layer(source_pdf, report)
    try:
        for page in record.pages:
            _recover_page_missing_heading_text(record, page, pdf_document, report)
    finally:
        if pdf_document is not None:
            pdf_document.close()


def _restore_sections(record: DocumentRecord) -> None:
    """根据原始标题顺序恢复章节树；不按页面坐标重新排列正文。

    清洗前某些解析器只给出标题级别，没有 parent_section_id。
    如果不恢复父子关系，章节全文、标题路径和跨页段落都可能归错章节。
    """
    by_heading = {section.heading_block_id: section for section in record.sections}
    stack = []  # (标题级别, SectionRecord)
    ordered = sorted(record.layout_blocks, key=lambda b: (b.reading_order, b.page_order))
    for block in ordered:
        section = by_heading.get(block.block_id)
        if section is not None:
            level = max(1, section.level or block.heading_level or 1)
            while stack and stack[-1][0] >= level:
                stack.pop()
            section.level = level
            section.parent_section_id = stack[-1][1].section_id if stack else None
            section.title = block.text
            section.page_number = block.page_number
            block.section_id = section.section_id
            stack.append((level, section))
        else:
            block.section_id = stack[-1][1].section_id if stack else None
    order = {b.block_id: index for index, b in enumerate(ordered)}
    record.sections.sort(key=lambda section: order.get(section.heading_block_id, 10**12))


def _validate_cleaning_options(options: CleaningOptions) -> None:
    for ratio in (options.header_ratio, options.footer_ratio, options.repeat_fraction):
        if not 0 < ratio < 1:
            raise ValueError("Cleaning ratios must be between 0 and 1")
    for drift in (options.max_repeat_x_drift, options.max_repeat_y_drift):
        if not 0 < drift < 1:
            raise ValueError("Repeat-position drifts must be between 0 and 1")


def _normalize_layout_blocks(cleaned: DocumentRecord, report: CleaningReport,
                             removals: dict[str, str]) -> None:
    kept = []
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
                                       page_number=block.page_number, before=before,
                                       after=block.text, issues=issues)
        else:
            block.text = _normalize_text_field(
                before, report, "block", block.block_id, block.page_number)
        kept.append(block)
    cleaned.layout_blocks = kept


def _normalize_block_bboxes(cleaned: DocumentRecord, report: CleaningReport) -> None:
    page_by_num = {page.page_number: page for page in cleaned.pages}
    for block in cleaned.layout_blocks:
        page = page_by_num.get(block.page_number)
        if page is None or block.bbox is None:
            continue
        before = list(block.bbox)
        points = _bbox_in_points(before, page.width or 0, page.height or 0)
        if points is not None and points != before:
            block.bbox = points
            report.normalized_bboxes.append({"block_id": block.block_id,
                                             "page_number": block.page_number,
                                             "before": before, "after": points})


def _normalize_table_cell(cell: TableCellRecord, report: CleaningReport) -> None:
    existing = cell.normalized_text
    changed_categories = _critical_token_changes(cell.text, existing)
    if existing and changed_categories:
        _record_critical_content_change(
            report, source_type="table_cell_normalized_text", source_id=cell.cell_id,
            page_number=cell.page_number, before=cell.text,
            proposed_after=cell.normalized_text, changed_categories=changed_categories)
        normalized_text = cell.text
    else:
        normalized_text = _normalize_text_field(
            cell.text, report, "table_cell_normalized_text", cell.cell_id, cell.page_number)
    if existing and existing != normalized_text:
        report.changed_text.append({
            "source_type": "table_cell_existing_normalized_text",
            "source_id": cell.cell_id, "before": existing, "after": normalized_text,
        })
    cell.normalized_text = normalized_text


def _normalize_table_text(cleaned: DocumentRecord, report: CleaningReport) -> None:
    for table in cleaned.tables:
        if table.caption:
            table.caption = _normalize_text_field(
                table.caption, report, "table_caption", table.table_id,
                table.page_numbers[0] if table.page_numbers else None)
        for cell in table.cells:
            _normalize_table_cell(cell, report)
    for logical in cleaned.logical_tables:
        for cell in logical.cells:
            cell.text = _normalize_text_field(
                cell.text, report, "logical_table_cell", cell.logical_cell_id,
                cell.page_numbers[0] if cell.page_numbers else None)


def _apply_reviewed_table_cell_corrections(
        cleaned: DocumentRecord, report: CleaningReport,
        corrections: list[ReviewedTableCellCorrection], source_pdf: Path | None) -> None:
    """只在 PDF 摘要、页码、单元格和原 OCR 文本全匹配时应用人工复核值。"""
    selected = [item for item in corrections if item.doc_id == cleaned.doc_id]
    if not selected:
        return
    if source_pdf is None or not source_pdf.is_file():
        raise ValueError(f"人工表格修正缺少来源 PDF：{cleaned.doc_id}")
    source_sha256 = file_sha256(source_pdf)
    for correction in selected:
        if source_sha256 != correction.source_pdf_sha256:
            raise ValueError(f"人工表格修正的来源 PDF 摘要不匹配：{correction.cell_id}")
        physical_matches = [
            cell for table in cleaned.tables for cell in table.cells
            if cell.cell_id == correction.cell_id
        ]
        if len(physical_matches) != 1:
            raise ValueError(f"人工表格修正的物理单元格不是唯一项：{correction.cell_id}")
        physical_cell = physical_matches[0]
        if (physical_cell.page_number != correction.page_number
                or physical_cell.text != correction.expected_text):
            raise ValueError(f"人工表格修正的页码或原始 OCR 文本不匹配：{correction.cell_id}")
        logical_matches = [
            cell for table in cleaned.logical_tables for cell in table.cells
            if correction.cell_id in cell.source_cell_ids
        ]
        if (len(logical_matches) != 1
                or logical_matches[0].source_cell_ids != [correction.cell_id]):
            raise ValueError(f"人工表格修正的逻辑单元格映射不是一对一：{correction.cell_id}")
        logical_cell = logical_matches[0]
        physical_before = physical_cell.normalized_text
        logical_before = logical_cell.text
        physical_cell.normalized_text = correction.corrected_text
        logical_cell.text = correction.corrected_text
        report.changed_text.append({
            "source_type": "reviewed_table_cell_correction",
            "source_id": correction.cell_id,
            "page_number": str(correction.page_number),
            "before": physical_before,
            "after": correction.corrected_text,
            "logical_before": logical_before,
            "source_pdf_sha256": source_sha256,
            "evidence": correction.evidence,
        })


def _normalize_figure_captions(cleaned: DocumentRecord, report: CleaningReport) -> None:
    for figure in cleaned.figures:
        if not figure.caption:
            continue
        before = figure.caption
        figure.caption = _normalize_text_field(
            before, report, "figure_caption", figure.figure_id, figure.page_number)


def _should_swap_inline_floating_blocks(left: LayoutBlockRecord, right: LayoutBlockRecord) -> bool:
    """判断两个相邻段落块是否因行内嵌入式小文本框高度略大导致 x 方向逆序。"""
    if left.kind != "paragraph" or right.kind != "paragraph":
        return False
    if not left.bbox or not right.bbox or len(left.bbox) != 4 or len(right.bbox) != 4:
        return False
    lx0, ly0, lx1, ly1 = left.bbox
    rx0, ry0, rx1, ry1 = right.bbox
    if lx0 <= rx0:
        return False
    if len((left.text or "").strip()) > 20:
        return False
    overlap_y = min(ly1, ry1) - max(ly0, ry0)
    if overlap_y <= 0:
        return False
    l_center = (ly0 + ly1) / 2.0
    r_center = (ry0 + ry1) / 2.0
    max_height = max(ly1 - ly0, ry1 - ry0, 1.0)
    return abs(l_center - r_center) <= 0.5 * max_height


def _fix_inline_floating_block_order(blocks: list[LayoutBlockRecord]) -> list[LayoutBlockRecord]:
    """对同一水平带内因 bbox 略高而被提前的短行内文本框按 x0 局部纠偏。"""
    ordered = list(blocks)
    n = len(ordered)
    for _ in range(n):
        swapped = False
        for i in range(n - 1):
            if _should_swap_inline_floating_blocks(ordered[i], ordered[i + 1]):
                ordered[i], ordered[i + 1] = ordered[i + 1], ordered[i]
                swapped = True
        if not swapped:
            break
    return ordered


def _reorder_cleaned_layout(cleaned: DocumentRecord) -> None:
    # Keep parser order; only fix inline floating short textboxes on the same horizontal band.
    by_page: dict[int, list[LayoutBlockRecord]] = defaultdict(list)
    for block in cleaned.layout_blocks:
        by_page[block.page_number].append(block)
    reordered = []
    for page in cleaned.pages:
        current = _fix_inline_floating_block_order(by_page.get(page.page_number, []))
        page.block_ids = [block.block_id for block in current]
        reordered.extend(current)
        for page_order, block in enumerate(current, 1):
            block.page_order = page_order
    cleaned.layout_blocks = reordered
    for index, block in enumerate(cleaned.layout_blocks, 1):
        block.reading_order = index
    table_order = {block.table_id: block.reading_order
                   for block in cleaned.layout_blocks if block.table_id}
    figure_order = {block.figure_id: block.reading_order
                    for block in cleaned.layout_blocks if block.figure_id}
    for table in cleaned.tables:
        if table.table_id in table_order:
            table.reading_order = table_order[table.table_id]
    for figure in cleaned.figures:
        if figure.figure_id in figure_order:
            figure.reading_order = figure_order[figure.figure_id]


def _rebuild_cleaned_views(cleaned: DocumentRecord, options: CleaningOptions,
                           report: CleaningReport, source_pdf: Path | None) -> None:
    _recover_numbered_headings(cleaned, report)
    _promote_model_headings(cleaned, report)
    _recover_missing_heading_text(cleaned, report, source_pdf)
    _restore_sections(cleaned)
    page_text_before = {page.page_number: page.clean_text for page in cleaned.pages}
    rebuild_text_views(cleaned, join_cross_page=options.join_cross_page_paragraphs,
                       overwrite_empty_pages=True)
    unresolved_pages = {
        candidate["page_number"] for candidate in report.review_candidates
        if candidate.get("candidate_type") == "text_recovery"
    }
    for page in cleaned.pages:
        before = page_text_before[page.page_number]
        if page.page_number in unresolved_pages:
            page.clean_text = before
            continue
        if before != page.clean_text:
            report.changed_text.append({
                "source_type": "page_clean_text_view",
                "source_id": f"page:{page.page_number}",
                "before": before,
                "after": page.clean_text,
            })


def _append_sidecar_notes(cleaned: DocumentRecord) -> None:
    """若同目录或 source_documents 中存在 <stem>.notes.txt，将其作为人工补充说明块注入文档。"""
    if not cleaned.source_path:
        return
    src = Path(cleaned.source_path)
    candidates = [src.with_name(f"{src.stem}.notes.txt")]
    if src.parent.name == "converted_pdfs":
        base_stem = src.stem.rsplit("_", 1)[0] if "_" in src.stem else src.stem
        src_docs = src.parent.parent / "source_documents"
        candidates.extend([src_docs / f"{base_stem}.notes.txt", src_docs / f"{src.stem}.notes.txt"])
    notes_path = next((p for p in candidates if p.is_file()), None)
    if notes_path is None:
        return
    text = notes_path.read_text(encoding="utf-8").strip()
    if not text:
        return
    block_id = f"{cleaned.doc_id}_manual_notes"
    if any(b.block_id == block_id for b in cleaned.layout_blocks):
        return
    next_order = max((b.reading_order for b in cleaned.layout_blocks), default=0) + 1
    page_no = cleaned.pages[0].page_number if cleaned.pages else 1
    cleaned.layout_blocks.append(LayoutBlockRecord(
        block_id=block_id, page_number=page_no, reading_order=next_order,
        page_order=next_order, kind="paragraph", label="manual_notes",
        text=text, engine="manual_notes",
    ))
    if cleaned.pages:
        cleaned.pages[0].block_ids.append(block_id)


def clean_layout_record(record: DocumentRecord, *, options: CleaningOptions | None = None,
                        source_layout: str = "",
                        source_pdf: str | Path | None = None) -> tuple[DocumentRecord, CleaningReport]:
    """清洗已选中的解析布局，返回新副本与审计报告。

    阅读顺序固定沿用所选解析器提供的顺序。
    """
    ensure_supported_parser(record.parser, source=source_layout)
    options = options or CleaningOptions()
    _validate_cleaning_options(options)
    cleaned = record.model_copy(deep=True)
    report = CleaningReport(doc_id=record.doc_id, source_layout=source_layout,
                            source_parser=record.parser)
    _normalize_document_title(cleaned, report)
    _demote_cad_noise_headings(cleaned, report)
    removals, review_candidates = _detect_repeated_furniture(cleaned, options)
    cad_removals = _detect_cad_title_block_furniture(cleaned)
    if cad_removals:
        removals.update(cad_removals)
        review_candidates = [
            candidate for candidate in review_candidates
            if candidate.get("block_id") not in cad_removals
        ]
    report.review_candidates = review_candidates
    _normalize_layout_blocks(cleaned, report, removals)
    _normalize_block_bboxes(cleaned, report)
    _normalize_table_text(cleaned, report)
    _normalize_figure_captions(cleaned, report)
    _reorder_cleaned_layout(cleaned)
    source_pdf_path = Path(source_pdf).expanduser() if source_pdf is not None else None
    _apply_reviewed_table_cell_corrections(
        cleaned, report, options.manual_table_cell_corrections, source_pdf_path)
    _append_sidecar_notes(cleaned)
    _rebuild_cleaned_views(cleaned, options, report, source_pdf_path)
    cleaned.warnings.extend(report.warnings)
    return cleaned, report
