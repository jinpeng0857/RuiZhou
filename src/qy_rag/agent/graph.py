"""Build retrieval and answer workflows over shared evidence contracts."""
from __future__ import annotations
from collections.abc import Mapping
from pathlib import PureWindowsPath
import re
from typing import Any, Callable, TypedDict

from qy_rag.schemas.api import AnswerDraft, EvidenceBundle, EvidenceCitation, EvidenceImage, EvidenceWindow
from qy_rag.schemas.retrieval import MAX_SEARCH_TOP_K

_CITATION_MARKER_PATTERN = re.compile(r"\[([1-9][0-9]*)\]")
_THINK_BLOCK_PATTERN = re.compile(r"^\s*<think>.*?</think>\s*", flags=re.DOTALL | re.IGNORECASE)
_ABSTENTION_CUE_PATTERN = re.compile(
    r"(?:无法从.*确认|无法确认|无法回答|未包含|未提供|没有包含|没有提供|没有找到.*(?:相关|对应)|"
    r"暂无.*(?:相关|对应)|并未(?:包含|提供|提及|记载|说明|涉及)|"
    r"(?:资料|手册|文档|证据)中?(?:没有|未)(?:包含|提供|提及|记载|说明|涉及)|无相关(?:资料|信息|说明|记载))"
)
_SUBSTANTIVE_LIST_OR_TABLE_PATTERN = re.compile(r"(?m)^\s*(?:\d+[\.、]|步骤[一二三四五六七八九十\d]|\|[^|\n]+\|)")
_UNIT_GROUPS: tuple[tuple[str, ...], ...] = (
    ("mm", "毫米"),
    ("cm", "厘米"),
    ("μm", "um", "微米"),
    ("bar",),
    ("mpa",),
    ("kpa",),
    ("kv",),
    ("mv",),
    ("v", "伏", "伏特"),
    ("ma",),
    ("kw",),
    ("hz",),
    ("khz",),
    ("mhz",),
    ("℃", "°c"),
    ("%", "％"),
    ("rpm", "r/min"),
    ("n·m", "nm"),
    ("kg", "千克", "公斤"),
    ("ms", "毫秒"),
)
_UNIT_SYNONYMS: dict[str, tuple[str, ...]] = {
    alias: group for group in _UNIT_GROUPS for alias in group
}
_NUMERIC_UNIT_PATTERN = re.compile(
    r"(?<![A-Za-z0-9.\-])(\d+(?:\.\d+)?)\s*"
    r"(mm|cm|μm|um|毫米|厘米|微米|bar|MPa|kPa|kV|mV|V|伏特|伏|mA|kW|kHz|MHz|Hz|℃|°C|%|％|rpm|r/min|N·m|Nm|kg|千克|公斤|ms|毫秒)"
    r"(?![A-Za-z0-9])",
    flags=re.IGNORECASE,
)
INSUFFICIENT_EVIDENCE_ANSWER = "无法从当前检索到的可引用资料中确认这个问题。"


def _normalized_stem(name: str | None) -> str:
    """提取文件名主干并小写归一化，用于识别由文件名派生的占位标题。"""
    if not isinstance(name, str) or not name.strip():
        return ""
    stem = PureWindowsPath(name.strip()).stem
    stem = re.sub(r"_(?:jpe?g|png|bmp|webp|tiff?|svg|pdf)$", "", stem, flags=re.IGNORECASE)
    return stem.strip().casefold()


def extract_document_title(source: Mapping[str, Any]) -> str | None:
    """提取文档标题：优先使用显式 document_title，其次在 __document__ 级回退到首个 heading_path。"""
    explicit = source.get("document_title")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if source.get("section_id") == "__document__":
        for item in source.get("heading_path") or ():
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


def extract_real_section_path(
    source: Mapping[str, Any],
    *,
    pdf_name: str | None = None,
) -> list[str]:
    """提取原文真实章节路径，禁止将 __document__ 占位或文件名派生的 heading_path 当作章节。"""
    explicit = source.get("section_path")
    if isinstance(explicit, (list, tuple)):
        cleaned = [item.strip() for item in explicit if isinstance(item, str) and item.strip()]
        if cleaned:
            return cleaned
    if source.get("section_id") == "__document__":
        return []
    headings = [
        item.strip()
        for item in (source.get("heading_path") or ())
        if isinstance(item, str) and item.strip()
    ]
    if not headings:
        return []
    if len(headings) == 1:
        sole = headings[0].casefold()
        candidates = {
            _normalized_stem(pdf_name),
            _normalized_stem(source.get("source_pdf_name")),
            _normalized_stem(source.get("source_path")),
        }
        doc_title = source.get("document_title")
        if isinstance(doc_title, str) and doc_title.strip():
            candidates.add(doc_title.strip().casefold())
        candidates.discard("")
        if sole in candidates or _normalized_stem(headings[0]) in candidates:
            return []
    return headings


def _is_full_abstention_text(text: str) -> bool:
    """判断正文是否属于整题拒答（而非已作答后补充指出缺项）。"""
    stripped = _CITATION_MARKER_PATTERN.sub("", text).strip()
    if not stripped or not _ABSTENTION_CUE_PATTERN.search(stripped):
        return False
    if _SUBSTANTIVE_LIST_OR_TABLE_PATTERN.search(stripped):
        return False
    first_sentence = re.split(r"[。！？!\n]", stripped, maxsplit=1)[0]
    if _ABSTENTION_CUE_PATTERN.search(first_sentence) and len(stripped) <= 300:
        return True
    return len(stripped) <= 120


def _sanitize_unverified_numeric_units(
    text: str,
    evidence_texts: list[str] | None,
) -> tuple[str, bool]:
    """若回答为原文无单位的数字自行补写了单位，则还原为裸数字并注明原文未给单位。"""
    if not evidence_texts:
        return text, False
    evidence_joined = "\n".join(t for t in evidence_texts if t)
    if not evidence_joined:
        return text, False

    changed = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal changed
        num, unit = match.group(1), match.group(2)
        synonyms = _UNIT_SYNONYMS.get(unit.lower(), (unit,))
        unit_alt = "|".join(re.escape(item) for item in synonyms)
        num_re = re.escape(num)
        if re.search(rf"(?<![0-9.]){num_re}\s*(?:{unit_alt})(?![A-Za-z0-9])", evidence_joined, flags=re.IGNORECASE):
            return match.group(0)
        if re.search(rf"(?<![0-9.]){num_re}(?![0-9.])", evidence_joined):
            changed = True
            return f"{num}（原文未注明单位）"
        return match.group(0)

    sanitized = _NUMERIC_UNIT_PATTERN.sub(_replace, text)
    return sanitized, changed


def extract_citation_numbers(text: str, *, max_top_k: int = MAX_SEARCH_TOP_K) -> list[int]:
    """从文本中按首次出现顺序提取有效引用编号（1..max_top_k），忽略 [0] 等非引用方括号数字。"""
    max_digits = len(str(max_top_k))
    numbers: list[int] = []
    seen: set[int] = set()
    for raw in _CITATION_MARKER_PATTERN.findall(text):
        if len(raw) > max_digits:
            continue
        number = int(raw)
        if 1 <= number <= max_top_k and number not in seen:
            seen.add(number)
            numbers.append(number)
    return numbers


def finalize_markdown_draft(
    raw_text: str,
    evidence: EvidenceBundle,
    *,
    max_top_k: int = MAX_SEARCH_TOP_K,
    allowed_citation_numbers: set[int] | None = None,
    evidence_texts: list[str] | None = None,
) -> tuple[AnswerDraft, bool]:
    """将模型原始 Markdown 文本确定性校验为 AnswerDraft，严格限制可见引用、修正整题拒答与未证单位。"""
    cleaned = _THINK_BLOCK_PATTERN.sub("", raw_text).strip()
    if not cleaned or cleaned.lower().startswith("<think>"):
        raise ValueError("The model returned empty answer text")
    cleaned.encode("utf-8")

    usable_numbers = usable_answer_citation_numbers(evidence)
    if allowed_citation_numbers is not None:
        usable_numbers = usable_numbers.intersection(allowed_citation_numbers)
    extracted = extract_citation_numbers(cleaned, max_top_k=max_top_k)
    valid_numbers = [number for number in extracted if number in usable_numbers]
    invalid_numbers = {number for number in extracted if number not in usable_numbers}

    was_sanitized = False
    final_text = cleaned
    if invalid_numbers:
        max_digits = len(str(max_top_k))

        def _strip_invalid(match: re.Match[str]) -> str:
            raw = match.group(1)
            if len(raw) <= max_digits and int(raw) in invalid_numbers:
                return ""
            return match.group(0)

        final_text = _CITATION_MARKER_PATTERN.sub(_strip_invalid, final_text).strip()
        was_sanitized = final_text != cleaned

    if _is_full_abstention_text(final_text):
        stripped = re.sub(r"\[\d+\]", "", final_text).strip()
        final_text = stripped or INSUFFICIENT_EVIDENCE_ANSWER
        return (
            AnswerDraft(status="insufficient_evidence", answer=final_text, citation_numbers=[]),
            True,
        )

    final_text, unit_sanitized = _sanitize_unverified_numeric_units(final_text, evidence_texts)
    was_sanitized = was_sanitized or unit_sanitized

    if valid_numbers:
        if not final_text:
            raise ValueError("The model returned no substantive answer text")
        return (
            AnswerDraft(status="answered", answer=final_text, citation_numbers=valid_numbers),
            was_sanitized,
        )

    if re.search(r"\[\d+\]", final_text):
        stripped = re.sub(r"\[\d+\]", "", final_text).strip()
        final_text = stripped or INSUFFICIENT_EVIDENCE_ANSWER
        was_sanitized = True
    elif not final_text:
        final_text = INSUFFICIENT_EVIDENCE_ANSWER
        was_sanitized = True

    return (
        AnswerDraft(status="insufficient_evidence", answer=final_text, citation_numbers=[]),
        was_sanitized,
    )


class RetrievalState(TypedDict, total=False):
    """State returned by retrieval; it contains evidence, not a drafted answer."""

    question: str
    active_release_snapshot: tuple[tuple[str, str | tuple[str, str | None]], ...]
    evidence_windows: list[Any]


class AnswerState(TypedDict, total=False):
    """Input and output contract for an answerer that consumes a shared evidence bundle."""

    question: str
    evidence: EvidenceBundle
    answer: AnswerDraft


class _FunctionWorkflow:
    """轻量纯 Python 工作流封装，保留 .invoke(state) 契约而不依赖 LangGraph。"""

    def __init__(self, handler: Callable[[dict[str, Any]], dict[str, Any]]):
        self._handler = handler

    def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
        return {**state, **self._handler(state)}


def build_retrieval_graph(retriever):
    """Build a retrieval-only workflow that returns evidence windows."""
    def retrieve_node(state: RetrievalState) -> dict:
        question = state.get("question", "").strip()
        if not question:
            raise ValueError("question is required")
        active_release_snapshot = state.get("active_release_snapshot")
        if active_release_snapshot is None:
            evidence_windows = retriever.invoke(question)
        elif not active_release_snapshot:
            raise ValueError("active release snapshot is required")
        else:
            evidence_windows = retriever.invoke(
                question, active_release_ids=dict(active_release_snapshot))
        return {"evidence_windows": evidence_windows}

    return _FunctionWorkflow(retrieve_node)


def build_answer_graph(answerer: Callable[[str, EvidenceBundle], AnswerDraft]):
    """Build a conditional answer workflow over the shared evidence bundle."""
    def answer_node(state: AnswerState) -> dict:
        question = state.get("question", "").strip()
        evidence = state.get("evidence")
        draft = prepare_answer(question, evidence)
        if draft is None:
            draft = AnswerDraft.model_validate(answerer(question, evidence))
        return {"answer": draft}

    return _FunctionWorkflow(answer_node)


def prepare_answer(
    question: str,
    evidence: EvidenceBundle | None,
    *,
    min_score: float | None = None,
    scores_by_rank: Mapping[int, float] | None = None,
) -> AnswerDraft | None:
    """同步验证内部证据；证据为空、无可引用来源或全部未过及格线时短路拒答，严禁调用 LLM。"""
    if not question.strip():
        raise ValueError("question is required")
    if evidence is None:
        raise ValueError("evidence is required")
    usable = usable_answer_citation_numbers(evidence)
    if min_score is not None and scores_by_rank:
        usable = {
            rank for rank in usable
            if rank not in scores_by_rank or scores_by_rank[rank] >= min_score
        }
    if usable:
        return None
    return AnswerDraft(
        status="insufficient_evidence",
        answer=INSUFFICIENT_EVIDENCE_ANSWER,
        citation_numbers=[],
    )


def usable_answer_citation_numbers(evidence: EvidenceBundle) -> set[int]:
    """Return citation numbers whose matched source has answerable text or images."""
    sources_by_number = {source.citation_number: source for source in evidence._answer_sources}
    windows_by_rank = {window.rank: window for window in evidence.evidence_windows}
    usable_numbers = set()
    for citation in evidence.citations:
        window = windows_by_rank.get(citation.n)
        if window is None or window.matched_chunk_id != citation.matched_chunk_id:
            continue
        source_record = matched_source_record(citation)
        if not source_record:
            continue
        projection = sources_by_number.get(citation.n)
        has_matched_text = bool(
            projection
            and projection.source_id == citation.matched_chunk_id
            and projection.doc_id == citation.doc_id
            and projection.release_id == source_record.get("release_id")
            and projection.page_numbers == citation.page_numbers
            and projection.quoteable_text.strip()
        )
        has_associated_image = bool(window and associated_images_for_citation(citation, window))
        if has_matched_text or has_associated_image:
            usable_numbers.add(citation.n)
    return usable_numbers


def associated_images_for_citation(
    citation: EvidenceCitation,
    window: EvidenceWindow,
) -> list[EvidenceImage]:
    """按可引用来源关系返回图片，允许保留真实物理页的跨页绑定。"""
    source = matched_source_record(citation)
    if window.rank != citation.n or source is None:
        return []
    from qy_rag.retrieval.retriever import image_matches_source, quoteable_sources

    sources = quoteable_sources(source, citation.source_chunks)
    return [image for image in window.images
            if image.evidence_rank == citation.n and image.doc_id == citation.doc_id
            and image.source_pdf_sha256 in (None, source["release_id"])
            and any(image_matches_source(image, item) for item in sources)]


def matched_source_record(citation: EvidenceCitation) -> dict[str, Any] | None:
    if not citation.doc_id or not citation.page_numbers or not citation.matched_chunk_id:
        return None
    return next((source for source in citation.source_chunks
                 if source.get("chunk_id") == citation.matched_chunk_id
                 and source.get("doc_id") == citation.doc_id
                 and source.get("release_id")
                 and source.get("page_numbers") == citation.page_numbers), None)


def citations_for_windows(evidence_windows: list[Any]) -> list[dict[str, Any]]:
    """Build citations from matched child sources rather than parent-wide metadata."""
    citations = []
    for rank, window in enumerate(evidence_windows, start=1):
        metadata = window.metadata
        matched = metadata.get("matched_source") or _find_matched_source(metadata)
        citations.append({
            "n": rank,
            "doc_id": matched.get("doc_id") or metadata.get("doc_id"),
            "source": matched.get("source") or matched.get("source_path"),
            "parent_id": metadata.get("parent_id"),
            "matched_chunk_id": metadata.get("matched_chunk_id"),
            "page_numbers": matched.get("page_numbers", []),
            "source_chunks": metadata.get("quoteable_sources", [matched] if matched else []),
        })
    return citations


def _find_matched_source(metadata: dict[str, Any]) -> dict[str, Any]:
    matched_id = metadata.get("matched_chunk_id")
    if not matched_id:
        return {}
    matches = [source for source in metadata.get("source_chunks", [])
               if source.get("chunk_id") == matched_id
               and source.get("doc_id") == metadata.get("doc_id")
               and source.get("release_id") == metadata.get("release_id")]
    return matches[0] if len(matches) == 1 else {}
