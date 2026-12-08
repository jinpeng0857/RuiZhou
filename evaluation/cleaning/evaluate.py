"""计算清洗删除指标、有效内容状态和无法对齐项。"""
from __future__ import annotations

from dataclasses import dataclass
import unicodedata

from evaluation.cleaning.adapter import adapt_document_elements, find_cleaned_element
from qy_rag.schemas.cleaning_evaluation import (
    AlignmentMethod,
    CleaningDeletionMetrics,
    CleaningEvaluationReport,
    CleaningFinding,
    CleaningGold,
    CleaningGoldItem,
    CleaningSourceElement,
    CleaningSourceType,
    CleaningContentMetrics,
    MetricRatio,
)
from qy_rag.schemas.document import DocumentRecord


@dataclass(frozen=True)
class _ItemScore:
    true_positive: int = 0
    false_positive: int = 0
    false_negative: int = 0
    fully_preserved: int = 0
    partially_damaged: int = 0
    fully_lost: int = 0
    skipped: int = 0
    unaligned: int = 0
    finding: CleaningFinding | None = None


def evaluate_cleaning(
    gold: CleaningGold,
    input_record: DocumentRecord,
    output_record: DocumentRecord,
) -> CleaningEvaluationReport:
    """按人工 Gold 评估一份清洗前后布局，不重跑清洗或解析。"""
    _validate_document_pair(input_record, output_record)
    input_elements = adapt_document_elements(input_record)
    output_elements = adapt_document_elements(output_record)
    input_by_id = _index_elements(input_elements, input_record.doc_id)
    output_by_id = _index_elements(output_elements, output_record.doc_id)
    stable_types = _stable_source_types(input_elements, output_by_id)
    scores = _score_items(gold, input_by_id, output_elements, output_by_id, stable_types)
    return _build_report(gold, input_record.doc_id, input_elements, output_elements, scores)


def _validate_document_pair(input_record: DocumentRecord, output_record: DocumentRecord) -> None:
    if input_record.doc_id != output_record.doc_id:
        raise ValueError(
            f"input doc_id {input_record.doc_id!r} does not match output {output_record.doc_id!r}"
        )


def _index_elements(
    elements: list[CleaningSourceElement], doc_id: str,
) -> dict[str, CleaningSourceElement]:
    element_by_id = {element.source_id: element for element in elements}
    if len(element_by_id) != len(elements):
        raise ValueError(f"document {doc_id!r} has duplicate cleaning source IDs")
    return element_by_id


def _stable_source_types(
    input_elements: list[CleaningSourceElement],
    output_by_id: dict[str, CleaningSourceElement],
) -> set[CleaningSourceType]:
    return {
        element.source_type for element in input_elements
        if (output := output_by_id.get(element.source_id)) is not None
        and output.source_type == element.source_type
    }


def _score_items(
    gold: CleaningGold,
    input_by_id: dict[str, CleaningSourceElement],
    output_elements: list[CleaningSourceElement],
    output_by_id: dict[str, CleaningSourceElement],
    stable_types: set[CleaningSourceType],
) -> list[_ItemScore]:
    scores = []
    for item in gold.items:
        if item.action == "skip":
            scores.append(_ItemScore(skipped=1))
            continue
        source = input_by_id.get(item.source_id)
        if source is None:
            scores.append(_missing_input_score(item))
            continue
        matched, method = find_cleaned_element(source, output_elements, output_by_id, stable_types)
        scores.append(_score_item(item, source, matched, method))
    return scores


def _missing_input_score(item: CleaningGoldItem) -> _ItemScore:
    return _unaligned_score(item, "SOURCE_NOT_IN_INPUT", None)


def _score_item(
    item: CleaningGoldItem,
    source: CleaningSourceElement,
    output: CleaningSourceElement | None,
    alignment: AlignmentMethod,
) -> _ItemScore:
    if item.action == "skip":
        return _ItemScore(skipped=1)
    if item.text != source.text:
        return _unaligned_score(item, "GOLD_SOURCE_MISMATCH", source.text)
    if alignment == "unaligned":
        return _unaligned_score(item, "UNALIGNED", output.text if output else None)
    actual_text = output.text if output is not None else None
    is_removed = alignment == "removed" or not (actual_text or "").strip()
    if item.action == "remove":
        return _score_noise_removal(item, alignment, actual_text, is_removed)
    return _score_valid_content(item, alignment, actual_text, is_removed)


def _unaligned_score(
    item: CleaningGoldItem,
    code: str,
    actual_text: str | None,
) -> _ItemScore:
    return _ItemScore(
        unaligned=1,
        finding=CleaningFinding(
            source_id=item.source_id,
            expected_action=item.action,
            actual_result="unaligned",
            code=code,
            alignment="unaligned",
            expected_text=item.expected_text or item.text,
            actual_text=actual_text,
        ),
    )


def _score_noise_removal(
    item: CleaningGoldItem,
    alignment: AlignmentMethod,
    actual_text: str | None,
    is_removed: bool,
) -> _ItemScore:
    if is_removed:
        return _ItemScore(true_positive=1)
    return _ItemScore(
        false_negative=1,
        finding=_finding(item, "retained_noise", "NOISE_RETAINED", alignment, actual_text),
    )


def _score_valid_content(
    item: CleaningGoldItem,
    alignment: AlignmentMethod,
    actual_text: str | None,
    is_removed: bool,
) -> _ItemScore:
    expected_text = item.expected_text if item.action == "normalize" else item.text
    if is_removed:
        return _ItemScore(
            false_positive=1,
            fully_lost=1,
            finding=_finding(item, "fully_lost", "VALID_CONTENT_REMOVED", alignment, actual_text),
        )
    if actual_text == expected_text:
        return _ItemScore(fully_preserved=1)
    if _shares_nonspace_character(expected_text or "", actual_text or ""):
        return _ItemScore(
            partially_damaged=1,
            finding=_finding(item, "partially_damaged", "VALID_CONTENT_DAMAGED", alignment, actual_text),
        )
    return _ItemScore(
        fully_lost=1,
        finding=_finding(item, "fully_lost", "VALID_CONTENT_LOST", alignment, actual_text),
    )


def _finding(
    item: CleaningGoldItem,
    actual_result: str,
    code: str,
    alignment: AlignmentMethod,
    actual_text: str | None,
) -> CleaningFinding:
    return CleaningFinding(
        source_id=item.source_id,
        expected_action=item.action,
        actual_result=actual_result,
        code=code,
        alignment=alignment,
        expected_text=item.expected_text or item.text,
        actual_text=actual_text,
    )


def _shares_nonspace_character(expected_text: str, actual_text: str) -> bool:
    expected_characters = {
        character for character in unicodedata.normalize("NFC", expected_text)
        if not character.isspace()
    }
    actual_characters = {
        character for character in unicodedata.normalize("NFC", actual_text)
        if not character.isspace()
    }
    return bool(expected_characters & actual_characters)


def _build_report(
    gold: CleaningGold,
    doc_id: str,
    input_elements: list[CleaningSourceElement],
    output_elements: list[CleaningSourceElement],
    scores: list[_ItemScore],
) -> CleaningEvaluationReport:
    skipped_count = sum(score.skipped for score in scores)
    unaligned_count = sum(score.unaligned for score in scores)
    deletion_scope_complete = gold.exhaustive and unaligned_count == 0
    content_scope_complete = deletion_scope_complete and skipped_count == 0
    deletion_metrics = _deletion_metrics(scores, gold.exhaustive, unaligned_count)
    content_metrics = _content_metrics(scores, content_scope_complete)
    findings = [score.finding for score in scores if score.finding is not None]
    return CleaningEvaluationReport(
        case_id=gold.case_id,
        doc_id=doc_id,
        status="ok" if content_scope_complete else "partial",
        exhaustive=gold.exhaustive,
        input_element_count=len(input_elements),
        output_element_count=len(output_elements),
        skipped_count=skipped_count,
        unaligned_count=unaligned_count,
        deletion_metrics=deletion_metrics,
        valid_content=content_metrics,
        findings=findings,
    )


def _deletion_metrics(
    scores: list[_ItemScore],
    exhaustive: bool,
    unaligned_count: int,
) -> CleaningDeletionMetrics:
    true_positive = sum(score.true_positive for score in scores)
    false_positive = sum(score.false_positive for score in scores)
    false_negative = sum(score.false_negative for score in scores)
    status = "unaligned" if unaligned_count else "complete" if exhaustive else "incomplete_gold"
    can_score = status == "complete"
    precision = _ratio(true_positive, true_positive + false_positive, can_score)
    recall = _ratio(true_positive, true_positive + false_negative, can_score)
    f1 = _ratio(2 * true_positive, 2 * true_positive + false_positive + false_negative, can_score)
    return CleaningDeletionMetrics(
        status=status,
        true_positive=true_positive,
        false_positive=false_positive,
        false_negative=false_negative,
        precision=precision,
        recall=recall,
        noise_removal_rate=recall,
        f1=f1,
    )


def _content_metrics(scores: list[_ItemScore], scope_complete: bool) -> CleaningContentMetrics:
    fully_preserved = sum(score.fully_preserved for score in scores)
    partially_damaged = sum(score.partially_damaged for score in scores)
    fully_lost = sum(score.fully_lost for score in scores)
    denominator = fully_preserved + partially_damaged + fully_lost
    return CleaningContentMetrics(
        scope_status="complete_scope" if scope_complete else "reviewed_subset",
        fully_preserved_count=fully_preserved,
        partially_damaged_count=partially_damaged,
        fully_lost_count=fully_lost,
        denominator=denominator,
        fully_preserved_rate=_ratio(fully_preserved, denominator),
        partially_damaged_rate=_ratio(partially_damaged, denominator),
        fully_lost_rate=_ratio(fully_lost, denominator),
    )


def _ratio(numerator: int, denominator: int, enabled: bool = True) -> MetricRatio:
    value = numerator / denominator if denominator and enabled else None
    return MetricRatio(numerator=numerator, denominator=denominator, value=value)
