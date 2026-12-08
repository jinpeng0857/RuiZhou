"""Build retrieval and answer workflows over shared evidence contracts."""
from __future__ import annotations
import re
from typing import Any, Callable, TypedDict

from qy_rag.schemas.api import AnswerDraft, EvidenceBundle, EvidenceCitation, EvidenceImage, EvidenceWindow
from qy_rag.schemas.retrieval import MAX_SEARCH_TOP_K

_CITATION_MARKER_PATTERN = re.compile(r"\[([1-9][0-9]*)\]")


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
        if not question:
            raise ValueError("question is required")
        evidence = state.get("evidence")
        if evidence is None:
            raise ValueError("evidence is required")
        if _has_usable_answer_evidence(evidence):
            draft = answerer(question, evidence)
            return {"answer": AnswerDraft.model_validate(draft)}
        return {"answer": AnswerDraft(
            status="insufficient_evidence",
            answer="无法从当前检索到的可引用资料中确认这个问题。",
            citation_numbers=[],
        )}

    return _FunctionWorkflow(answer_node)


def _has_usable_answer_evidence(evidence: EvidenceBundle) -> bool:
    """Require a page-backed matched source with text or an associated image."""
    return bool(usable_answer_citation_numbers(evidence))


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
