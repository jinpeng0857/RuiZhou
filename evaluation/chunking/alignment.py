"""把预测子块映射回已复核的原子源单元。"""
from __future__ import annotations

from dataclasses import dataclass, field

from evaluation.schemas.chunk_evaluation import (
    ChunkGold,
    ChunkPrediction,
    EvaluationError,
    GoldUnit,
    SourceSpan,
)


ALIGNMENT_ERROR_CODES = frozenset({
    "SOURCE_ALIGNMENT_MISSING",
    "SOURCE_ELEMENT_AMBIGUOUS",
    "SOURCE_ALIGNMENT_CONFLICT",
    "DUPLICATE_CHUNK_ID",
    "UNIT_NOT_COVERED",
    "UNIT_MAPPING_AMBIGUOUS",
    "OVERLAP_UNSUPPORTED",
    "CHUNK_UNIT_GAP",
})


@dataclass
class _MappedChunk:
    """一个 chunk 映射到的基准单元和实际源字符区间。"""

    chunk_id: str
    unit_indexes: set[int] = field(default_factory=set)
    spans_by_unit: dict[int, list[tuple[int, int]]] = field(default_factory=dict)
    alignment_mode: str = ""


@dataclass
class _AlignmentResult:
    """来源对齐、中间映射以及可计算覆盖率所需数据。"""

    chunks: list[_MappedChunk]
    unit_chunks: dict[int, set[int]]
    covered_by_unit: dict[int, list[tuple[int, int]]]
    modes: set[str]
    errors: list[EvaluationError]


@dataclass
class _ErrorLocation:
    """问题定位字段，保持错误创建接口固定且有类型。"""

    unit_id: str | None = None
    chunk_ids: list[str] = field(default_factory=list)
    element_id: str | None = None


def _align_chunks(gold: ChunkGold, predictions: list[ChunkPrediction]) -> _AlignmentResult:
    errors: list[EvaluationError] = []
    chunks, modes = _map_chunks(gold, predictions, errors)
    unit_chunks = _unit_chunk_indexes(gold, chunks)
    covered = _covered_ranges(gold, chunks)
    _check_alignment(gold, chunks, unit_chunks, covered, errors)
    return _AlignmentResult(chunks, unit_chunks, covered, modes, errors)


def _map_chunks(
    gold: ChunkGold,
    predictions: list[ChunkPrediction],
    errors: list[EvaluationError],
) -> tuple[list[_MappedChunk], set[str]]:
    units_by_element = _units_by_element(gold)
    mapped: list[_MappedChunk] = []
    modes: set[str] = set()
    seen_chunk_ids: set[str] = set()
    for prediction in predictions:
        error_count = len(errors)
        mapped_chunk = _map_chunk(prediction, gold, units_by_element, errors)
        has_alignment_issue = len(errors) > error_count
        if mapped_chunk.alignment_mode and (mapped_chunk.unit_indexes or has_alignment_issue):
            modes.add(mapped_chunk.alignment_mode)
        if not mapped_chunk.unit_indexes:
            continue
        if prediction.chunk_id in seen_chunk_ids:
            _add_error(errors, "DUPLICATE_CHUNK_ID", f"chunk_id 重复：{prediction.chunk_id}")
        seen_chunk_ids.add(prediction.chunk_id)
        mapped.append(mapped_chunk)
    if not predictions:
        _add_error(errors, "SOURCE_ALIGNMENT_MISSING", "预测文件没有检索子块记录")
    return mapped, modes


def _units_by_element(gold: ChunkGold) -> dict[str, list[int]]:
    units_by_element: dict[str, list[int]] = {}
    for index, unit in enumerate(gold.units):
        if unit.source_element_id:
            units_by_element.setdefault(unit.source_element_id, []).append(index)
    return units_by_element


def _map_chunk(
    prediction: ChunkPrediction,
    gold: ChunkGold,
    units_by_element: dict[str, list[int]],
    errors: list[EvaluationError],
) -> _MappedChunk:
    mapped = _MappedChunk(chunk_id=prediction.chunk_id)
    if prediction.source_spans:
        mapped.alignment_mode = "source_spans"
        _map_source_spans(prediction, gold, mapped)
        _check_source_unit_ids(prediction, errors)
        return mapped
    if prediction.source_unit_ids:
        mapped.alignment_mode = "source_unit_ids"
        _map_source_elements(prediction, gold, units_by_element, mapped, errors)
        return mapped
    if prediction.block_ids:
        mapped.alignment_mode = "source_element_ids"
        _map_source_elements(prediction, gold, units_by_element, mapped, errors)
        return mapped
    _add_error(
        errors,
        "SOURCE_ALIGNMENT_MISSING",
        f"chunk {prediction.chunk_id} 没有来源 ID 或 span",
        _ErrorLocation(chunk_ids=[prediction.chunk_id]),
    )
    return mapped


def _map_source_spans(
    prediction: ChunkPrediction,
    gold: ChunkGold,
    mapped: _MappedChunk,
) -> None:
    for source_span in prediction.source_spans:
        matches = _span_matches(source_span, gold)
        for unit_index, start, end in matches:
            mapped.unit_indexes.add(unit_index)
            mapped.spans_by_unit.setdefault(unit_index, []).append((start, end))


def _span_matches(source_span: SourceSpan, gold: ChunkGold) -> list[tuple[int, int, int]]:
    matches = []
    for index, unit in enumerate(gold.units):
        for unit_span, position in unit.positioned_spans():
            if unit_span.element_id != source_span.element_id:
                continue
            start = max(source_span.start, unit_span.start)
            end = min(source_span.end, unit_span.end)
            if start < end:
                offset = position - unit_span.start
                matches.append((index, start + offset, end + offset))
    return matches


def _check_source_unit_ids(
    prediction: ChunkPrediction,
    errors: list[EvaluationError],
) -> None:
    if not prediction.source_unit_ids:
        return
    span_element_ids = {span.element_id for span in prediction.source_spans}
    missing_element_ids = sorted(span_element_ids.difference(prediction.source_unit_ids))
    if missing_element_ids:
        _add_error(
            errors,
            "SOURCE_ALIGNMENT_CONFLICT",
            f"chunk {prediction.chunk_id} 的 source_unit_ids 缺少 source_spans 源元素："
            f"{', '.join(missing_element_ids)}",
            _ErrorLocation(chunk_ids=[prediction.chunk_id]),
        )


def _map_source_elements(
    prediction: ChunkPrediction,
    gold: ChunkGold,
    units_by_element: dict[str, list[int]],
    mapped: _MappedChunk,
    errors: list[EvaluationError],
) -> None:
    source_ids = prediction.source_unit_ids or prediction.block_ids
    source_name = "source_unit_id" if prediction.source_unit_ids else "block_id"
    for source_id in source_ids:
        indexes = units_by_element.get(source_id, [])
        if not indexes:
            continue
        if len(indexes) > 1:
            _add_error(
                errors,
                "SOURCE_ELEMENT_AMBIGUOUS",
                f"{source_name} {source_id} 对应多个 GT 单元，需提供 source_spans",
                _ErrorLocation(element_id=source_id, chunk_ids=[prediction.chunk_id]),
            )
            continue
        unit_index = indexes[0]
        mapped.unit_indexes.add(unit_index)
        mapped.spans_by_unit.setdefault(unit_index, []).append(
            _unit_interval(gold.units[unit_index])[1:]
        )


def _unit_interval(unit: GoldUnit) -> tuple[str, int, int]:
    if unit.source_span:
        return (unit.source_span.element_id, unit.source_span.start, unit.source_span.end)
    return (f"unit:{unit.id}", 0, len(unit.text))


def _unit_chunk_indexes(
    gold: ChunkGold,
    chunks: list[_MappedChunk],
) -> dict[int, set[int]]:
    unit_chunks = {index: set() for index in range(len(gold.units))}
    for chunk_index, chunk in enumerate(chunks):
        for unit_index in chunk.unit_indexes:
            unit_chunks[unit_index].add(chunk_index)
    return unit_chunks


def _covered_ranges(
    gold: ChunkGold,
    chunks: list[_MappedChunk],
) -> dict[int, list[tuple[int, int]]]:
    covered = {index: [] for index in range(len(gold.units))}
    for chunk in chunks:
        for index, spans in chunk.spans_by_unit.items():
            covered[index].extend(spans)
    return {index: _merge_ranges(ranges) for index, ranges in covered.items()}


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
            continue
        merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    return merged


def _check_alignment(
    gold: ChunkGold,
    chunks: list[_MappedChunk],
    unit_chunks: dict[int, set[int]],
    covered_by_unit: dict[int, list[tuple[int, int]]],
    errors: list[EvaluationError],
) -> None:
    _check_chunk_contiguity(chunks, errors)
    for index, unit in enumerate(gold.units):
        if not covered_by_unit[index]:
            _add_error(
                errors,
                "UNIT_NOT_COVERED",
                f"GT 单元未在任何预测 chunk 中找到：{unit.id}",
                _ErrorLocation(unit_id=unit.id),
            )
            continue
        if len(unit_chunks[index]) > 1 and not _unit_has_span_mapping(index, chunks):
            chunk_ids = [chunks[item].chunk_id for item in sorted(unit_chunks[index])]
            _add_error(
                errors,
                "UNIT_MAPPING_AMBIGUOUS",
                f"GT 单元 {unit.id} 出现在多个 chunk，但没有字符 span，无法区分拆分和重叠",
                _ErrorLocation(unit_id=unit.id, chunk_ids=chunk_ids),
            )
    _check_source_overlaps(gold, chunks, errors)


def _unit_has_span_mapping(unit_index: int, chunks: list[_MappedChunk]) -> bool:
    return any(
        chunk.alignment_mode == "source_spans" and unit_index in chunk.unit_indexes
        for chunk in chunks
    )


def _check_chunk_contiguity(chunks: list[_MappedChunk], errors: list[EvaluationError]) -> None:
    for chunk in chunks:
        indexes = sorted(chunk.unit_indexes)
        if len(indexes) < 2 or indexes == list(range(indexes[0], indexes[-1] + 1)):
            continue
        _add_error(
            errors,
            "CHUNK_UNIT_GAP",
            f"chunk {chunk.chunk_id} 映射到不连续的 GT 单元",
            _ErrorLocation(chunk_ids=[chunk.chunk_id]),
        )


def _check_source_overlaps(
    gold: ChunkGold,
    chunks: list[_MappedChunk],
    errors: list[EvaluationError],
) -> None:
    for index, unit in enumerate(gold.units):
        ranges = [
            (start, end, chunk.chunk_id)
            for chunk in chunks
            for start, end in chunk.spans_by_unit.get(index, [])
        ]
        if not _has_cross_chunk_overlap(ranges):
            continue
        chunk_ids = sorted({chunk_id for _, _, chunk_id in ranges})
        _add_error(
            errors,
            "OVERLAP_UNSUPPORTED",
            f"单元 {unit.id} 的源字符被多个 chunk 重复覆盖，首版不评估重叠切块",
            _ErrorLocation(unit_id=unit.id, chunk_ids=chunk_ids),
        )


def _has_cross_chunk_overlap(ranges: list[tuple[int, int, str]]) -> bool:
    ordered = sorted(ranges)
    for index, current in enumerate(ordered):
        for candidate in ordered[index + 1:]:
            if candidate[0] >= current[1]:
                break
            if candidate[2] != current[2] and candidate[1] > current[0]:
                return True
    return False


def _add_error(
    errors: list[EvaluationError],
    code: str,
    message: str,
    location: _ErrorLocation | None = None,
) -> None:
    issue = location or _ErrorLocation()
    errors.append(EvaluationError(
        code=code,
        message=message,
        unit_id=issue.unit_id,
        chunk_ids=issue.chunk_ids,
        element_id=issue.element_id,
    ))
