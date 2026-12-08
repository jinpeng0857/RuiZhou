"""检索参数及其跨入口共用的数值约束。"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_TOP_K = 8
DEFAULT_LAMBDA_MULT = 0.85
MAX_SEARCH_TOP_K = 20

TopKValue = Annotated[int, Field(strict=True, ge=1)]
CandidateKValue = Annotated[int, Field(strict=True, ge=1)]
WindowRadiusValue = Annotated[int, Field(strict=True, ge=0)]


class RetrievalParameters(BaseModel):
    """检索器使用的候选数、返回数和上下文窗口参数。"""

    model_config = {"extra": "forbid"}

    top_k: TopKValue = DEFAULT_TOP_K
    candidate_k: CandidateKValue | None = None
    window_radius: WindowRadiusValue = 1
    lambda_mult: float = Field(default=DEFAULT_LAMBDA_MULT, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_candidate_k(self) -> RetrievalParameters:
        if self.candidate_k is not None and self.candidate_k < self.top_k:
            raise ValueError("candidate_k must be greater than or equal to top_k")
        return self

    @property
    def effective_candidate_k(self) -> int:
        """返回向量召回阶段实际请求的候选子块数。"""
        if self.candidate_k is not None:
            return self.candidate_k
        return self.top_k * 4


class ImageBinding(BaseModel):
    """同一发布中来源单元与图片资产的可核验关联。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    source_unit_ids: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)
    asset_ref: str = Field(min_length=1)
    figure_id: str | None = None
    page_no: int = Field(ge=1)
    relation_type: Literal["parser", "table_row", "figure_reference", "geometric"]
    evidence: dict[str, Any] = Field(default_factory=dict)


def select_image_bindings(metadata: dict[str, Any]) -> list[ImageBinding]:
    """按来源单元与实际字符区间选择可引用关系，不从缺失区间推测命中。"""
    source_ids = set(metadata.get("source_unit_ids", []))
    spans = metadata.get("source_spans", [])
    selected = []
    for raw in metadata.get("image_bindings", []):
        binding = ImageBinding.model_validate(raw)
        if not source_ids.intersection(binding.source_unit_ids):
            continue
        anchors = binding.evidence.get("source_spans", [])
        if anchors and not any(
            anchor["element_id"] == span.get("element_id")
            and anchor["start"] < span["end"] and span["start"] < anchor["end"]
            for anchor in anchors for span in spans):
            continue
        selected.append(binding)
    return selected
