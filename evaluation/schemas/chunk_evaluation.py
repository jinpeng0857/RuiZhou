"""人工分块基准、来源映射和评估报告的数据契约。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SourceSpan(BaseModel):
    """原子源文本中的 0 起始半开字符区间。"""

    model_config = ConfigDict(extra="forbid")

    element_id: str = Field(min_length=1)
    start: int = Field(ge=0)
    end: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_order(self) -> SourceSpan:
        if self.start >= self.end:
            raise ValueError("source span must be a non-empty half-open range")
        return self


class GoldUnit(BaseModel):
    """人工确认的一个应保持完整的源文本单元。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    source_element_id: str | None = Field(default=None, min_length=1)
    source_span: SourceSpan | None = None
    source_spans: list[SourceSpan] = Field(default_factory=list)

    @model_validator(mode="after")
    def bind_source_element(self) -> GoldUnit:
        if self.source_spans:
            if self.source_span is not None or self.source_element_id is not None:
                raise ValueError("source_spans cannot be mixed with a single source anchor")
            if sum(span.end - span.start for span in self.source_spans) != len(self.text):
                raise ValueError("source_spans must cover the full Gold unit text")
            return self
        if self.source_span is None:
            return self
        span_element_id = self.source_span.element_id
        if self.source_element_id and self.source_element_id != span_element_id:
            raise ValueError("source_element_id must match source_span.element_id")
        self.source_element_id = span_element_id
        return self

    def positioned_spans(self) -> list[tuple[SourceSpan, int]]:
        """将有序来源区间映射到单元坐标，单区间沿用物理偏移。"""
        if self.source_span:
            return [(self.source_span, self.source_span.start)]
        position = 0
        positioned = []
        for span in self.source_spans:
            positioned.append((span, position))
            position += span.end - span.start
        return positioned


class BoundaryAnnotation(BaseModel):
    """两个相邻原子单元之间的人工边界要求。"""

    model_config = ConfigDict(extra="forbid")

    after: str = Field(min_length=1)
    before: str = Field(min_length=1)
    policy: Literal["required", "optional", "forbidden"]


class ChunkGold(BaseModel):
    """一份已复核、有顺序的原子单元和边界基准。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    reviewed: bool
    units: list[GoldUnit] = Field(min_length=1)
    boundaries: list[BoundaryAnnotation]
    doc_id: str | None = Field(default=None, min_length=1)
    page_numbers: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_review_and_boundaries(self) -> ChunkGold:
        if not self.reviewed:
            raise ValueError("gold must be manually reviewed before scoring")
        if any(page_number < 1 for page_number in self.page_numbers):
            raise ValueError("page_numbers must contain positive page numbers")
        if len(self.page_numbers) != len(set(self.page_numbers)):
            raise ValueError("page_numbers must be unique")
        unit_ids = [unit.id for unit in self.units]
        if len(unit_ids) != len(set(unit_ids)):
            raise ValueError("gold unit ids must be unique")
        expected = list(zip(unit_ids, unit_ids[1:]))
        actual = [(item.after, item.before) for item in self.boundaries]
        if actual != expected:
            raise ValueError("boundaries must label each adjacent unit pair in order")
        self._validate_source_spans()
        return self

    def _validate_source_spans(self) -> None:
        spans_by_element: dict[str, list[tuple[int, int]]] = {}
        for unit in self.units:
            for span, _ in unit.positioned_spans():
                spans_by_element.setdefault(span.element_id, []).append((span.start, span.end))
        for spans in spans_by_element.values():
            for previous, current in zip(spans, spans[1:]):
                if previous[0] >= current[0] or previous[1] > current[0]:
                    raise ValueError("gold source spans must follow unit order and must not overlap")


class ChunkPrediction(BaseModel):
    """单个检索子块及其可验证的来源映射。"""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(min_length=1)
    source_unit_ids: list[str] = Field(default_factory=list)
    source_spans: list[SourceSpan] = Field(default_factory=list)
    block_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_sources(self) -> ChunkPrediction:
        for values in (self.source_unit_ids, self.block_ids):
            if len(values) != len(set(values)):
                raise ValueError("chunk source ids must be unique within a chunk")
        return self


class BoundaryCounts(BaseModel):
    """边界真阳性、假阳性和假阴性数量。"""

    model_config = ConfigDict(extra="forbid")

    tp: int = Field(ge=0)
    fp: int = Field(ge=0)
    fn: int = Field(ge=0)


class BoundaryMetrics(BaseModel):
    """边界 Precision、Recall 和 F1；零分母用 null 表示。"""

    model_config = ConfigDict(extra="forbid")

    precision: float | None = Field(ge=0, le=1)
    recall: float | None = Field(ge=0, le=1)
    f1: float | None = Field(ge=0, le=1)


class EvaluationError(BaseModel):
    """一项可定位的边界、覆盖或对齐问题。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    unit_id: str | None = None
    after: str | None = None
    before: str | None = None
    chunk_ids: list[str] = Field(default_factory=list)
    element_id: str | None = None
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)


class ChunkEvaluationReport(BaseModel):
    """分块边界和源内容覆盖评估结果。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    status: Literal["ok", "alignment_insufficient"]
    alignment_mode: str | None
    coverage_basis: Literal[
        "source_spans", "atomic_unit_ids", "source_element_ids", "mixed"
    ] | None
    counts: BoundaryCounts | None
    boundary_metrics: BoundaryMetrics | None
    content_coverage: float | None = Field(ge=0, le=1)
    unit_completeness: float | None = Field(ge=0, le=1)
    covered_characters: int | None = Field(default=None, ge=0)
    required_characters: int | None = Field(default=None, ge=0)
    errors: list[EvaluationError] = Field(default_factory=list)
