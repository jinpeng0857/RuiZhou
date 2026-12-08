"""重复页面与重复分块的来源数据模型。"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator


class PageEquivalenceGroup(BaseModel):
    """由页面像素摘要确认的一组物理等价页。"""

    model_config = ConfigDict(extra="forbid")

    group_id: str = Field(min_length=1)
    doc_id: str = Field(min_length=1)
    canonical_page_no: PositiveInt
    page_numbers: list[PositiveInt] = Field(min_length=2)
    pixel_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_pages(self) -> PageEquivalenceGroup:
        if len(self.page_numbers) != len(set(self.page_numbers)):
            raise ValueError("page equivalence groups must contain unique page numbers")
        if self.page_numbers != sorted(self.page_numbers):
            raise ValueError("page equivalence groups must be ordered by physical page number")
        if self.canonical_page_no != self.page_numbers[0]:
            raise ValueError("canonical_page_no must be the first physical page in the group")
        return self


class DuplicateChunkSource(BaseModel):
    """被同内容代表块合并的原始分块来源位置。"""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(min_length=1)
    parent_id: str | None = None
    chunk_index: int | None = None
    element_type: str = Field(min_length=1)
    page_numbers: list[PositiveInt] = Field(default_factory=list)
    table_id: str | None = None
    source_unit_ids: list[str] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)
    source_table_ids: list[str] = Field(default_factory=list)
    block_ids: list[str] = Field(default_factory=list)
    cell_ids: list[str] = Field(default_factory=list)
    figure_ids: list[str] = Field(default_factory=list)
    bboxes: list[dict[str, object]] = Field(default_factory=list)
    cell_provenance: list[dict[str, object]] = Field(default_factory=list)
    source_spans: list[dict[str, object]] = Field(default_factory=list)
