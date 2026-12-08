"""标题、列表项和表格的保守一对一检测匹配。"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, TypeVar

from evaluation.parsing.adapter import ELEMENT_CATEGORIES
from evaluation.parsing.text_metrics import normalize_text
from qy_rag.schemas.parsing_evaluation import (
    BoundingBox,
    ElementCounts,
    ElementTypeMetrics,
    ParseGoldElement,
    ParsedElement,
    ParsingError,
    ParsingGold,
    RatioMetric,
)

_Matchable = TypeVar("_Matchable", ParseGoldElement, ParsedElement)
_FieldName = Literal["source_ref", "bbox"]


@dataclass(frozen=True)
class _CategoryInput:
    gold: ParsingGold
    category: str
    gold_elements: list[ParseGoldElement]
    predictions: list[ParsedElement]
    has_scope_ambiguity: bool
    errors: list[ParsingError]


def score_element_types(
    gold: ParsingGold,
    predictions: list[ParsedElement],
    errors: list[ParsingError],
) -> dict[str, ElementTypeMetrics]:
    """按 GT 类别计算有穷标注下可确认的检测指标。"""
    metrics_by_type: dict[str, ElementTypeMetrics] = {}
    for category in ELEMENT_CATEGORIES:
        category_gold = [item for item in gold.elements if item.type == category]
        page_predictions = [
            item for item in predictions
            if item.page_no == gold.page_no and item.category == category
        ]
        scoped_predictions, has_scope_ambiguity = _select_scoped_predictions(
            gold, page_predictions, errors
        )
        category_input = _CategoryInput(
            gold=gold,
            category=category,
            gold_elements=category_gold,
            predictions=scoped_predictions,
            has_scope_ambiguity=has_scope_ambiguity,
            errors=errors,
        )
        metrics_by_type[category] = _score_category(category_input)
    return metrics_by_type


def _select_scoped_predictions(
    gold: ParsingGold,
    predictions: list[ParsedElement],
    errors: list[ParsingError],
) -> tuple[list[ParsedElement], bool]:
    if gold.scope == "full_page":
        return predictions, False
    scoped: list[ParsedElement] = []
    has_ambiguity = False
    for element in predictions:
        if _bbox_inside(element.bbox, gold.region_bbox):
            scoped.append(element)
            continue
        reason = _scope_ambiguity_reason(element, gold.region_bbox)
        if reason:
            has_ambiguity = True
            scoped.append(element)
            errors.append(_error(
                "UNALIGNED", gold.page_no,
                f"区域评估无法唯一定位解析元素 {element.element_id}：{reason}",
                prediction=element,
            ))
    return scoped, has_ambiguity


def _scope_ambiguity_reason(
    element: ParsedElement,
    region_bbox: BoundingBox | None,
) -> str | None:
    if element.bbox is None:
        return "缺少 bbox"
    if _bbox_overlaps(element.bbox, region_bbox):
        return "bbox 与标注区域部分相交"
    return None


def _bbox_inside(bbox: BoundingBox | None, region: BoundingBox | None) -> bool:
    if bbox is None or region is None:
        return False
    left, top, right, bottom = bbox
    region_left, region_top, region_right, region_bottom = region
    return (region_left <= left and top >= region_top
            and right <= region_right and bottom <= region_bottom)


def _bbox_overlaps(
    bbox: BoundingBox,
    region: BoundingBox | None,
) -> bool:
    if region is None:
        return False
    left, top, right, bottom = bbox
    region_left, region_top, region_right, region_bottom = region
    return (left < region_right and right > region_left
            and top < region_bottom and bottom > region_top)


def _score_category(
    category_input: _CategoryInput,
) -> ElementTypeMetrics:
    gold = category_input.gold
    gold_elements = category_input.gold_elements
    predictions = category_input.predictions
    errors = category_input.errors
    matches, ambiguous = _match_elements(
        gold.page_no, category_input.category, gold_elements, predictions, errors
    )
    is_ambiguous = category_input.has_scope_ambiguity or ambiguous
    if is_ambiguous:
        return _unaligned_metrics(len(gold_elements), len(predictions))
    true_positive = len(matches)
    false_negative = len(gold_elements) - true_positive
    unmatched_predictions = len(predictions) - true_positive
    false_positive = unmatched_predictions if gold.exhaustive else None
    _report_unmatched(gold, gold_elements, predictions, matches, errors)
    return _build_metrics(
        true_positive, false_positive, false_negative,
        len(gold_elements), len(predictions),
    )


def _match_elements(
    page_no: int,
    category: str,
    gold_elements: list[ParseGoldElement],
    predictions: list[ParsedElement],
    errors: list[ParsingError],
) -> tuple[list[tuple[ParseGoldElement, ParsedElement]], bool]:
    unmatched_gold = {element.id: element for element in gold_elements}
    unmatched_predictions = {element.element_id: element for element in predictions}
    matches: list[tuple[ParseGoldElement, ParsedElement]] = []
    _match_unique_field(unmatched_gold, unmatched_predictions, "source_ref", matches)
    _match_unique_bbox(unmatched_gold, unmatched_predictions, matches)
    ambiguous = (
        _match_tables(page_no, unmatched_gold, unmatched_predictions, matches, errors)
        if category == "table"
        else _match_text(unmatched_gold, unmatched_predictions, page_no, matches, errors)
    )
    return matches, ambiguous


def _match_unique_field(
    unmatched_gold: dict[str, ParseGoldElement],
    unmatched_predictions: dict[str, ParsedElement],
    field_name: str,
    matches: list[tuple[ParseGoldElement, ParsedElement]],
) -> None:
    gold_by_value = _group_by_field(unmatched_gold.values(), field_name)
    prediction_by_value = _group_by_field(unmatched_predictions.values(), field_name)
    for value in sorted(gold_by_value.keys() & prediction_by_value.keys()):
        gold_group = gold_by_value[value]
        prediction_group = prediction_by_value[value]
        if value and len(gold_group) == len(prediction_group) == 1:
            _record_match(gold_group[0], prediction_group[0], unmatched_gold,
                          unmatched_predictions, matches)


def _match_unique_bbox(
    unmatched_gold: dict[str, ParseGoldElement],
    unmatched_predictions: dict[str, ParsedElement],
    matches: list[tuple[ParseGoldElement, ParsedElement]],
) -> None:
    gold_by_bbox = _group_by_field(unmatched_gold.values(), "bbox")
    prediction_by_bbox = _group_by_field(unmatched_predictions.values(), "bbox")
    for bbox in sorted(gold_by_bbox.keys() & prediction_by_bbox.keys()):
        gold_group = gold_by_bbox[bbox]
        prediction_group = prediction_by_bbox[bbox]
        if bbox and len(gold_group) == len(prediction_group) == 1:
            _record_match(gold_group[0], prediction_group[0], unmatched_gold,
                          unmatched_predictions, matches)


def _match_tables(
    page_no: int,
    unmatched_gold: dict[str, ParseGoldElement],
    unmatched_predictions: dict[str, ParsedElement],
    matches: list[tuple[ParseGoldElement, ParsedElement]],
    errors: list[ParsingError],
) -> bool:
    gold_elements = list(unmatched_gold.values())
    prediction_elements = list(unmatched_predictions.values())
    if not gold_elements or not prediction_elements:
        return False
    if len(gold_elements) == len(prediction_elements) == 1:
        _record_match(gold_elements[0], prediction_elements[0], unmatched_gold,
                      unmatched_predictions, matches)
        return False
    if len(gold_elements) > 1 or len(prediction_elements) > 1:
        _report_unaligned_group(page_no, gold_elements, prediction_elements, errors)
        return True
    return False


def _match_text(
    unmatched_gold: dict[str, ParseGoldElement],
    unmatched_predictions: dict[str, ParsedElement],
    page_no: int,
    matches: list[tuple[ParseGoldElement, ParsedElement]],
    errors: list[ParsingError],
) -> bool:
    gold_by_text = _group_by_text(unmatched_gold.values())
    prediction_by_text = _group_by_text(unmatched_predictions.values())
    ambiguous = False
    for text in sorted(gold_by_text.keys() & prediction_by_text.keys()):
        gold_group = gold_by_text[text]
        prediction_group = prediction_by_text[text]
        if len(gold_group) == len(prediction_group) == 1:
            _record_match(gold_group[0], prediction_group[0], unmatched_gold,
                          unmatched_predictions, matches)
            continue
        ambiguous = True
        _report_unaligned_group(page_no, gold_group, prediction_group, errors)
    return ambiguous


def _report_unaligned_group(
    page_no: int,
    gold_group: list[ParseGoldElement],
    prediction_group: list[ParsedElement],
    errors: list[ParsingError],
) -> None:
    for element in gold_group:
        errors.append(_error(
            "UNALIGNED", page_no,
            f"重复文本的标注元素 {element.id} 无法唯一匹配预测位置或来源 ID",
            gold=element,
        ))
    for element in prediction_group:
        errors.append(_error(
            "UNALIGNED", page_no,
            f"重复文本的预测元素 {element.element_id} 无法唯一匹配标注位置或来源 ID",
            prediction=element,
        ))


def _group_by_field(
    elements: Iterable[_Matchable],
    field_name: _FieldName,
) -> dict[object, list[_Matchable]]:
    grouped: dict[object, list[_Matchable]] = defaultdict(list)
    for element in elements:
        value = getattr(element, field_name)
        if value is not None:
            grouped[value].append(element)
    return grouped


def _group_by_text(elements: Iterable[_Matchable]) -> dict[str, list[_Matchable]]:
    grouped: dict[str, list[_Matchable]] = defaultdict(list)
    for element in elements:
        normalized_text = normalize_text(element.text)
        if normalized_text:
            grouped[normalized_text].append(element)
    return grouped


def _record_match(
    gold: ParseGoldElement,
    prediction: ParsedElement,
    unmatched_gold: dict[str, ParseGoldElement],
    unmatched_predictions: dict[str, ParsedElement],
    matches: list[tuple[ParseGoldElement, ParsedElement]],
) -> None:
    unmatched_gold.pop(gold.id)
    unmatched_predictions.pop(prediction.element_id)
    matches.append((gold, prediction))


def _report_unmatched(
    gold: ParsingGold,
    gold_elements: list[ParseGoldElement],
    predictions: list[ParsedElement],
    matches: list[tuple[ParseGoldElement, ParsedElement]],
    errors: list[ParsingError],
) -> None:
    matched_gold = {item.id for item, _ in matches}
    matched_predictions = {item.element_id for _, item in matches}
    for element in gold_elements:
        if element.id not in matched_gold:
            errors.append(_error(
                "MISSING_ELEMENT", gold.page_no,
                f"漏识别已标注元素 {element.id}", gold=element,
            ))
    if not gold.exhaustive:
        return
    for element in predictions:
        if element.element_id not in matched_predictions:
            errors.append(_error(
                "FALSE_POSITIVE_ELEMENT", gold.page_no,
                f"完整标注范围内存在未匹配元素 {element.element_id}",
                prediction=element,
            ))


def _error(
    code: str,
    page_no: int,
    message: str,
    *,
    gold: ParseGoldElement | None = None,
    prediction: ParsedElement | None = None,
) -> ParsingError:
    return ParsingError(
        code=code,
        page_no=page_no,
        message=message,
        element_type=_element_type(gold, prediction),
        gold_element_id=gold.id if gold else None,
        prediction_element_id=prediction.element_id if prediction else None,
        source_ref=prediction.source_ref if prediction else gold.source_ref if gold else None,
        bbox=prediction.bbox if prediction else gold.bbox if gold else None,
    )


def _element_type(
    gold: ParseGoldElement | None,
    prediction: ParsedElement | None,
) -> str | None:
    if gold is not None:
        return gold.type
    if prediction is not None and prediction.category != "other":
        return prediction.category
    return None


def _build_metrics(
    true_positive: int,
    false_positive: int | None,
    false_negative: int,
    gold_count: int,
    prediction_count: int,
) -> ElementTypeMetrics:
    precision_denominator = (
        true_positive + false_positive if false_positive is not None else None
    )
    recall_denominator = true_positive + false_negative
    f1_denominator = (
        2 * true_positive + false_positive + false_negative
        if false_positive is not None else None
    )
    return ElementTypeMetrics(
        status="ok",
        counts=ElementCounts(
            tp=true_positive, fp=false_positive, fn=false_negative,
            gold_count=gold_count, prediction_count=prediction_count,
        ),
        precision=_ratio(true_positive, precision_denominator),
        recall=_ratio(true_positive, recall_denominator),
        f1=_ratio(2 * true_positive, f1_denominator),
    )


def _unaligned_metrics(gold_count: int, prediction_count: int) -> ElementTypeMetrics:
    return ElementTypeMetrics(
        status="alignment_insufficient",
        counts=ElementCounts(
            gold_count=gold_count,
            prediction_count=prediction_count,
        ),
        precision=_ratio(None, None),
        recall=_ratio(None, None),
        f1=_ratio(None, None),
    )


def _ratio(numerator: int | None, denominator: int | None) -> RatioMetric:
    value = numerator / denominator if numerator is not None and denominator else None
    return RatioMetric(numerator=numerator, denominator=denominator, value=value)


def aggregate_element_metrics(
    metrics_by_type: dict[str, ElementTypeMetrics],
) -> ElementTypeMetrics:
    """对类别计数做 micro 汇总；任一类别不可对齐时不输出总分。"""
    gold_count = sum(metric.counts.gold_count for metric in metrics_by_type.values())
    prediction_count = sum(
        metric.counts.prediction_count for metric in metrics_by_type.values()
    )
    if any(metric.status == "alignment_insufficient" for metric in metrics_by_type.values()):
        return _unaligned_metrics(gold_count, prediction_count)
    true_positive = sum(metric.counts.tp or 0 for metric in metrics_by_type.values())
    false_negative = sum(metric.counts.fn or 0 for metric in metrics_by_type.values())
    false_positives = [metric.counts.fp for metric in metrics_by_type.values()]
    false_positive = (
        sum(value for value in false_positives if value is not None)
        if all(value is not None for value in false_positives) else None
    )
    return _build_metrics(
        true_positive, false_positive, false_negative, gold_count, prediction_count,
    )

