"""图片资产人工基准、清单适配结果和评估报告契约。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qy_rag.schemas.evidence import RawBoundingBox, Sha256


class ManualLabelCheck(BaseModel):
    """人工对照的一条原图与展示图标签记录。"""

    model_config = ConfigDict(extra="forbid")

    label_id: str = Field(min_length=1)
    expected: str = Field(min_length=1)
    raw_observed: str | None = None
    display_observed: str | None = None
    structure_issues: list[str] = Field(default_factory=list)


class ImageContentReview(BaseModel):
    """一张预期图与当前提取资产的人工裁决。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal[
        "pending", "correct_complete", "incomplete", "abnormal", "uncertain",
    ] = "pending"
    asset_id: str | None = None
    asset_file_sha256: Sha256 | None = None
    reviewer: str | None = None
    reviewed_at: str | None = None
    notes: str | None = None


class AssetContentReview(BaseModel):
    """一条无法直接映射 Gold 实例的预测资产裁决。"""

    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(min_length=1)
    status: Literal[
        "pending", "matched", "false_positive", "fragment", "page_render", "uncertain",
    ] = "pending"
    image_category: Literal["ordinary_image", "exploded_view", "unknown"] = "unknown"
    in_table: bool | None = None
    asset_file_sha256: Sha256 | None = None
    reviewer: str | None = None
    reviewed_at: str | None = None
    notes: str | None = None


class ImageInstanceGold(BaseModel):
    """原始 PDF 页面上人工标注的图像实例。"""

    model_config = ConfigDict(extra="forbid")

    image_id: str = Field(min_length=1)
    page_no: int = Field(ge=1)
    bbox: RawBoundingBox | None = None
    bbox_normalized: tuple[float, float, float, float] | None = None
    image_type: str = Field(min_length=1)
    image_category: Literal["ordinary_image", "exploded_view", "unknown"] = "unknown"
    in_table: bool | None = None
    source_kind: Literal["embedded_raster", "pdf_vector"] | None = None
    figure_title: str | None = None
    section_title: str | None = None
    related_element_ids: list[str] = Field(default_factory=list)
    raw_sha256: Sha256 | None = None
    manual_label_checks: list[ManualLabelCheck] = Field(default_factory=list)
    content_review: ImageContentReview = Field(default_factory=ImageContentReview)

    @model_validator(mode="after")
    def validate_unique_annotations(self) -> ImageInstanceGold:
        if self.bbox is not None and (self.bbox[0] >= self.bbox[2] or self.bbox[1] >= self.bbox[3]):
            raise ValueError("bbox must have positive width and height")
        if self.bbox_normalized is not None:
            x0, y0, x1, y1 = self.bbox_normalized
            if (x0 < 0 or y0 < 0 or x1 > 1 or y1 > 1 or x0 >= x1 or y0 >= y1):
                raise ValueError("bbox_normalized must be an ordered box inside the page")
        element_ids = self.related_element_ids
        if len(element_ids) != len(set(element_ids)):
            raise ValueError("related_element_ids must be unique per image")
        label_ids = [check.label_id for check in self.manual_label_checks]
        if len(label_ids) != len(set(label_ids)):
            raise ValueError("manual label check IDs must be unique per image")
        return self


class ImageAssetGold(BaseModel):
    """一份 PDF 版本的逐页图片基准及其复核状态。

    reviewed 表示独立复核者确认了当前标注。
    exhaustive 表示 scope_pages 中的每一页都已清点全部目标图片。
    """

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    reviewed: bool
    exhaustive: bool
    scope_reviewed: bool = False
    reviewer: str | None = None
    reviewed_at: str | None = None
    source_pdf_path: str | None = None
    source_pdf_sha256: Sha256 | None = None
    scope_pages: list[int] | None = None
    relations_exhaustive: bool = False
    images: list[ImageInstanceGold] = Field(default_factory=list)
    asset_reviews: list[AssetContentReview] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_gold(self) -> ImageAssetGold:
        if self.exhaustive and not self.scope_pages:
            raise ValueError("exhaustive image gold must declare its checked pages")
        image_ids = [image.image_id for image in self.images]
        if len(image_ids) != len(set(image_ids)):
            raise ValueError("image_id values must be unique within a document")
        if self.scope_pages is not None:
            if not self.scope_pages or min(self.scope_pages) < 1:
                raise ValueError("scope_pages must contain positive page numbers")
            if len(self.scope_pages) != len(set(self.scope_pages)):
                raise ValueError("scope_pages values must be unique")
            if any(image.page_no not in self.scope_pages for image in self.images):
                raise ValueError("all gold image pages must be inside scope_pages")
        return self


class ImageAssetRecord(BaseModel):
    """从旧 JSONL 或发布清单归一化的一条图片资产实例。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    asset_id: str
    doc_id: str
    page_no: int | None = Field(default=None, ge=1)
    bbox: RawBoundingBox | None = None
    source_kind: Literal["embedded_raster", "pdf_vector"]
    asset_path: str | None = None
    raw_path: str | None = None
    display_path: str | None = None
    asset_sha256: Sha256 | None = None
    raw_sha256: Sha256 | None = None
    source_pdf_name: str | None = None
    source_pdf_path: str | None = None
    source_pdf_sha256: Sha256 | None = None
    figure_title: str | None = None
    section_title: str | None = None
    related_element_ids: tuple[str, ...] = ()
    related_chunk_ids: tuple[str, ...] = ()
    relation_anchor_ids: tuple[str, ...] = ()
    asset_kind: str | None = None
    cell_id: str | None = None
    in_table: bool | None = None
    image_category: Literal["ordinary_image", "exploded_view", "unknown"] | None = None
    render_method: str | None = None

    @property
    def is_page_render(self) -> bool:
        """整页矢量兜底渲染不是独立图片实例。"""
        return self.asset_kind == "vector_page"


class RatioMetric(BaseModel):
    """带分子、分母和不可计算状态的比例。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal[
        "available", "reviewed_subset", "incomplete_gold", "not_applicable",
        "unaligned", "no_denominator", "unreviewed_gold",
    ]
    numerator: int | None = Field(default=None, ge=0)
    denominator: int | None = Field(default=None, ge=0)
    value: float | None = Field(default=None, ge=0, le=1)


class ExtractionMetrics(BaseModel):
    """图片实例一对一匹配的计数及 P/R/F1。"""

    true_positive: int = Field(ge=0)
    false_positive: int | None = Field(default=None, ge=0)
    false_negative: int = Field(ge=0)
    unaligned: int = Field(ge=0)
    precision: RatioMetric
    recall: RatioMetric
    f1: RatioMetric


class RelationMetrics(BaseModel):
    """经图片实例对齐后的图文关系边指标。"""

    true_positive: int = Field(ge=0)
    false_positive: int | None = Field(default=None, ge=0)
    false_negative: int = Field(ge=0)
    unaligned: int = Field(ge=0)
    precision: RatioMetric
    recall: RatioMetric
    f1: RatioMetric


class EnhancementMetrics(BaseModel):
    """人工标签对照的原图、展示图可读性及结构问题。"""

    raw_readability: RatioMetric
    display_readability: RatioMetric
    degraded_labels: list[str]
    structure_issues: list[str]


class ImageAssetFinding(BaseModel):
    """逐图或逐资产的可复核问题。"""

    image_id: str | None = None
    asset_id: str | None = None
    code: str
    message: str


class AssetArtifactCheck(BaseModel):
    """资产清单中一条记录的逐文件完整性结果。"""

    asset_id: str
    page_no: int | None
    raw_path: str | None
    asset_path: str | None
    display_path: str | None
    asset_file_sha256: Sha256 | None = None
    raw_integrity: bool
    asset_integrity: bool | None
    asset_decodable: bool
    display_decodable: bool | None
    issue_codes: list[str] = Field(default_factory=list)


class ImageAssetMatch(BaseModel):
    """一条唯一的位置匹配及其内容复核状态。"""

    image_id: str
    asset_id: str
    page_no: int
    bbox_iou: float = Field(ge=0, le=1)
    image_category: Literal["ordinary_image", "exploded_view", "unknown"]
    in_table: bool | None
    content_review_status: Literal[
        "pending", "correct_complete", "incomplete", "abnormal", "uncertain",
    ]


class ImageAssetGroupPassMetrics(BaseModel):
    """表格内图片或爆炸图的独立内容通过统计。"""

    group: Literal["table_image", "exploded_view"]
    expected_count: int = Field(ge=0)
    position_matched_count: int = Field(ge=0)
    missing_count: int = Field(ge=0)
    unaligned_count: int = Field(ge=0)
    false_positive_count: int = Field(ge=0)
    pending_asset_review_count: int = Field(ge=0)
    content_passed_count: int = Field(ge=0)
    incomplete_count: int = Field(ge=0)
    abnormal_count: int = Field(ge=0)
    uncertain_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)


class ImageAssetEvaluationReport(BaseModel):
    """单文档图片资产质量评估结果。"""

    doc_id: str
    status: Literal["ok", "partial", "unaligned"]
    reviewed: bool = False
    source_pdf_sha256: str | None
    version_basis: Literal["gold", "single_manifest_version", "unaligned"]
    bbox_iou_threshold: float = Field(ge=0, le=1)
    scope_pages: list[int]
    exhaustive: bool
    gold_image_count: int = Field(ge=0)
    asset_instance_count: int = Field(ge=0)
    image_metrics: ExtractionMetrics
    original_integrity: RatioMetric
    asset_validity: RatioMetric
    title_hit_rate: RatioMetric
    title_pending_count: int = Field(ge=0)
    relation_metrics: RelationMetrics
    enhancement: EnhancementMetrics
    findings: list[ImageAssetFinding]
    record_checks: list[AssetArtifactCheck] = Field(default_factory=list)
    matches: list[ImageAssetMatch] = Field(default_factory=list)
    page_render_count: int = Field(default=0, ge=0)
    page_render_asset_ids: list[str] = Field(default_factory=list)
    content_pass_rate: RatioMetric = Field(
        default_factory=lambda: RatioMetric(status="unreviewed_gold"),
    )
    table_image_passes: ImageAssetGroupPassMetrics = Field(
        default_factory=lambda: ImageAssetGroupPassMetrics(
            group="table_image", expected_count=0, position_matched_count=0,
            missing_count=0, unaligned_count=0, false_positive_count=0,
            pending_asset_review_count=0,
            content_passed_count=0, incomplete_count=0, abnormal_count=0,
            uncertain_count=0, pending_count=0,
        ),
    )
    exploded_view_passes: ImageAssetGroupPassMetrics = Field(
        default_factory=lambda: ImageAssetGroupPassMetrics(
            group="exploded_view", expected_count=0, position_matched_count=0,
            missing_count=0, unaligned_count=0, false_positive_count=0,
            pending_asset_review_count=0,
            content_passed_count=0, incomplete_count=0, abnormal_count=0,
            uncertain_count=0, pending_count=0,
        ),
    )
