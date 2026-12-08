"""按人工页面基准计算 PDF 文字与关键元素质量。"""
from __future__ import annotations

from evaluation.parsing.matching import (
    aggregate_element_metrics,
    score_element_types,
)
from evaluation.parsing.text_metrics import calculate_cer, normalize_text
from qy_rag.schemas.parsing_evaluation import (
    AdapterLoss,
    BoundingBox,
    CERMetrics,
    ElementTypeMetrics,
    ParsedElement,
    ParsingError,
    ParsingEvaluationInput,
    ParsingEvaluationReport,
    ParsingGold,
    RatioMetric,
)


TRANSFER_ERROR_CODE = "ADAPTER_DATA_LOSS"
ALIGNMENT_ERROR_CODE = "UNALIGNED"


def evaluate_parsing(inputs: ParsingEvaluationInput) -> ParsingEvaluationReport:
    """计算 CER、元素检测指标和评估器适配传递对账。"""
    gold, prediction = inputs.gold, inputs.prediction
    if gold.doc_id != prediction.doc_id:
        raise ValueError(
            f"gold doc_id {gold.doc_id!r} does not match prediction {prediction.doc_id!r}"
        )
    errors = _adapter_errors(gold.page_no, prediction.transfer_audit.losses)
    transfer_lost = any(error.code == TRANSFER_ERROR_CODE for error in errors)
    cer, scope_errors = _evaluate_cer(gold, prediction.elements, transfer_lost)
    errors.extend(scope_errors)
    elements_by_type = _evaluate_elements(gold, prediction.elements, errors, transfer_lost)
    return _build_report(gold, prediction, cer, elements_by_type, errors)


def _evaluate_elements(
    gold: ParsingGold,
    predictions: list[ParsedElement],
    errors: list[ParsingError],
    transfer_lost: bool,
) -> dict[str, ElementTypeMetrics]:
    metrics_by_type = score_element_types(gold, predictions, errors)
    return _invalidate_element_metrics(metrics_by_type) if transfer_lost else metrics_by_type


def _build_report(
    gold: ParsingGold,
    prediction,
    cer: CERMetrics,
    elements_by_type: dict[str, ElementTypeMetrics],
    errors: list[ParsingError],
) -> ParsingEvaluationReport:
    errors = _unique_errors(errors)
    status = "alignment_insufficient" if _has_alignment_error(errors) else "ok"
    return ParsingEvaluationReport(
        doc_id=gold.doc_id,
        page_no=gold.page_no,
        parser=prediction.parser,
        scope=gold.scope,
        exhaustive=gold.exhaustive,
        region_bbox=gold.region_bbox,
        status=status,
        cer=cer,
        elements_by_type=elements_by_type,
        overall=aggregate_element_metrics(elements_by_type),
        transfer_audit=prediction.transfer_audit,
        candidate=prediction.candidate,
        errors=errors,
    )


def _evaluate_cer(
    gold: ParsingGold,
    predictions: list[ParsedElement],
    transfer_lost: bool,
) -> tuple[CERMetrics, list[ParsingError]]:
    page_elements = [item for item in predictions if item.page_no == gold.page_no]
    predicted_text, scope_errors = _select_text_scope(gold, page_elements)
    return (
        _cer_for_scope(gold.reference_text, predicted_text, scope_errors, transfer_lost),
        scope_errors,
    )


def _adapter_errors(page_no: int, losses: list[AdapterLoss]) -> list[ParsingError]:
    return [
        ParsingError(
            code=TRANSFER_ERROR_CODE,
            page_no=loss.page_no or page_no,
            message=f"最终解析元素 {loss.element_id} 的文字未被评估器适配器完整读取",
            prediction_element_id=loss.element_id,
            source_ref=loss.source_ref or loss.element_id,
        )
        for loss in losses if loss.page_no in {None, page_no}
    ]


def _select_text_scope(
    gold: ParsingGold,
    page_elements: list[ParsedElement],
) -> tuple[str, list[ParsingError]]:
    if gold.scope == "full_page":
        return _join_page_text(page_elements), []
    return _join_region_text(gold, page_elements)


def _join_region_text(
    gold: ParsingGold,
    page_elements: list[ParsedElement],
) -> tuple[str, list[ParsingError]]:
    included: list[ParsedElement] = []
    errors: list[ParsingError] = []
    for element in page_elements:
        if not element.text.strip():
            continue
        if element.bbox is None:
            errors.append(_scope_error(gold.page_no, element, "缺少 bbox"))
            continue
        if _inside_region(element.bbox, gold.region_bbox):
            included.append(element)
            continue
        if _overlaps_region(element.bbox, gold.region_bbox):
            errors.append(_scope_error(gold.page_no, element, "bbox 与标注区域部分相交"))
    return _join_page_text(included), errors


def _scope_error(page_no: int, element: ParsedElement, reason: str) -> ParsingError:
    return ParsingError(
        code=ALIGNMENT_ERROR_CODE,
        page_no=page_no,
        message=f"区域 CER 无法确定解析元素 {element.element_id} 是否完整属于标注区域：{reason}",
        element_type=element.category if element.category != "other" else None,
        prediction_element_id=element.element_id,
        source_ref=element.source_ref,
        bbox=element.bbox,
    )


def _join_page_text(elements: list[ParsedElement]) -> str:
    ordered = sorted(elements, key=lambda item: (
        item.reading_order, item.page_order, item.element_id,
    ))
    return "\n".join(element.text for element in ordered if element.text.strip())


def _inside_region(bbox: BoundingBox, region_bbox: BoundingBox | None) -> bool:
    if region_bbox is None:
        return False
    left, top, right, bottom = bbox
    region_left, region_top, region_right, region_bottom = region_bbox
    return (region_left <= left and top >= region_top
            and right <= region_right and bottom <= region_bottom)


def _overlaps_region(bbox: BoundingBox, region_bbox: BoundingBox | None) -> bool:
    if region_bbox is None:
        return False
    left, top, right, bottom = bbox
    region_left, region_top, region_right, region_bottom = region_bbox
    return (left < region_right and right > region_left
            and top < region_bottom and bottom > region_top)


def _cer_for_scope(
    reference_text: str,
    predicted_text: str,
    scope_errors: list[ParsingError],
    transfer_lost: bool,
) -> CERMetrics:
    if scope_errors or transfer_lost:
        return CERMetrics(
            status="alignment_insufficient",
            reference_characters=len(normalize_text(reference_text)),
        )
    return calculate_cer(reference_text, predicted_text)


def _invalidate_element_metrics(
    metrics_by_type: dict[str, ElementTypeMetrics],
) -> dict[str, ElementTypeMetrics]:
    return {
        category: _with_unavailable_scores(metric)
        for category, metric in metrics_by_type.items()
    }


def _with_unavailable_scores(metric: ElementTypeMetrics) -> ElementTypeMetrics:
    if metric.status == "alignment_insufficient":
        return metric
    return ElementTypeMetrics(
        status="alignment_insufficient",
        counts=metric.counts.model_copy(update={"tp": None, "fp": None, "fn": None}),
        precision=_unavailable_ratio(),
        recall=_unavailable_ratio(),
        f1=_unavailable_ratio(),
    )


def _unavailable_ratio() -> RatioMetric:
    return RatioMetric()


def _has_alignment_error(errors: list[ParsingError]) -> bool:
    return any(error.code in {ALIGNMENT_ERROR_CODE, TRANSFER_ERROR_CODE} for error in errors)


def _unique_errors(errors: list[ParsingError]) -> list[ParsingError]:
    unique_by_key: dict[tuple[object, ...], ParsingError] = {}
    for error in errors:
        key = (
            error.code, error.page_no, error.gold_element_id,
            error.prediction_element_id, error.source_ref,
        )
        unique_by_key.setdefault(key, error)
    return list(unique_by_key.values())

