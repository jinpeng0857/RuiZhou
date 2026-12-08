"""按模式无关的标准证据契约对检索结果评分（不区分 Dense / Hybrid）。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from qy_rag.retrieval.active_releases import IndexScopeValue
from qy_rag.retrieval.retriever import EvidenceRetriever
from evaluation.answer_quality.assets import canonical_image_asset_path
from evaluation.schemas.answer_quality_evaluation import (
    AnswerQualityGold,
    AnswerQualityQuestion,
    RatioMetric,
    RetrievalBaselineReport,
    RetrievalEvidence,
    RetrievalFalseNegative,
    RetrievalFalsePositive,
    RetrievalGoldAnchor,
    RetrievalQuestionEvidence,
    RetrievalQuestionScore,
    RetrievalRunMetadata,
    RetrievalRunSettings,
    RetrievalSummary,
)
from qy_rag.schemas.deduplication import PageEquivalenceGroup
from qy_rag.schemas.document import DocumentRecord
from qy_rag.ingestion.duplicate_pages import detect_duplicate_page_groups

_LIMITATION = (
    "本报告按模式无关的标准化证据包（parent_id、doc_id+物理页码、显式关联图片）评估检索质量，"
    "锁定相同父块 top-k，返回已绑定来源的全部有效图片；"
    "页面像素完全一致时按最小物理页码作为等价组代表；"
    "图片资产按同页已登记 pymupdf_page 整页渲染与 pages/page_NNNN.png 等价匹配，"
    "未登记整页渲染的手册页保留其局部步骤图或表格单元格图。未运行答案生成或语义裁判。"
)


@dataclass(frozen=True)
class _CollectionQuery:
    question_evidence: list[RetrievalQuestionEvidence]
    embedding_dimension: int
    collection_points: int
    active_point_count: int
    active_release_count: int
    active_release_sha256: str


def _gold_page_equivalence_groups(
    gold: AnswerQualityGold,
    data_dir: Path,
) -> list[PageEquivalenceGroup]:
    doc_ids = {citation.doc_id for question in gold.questions for citation in question.citations}
    groups = []
    for doc_id in sorted(doc_ids):
        layout_path = data_dir / "interim" / f"{doc_id}_layout.json"
        if not layout_path.is_file():
            continue
        document = DocumentRecord.model_validate_json(layout_path.read_text(encoding="utf-8"))
        if document.doc_id != doc_id:
            raise ValueError(f"layout doc_id does not match file name: {layout_path}")
        groups.extend(detect_duplicate_page_groups(document, data_dir=data_dir))
    return groups


def _active_release_digest(active_release_ids: Mapping[str, IndexScopeValue]) -> str:
    payload = json.dumps(sorted(active_release_ids.items()), separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _run_metadata(
    settings: RetrievalRunSettings,
    model_path: Path,
    config_path: Path,
    collection_query: _CollectionQuery,
    started_at: str,
    page_equivalence_groups: list[PageEquivalenceGroup],
    *,
    retriever: EvidenceRetriever,
) -> RetrievalRunMetadata:
    """从本次实际检索器导出模型、融合与重排参数。"""
    model_config_sha256 = _sha256(config_path)
    return RetrievalRunMetadata(
        model_name="BAAI/bge-m3",
        model_path=str(model_path),
        model_config_sha256=f"sha256:{model_config_sha256}",
        embedding_dimension=collection_query.embedding_dimension,
        device=settings.device,
        retrieval_mode=settings.retrieval_mode,
        qdrant_url=_safe_endpoint(settings.qdrant_url),
        collection=settings.collection,
        collection_points=collection_query.collection_points,
        active_point_count=collection_query.active_point_count,
        active_release_count=collection_query.active_release_count,
        active_release_sha256=collection_query.active_release_sha256,
        top_k=settings.top_k,
        reranker_model_path=str(retriever.reranker.model_path) if retriever.reranker else None,
        dense_weight=retriever.dense_weight if settings.retrieval_mode == "hybrid" else None,
        sparse_weight=retriever.sparse_weight if settings.retrieval_mode == "hybrid" else None,
        min_rerank_score=retriever.min_rerank_score if retriever.reranker else None,
        rerank_relative_ratio=retriever.rerank_relative_ratio if retriever.reranker else None,
        page_equivalence_groups=page_equivalence_groups,
        started_at=started_at,
    )


def score_retrieval_evidence(
    gold: AnswerQualityGold,
    question_evidence: list[RetrievalQuestionEvidence],
    metadata: RetrievalRunMetadata,
    gold_path: Path,
    *,
    page_equivalence_groups: list[PageEquivalenceGroup] | None = None,
    asset_aliases: Mapping[str, str] | None = None,
    alias_records: list[dict[str, object]] | None = None,
) -> RetrievalBaselineReport:
    """按 Gold 的精确来源页锚点评价已获得的 top-k 检索结果。"""
    evidence_by_id = {item.question_id: item.evidence for item in question_evidence}
    expected_ids = {question.id for question in gold.questions}
    if len(evidence_by_id) != len(question_evidence) or set(evidence_by_id) != expected_ids:
        raise ValueError("retrieval question IDs must match Gold exactly and be unique")
    selected_page_groups = page_equivalence_groups
    if selected_page_groups is None:
        selected_page_groups = metadata.page_equivalence_groups
    elif selected_page_groups != metadata.page_equivalence_groups:
        metadata = metadata.model_copy(update={"page_equivalence_groups": selected_page_groups})
    if alias_records is not None:
        metadata = metadata.model_copy(update={"whole_page_asset_aliases": alias_records})
    question_scores = [
        _score_question(
            question, evidence_by_id[question.id], selected_page_groups,
            asset_aliases=asset_aliases,
        )
        for question in gold.questions
    ]
    summary = _summarize(question_scores, gold.questions, asset_aliases)
    false_negatives, false_positives = _anchor_differences(
        question_scores, selected_page_groups)
    return RetrievalBaselineReport(
        benchmark_id=gold.benchmark_id,
        benchmark_version=gold.version,
        gold_sha256=_sha256(gold_path),
        report_type="retrieval_only",
        limitation=_LIMITATION,
        metadata=metadata,
        summary=summary,
        questions=question_scores,
        false_negatives=false_negatives,
        false_positives=false_positives,
    )


def _score_question(
    question: AnswerQualityQuestion,
    evidence: list[RetrievalEvidence],
    page_equivalence_groups: list[PageEquivalenceGroup],
    *,
    asset_aliases: Mapping[str, str] | None = None,
) -> RetrievalQuestionScore:
    gold_anchors = _gold_anchors(question, page_equivalence_groups)
    gold_keys = {(anchor.doc_id, anchor.page_no) for anchor in gold_anchors}
    retrieved_anchors = _retrieved_anchor_keys(evidence, page_equivalence_groups)
    matched = gold_keys & retrieved_anchors
    first_hit_rank = min(
        (hit.rank for hit in evidence
         if any((hit.doc_id, _canonical_page(hit.doc_id, page, page_equivalence_groups)) in gold_keys
                for page in hit.page_numbers)),
        default=None,
    )
    reciprocal_rank = 1 / first_hit_rank if first_hit_rank else 0.0
    expected_images = _expected_image_assets(question, asset_aliases)
    retrieved_images = {path for hit in evidence for reference in hit.asset_references
                        if (path := canonical_image_asset_path(reference, asset_aliases)) is not None}
    matched_images = expected_images & retrieved_images
    return RetrievalQuestionScore(
        question_id=question.id,
        question=question.question,
        gold_anchors=gold_anchors,
        gold_anchor_count=len(gold_keys),
        retrieved_anchor_count=len(retrieved_anchors),
        matched_anchor_count=len(matched),
        hit_at_k=bool(matched),
        reciprocal_rank=reciprocal_rank,
        anchor_precision=_ratio(len(matched), len(retrieved_anchors)),
        anchor_recall=_ratio(len(matched), len(gold_anchors)),
        expected_image_asset_count=len(expected_images),
        matched_image_asset_count=len(matched_images),
        image_asset_recall=_ratio(len(matched_images), len(expected_images)),
        evidence=evidence,
    )


def _expected_image_assets(
    question: AnswerQualityQuestion,
    asset_aliases: Mapping[str, str] | None = None,
) -> set[str]:
    return {
        path for asset in question.expected_assets
        if (path := canonical_image_asset_path(asset.path, asset_aliases)) is not None
    }


def _gold_anchors(
    question: AnswerQualityQuestion,
    page_equivalence_groups: list[PageEquivalenceGroup],
) -> list[RetrievalGoldAnchor]:
    keys = {(citation.doc_id, _canonical_page(citation.doc_id, page, page_equivalence_groups))
            for citation in question.citations for page in citation.pages}
    return [RetrievalGoldAnchor(doc_id=doc_id, page_no=page_no)
            for doc_id, page_no in sorted(keys)]


def _retrieved_anchor_keys(
    evidence: list[RetrievalEvidence],
    page_equivalence_groups: list[PageEquivalenceGroup],
) -> set[tuple[str, int]]:
    return {(hit.doc_id, page) for hit in evidence if hit.doc_id
            for page in (_canonical_page(hit.doc_id, page, page_equivalence_groups)
                         for page in hit.page_numbers)}


def _canonical_page(
    doc_id: str,
    page_no: int,
    page_equivalence_groups: list[PageEquivalenceGroup],
) -> int:
    for group in page_equivalence_groups:
        if group.doc_id == doc_id and page_no in group.page_numbers:
            return group.canonical_page_no
    return page_no


def _anchor_differences(
    scores: list[RetrievalQuestionScore],
    page_equivalence_groups: list[PageEquivalenceGroup],
) -> tuple[list[RetrievalFalseNegative], list[RetrievalFalsePositive]]:
    false_negatives: list[RetrievalFalseNegative] = []
    false_positives: list[RetrievalFalsePositive] = []
    for score in scores:
        gold_keys = {(anchor.doc_id, anchor.page_no) for anchor in score.gold_anchors}
        retrieved_keys = _retrieved_anchor_keys(score.evidence, page_equivalence_groups)
        false_negatives.extend(_false_negative_records(score, gold_keys - retrieved_keys))
        false_positives.extend(_false_positive_records(score, retrieved_keys - gold_keys))
    return false_negatives, false_positives


def _false_negative_records(
    score: RetrievalQuestionScore,
    missing_anchors: set[tuple[str, int]],
) -> list[RetrievalFalseNegative]:
    return [
        RetrievalFalseNegative(
            question_id=score.question_id, question=score.question,
            doc_id=doc_id, page_no=page_no, returned_chunks=score.evidence,
        )
        for doc_id, page_no in sorted(missing_anchors)
    ]


def _false_positive_records(
    score: RetrievalQuestionScore,
    extra_anchors: set[tuple[str, int]],
) -> list[RetrievalFalsePositive]:
    gold_anchors = score.gold_anchors
    return [
        RetrievalFalsePositive(
            question_id=score.question_id, question=score.question,
            doc_id=doc_id, page_no=page_no, gold_anchors=gold_anchors,
            returned_chunks=[
                hit for hit in score.evidence
                if hit.doc_id == doc_id and page_no in hit.page_numbers
            ],
        )
        for doc_id, page_no in sorted(extra_anchors)
    ]


def _summarize(
    scores: list[RetrievalQuestionScore],
    questions: Sequence[AnswerQualityQuestion] = (),
    asset_aliases: Mapping[str, str] | None = None,
) -> RetrievalSummary:
    gold_count = sum(score.gold_anchor_count for score in scores)
    retrieved_count = sum(score.retrieved_anchor_count for score in scores)
    matched_count = sum(score.matched_anchor_count for score in scores)
    expected_image_count = sum(score.expected_image_asset_count for score in scores)
    matched_image_count = sum(score.matched_image_asset_count for score in scores)
    whole_page_targets = set((asset_aliases or {}).values())
    whole_page_expected = 0
    whole_page_matched = 0
    retrieved_image_total = 0
    for question, score in zip(questions, scores):
        expected_images = _expected_image_assets(question, asset_aliases)
        retrieved_images = {
            path for hit in score.evidence for reference in hit.asset_references
            if (path := canonical_image_asset_path(reference, asset_aliases)) is not None
        }
        retrieved_image_total += len(retrieved_images)
        wp_expected = expected_images & whole_page_targets
        whole_page_expected += len(wp_expected)
        whole_page_matched += len(wp_expected & retrieved_images)

    precision = _ratio(matched_count, retrieved_count)
    recall = _ratio(matched_count, gold_count)
    return RetrievalSummary(
        evaluated_questions=len(scores),
        gold_anchor_count=gold_count,
        matched_anchor_count=matched_count,
        retrieved_anchor_count=retrieved_count,
        citation_anchor_hit_rate_at_k=_ratio(sum(score.hit_at_k for score in scores), len(scores)),
        anchor_precision_micro=precision,
        anchor_recall_micro=recall,
        anchor_f1_micro=_f1(matched_count, retrieved_count, gold_count),
        anchor_precision_macro=_macro(scores, "anchor_precision"),
        anchor_recall_macro=_macro(scores, "anchor_recall"),
        mean_reciprocal_rank_at_k=_ratio(
            sum(score.reciprocal_rank for score in scores), len(scores),
        ),
        expected_image_asset_count=expected_image_count,
        matched_image_asset_count=matched_image_count,
        image_asset_hit_rate=_ratio(matched_image_count, expected_image_count),
        whole_page_image_hit_rate=_ratio(whole_page_matched, whole_page_expected),
        retrieved_image_asset_count=retrieved_image_total,
        image_asset_precision=_ratio(matched_image_count, retrieved_image_total),
    )


def _ratio(numerator: float, denominator: float) -> RatioMetric:
    if denominator == 0:
        return RatioMetric(status="no_denominator", numerator=0, denominator=0)
    return RatioMetric(status="available", numerator=numerator, denominator=denominator,
                       value=numerator / denominator)


def _f1(matched: float, retrieved: float, gold: float) -> RatioMetric:
    denominator = retrieved + gold
    if denominator == 0:
        return RatioMetric(status="no_denominator", numerator=0, denominator=0)
    numerator = 2 * matched
    return RatioMetric(status="available", numerator=numerator, denominator=denominator,
                       value=numerator / denominator)


def _macro(scores: list[RetrievalQuestionScore], field: str) -> RatioMetric:
    values = [
        getattr(score, field).value or 0.0
        if getattr(score, field).status == "available" else 0.0
        for score in scores
    ]
    return _ratio(sum(values), len(values))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _safe_endpoint(value: str) -> str:
    parsed = urlsplit(value)
    hostname = parsed.hostname or ""
    if parsed.port:
        hostname = f"{hostname}:{parsed.port}"
    return urlunsplit((parsed.scheme, hostname, parsed.path, "", ""))
