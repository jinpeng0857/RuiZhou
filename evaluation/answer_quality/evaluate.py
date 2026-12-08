"""对模型答案的外部裁判标签、引用页码和资产引用计算指标。"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evaluation.answer_quality.assets import (
    build_whole_page_asset_aliases,
    canonical_image_asset_path,
)
from qy_rag.retrieval.active_releases import IndexScopeValue
from evaluation.schemas.answer_quality_evaluation import (
    AnswerPrediction,
    AnswerPredictionSet,
    AnswerQualityEvaluationReport,
    AnswerQualityGold,
    AnswerQuestionScore,
    AnswerQualitySummary,
    RatioMetric,
)

_SCORING_VERSION = "1.0.0"
_FACT_WEIGHT = {"supported": 1.0, "partial": 0.5, "missing": 0.0, "contradicted": 0.0}


@dataclass(frozen=True)
class _FactMetrics:
    supported: int
    partial: int
    missing: int
    contradicted: int
    coverage: RatioMetric
    strict_coverage: RatioMetric
    contradiction_rate: RatioMetric


@dataclass(frozen=True)
class _CitationMetrics:
    precision: RatioMetric
    recall: RatioMetric
    f1: RatioMetric


@dataclass(frozen=True)
class _ClaimMetrics:
    support_rate: RatioMetric
    unsupported_rate: RatioMetric


@dataclass(frozen=True)
class _AssetMetrics:
    precision: RatioMetric
    recall: RatioMetric


def evaluate_answers(
    gold: AnswerQualityGold,
    predictions: AnswerPredictionSet,
    gold_path: Path,
    *,
    data_dir: Path | None = None,
    active_release_ids: Mapping[str, IndexScopeValue] | None = None,
) -> AnswerQualityEvaluationReport:
    """校验题目和逐事实标签覆盖后，计算可复算答案质量指标。"""
    predictions_by_id = _validate_benchmark(gold, predictions)
    asset_aliases, alias_records = build_whole_page_asset_aliases(
        {citation.doc_id for question in gold.questions for citation in question.citations},
        data_dir,
        active_release_ids=active_release_ids,
    )
    questions = [
        _score_question(question, predictions_by_id[question.id], asset_aliases=asset_aliases)
        for question in gold.questions
    ]
    summary = _summarize(gold, questions)
    return AnswerQualityEvaluationReport(
        benchmark_id=gold.benchmark_id,
        benchmark_version=gold.version,
        gold_sha256=_sha256(gold_path),
        run_id=predictions.run_id,
        system_name=predictions.system_name,
        answer_model=predictions.answer_model,
        judgment_method=predictions.judgment_method,
        judgment_model=predictions.judgment_model,
        scoring_version=_SCORING_VERSION,
        overlap_groups=gold.overlap_groups,
        whole_page_asset_aliases=alias_records,
        summary=summary,
        questions=questions,
    )


def _validate_benchmark(
    gold: AnswerQualityGold, predictions: AnswerPredictionSet,
) -> dict[str, AnswerPrediction]:
    if (gold.benchmark_id, gold.version) != (
        predictions.benchmark_id, predictions.benchmark_version,
    ):
        raise ValueError("prediction benchmark_id/version does not match Gold")
    gold_ids = [question.id for question in gold.questions]
    if len(gold_ids) != len(set(gold_ids)):
        raise ValueError("Gold question IDs must be unique")
    predictions_by_id: dict[str, AnswerPrediction] = {}
    for prediction in predictions.predictions:
        if prediction.question_id in predictions_by_id:
            raise ValueError("prediction question IDs must be unique")
        predictions_by_id[prediction.question_id] = prediction
    missing = sorted(set(gold_ids) - set(predictions_by_id))
    extra = sorted(set(predictions_by_id) - set(gold_ids))
    if missing or extra:
        raise ValueError(f"prediction question IDs mismatch: missing={missing}, extra={extra}")
    for question in gold.questions:
        prediction = predictions_by_id[question.id]
        fact_ids = [item.fact_index for item in prediction.fact_judgments]
        expected_fact_ids = list(range(len(question.required_facts)))
        if sorted(fact_ids) != expected_fact_ids:
            raise ValueError(
                f"{question.id} fact_judgments must cover each required fact exactly once"
            )
        claim_ids = [item.claim_index for item in prediction.claim_judgments]
        if len(claim_ids) != len(set(claim_ids)):
            raise ValueError(f"{question.id} claim_index values must be unique")
    return predictions_by_id


def _score_question(
    question,
    prediction,
    *,
    asset_aliases: Mapping[str, str] | None = None,
) -> AnswerQuestionScore:
    facts = _fact_metrics(prediction)
    citations = _citation_metrics(question, prediction)
    claims = _claim_metrics(prediction)
    assets = _asset_metrics(question, prediction, asset_aliases=asset_aliases)
    return AnswerQuestionScore(
        question_id=question.id,
        answer_present=bool(prediction.answer.strip()),
        supported_fact_count=facts.supported,
        partial_fact_count=facts.partial,
        missing_fact_count=facts.missing,
        contradicted_fact_count=facts.contradicted,
        fact_coverage=facts.coverage,
        strict_fact_coverage=facts.strict_coverage,
        contradiction_rate=facts.contradiction_rate,
        gold_page_anchor_precision=citations.precision,
        gold_page_anchor_recall=citations.recall,
        gold_page_anchor_f1=citations.f1,
        claim_support_rate=claims.support_rate,
        unsupported_claim_rate=claims.unsupported_rate,
        asset_reference_precision=assets.precision,
        asset_reference_recall=assets.recall,
    )


def _fact_metrics(prediction) -> _FactMetrics:
    facts = sorted(prediction.fact_judgments, key=lambda judgment: judgment.fact_index)
    counts = {verdict: sum(item.verdict == verdict for item in facts)
              for verdict in _FACT_WEIGHT}
    points = sum(_FACT_WEIGHT[item.verdict] for item in facts)
    denominator = len(facts)
    return _FactMetrics(
        supported=counts["supported"], partial=counts["partial"],
        missing=counts["missing"], contradicted=counts["contradicted"],
        coverage=_ratio(points, denominator),
        strict_coverage=_ratio(counts["supported"], denominator),
        contradiction_rate=_ratio(counts["contradicted"], denominator),
    )


def _citation_metrics(question, prediction) -> _CitationMetrics:
    expected = _gold_anchors(question)
    predicted = _prediction_anchors(prediction)
    matched = len(expected & predicted)
    return _CitationMetrics(
        precision=_ratio(matched, len(predicted)),
        recall=_ratio(matched, len(expected)),
        f1=_f1(matched, len(predicted), len(expected)),
    )


def _claim_metrics(prediction) -> _ClaimMetrics:
    claims = prediction.claim_judgments
    supported = sum(item.verdict == "supported" for item in claims)
    unsupported = sum(item.verdict in {"unsupported", "contradicted"} for item in claims)
    return _ClaimMetrics(
        support_rate=_optional_ratio(supported, len(claims)),
        unsupported_rate=_optional_ratio(unsupported, len(claims)),
    )


def _asset_metrics(
    question,
    prediction,
    *,
    asset_aliases: Mapping[str, str] | None = None,
) -> _AssetMetrics:
    expected = {path for asset in question.expected_assets
                if (path := canonical_image_asset_path(asset.path, asset_aliases)) is not None}
    predicted = {path for reference in prediction.asset_references
                 if (path := canonical_image_asset_path(reference, asset_aliases)) is not None}
    matched = len(expected & predicted)
    return _AssetMetrics(
        precision=_ratio(matched, len(predicted)),
        recall=_ratio(matched, len(expected)),
    )


def _summarize(gold: AnswerQualityGold, scores: list[AnswerQuestionScore]) -> AnswerQualitySummary:
    fact_count = sum(len(question.required_facts) for question in gold.questions)
    return AnswerQualitySummary(
        evaluated_questions=len(scores),
        independent_question_units=_independent_unit_count(gold, scores),
        required_fact_count=fact_count,
        answered_questions=_ratio(sum(score.answer_present for score in scores), len(scores)),
        fact_coverage_micro=_ratio(
            sum(score.fact_coverage.numerator or 0 for score in scores), fact_count,
        ),
        strict_fact_coverage_micro=_ratio(
            sum(score.supported_fact_count for score in scores), fact_count,
        ),
        fact_coverage_macro=_macro_metric(scores, "fact_coverage"),
        fact_coverage_overlap_adjusted_macro=_overlap_adjusted_macro(gold, scores),
        contradiction_rate_micro=_ratio(
            sum(score.contradicted_fact_count for score in scores), fact_count,
        ),
        gold_page_anchor_precision_micro=_sum_metric(scores, "gold_page_anchor_precision"),
        gold_page_anchor_recall_micro=_sum_metric(scores, "gold_page_anchor_recall"),
        gold_page_anchor_f1_micro=_micro_f1(
            scores, "gold_page_anchor_precision", "gold_page_anchor_recall",
        ),
        claim_support_rate=_sum_metric(scores, "claim_support_rate"),
        unsupported_claim_rate=_sum_metric(scores, "unsupported_claim_rate"),
        asset_reference_precision_micro=_sum_metric(scores, "asset_reference_precision"),
        asset_reference_recall_micro=_sum_metric(scores, "asset_reference_recall"),
    )


def _gold_anchors(question) -> set[tuple[str, int]]:
    return {(citation.doc_id, page) for citation in question.citations for page in citation.pages}


def _prediction_anchors(prediction) -> set[tuple[str, int]]:
    return {(citation.doc_id, page) for citation in prediction.citations for page in citation.pages}


def _ratio(numerator: float, denominator: float) -> RatioMetric:
    if denominator == 0:
        return RatioMetric(status="no_denominator", numerator=0, denominator=0)
    return RatioMetric(status="available", numerator=numerator, denominator=denominator,
                       value=numerator / denominator)


def _optional_ratio(numerator: float, denominator: float) -> RatioMetric:
    if denominator == 0:
        return RatioMetric(status="not_scored", numerator=0, denominator=0)
    return _ratio(numerator, denominator)


def _f1(matched: float, predicted: float, expected: float) -> RatioMetric:
    denominator = predicted + expected
    if denominator == 0:
        return RatioMetric(status="no_denominator", numerator=0, denominator=0)
    numerator = 2 * matched
    return RatioMetric(status="available", numerator=numerator, denominator=denominator,
                       value=numerator / denominator)


def _sum_metric(scores: list[AnswerQuestionScore], field: str) -> RatioMetric:
    metrics = [getattr(score, field) for score in scores]
    available = [item for item in metrics if item.status == "available"]
    if not available:
        return RatioMetric(status="not_scored", numerator=0, denominator=0)
    numerator = sum(item.numerator or 0 for item in available)
    denominator = sum(item.denominator or 0 for item in available)
    return _ratio(numerator, denominator)


def _micro_f1(scores: list[AnswerQuestionScore], precision_field: str,
              recall_field: str) -> RatioMetric:
    precision = _sum_metric(scores, precision_field)
    recall = _sum_metric(scores, recall_field)
    return _f1(
        precision.numerator or 0, precision.denominator or 0,
        recall.denominator or 0,
    )


def _macro_metric(scores: list[AnswerQuestionScore], field: str) -> RatioMetric:
    values = [getattr(score, field).value for score in scores
              if getattr(score, field).status == "available"]
    if not values:
        return RatioMetric(status="no_denominator", numerator=0, denominator=0)
    return _ratio(sum(values), len(values))


def _overlap_adjusted_macro(gold: AnswerQualityGold, scores: list[AnswerQuestionScore]) -> RatioMetric:
    score_by_id = {score.question_id: score.fact_coverage.value or 0.0 for score in scores}
    grouped_ids: set[str] = set()
    unit_values: list[float] = []
    for group in gold.overlap_groups:
        group_values = [score_by_id[item] for item in group.question_ids if item in score_by_id]
        grouped_ids.update(group.question_ids)
        if group_values:
            unit_values.append(sum(group_values) / len(group_values))
    unit_values.extend(score_by_id[qid] for qid in score_by_id if qid not in grouped_ids)
    if not unit_values:
        return RatioMetric(status="no_denominator", numerator=0, denominator=0)
    return _ratio(sum(unit_values), len(unit_values))


def _independent_unit_count(gold: AnswerQualityGold, scores: list[AnswerQuestionScore]) -> int:
    score_ids = {score.question_id for score in scores}
    grouped_ids = {question_id for group in gold.overlap_groups for question_id in group.question_ids}
    present_groups = sum(bool(set(group.question_ids) & score_ids) for group in gold.overlap_groups)
    return present_groups + len(score_ids - grouped_ids)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
