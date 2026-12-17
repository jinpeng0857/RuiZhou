"""API 响应装配、引用/图片筛选、错误信封与 SSE 格式化辅助函数。"""
from __future__ import annotations

import json
from pathlib import PureWindowsPath
from typing import Any

from fastapi import HTTPException

from qy_rag.schemas.api import (
    AnswerCitation,
    AnswerDraft,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceImage,
)
from qy_rag.storage.asset_manifest import source_pdf_name

PUBLIC_SOURCE_CHUNK_FIELDS = (
    "chunk_id", "chunk_index", "doc_id", "page_numbers", "source_refs",
    "source_spans", "source_table_ids", "table_id", "cell_provenance",
    "table_row_indices", "table_part_index", "row_image_refs", "block_ids",
    "cell_ids", "figure_ids", "asset_ref", "bboxes", "source_unit_ids",
    "heading_path", "figure_title", "source_pdf_name", "element_type",
    "image_text", "duplicate_group_id", "duplicate_sources",
    "page_equivalence_groups",
)
PUBLIC_SEARCH_CITATION_FIELDS = frozenset({
    "n", "doc_id", "source", "parent_id", "matched_chunk_id", "page_numbers",
    "source_chunks", "source_pdf_name", "section_path", "quote",
})
PUBLIC_SEARCH_IMAGE_FIELDS = frozenset({
    "evidence_rank", "doc_id", "asset_ref", "display_ref", "original_url",
    "display_url", "page_no", "figure_id", "figure_title", "source_pdf_name",
})


def _bad_gateway(error: str, message: str) -> HTTPException:
    return HTTPException(status_code=502, detail={"error": error, "message": message})


def _selected_citations(draft: AnswerDraft, evidence: EvidenceBundle) -> list[EvidenceCitation]:
    """Validate answer citation markers and select cited source pages."""
    from qy_rag.agent.graph import extract_citation_numbers, usable_answer_citation_numbers

    usable_numbers = usable_answer_citation_numbers(evidence)
    citations_by_number = {item.n: item for item in evidence.citations if item.n in usable_numbers}
    if len(set(draft.citation_numbers)) != len(draft.citation_numbers):
        raise _bad_gateway("invalid_answer_citations", "The answer backend returned duplicate citation numbers")
    answer_markers = extract_citation_numbers(draft.answer)
    if not answer_markers:
        raise _bad_gateway("invalid_answer_citations", "Substantive answers must include at least one citation")
    if any(marker not in citations_by_number for marker in answer_markers):
        raise _bad_gateway("invalid_answer_citations", "The answer backend cited evidence without a valid source page")
    if answer_markers != draft.citation_numbers:
        raise _bad_gateway("invalid_answer_citations", "Citation numbers must match first appearance order in the answer")
    return [citations_by_number[marker] for marker in answer_markers]


DEFAULT_MAX_SELECTED_IMAGES = 3


def _selected_images(
    draft: AnswerDraft,
    evidence: EvidenceBundle,
    citations: list[EvidenceCitation] | None = None,
    *,
    max_images: int | None = DEFAULT_MAX_SELECTED_IMAGES,
) -> list[EvidenceImage]:
    """按正文引用顺序返回正式关联的全部图片，合并同一实例的引用编号。"""
    from qy_rag.agent.graph import associated_images_for_citation

    windows_by_rank = {window.rank: window for window in evidence.evidence_windows}
    selected_by_identity: dict[tuple, EvidenceImage] = {}
    per_citation_identities: list[list[tuple]] = []
    for citation in (citations if citations is not None else _selected_citations(draft, evidence)):
        window = windows_by_rank[citation.n]
        cit_ids: list[tuple] = []
        for image in associated_images_for_citation(citation, window):
            identity = (image.doc_id, image.source_pdf_sha256, image.asset_ref,
                        getattr(image, "asset_id", None) or image.figure_id, image.page_no)
            selected = selected_by_identity.get(identity)
            if selected is None:
                selected_by_identity[identity] = image.model_copy(update={
                    "evidence_rank": citation.n, "evidence_ranks": [citation.n],
                })
                cit_ids.append(identity)
            elif citation.n not in selected.evidence_ranks:
                selected.evidence_ranks.append(citation.n)
        if cit_ids:
            per_citation_identities.append(cit_ids)
    # 跨引用轮询排序，避免单个多图窗口占满 max_images 配额而截断后续引用的整页原图
    ordered_images: list[EvidenceImage] = []
    round_idx = 0
    while True:
        added = False
        for cit_ids in per_citation_identities:
            if round_idx < len(cit_ids):
                ordered_images.append(selected_by_identity[cit_ids[round_idx]])
                added = True
        if not added:
            break
        round_idx += 1
    from qy_rag.retrieval.retriever import filter_page_render_images

    filtered = filter_page_render_images(ordered_images)
    if max_images is not None and max_images >= 0:
        return filtered[:max_images]
    return filtered


def _fallback_source_name(*values: object) -> str | None:
    """对非 PDF 来源（如 .md Wiki / .xlsx）提取可读文件名。"""
    for value in values:
        if isinstance(value, str) and value.strip():
            name = PureWindowsPath(value.strip()).name
            if name:
                return name
    return None


def _readable_citations(citations: list[EvidenceCitation]) -> list[AnswerCitation]:
    """构造只包含可核对文档位置的问答来源。"""
    from qy_rag.agent.graph import extract_real_section_path, matched_source_record

    readable = []
    for citation in citations:
        source = matched_source_record(citation) or {}
        pdf_name = (
            source_pdf_name(source.get("source_path"))
            or source_pdf_name(citation.source)
            or source_pdf_name(source.get("source_pdf_name"))
            or _fallback_source_name(source.get("source_path"), citation.source, source.get("source_pdf_name"))
        )
        readable.append(AnswerCitation(
            n=citation.n,
            source_pdf_name=pdf_name,
            page_numbers=citation.page_numbers,
            section_path=extract_real_section_path(source, pdf_name=pdf_name),
        ))
    return readable


def _public_source_chunk(source: dict[str, Any]) -> dict[str, Any]:
    """Project source lineage to documented fields and keep only the PDF basename."""
    public_source = {
        field: source[field]
        for field in PUBLIC_SOURCE_CHUNK_FIELDS
        if field in source
    }
    public_source.pop("source_pdf_name", None)
    pdf_name = (
        source_pdf_name(source.get("source_pdf_name"))
        or source_pdf_name(source.get("source_path"))
        or source_pdf_name(source.get("source"))
    )
    if pdf_name:
        public_source["source_pdf_name"] = pdf_name
    return public_source


def _public_search_image(image: EvidenceImage) -> dict[str, Any]:
    """Serialize declared search image fields and normalize the source filename."""
    public_image = image.model_dump(include=PUBLIC_SEARCH_IMAGE_FIELDS)
    pdf_name = source_pdf_name(image.source_pdf_name)
    if pdf_name:
        public_image["source_pdf_name"] = pdf_name
    else:
        public_image.pop("source_pdf_name", None)
    return public_image


def _public_search_response(evidence: EvidenceBundle) -> dict[str, Any]:
    """Serialize search evidence with the public source-field allowlist."""
    citations = []
    for citation in evidence.citations:
        source_chunks = [_public_source_chunk(source) for source in citation.source_chunks]
        pdf_name = next(
            (source["source_pdf_name"] for source in source_chunks
             if source.get("source_pdf_name")),
            source_pdf_name(citation.source),
        )
        citation_data = citation.model_dump(include=PUBLIC_SEARCH_CITATION_FIELDS)
        citation_data.update(
            source=pdf_name,
            source_pdf_name=pdf_name,
            source_chunks=source_chunks,
        )
        citations.append(citation_data)
    return {
        "evidence_windows": [
            {
                **window.model_dump(exclude={"images"}),
                "images": [_public_search_image(image) for image in window.images],
            }
            for window in evidence.evidence_windows
        ],
        "citations": citations,
    }


def _snapshot_text_piece(value: object) -> str:
    """从快照条目（字符串或含 content 的字典）中提取纯文本。"""
    if isinstance(value, dict):
        return str(value.get("content") or "").strip()
    if isinstance(value, str):
        return value.strip()
    return ""


def _format_evidence_snapshot_contexts(snapshot: dict[str, Any]) -> list[str]:
    """将与 LLM 输入一致的证据快照格式化为带 [citation_number] 编号与来源头的评测文本列表。"""
    cit_by_n = {
        c.get("n"): c
        for c in (snapshot.get("citations") or [])
        if isinstance(c, dict) and c.get("n") is not None
    }
    contexts: list[str] = []
    for idx, entry in enumerate(snapshot.get("evidence_windows") or [], 1):
        if not isinstance(entry, dict):
            continue
        number = entry.get("citation_number") or entry.get("rank") or idx
        quoteable = _snapshot_text_piece(entry.get("quoteable_source"))
        bg_parts = [
            text
            for item in (entry.get("background_context") or [])
            if (text := _snapshot_text_piece(item))
        ]
        parts: list[str] = []
        if quoteable:
            parts.append(quoteable)
        if bg_parts:
            parts.append("[背景上下文]\n" + "\n".join(bg_parts))
        if not parts:
            image_titles = [
                str(img.get("figure_title") or img.get("asset_ref") or "").strip()
                for img in (entry.get("images") or [])
                if isinstance(img, dict)
            ]
            image_titles = [t for t in image_titles if t]
            if not image_titles:
                continue
            parts.append("[关联图片] " + "；".join(image_titles))
        cit = cit_by_n.get(number) or {}
        title = cit.get("source_pdf_name") or ""
        pages = cit.get("page_numbers") or []
        page_text = f" 第 {', '.join(str(p) for p in pages)} 页" if pages else ""
        header = f"[{number}] 《{title}》{page_text}".strip() if title else f"[{number}]"
        contexts.append(f"{header}\n" + "\n\n".join(parts))
    return contexts


def _retrieval_unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail={
        "error": "evidence_unavailable",
        "message": "The retrieval backend is unavailable",
    })


def _format_sse(event: str, payload: dict[str, Any]) -> str:
    """Format one Server-Sent Event frame with JSON data."""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _error_payload_from_http(exc: HTTPException) -> dict[str, Any]:
    """Convert an HTTPException into a structured SSE error payload."""
    detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
    payload: dict[str, Any] = {
        "status": exc.status_code,
        "error": detail.get("error", "request_failed"),
        "message": detail.get("message", "Request failed"),
    }
    for key in ("upstream_status_code", "upstream_error_type"):
        if key in detail:
            payload[key] = detail[key]
    return payload
