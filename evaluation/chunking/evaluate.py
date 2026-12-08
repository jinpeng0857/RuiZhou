"""按三态边界标注计算检索子块质量。"""
from __future__ import annotations

from typing import Literal

from evaluation.chunking.alignment import (
    ALIGNMENT_ERROR_CODES,
    _AlignmentResult,
    _MappedChunk,
    _align_chunks,
    _merge_ranges,
    _unit_interval,
)
from evaluation.schemas.chunk_evaluation import (
    BoundaryAnnotation,
    BoundaryCounts,
    BoundaryMetrics,
    ChunkEvaluationReport,
    ChunkGold,
    ChunkPrediction,
    EvaluationError,
    GoldUnit,
)


def evaluate_chunking(
    gold: ChunkGold,
    predictions: list[ChunkPrediction],
) -> ChunkEvaluationReport:
    """计算边界 P/R/F1、原子单元完整性和源字符覆盖率。"""
    alignment = _align_chunks(gold, predictions)
    coverage = _coverage_stats(gold, alignment, alignment.errors)
    if any(error.code in ALIGNMENT_ERROR_CODES for error in alignment.errors):
        return _incomplete_report(gold, alignment, coverage)
    counts = _score_boundaries(gold, alignment.chunks, alignment.unit_chunks, alignment.errors)
    _score_internal_splits(gold, alignment.chunks, alignment.errors, counts)
    return _complete_report(gold, alignment, coverage, counts)


def _coverage_stats(
    gold: ChunkGold,
    alignment: _AlignmentResult,
    errors: list[EvaluationError],
) -> tuple[float | None, float | None, int | None, int | None]:
    if not any(alignment.covered_by_unit.values()):
        return None, None, None, None
    covered_total = required_total = complete_units = 0
    for index, unit in enumerate(gold.units):
        _, start, end = _unit_interval(unit)
        required_total += end - start
        covered_ranges = _clip_ranges(alignment.covered_by_unit[index], start, end)
        covered_length = sum(right - left for left, right in covered_ranges)
        covered_total += covered_length
        complete_units += _unit_complete_in_one_chunk(index, start, end, alignment.chunks)
        _report_missing_ranges(unit, start, end, covered_ranges, errors)
    return (
        covered_total / required_total,
        complete_units / len(gold.units),
        covered_total,
        required_total,
    )


def _unit_complete_in_one_chunk(
    unit_index: int,
    start: int,
    end: int,
    chunks: list[_MappedChunk],
) -> bool:
    return any(
        _merge_ranges(chunk.spans_by_unit.get(unit_index, [])) == [(start, end)]
        for chunk in chunks
    )


def _clip_ranges(
    ranges: list[tuple[int, int]],
    start: int,
    end: int,
) -> list[tuple[int, int]]:
    clipped = [(max(start, left), min(end, right)) for left, right in ranges]
    return _merge_ranges([(left, right) for left, right in clipped if left < right])



def _report_missing_ranges(
    unit: GoldUnit,
    start: int,
    end: int,
    covered_ranges: list[tuple[int, int]],
    errors: list[EvaluationError],
) -> None:
    cursor = start
    for left, right in covered_ranges:
        if cursor < left:
            _add_missing_range(unit, cursor, left, errors)
        cursor = max(cursor, right)
    if cursor < end:
        _add_missing_range(unit, cursor, end, errors)


def _add_missing_range(
    unit: GoldUnit,
    start: int,
    end: int,
    errors: list[EvaluationError],
) -> None:
    positioned_spans = unit.positioned_spans()
    if not positioned_spans:
        errors.append(EvaluationError(
            code="CONTENT_MISSING",
            message=f"原子单元 {unit.id} 未被覆盖；GT 没有 source_span，无法定位源字符",
            unit_id=unit.id,
            element_id=unit.source_element_id,
        ))
        return
    for span, position in positioned_spans:
        left = max(start - position + span.start, span.start)
        right = min(end - position + span.start, span.end)
        if left < right:
            errors.append(EvaluationError(
                code="CONTENT_MISSING",
                message=f"源单元 {unit.id} 未被 chunk 覆盖的字符区间：[{left}, {right})",
                unit_id=unit.id, element_id=span.element_id, start=left, end=right,
            ))


def _score_boundaries(
    gold: ChunkGold,
    chunks: list[_MappedChunk],
    unit_chunks: dict[int, set[int]],
    errors: list[EvaluationError],
) -> BoundaryCounts:
    unit_indexes = {unit.id: index for index, unit in enumerate(gold.units)}
    counts = BoundaryCounts(tp=0, fp=0, fn=0)
    for boundary in gold.boundaries:
        after_index = unit_indexes[boundary.after]
        before_index = unit_indexes[boundary.before]
        is_cut = not unit_chunks[after_index].intersection(unit_chunks[before_index])
        if boundary.policy == "required" and is_cut:
            counts.tp += 1
        elif boundary.policy == "required":
            counts.fn += 1
            chunk_ids = _boundary_chunk_ids(after_index, before_index, chunks, unit_chunks)
            _add_boundary_error(errors, "BOUNDARY_MISSED", boundary, chunk_ids)
        elif boundary.policy == "forbidden" and is_cut:
            counts.fp += 1
            chunk_ids = _boundary_chunk_ids(after_index, before_index, chunks, unit_chunks)
            _add_boundary_error(errors, "FORBIDDEN_BOUNDARY", boundary, chunk_ids)
    return counts


def _add_boundary_error(
    errors: list[EvaluationError],
    code: str,
    boundary: BoundaryAnnotation,
    chunk_ids: list[str],
) -> None:
    message = f"预测边界与 GT {boundary.policy} 要求不符：{boundary.after} | {boundary.before}"
    errors.append(EvaluationError(
        code=code,
        message=message,
        after=boundary.after,
        before=boundary.before,
        chunk_ids=chunk_ids,
    ))


def _boundary_chunk_ids(
    after_index: int,
    before_index: int,
    chunks: list[_MappedChunk],
    unit_chunks: dict[int, set[int]],
) -> list[str]:
    indexes = unit_chunks[after_index] | unit_chunks[before_index]
    return [chunks[index].chunk_id for index in sorted(indexes)]


def _score_internal_splits(
    gold: ChunkGold,
    chunks: list[_MappedChunk],
    errors: list[EvaluationError],
    counts: BoundaryCounts,
) -> None:
    for unit_index, unit in enumerate(gold.units):
        positioned_spans = unit.positioned_spans()
        if not positioned_spans:
            continue
        _, start, end = _unit_interval(unit)
        pieces = sorted(
            (start, end, chunk.chunk_id)
            for chunk in chunks
            for start, end in chunk.spans_by_unit.get(unit_index, [])
        )
        for previous, current in zip(pieces, pieces[1:]):
            if previous[1] != current[0] or previous[2] == current[2]:
                continue
            if not start < current[0] < end:
                continue
            span, position = next(
                (span, position) for span, position in reversed(positioned_spans)
                if position <= current[0])
            split_at = span.start + current[0] - position
            counts.fp += 1
            errors.append(EvaluationError(
                code="ATOMIC_UNIT_SPLIT",
                message=f"原子单元 {unit.id} 内部在字符位置 {split_at} 被切开",
                unit_id=unit.id,
                chunk_ids=[previous[2], current[2]],
                element_id=span.element_id,
                start=split_at,
                end=split_at,
            ))


def _complete_report(
    gold: ChunkGold,
    alignment: _AlignmentResult,
    coverage: tuple[float | None, float | None, int | None, int | None],
    counts: BoundaryCounts,
) -> ChunkEvaluationReport:
    precision = _ratio(counts.tp, counts.tp + counts.fp)
    recall = _ratio(counts.tp, counts.tp + counts.fn)
    f1 = _ratio(2 * counts.tp, 2 * counts.tp + counts.fp + counts.fn)
    return ChunkEvaluationReport(
        case_id=gold.case_id,
        status="ok",
        alignment_mode=_alignment_mode(alignment.modes),
        coverage_basis=_coverage_basis(alignment.modes),
        counts=counts,
        boundary_metrics=BoundaryMetrics(precision=precision, recall=recall, f1=f1),
        content_coverage=coverage[0],
        unit_completeness=coverage[1],
        covered_characters=coverage[2],
        required_characters=coverage[3],
        errors=alignment.errors,
    )


def _incomplete_report(
    gold: ChunkGold,
    alignment: _AlignmentResult,
    coverage: tuple[float | None, float | None, int | None, int | None],
) -> ChunkEvaluationReport:
    return ChunkEvaluationReport(
        case_id=gold.case_id,
        status="alignment_insufficient",
        alignment_mode=_alignment_mode(alignment.modes),
        coverage_basis=_coverage_basis(alignment.modes),
        counts=None,
        boundary_metrics=None,
        content_coverage=coverage[0],
        unit_completeness=coverage[1],
        covered_characters=coverage[2],
        required_characters=coverage[3],
        errors=alignment.errors,
    )


def _alignment_mode(modes: set[str]) -> str | None:
    if not modes:
        return None
    return next(iter(modes)) if len(modes) == 1 else "mixed"


def _coverage_basis(
    modes: set[str],
) -> Literal["source_spans", "atomic_unit_ids", "source_element_ids", "mixed"] | None:
    if not modes:
        return None
    basis_by_mode = {
        "source_spans": "source_spans",
        "source_unit_ids": "source_element_ids",
        "source_element_ids": "source_element_ids",
    }
    bases = {basis_by_mode[mode] for mode in modes}
    return next(iter(bases)) if len(bases) == 1 else "mixed"


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None
