"""离线发布的图证据、原件、独立副本及图文关系契约。"""

from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from qy_rag.schemas.evidence import NonblankText, PositiveInt, RawBoundingBox, ReviewStatus, Sha256


def _require_absolute_path(value: str) -> str:
    paths = (PurePosixPath(value), PureWindowsPath(value))
    if not any(path.is_absolute() for path in paths) or any(".." in path.parts for path in paths):
        raise ValueError("原件路径必须为绝对路径且不能含父目录段")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("原件路径不能含控制字符")
    return value


ScopedId = Annotated[str, Field(strict=True, min_length=1, max_length=255,
                                pattern=r"^[^\s./\\:\x00-\x1f\x7f][^\s/\\:\x00-\x1f\x7f]*$")]
AnchorId = Annotated[str, Field(strict=True, min_length=68, max_length=68, pattern=r"^anc_[0-9a-f]{64}$")]
AssetId = Annotated[str, Field(strict=True, min_length=70, max_length=70, pattern=r"^asset_[0-9a-f]{64}$")]
RelationId = Annotated[str, Field(strict=True, min_length=68, max_length=68, pattern=r"^rel_[0-9a-f]{64}$")]
SidecarPath = Annotated[str, Field(strict=True, pattern=r"^(originals|derived)/[0-9a-f]{64}$")]
AbsoluteSourcePath = Annotated[NonblankText, AfterValidator(_require_absolute_path)]
DecisionBasis = Literal["manual_review", "confirmed_source_reference"]


class FigureScope(BaseModel):
    """明确指定发布代次和文档，供清单及其记录核对归属。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_key: ScopedId
    doc_id: ScopedId
    release_id: ScopedId

    @property
    def scope(self) -> tuple[str, str, str]:
        """返回可直接比较的业务文档、物理文档和发布代次。"""
        return self.doc_key, self.doc_id, self.release_id


class FigureEvidence(FigureScope):
    """单个图片实例及其原件位置。相同原件可以服务多个实例。"""

    figure_id: ScopedId
    asset_id: AssetId
    anchor_id: AnchorId
    page_no: PositiveInt
    bbox: RawBoundingBox | None
    figure_title: NonblankText | None = None
    figure_title_anchor_id: AnchorId | None = None
    section_title: NonblankText | None = None
    caption: None = None
    source_kind: Literal["raster", "pdf"]
    source_pdf_path: AbsoluteSourcePath
    source_sha256: Sha256
    asset_sha256: Sha256
    asset_ref: SidecarPath | AbsoluteSourcePath
    raw_asset_ref: SidecarPath | AbsoluteSourcePath
    display_asset_ref: SidecarPath | None = None
    related_chunk_ids: tuple[ScopedId, ...] = ()
    review_status: ReviewStatus

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        """核对原件指纹、路径和图题定位。"""
        expected = f"originals/{self.asset_sha256}"
        if self.source_kind == "pdf":
            if self.asset_sha256 != self.source_sha256:
                raise ValueError("PDF 原件的哈希须与源 PDF 一致")
            expected = self.source_pdf_path
        if self.asset_ref != expected or self.raw_asset_ref != expected:
            raise ValueError("原件引用须绑定对应的内容哈希或源 PDF")
        if self.display_asset_ref and not self.display_asset_ref.startswith("derived/"):
            raise ValueError("展示副本必须保存在 derived 目录")
        if self.figure_title_anchor_id and (not self.figure_title or self.figure_title_anchor_id == self.anchor_id):
            raise ValueError("图题须使用单独的文字锚点")
        has_location = self.bbox is not None and self.bbox[0] < self.bbox[2] and self.bbox[1] < self.bbox[3]
        if self.review_status == "verified" and not (has_location and self.figure_title_anchor_id):
            raise ValueError("图证据核验需要非空图框和独立图题锚点")
        return self


class AssetVariant(FigureScope):
    """派生副本的原件引用、哈希和变换。"""

    asset_id: AssetId
    source_sha256: Sha256
    variant_kind: Literal["crop", "enhanced", "highlight"]
    variant_sha256: Sha256
    asset_ref: SidecarPath
    transformation: NonblankText | None = None

    @model_validator(mode="after")
    def validate_asset_ref(self) -> Self:
        """限制派生文件路径为其内容哈希。"""
        if self.asset_ref != f"derived/{self.variant_sha256}":
            raise ValueError("派生副本路径与其内容哈希必须一致")
        return self


class RelationDecision(FigureScope):
    """调用方显式提交的图文关系核验状态及依据。"""

    figure_id: ScopedId
    target_anchor_id: AnchorId
    chunk_id: ScopedId
    basis: DecisionBasis
    evidence: NonblankText
    review_status: ReviewStatus


class FigureRelation(FigureScope):
    """图锚点和正文/表格锚点之间的关联与核验状态。"""

    relation_id: RelationId
    asset_id: AssetId
    figure_id: ScopedId
    anchor_id: AnchorId
    target_anchor_id: AnchorId
    chunk_id: ScopedId | None = None
    basis: Literal["parser_reference", "manual_review", "confirmed_source_reference"]
    evidence: NonblankText
    review_status: ReviewStatus

    @model_validator(mode="after")
    def validate_basis(self) -> Self:
        """解析器引用只能形成待复核候选，确认决定必须绑定分块。"""
        if self.anchor_id == self.target_anchor_id:
            raise ValueError("图文关系不能指向原图锚点")
        if self.basis == "parser_reference":
            if self.review_status != "needs_review" or self.chunk_id is not None:
                raise ValueError("解析器关系只能形成待复核候选")
        elif self.chunk_id is None:
            raise ValueError("显式关系决定需要分块 ID")
        return self


class FigureFailure(FigureScope):
    """原件路径不可读时保留问题和对应图片实例。"""

    asset_id: AssetId
    figure_id: ScopedId
    reason: Literal["missing_raster", "unreadable_raster"]
    source_path: NonblankText


class FigureSource(FigureScope):
    """构建所依赖的原始 PDF 与解析布局身份。"""

    source_pdf_path: AbsoluteSourcePath
    source_pdf_sha256: Sha256
    layout_sha256: Sha256
    version_id: PositiveInt | None = None


class FigureManifest(FigureSource):
    """一次完整的离线发布，记录数据家系以及待复核状态。"""

    schema_version: Literal["1.0"] = "1.0"
    figures: tuple[FigureEvidence, ...]
    relations: tuple[FigureRelation, ...] = ()
    variants: tuple[AssetVariant, ...] = ()
    failures: tuple[FigureFailure, ...] = ()

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        """拒绝跨发布条目、错配引用和未经确认的分块关联。"""
        figures_by_id = {figure.asset_id: figure for figure in self.figures}
        if len(figures_by_id) != len(self.figures):
            raise ValueError("清单中有重复图片资产 ID")
        if len({relation.relation_id for relation in self.relations}) != len(self.relations):
            raise ValueError("清单中有重复图文关系 ID")
        for record in (*self.figures, *self.relations, *self.variants, *self.failures):
            if record.scope != self.scope or record.asset_id not in figures_by_id:
                raise ValueError("记录所属发布、文档或资产与清单不匹配")
        self._validate_figure_references(figures_by_id)
        return self

    def _validate_figure_references(self, figures_by_id: dict[str, FigureEvidence]) -> None:
        variants_by_asset = {(variant.asset_id, variant.asset_ref) for variant in self.variants}
        confirmed_chunks_by_asset: dict[str, set[str]] = {asset_id: set() for asset_id in figures_by_id}
        for variant in self.variants:
            if variant.source_sha256 != figures_by_id[variant.asset_id].asset_sha256:
                raise ValueError("派生副本记录与其原件哈希不一致")
        for failure in self.failures:
            if failure.figure_id != figures_by_id[failure.asset_id].figure_id:
                raise ValueError("失败记录与图片实例不一致")
        for relation in self.relations:
            figure = figures_by_id[relation.asset_id]
            if relation.figure_id != figure.figure_id or relation.anchor_id != figure.anchor_id:
                raise ValueError("关系记录的原图或锚点不匹配")
            if relation.review_status != "verified":
                continue
            if figure.review_status == "rejected":
                raise ValueError("图文关系不能确认已拒绝的图证据")
            if relation.chunk_id is not None:
                confirmed_chunks_by_asset[relation.asset_id].add(relation.chunk_id)
        for figure in self.figures:
            if (figure.source_pdf_path, figure.source_sha256) != (self.source_pdf_path, self.source_pdf_sha256):
                raise ValueError("图证据的源 PDF 与清单不一致")
            if figure.display_asset_ref and (figure.asset_id, figure.display_asset_ref) not in variants_by_asset:
                raise ValueError("未找到展示副本记录")
            if tuple(sorted(confirmed_chunks_by_asset[figure.asset_id])) != figure.related_chunk_ids:
                raise ValueError("相关分块须与已经确认的图文关系一致")
