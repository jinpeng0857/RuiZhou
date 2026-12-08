"""PDF 矢量技术图页转为可检索图片资产时使用的数据结构。"""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qy_rag.schemas.evidence import NonblankText, PositiveInt, RawBoundingBox, Sha256


class VectorPageAssetSource(BaseModel):
    """描述由原 PDF 页面渲染出的无损来源派生图片。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: NonblankText
    element_id: NonblankText
    figure_id: NonblankText
    source_pdf_name: NonblankText
    source_pdf_path: NonblankText
    source_pdf_sha256: Sha256
    source_path: NonblankText
    page_no: PositiveInt
    bbox: RawBoundingBox
    caption: None = None
    figure_title: NonblankText | None = None
    caption_refs: list[str] = Field(default_factory=list)
    parser_name: Literal["pymupdf"] = "pymupdf"
    parser_version: NonblankText
    asset_kind: Literal["figure"] = "figure"
    render_method: Literal["pymupdf_page"] = "pymupdf_page"
    render_dpi: PositiveInt

    @model_validator(mode="after")
    def validate_figure_identity(self) -> Self:
        """保证页级图资产的元素 ID 和图片 ID 一致。"""
        if self.element_id != self.figure_id:
            raise ValueError("Vector page element_id must match figure_id")
        return self


class VectorPageRenderFailure(BaseModel):
    """保留矢量图页不可渲染的原因，不伪装成无图页面。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: NonblankText
    source_pdf_name: NonblankText
    source_pdf_path: NonblankText
    page_no: PositiveInt | None = None
    error_type: NonblankText
    failure_reason: NonblankText
