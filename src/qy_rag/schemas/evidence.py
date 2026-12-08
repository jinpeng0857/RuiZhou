"""原件身份、发布代次、来源锚点和引用的字段契约。"""

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


def _require_nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("字段不能为空白")
    return value


def _validate_bbox_order(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    left, top, right, bottom = box
    if left > right or top > bottom:
        raise ValueError("bbox 坐标顺序必须为左、上、右、下")
    return box


def _validate_charspan(span: tuple[int, int]) -> tuple[int, int]:
    start, end = span
    if start >= end:
        raise ValueError("charspan 必须是非空的半开区间")
    return span


ElementKind = Literal["text_block", "table", "table_cell", "figure", "page"]
TextClass = Literal["extracted", "derived", "generated"]
ReviewStatus = Literal["verified", "needs_review", "rejected"]
NonblankText = Annotated[str, Field(strict=True), AfterValidator(_require_nonblank)]
Sha256 = Annotated[str, Field(strict=True, min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")]
PositiveInt = Annotated[int, Field(strict=True, ge=1)]
NonnegativeInt = Annotated[int, Field(strict=True, ge=0)]
PointCoordinate = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
NormalizedCoordinate = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
RawBoundingBox = Annotated[
    tuple[PointCoordinate, PointCoordinate, PointCoordinate, PointCoordinate],
    AfterValidator(_validate_bbox_order),
]
NormalizedBoundingBox = Annotated[
    tuple[NormalizedCoordinate, NormalizedCoordinate, NormalizedCoordinate, NormalizedCoordinate],
    AfterValidator(_validate_bbox_order),
]
CharacterSpan = Annotated[
    tuple[NonnegativeInt, NonnegativeInt],
    AfterValidator(_validate_charspan),
]


class DocIdentity(BaseModel):
    """资料清单提供的业务身份及源 PDF 的完整指纹。"""

    model_config = ConfigDict(extra="forbid")

    doc_key: NonblankText
    source_path: NonblankText
    business_version: NonblankText | None = None
    applicable_models: list[NonblankText] = Field(default_factory=list)
    content_sha256: Sha256


class EvidenceRelease(BaseModel):
    """由调用方显式提供的登记字段。"""

    model_config = ConfigDict(extra="forbid")

    doc_key: NonblankText
    release_id: NonblankText
    version_id: PositiveInt | None = None
    business_version: NonblankText | None = None
    applicable_models: list[NonblankText] = Field(default_factory=list)


class TableReference(BaseModel):
    """物理单元格的原表 ID 与从零开始的行列。"""

    model_config = ConfigDict(extra="forbid")

    table_id: NonblankText
    row: NonnegativeInt
    col: NonnegativeInt


class SourceAnchor(BaseModel):
    """绑定发布代次、物理元素与不可变原文的定位记录。"""

    model_config = ConfigDict(extra="forbid")

    anchor_id: NonblankText
    doc_key: NonblankText
    version_id: PositiveInt | None = None
    release_id: NonblankText
    element_kind: ElementKind
    element_uid: NonblankText
    page_no: PositiveInt
    bbox: RawBoundingBox | None = None
    bbox_norm: NormalizedBoundingBox | None = None
    charspan: CharacterSpan | None = None
    table_ref: TableReference | None = None
    quote_sha256: Sha256
    engine: NonblankText
    engine_version: NonblankText | None = None
    artifact_sha256: Sha256
    source_ref: str | None = None
    text_class: TextClass
    review_status: ReviewStatus = "needs_review"

    @model_validator(mode="after")
    def validate_table_ref(self) -> Self:
        """仅单元格锚点带物理表格引用，且该引用为必填项。"""
        if (self.element_kind == "table_cell") != (self.table_ref is not None):
            raise ValueError("table_ref 必须且只能用于单元格锚点")
        return self


class Citation(BaseModel):
    """呈现在答案中的单条来源引用。"""

    model_config = ConfigDict(extra="forbid")

    anchor_id: NonblankText
    doc_title: NonblankText
    business_version: NonblankText | None = None
    page_no: PositiveInt
    section_path: list[NonblankText] = Field(default_factory=list)
    element_kind: ElementKind
    release_id: NonblankText
    quote: str
    bbox_norm: NormalizedBoundingBox | None = None
    page_image_url: NonblankText | None = None
    crop_url: NonblankText | None = None
    text_class: TextClass
    review_status: ReviewStatus


class AnchorPrecision(BaseModel):
    """清单中按定位能力统计的锚点数量。"""

    model_config = ConfigDict(extra="forbid")

    page_only_count: NonnegativeInt
    missing_bbox_count: NonnegativeInt
    missing_charspan_count: NonnegativeInt


class EvidenceManifest(BaseModel):
    """登记此次导出的源文件和锚点指纹。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    identity: DocIdentity
    doc_id: NonblankText
    release_id: NonblankText
    version_id: PositiveInt | None = None
    text_artifact_path: NonblankText
    text_artifact_sha256: Sha256
    anchors_sha256: Sha256
    anchor_count: NonnegativeInt
    unanchored_cell_count: NonnegativeInt
    precision: AnchorPrecision
