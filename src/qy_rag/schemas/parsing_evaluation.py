"""PDF 解析评估的人工基准、适配结果和 JSON 报告契约。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


BoundingBox = tuple[float, float, float, float]


def _validate_bbox(bbox: BoundingBox | None) -> BoundingBox | None:
    if bbox is None:
        return None
    left, top, right, bottom = bbox
    if left >= right or top >= bottom:
        raise ValueError("bbox must be [left, top, right, bottom] with positive area")
    return bbox


class ParseGoldElement(BaseModel):
    """人工确认的一个标题、列表项或表格标注。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    type: Literal["title", "list_item", "table"]
    text: str = ""
    source_ref: str | None = None
    bbox: BoundingBox | None = None

    @model_validator(mode="after")
    def validate_content_and_bbox(self) -> ParseGoldElement:
        _validate_bbox(self.bbox)
        if self.type != "table" and not self.text.strip():
            raise ValueError("title and list_item gold elements require text")
        return self


class ParsingGold(BaseModel):
    """一页或一个 PDF 坐标区域的人工核验基准。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    page_no: int = Field(ge=1)
    scope: Literal["full_page", "region"]
    exhaustive: bool
    reviewed: bool
    reference_text: str = ""
    elements: list[ParseGoldElement] = Field(default_factory=list)
    region_bbox: BoundingBox | None = None

    @model_validator(mode="after")
    def validate_review_and_scope(self) -> ParsingGold:
        if not self.reviewed:
            raise ValueError("gold must be manually reviewed before scoring")
        _validate_bbox(self.region_bbox)
        if self.scope == "region" and self.region_bbox is None:
            raise ValueError("region scope requires region_bbox in top-left PDF points")
        if self.scope == "full_page" and self.region_bbox is not None:
            raise ValueError("full_page scope must not define region_bbox")
        if self.scope == "region":
            for element in self.elements:
                if element.bbox and not _bbox_inside(element.bbox, self.region_bbox):
                    raise ValueError(f"gold element {element.id} bbox must be inside region_bbox")
        element_ids = [element.id for element in self.elements]
        if len(element_ids) != len(set(element_ids)):
            raise ValueError("gold element ids must be unique")
        return self


def _bbox_inside(bbox: BoundingBox, region: BoundingBox | None) -> bool:
    if region is None:
        return False
    left, top, right, bottom = bbox
    region_left, region_top, region_right, region_bottom = region
    return (region_left <= left and region_top <= top
            and right <= region_right and bottom <= region_bottom)


class ParsedElement(BaseModel):
    """评估器从已保存布局中实际读到的一个解析元素。"""

    model_config = ConfigDict(extra="forbid")

    element_id: str = Field(min_length=1)
    page_no: int = Field(ge=1)
    category: Literal["title", "list_item", "table", "other"]
    kind: str
    label: str
    text: str = ""
    source_ref: str | None = None
    bbox: BoundingBox | None = None
    reading_order: int = Field(default=0, ge=0)
    page_order: int = Field(default=0, ge=0)
    engine: str | None = None

    @model_validator(mode="after")
    def validate_bbox(self) -> ParsedElement:
        _validate_bbox(self.bbox)
        return self


class SelectedTextElement(BaseModel):
    """最终解析文件中一个有稳定来源 ID 的文本元素。"""

    model_config = ConfigDict(extra="forbid")

    element_id: str = Field(min_length=1)
    text: str
    page_no: int | None = Field(default=None, ge=1)
    source_ref: str | None = None


class AdapterTextElement(BaseModel):
    """适配器输出的文本及其源元素 ID。"""

    model_config = ConfigDict(extra="forbid")

    element_id: str = Field(min_length=1)
    text: str
    page_no: int | None = Field(default=None, ge=1)
    source_ref: str | None = None


class AdapterLoss(BaseModel):
    """最终解析文本在评估器适配过程中丢失或被改写的元素。"""

    model_config = ConfigDict(extra="forbid")

    element_id: str
    selected_text: str
    adapter_text: str | None = None
    page_no: int | None = Field(default=None, ge=1)
    source_ref: str | None = None


class AdapterTransferAudit(BaseModel):
    """最终选中布局与评估器所读统一文本之间的传递核对。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "data_loss"]
    page_no: int | None = Field(default=None, ge=1)
    selected_text_count: int = Field(ge=0)
    adapter_text_count: int = Field(ge=0)
    losses: list[AdapterLoss] = Field(default_factory=list)


class CandidatePageDiagnostic(BaseModel):
    """一个原始候选解析结果与最终选中页面的文本元素数对照。"""

    model_config = ConfigDict(extra="forbid")

    page_no: int = Field(ge=1)
    candidate_text_count: int = Field(ge=0)
    selected_text_count: int = Field(ge=0)
    count_difference: int
    candidate_engine_selected: bool | None


class CandidateDiagnostic(BaseModel):
    """可选的 ODL 或 MinerU 原始候选数量级诊断，不参与评分。"""

    model_config = ConfigDict(extra="forbid")

    engine: Literal["opendataloader", "mineru"]
    page: CandidatePageDiagnostic


class ParsingPrediction(BaseModel):
    """单份已保存的最终解析输出及评估器适配结果。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    parser: str
    elements: list[ParsedElement]
    transfer_audit: AdapterTransferAudit
    candidate: CandidateDiagnostic | None = None

    @model_validator(mode="after")
    def validate_element_ids(self) -> ParsingPrediction:
        element_ids = [element.element_id for element in self.elements]
        if len(element_ids) != len(set(element_ids)):
            raise ValueError("prediction element ids must be unique")
        return self


class ParsingEvaluationInput(BaseModel):
    """交给纯计算层的一份类型化评估输入。"""

    model_config = ConfigDict(extra="forbid")

    gold: ParsingGold
    prediction: ParsingPrediction


class RatioMetric(BaseModel):
    """保留分子、分母和比值；分母为零或不可知时比值为 null。"""

    model_config = ConfigDict(extra="forbid")

    numerator: int | None = Field(default=None, ge=0)
    denominator: int | None = Field(default=None, ge=0)
    value: float | None = Field(default=None, ge=0)


class CERMetrics(BaseModel):
    """字符错误率及字符级最小编辑路径计数。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "not_applicable", "alignment_insufficient"]
    substitutions: int | None = Field(default=None, ge=0)
    deletions: int | None = Field(default=None, ge=0)
    insertions: int | None = Field(default=None, ge=0)
    reference_characters: int | None = Field(default=None, ge=0)
    extra_output_characters: int | None = Field(default=None, ge=0)
    value: float | None = Field(default=None, ge=0)


class ElementCounts(BaseModel):
    """关键元素检测的计数及可确认的标注、预测规模。"""

    model_config = ConfigDict(extra="forbid")

    tp: int | None = Field(default=None, ge=0)
    fp: int | None = Field(default=None, ge=0)
    fn: int | None = Field(default=None, ge=0)
    gold_count: int = Field(ge=0)
    prediction_count: int = Field(ge=0)


class ElementTypeMetrics(BaseModel):
    """单个元素类别的检测指标。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "alignment_insufficient"]
    counts: ElementCounts
    precision: RatioMetric
    recall: RatioMetric
    f1: RatioMetric


class ParsingError(BaseModel):
    """一条可定位的漏识别、误识别或对齐错误。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1)
    page_no: int = Field(ge=1)
    message: str = Field(min_length=1)
    element_type: Literal["title", "list_item", "table"] | None = None
    gold_element_id: str | None = None
    prediction_element_id: str | None = None
    source_ref: str | None = None
    bbox: BoundingBox | None = None


class ParsingEvaluationReport(BaseModel):
    """单页 PDF 解析评估报告。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str
    page_no: int = Field(ge=1)
    parser: str
    scope: Literal["full_page", "region"]
    exhaustive: bool
    region_bbox: BoundingBox | None = None
    status: Literal["ok", "alignment_insufficient"]
    cer: CERMetrics
    elements_by_type: dict[str, ElementTypeMetrics]
    overall: ElementTypeMetrics
    transfer_audit: AdapterTransferAudit
    candidate: CandidateDiagnostic | None = None
    errors: list[ParsingError] = Field(default_factory=list)

