"""数据清洗评估的人工基准、来源元素和 JSON 报告契约。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


CleaningAction = Literal["remove", "keep", "normalize", "skip"]
CleaningSourceType = Literal[
    "layout_block", "table_cell", "table_caption", "figure_caption",
]
AlignmentMethod = Literal[
    "source_id", "charspan", "source_ref", "bbox", "unique_text", "combined_range",
    "removed", "unaligned",
]


class CleaningGoldItem(BaseModel):
    """人工核验的一个清洗前元素及预期处理动作。"""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    text: str = ""
    action: CleaningAction
    expected_text: str | None = None

    @model_validator(mode="after")
    def validate_action_text(self) -> CleaningGoldItem:
        if self.action != "skip" and not self.text.strip():
            raise ValueError("remove, keep, and normalize items require non-empty text")
        if self.action == "normalize":
            if self.expected_text is None or not self.expected_text.strip():
                raise ValueError("normalize items require non-empty expected_text")
        elif self.expected_text is not None:
            raise ValueError("expected_text is only valid for normalize items")
        return self


class CleaningGold(BaseModel):
    """一个已人工审阅的清洗评估范围。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    reviewed: bool
    exhaustive: bool
    items: list[CleaningGoldItem]

    @model_validator(mode="after")
    def validate_gold(self) -> CleaningGold:
        if not self.reviewed:
            raise ValueError("cleaning gold must be manually reviewed before scoring")
        source_ids = [item.source_id for item in self.items]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("cleaning gold source_id values must be unique")
        return self


class CleaningSourceElement(BaseModel):
    """从清洗前或清洗后 DocumentRecord 适配出的可追溯文字元素。"""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    source_type: CleaningSourceType
    text: str
    page_no: int | None = Field(default=None, ge=1)
    bbox: tuple[float, float, float, float] | None = None
    charspan: tuple[int, int] | None = None
    source_ref: str | None = None


class MetricRatio(BaseModel):
    """带分子、分母和空分母语义的比率。"""

    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    value: float | None = Field(default=None, ge=0, le=1)


class CleaningDeletionMetrics(BaseModel):
    """以正确删除噪声为正类的分类计数与指标。"""

    status: Literal["complete", "incomplete_gold", "unaligned"]
    true_positive: int = Field(ge=0)
    false_positive: int = Field(ge=0)
    false_negative: int = Field(ge=0)
    precision: MetricRatio
    recall: MetricRatio
    noise_removal_rate: MetricRatio
    f1: MetricRatio


class CleaningContentMetrics(BaseModel):
    """有效内容完整、部分损坏、完全丢失的互斥分布。"""

    scope_status: Literal["complete_scope", "reviewed_subset"]
    fully_preserved_count: int = Field(ge=0)
    partially_damaged_count: int = Field(ge=0)
    fully_lost_count: int = Field(ge=0)
    denominator: int = Field(ge=0)
    fully_preserved_rate: MetricRatio
    partially_damaged_rate: MetricRatio
    fully_lost_rate: MetricRatio

    @model_validator(mode="after")
    def validate_distribution(self) -> CleaningContentMetrics:
        classified_count = (
            self.fully_preserved_count
            + self.partially_damaged_count
            + self.fully_lost_count
        )
        if classified_count != self.denominator:
            raise ValueError("valid-content outcome counts must sum to denominator")
        return self


class CleaningFinding(BaseModel):
    """一条需要复核的元素级清洗结果。"""

    source_id: str
    expected_action: CleaningAction
    actual_result: str
    code: str
    alignment: AlignmentMethod
    expected_text: str
    actual_text: str | None = None


class CleaningEvaluationReport(BaseModel):
    """数据清洗质量评估报告。"""

    case_id: str
    doc_id: str
    status: Literal["ok", "partial"]
    exhaustive: bool
    input_element_count: int = Field(ge=0)
    output_element_count: int = Field(ge=0)
    skipped_count: int = Field(ge=0)
    unaligned_count: int = Field(ge=0)
    deletion_metrics: CleaningDeletionMetrics
    valid_content: CleaningContentMetrics
    findings: list[CleaningFinding]
