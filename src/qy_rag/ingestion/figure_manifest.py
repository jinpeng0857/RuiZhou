"""结合已读源文件指纹与物理锚点，构建图证据及其关系。"""

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json

from qy_rag.ingestion.evidence_manifest import build_source_anchors
from qy_rag.schemas.document import DocumentRecord, FigureRecord, LayoutBlockRecord, SectionRecord
from qy_rag.schemas.evidence import ElementKind, EvidenceRelease, RawBoundingBox, ReviewStatus, SourceAnchor
from qy_rag.schemas.figure_evidence import (
    FigureEvidence, FigureManifest, FigureRelation, FigureScope, FigureSource, RelationDecision,
)


_PICTURE_KINDS = frozenset({"picture", "image", "figure", "chart"})
_RELATION_KINDS = frozenset({"text_block", "table", "table_cell"})


@dataclass(frozen=True)
class _FigureInputs:
    blocks_by_page: Mapping[int, list[LayoutBlockRecord]]
    sections_by_id: Mapping[str, SectionRecord]
    anchors_by_element: Mapping[tuple[ElementKind, str, int], SourceAnchor]


def build_figure_manifest(
    layout: DocumentRecord,
    source: FigureSource,
    anchors: Sequence[SourceAnchor] | None,
    rasters_by_figure: Mapping[str, str],
    decisions: Sequence[RelationDecision] = (),
) -> FigureManifest:
    """从原始布局与锚点生成图证据。未传入锚点时按同一来源契约生成。"""
    if source.doc_id != layout.doc_id:
        raise ValueError("布局所属文档与清单不匹配")
    anchors_by_id = _index_anchors(layout, source, anchors)
    figure_inputs = _FigureInputs(
        blocks_by_page=_group_blocks_by_page(layout.layout_blocks),
        sections_by_id={section.section_id: section for section in layout.sections},
        anchors_by_element={(anchor.element_kind, anchor.element_uid, anchor.page_no): anchor
                            for anchor in anchors_by_id.values()},
    )
    figures = [_build_figure(source, figure, figure_inputs, rasters_by_figure.get(figure.figure_id))
               for figure in sorted(layout.figures, key=lambda item: (item.page_number, item.figure_id))]

    relations = _build_relations(layout, figures, anchors_by_id, decisions)
    confirmed_chunks: dict[str, set[str]] = defaultdict(set)
    for relation in relations:
        if relation.review_status == "verified" and relation.chunk_id is not None:
            confirmed_chunks[relation.asset_id].add(relation.chunk_id)
    return FigureManifest(
        **source.model_dump(),
        figures=tuple(figure.model_copy(update={"related_chunk_ids": tuple(sorted(confirmed_chunks[figure.asset_id]))})
                      for figure in figures),
        relations=relations,
    )


def identify_figure(scope: FigureScope, anchor_id: str, asset_sha256: str) -> str:
    """按发布、文档、图位置和原件 SHA-256 生成图片实例 ID。"""
    return "asset_" + _hash_identity((*scope.scope, anchor_id, asset_sha256.lower()))


def _hash_identity(values: tuple[str, ...]) -> str:
    encoded = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def _index_anchors(layout: DocumentRecord, source: FigureSource,
                   anchors: Sequence[SourceAnchor] | None) -> dict[str, SourceAnchor]:
    release = EvidenceRelease(doc_key=source.doc_key, release_id=source.release_id, version_id=source.version_id)
    expected_anchors = build_source_anchors(layout, release, source.layout_sha256,
                                            content_sha256=source.source_pdf_sha256)
    expected_by_id = {anchor.anchor_id: anchor for anchor in expected_anchors}
    if anchors is None:
        return expected_by_id
    anchors_by_id = {}
    supplemental_fields = {"review_status", "bbox_norm", "engine_version"}
    for anchor in anchors:
        expected_anchor = expected_by_id.get(anchor.anchor_id)
        if expected_anchor is None or anchor.anchor_id in anchors_by_id:
            raise ValueError("来源锚点所属 PDF、布局或发布不匹配，或锚点 ID 重复")
        if anchor.model_dump(exclude=supplemental_fields) != expected_anchor.model_dump(exclude=supplemental_fields):
            raise ValueError("来源锚点的物理位置或文本与布局不匹配")
        anchors_by_id[anchor.anchor_id] = anchor
    return anchors_by_id


def _group_blocks_by_page(blocks: Sequence[LayoutBlockRecord]) -> dict[int, list[LayoutBlockRecord]]:
    blocks_by_page = defaultdict(list)
    for block in blocks:
        blocks_by_page[block.page_number].append(block)
    return blocks_by_page


def _find_title_anchors(figure: FigureRecord, blocks: Sequence[LayoutBlockRecord],
                        figure_inputs: _FigureInputs) -> list[SourceAnchor]:
    title = (figure.caption or "").strip()
    if not title:
        return []
    candidates = [figure_inputs.anchors_by_element.get(("text_block", block.block_id, block.page_number))
                  for block in blocks
                  if block.kind == "caption" and block.text.strip() == title
                  and (block.figure_id == figure.figure_id or block.source_ref in figure.caption_refs)]
    return [anchor for anchor in candidates if anchor is not None]


def _build_figure(source: FigureSource, figure: FigureRecord, figure_inputs: _FigureInputs,
                  raster_hash: str | None) -> FigureEvidence:
    anchor = figure_inputs.anchors_by_element.get(("figure", figure.figure_id, figure.page_number))
    if anchor is None:
        raise ValueError(f"缺少图片 {figure.figure_id} 的来源锚点")
    blocks = figure_inputs.blocks_by_page.get(figure.page_number, [])
    title_anchors = _find_title_anchors(figure, blocks, figure_inputs)
    title_anchor_id = title_anchors[0].anchor_id if len(title_anchors) == 1 else None
    section_ids = {block.section_id for block in blocks
                   if block.figure_id == figure.figure_id and block.kind in _PICTURE_KINDS
                   and block.section_id in figure_inputs.sections_by_id}
    section = figure_inputs.sections_by_id[next(iter(section_ids))] if len(section_ids) == 1 else None
    section_title = (section.title.strip() or None) if section else None
    bbox = anchor.bbox
    if bbox and (bbox[0] == bbox[2] or bbox[1] == bbox[3]):
        bbox = None
    has_raster = raster_hash is not None
    asset_sha256 = raster_hash.lower() if raster_hash is not None else source.source_pdf_sha256
    path = f"originals/{asset_sha256}" if has_raster else source.source_pdf_path
    has_raster_failure = bool(figure.image_path and not has_raster)
    # 解析器未提供栅格文件时使用 PDF 回源。声明过但无法读取的栅格另记失败。
    return FigureEvidence(
        doc_key=source.doc_key, doc_id=source.doc_id, release_id=source.release_id,
        figure_id=figure.figure_id, asset_id=identify_figure(source, anchor.anchor_id, asset_sha256), anchor_id=anchor.anchor_id,
        page_no=figure.page_number, bbox=bbox, figure_title=(figure.caption or "").strip() or None,
        figure_title_anchor_id=title_anchor_id, section_title=section_title,
        source_kind="raster" if has_raster else "pdf", source_pdf_path=source.source_pdf_path,
        source_sha256=source.source_pdf_sha256, asset_sha256=asset_sha256,
        asset_ref=path, raw_asset_ref=path,
        review_status=_figure_review_status(figure, anchor, title_anchors, bbox, has_raster_failure),
    )


def _figure_review_status(figure: FigureRecord, anchor: SourceAnchor, title_anchors: Sequence[SourceAnchor],
                          bbox: RawBoundingBox | None, has_raster_failure: bool) -> ReviewStatus:
    if any(item.review_status == "rejected" for item in (anchor, *title_anchors)):
        return "rejected"
    if figure.needs_review or bbox is None or has_raster_failure or len(title_anchors) != 1:
        return "needs_review"
    if anchor.review_status == title_anchors[0].review_status == "verified":
        return "verified"
    return "needs_review"


def _build_relations(layout: DocumentRecord, figures: Sequence[FigureEvidence],
                     anchors_by_id: Mapping[str, SourceAnchor],
                     decisions: Sequence[RelationDecision]) -> tuple[FigureRelation, ...]:
    figures_by_uid = {figure.figure_id: figure for figure in figures}
    if len(figures_by_uid) != len(figures):
        raise ValueError("物理布局含重复图片 ID，无法确认图文关系")
    relations = {}
    for decision in sorted(decisions, key=lambda item: (item.figure_id, item.target_anchor_id, item.chunk_id)):
        figure = figures_by_uid.get(decision.figure_id)
        target_anchor = anchors_by_id.get(decision.target_anchor_id)
        if figure is None or decision.scope != figure.scope:
            raise ValueError("图文关系决定所属发布、文档或图片不匹配")
        if target_anchor is None or target_anchor.element_kind not in _RELATION_KINDS:
            raise ValueError("图文关系决定缺少同一发布下的正文或表格锚点")
        if decision.review_status == "verified":
            if figure.review_status == "rejected":
                raise ValueError("图文关系不能确认已拒绝的图证据")
            if target_anchor.review_status == "rejected":
                raise ValueError("图文关系不能确认已拒绝的目标锚点")
        relation = _build_relation(figure, target_anchor.anchor_id, decision)
        if relation.relation_id in relations:
            raise ValueError("同一图片、来源锚点及分块不能重复提交核验决定")
        relations[relation.relation_id] = relation

    reviewed_pairs = {(relation.figure_id, relation.target_anchor_id) for relation in relations.values()}
    for relation in _find_parser_relations(layout, figures_by_uid, anchors_by_id):
        if (relation.figure_id, relation.target_anchor_id) not in reviewed_pairs:
            relations[relation.relation_id] = relation
    return tuple(relations[key] for key in sorted(relations))


def _find_parser_relations(layout: DocumentRecord, figures_by_uid: Mapping[str, FigureEvidence],
                           anchors_by_id: Mapping[str, SourceAnchor]) -> Iterator[FigureRelation]:
    anchors_by_block = {(anchor.element_uid, anchor.page_no): anchor for anchor in anchors_by_id.values()
                        if anchor.element_kind == "text_block"}
    for block in layout.layout_blocks:
        figure = figures_by_uid.get(block.figure_id)
        anchor = anchors_by_block.get((block.block_id, block.page_number))
        if figure and anchor and block.kind != "caption" and block.text.strip():
            yield _build_relation(figure, anchor.anchor_id, None)


def _build_relation(figure: FigureEvidence, anchor_id: str, decision: RelationDecision | None) -> FigureRelation:
    chunk_id = decision.chunk_id if decision else None
    relation_id = "rel_" + _hash_identity((figure.asset_id, anchor_id, chunk_id or ""))
    return FigureRelation(
        doc_key=figure.doc_key, doc_id=figure.doc_id, release_id=figure.release_id,
        figure_id=figure.figure_id, asset_id=figure.asset_id, anchor_id=figure.anchor_id,
        target_anchor_id=anchor_id, chunk_id=chunk_id, relation_id=relation_id,
        evidence=decision.evidence if decision else "物理文字块显式引用此 figure_id",
        basis=decision.basis if decision else "parser_reference",
        review_status=decision.review_status if decision else "needs_review",
    )
