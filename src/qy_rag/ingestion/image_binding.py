"""从解析器身份、表格行、图号和无歧义邻近位置建立图文关系。"""
from __future__ import annotations

import json
import re
from typing import Any

from qy_rag.schemas.document import DocumentRecord
from qy_rag.schemas.retrieval import ImageBinding, select_image_bindings

_FIGURE_NUMBER = re.compile(
    r"(?:图|figure|fig\.?)\s*([0-9]+(?:\s*[-.－—–]\s*[0-9]+)*)", re.IGNORECASE)
_BELOW_FIGURE = re.compile(r"(?:见下图|如下图|如图所示|见图示)")
_CAD_DRAWING_MARKERS = ("爆炸图", "装配图", "图号", "零件名称", "电路", "接线图", "原理图")
_MAX_CAPTION_GAP = 72.0


def figure_numbers(text: str) -> list[str]:
    """提取完整图号，避免把图 3-2 与图 3-3 都归为图 3。"""
    return list(dict.fromkeys(
        re.sub(r"\s+", "", match.group(1)).translate(str.maketrans("－—–", "---"))
        for match in _FIGURE_NUMBER.finditer(text)))


def enrich_asset_sources(record: DocumentRecord, sources: list[dict[str, Any]]) -> None:
    """补充原生题注、完整图号和可审计的几何图注候选，不改解析原件。"""
    captions = [block for block in record.layout_blocks
                if block.kind == "caption" and block.text.strip()]
    for source in sources:
        if source.get("asset_kind") != "figure":
            continue
        title = source.get("figure_title")
        if not title:
            candidates = [block for block in captions
                          if block.page_number == source.get("page_no")
                          and _near_below(source.get("bbox"), block.bbox)]
            # 反向也必须唯一，防止同一图注分配给两个并排图片。
            if len(candidates) == 1:
                caption = candidates[0]
                competitors = [item for item in sources
                               if item.get("asset_kind") == "figure"
                               and item.get("page_no") == caption.page_number
                               and _near_below(item.get("bbox"), caption.bbox)]
                blockers = _intervening_blocks(record, source.get("bbox"), caption)
                if len(competitors) == 1 and not blockers:
                    title = caption.text.strip()
                    source["figure_title"] = title
                    source["caption_binding"] = {
                        "relation_type": "geometric", "block_id": caption.block_id,
                        "bbox": caption.bbox,
                    }
                    source["related_element_ids"] = list(dict.fromkeys([
                        *source.get("related_element_ids", []), caption.block_id]))
                else:
                    source["image_binding_reviews"] = [{
                        "reason": "ambiguous_caption", "block_id": caption.block_id}]
            elif candidates:
                source["image_binding_reviews"] = [{
                    "reason": "ambiguous_caption", "block_ids": [b.block_id for b in candidates]}]
        source["caption"] = title
        source["figure_no"] = figure_numbers(title or "")


def attach_image_bindings(record: DocumentRecord, documents: list, assets) -> None:
    """给结构化来源和表格行添加关系，后续父子分块仅聚合和筛选。"""
    records = [asset for asset in assets.records
               if asset.get("doc_id", record.doc_id) == record.doc_id] if assets is not None else []
    for document in documents:
        metadata = document.metadata
        rows = metadata.get("_table_header_segments", []) + metadata.get("_table_row_segments", [])
        if rows:
            for row in rows:
                _bind_source(record, row["metadata"], row["text"], records)
            metadata["image_bindings"] = merge_image_bindings(
                [row["metadata"] for row in rows])
            metadata["image_binding_reviews"] = [review for row in rows
                for review in row["metadata"].get("image_binding_reviews", [])]
            _derive_asset_refs(metadata)
        else:
            _bind_source(record, metadata, document.page_content, records)


def merge_image_bindings(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按首次来源顺序汇总父块关系，保留每条边的核验依据。"""
    unique: dict[str, dict[str, Any]] = {}
    for source in sources:
        for raw in source.get("image_bindings", []):
            binding = ImageBinding.model_validate(raw).model_dump(mode="json")
            unique.setdefault(json.dumps(binding, sort_keys=True, ensure_ascii=False), binding)
    return list(unique.values())


def filter_image_bindings(metadata: dict[str, Any]) -> None:
    """按子块实际来源及字符区间筛选关系，防止父块图片泄漏到无关子块。"""
    metadata["image_bindings"] = [binding.model_dump(mode="json")
                                   for binding in select_image_bindings(metadata)]
    _derive_asset_refs(metadata)


def _bind_source(record, metadata, text, assets):
    units = metadata.get("source_unit_ids", [])
    metadata["image_bindings"] = []
    metadata["image_binding_reviews"] = []
    if not units:
        return
    ids = set(metadata.get("figure_ids", []))
    cells = set(metadata.get("cell_ids", []))
    blocks = set(metadata.get("block_ids", []))
    refs = set(metadata.get("asset_ref", []))
    pages = set(metadata.get("page_numbers", []))
    for asset in assets:
        asset_ids = {asset.get("figure_id"), asset.get("element_id"),
                     *asset.get("related_figure_ids", [])}
        linked_blocks = set(asset.get("related_element_ids", []))
        is_direct = bool(ids.intersection(asset_ids) or cells.intersection(
            {asset.get("cell_id"), asset.get("element_id")}) or blocks.intersection(linked_blocks))
        # 既有明确资产引用仍是来源事实；只在同物理页继承，跨页必须通过图号关系。
        ref = asset.get("asset_ref")
        is_direct |= (ref in refs and asset.get("page_no") in pages
                      and sum(item.get("asset_ref") == ref for item in assets) == 1)
        if is_direct:
            relation_type = "table_row" if cells else "parser"
            evidence = {"cell_ids": list(metadata.get("cell_ids", []))} if cells else {}
            if blocks.intersection(linked_blocks) and asset.get("caption_binding"):
                relation_type = "geometric"
                evidence = dict(asset["caption_binding"])
            _append_binding(metadata, asset, relation_type, evidence)
    if metadata.get("element_type") != "image" and not metadata.get("is_diagram_text"):
        _bind_number_references(record, metadata, text, assets)
        _bind_below_figure(record, metadata, text, assets)
        _bind_cad_drawing_page(record, metadata, text, assets)
    _derive_asset_refs(metadata)


def _bind_number_references(record, metadata, text, assets):
    for match in _FIGURE_NUMBER.finditer(text):
        number = figure_numbers(match.group(0))[0]
        matches = [asset for asset in assets
                   if number in figure_numbers(_asset_title(record, asset))]
        if len(matches) > 1:
            local = [asset for asset in matches
                     if _asset_section(record, asset) == metadata.get("section_id")]
            matches = local if len(local) == 1 else matches
        if len(matches) != 1:
            metadata["image_binding_reviews"].append({
                "reason": "ambiguous_figure_number" if matches else "unresolved_figure_number",
                "figure_no": number})
            continue
        evidence: dict[str, Any] = {"figure_no": number}
        # 精确逐字来源可建立局部字符锚点；带标题或表格渲染的文本不伪造偏移。
        spans = metadata.get("source_spans", [])
        if len(spans) == 1 and spans[0]["end"] - spans[0]["start"] == len(text):
            span = spans[0]
            evidence["source_spans"] = [{"element_id": span["element_id"],
                "start": span["start"] + match.start(), "end": span["start"] + match.end()}]
        _append_binding(metadata, matches[0], "figure_reference", evidence)


def _bind_below_figure(record, metadata, text, assets):
    if not _BELOW_FIGURE.search(text):
        return
    blocks = [block for block in record.layout_blocks if block.block_id in metadata.get("block_ids", [])]
    if not blocks:
        return
    last = max(blocks, key=lambda block: block.reading_order)
    following = [block for block in record.layout_blocks
                 if block.page_number == last.page_number and block.reading_order > last.reading_order]
    following.sort(key=lambda block: block.reading_order)
    if not following or following[0].kind != "picture":
        metadata["image_binding_reviews"].append({"reason": "unresolved_below_figure"})
        return
    picture = following[0]
    candidates = [asset for asset in assets if asset.get("figure_id") == picture.figure_id
                  and _near_below(last.bbox, asset.get("bbox"))]
    if len(candidates) == 1:
        _append_binding(metadata, candidates[0], "geometric", {
            "block_id": last.block_id, "picture_block_id": picture.block_id})
    else:
        metadata["image_binding_reviews"].append({"reason": "ambiguous_below_figure"})


def _bind_cad_drawing_page(record, metadata, text, assets) -> None:
    """单页图纸的标题栏/说明块命中时，确定性绑定该页唯一的 pymupdf_page 原图。"""
    pages = set(metadata.get("page_numbers", []))
    if pages != {1}:
        return
    all_pages = {
        *(block.page_number for block in record.layout_blocks),
        *(page for table in record.tables for page in table.page_numbers),
        *(asset.get("page_no") for asset in assets if asset.get("page_no") is not None),
    }
    if all_pages != {1}:
        return
    context_text = " ".join([
        record.source_path or "",
        " ".join(metadata.get("heading_path") or []),
        text or "",
    ])
    if not any(marker in context_text for marker in _CAD_DRAWING_MARKERS):
        return
    page_assets = [asset for asset in assets if asset.get("page_no") in pages]
    if any(asset.get("cell_id") for asset in page_assets):
        return
    whole_pages = [asset for asset in page_assets if asset.get("render_method") == "pymupdf_page"]
    if len(whole_pages) == 1:
        target = whole_pages[0]
    elif not whole_pages and len(page_assets) == 1:
        target = page_assets[0]
    else:
        return
    if any(item.get("asset_ref") == target.get("asset_ref") for item in metadata.get("image_bindings", [])):
        return
    _append_binding(metadata, target, "parser", {"drawing_page": True})


def _append_binding(metadata, asset, relation_type, evidence):
    if type(asset.get("page_no")) is not int or not asset.get("asset_ref"):
        raise ValueError("Image binding requires a persisted asset and physical page")
    evidence = dict(evidence)
    if asset.get("image_text"):
        evidence["image_text"] = asset["image_text"]
    if asset.get("figure_title"):
        evidence["figure_title"] = asset["figure_title"]
    binding = ImageBinding(source_unit_ids=list(metadata["source_unit_ids"]),
        asset_ref=asset["asset_ref"], figure_id=asset.get("figure_id"),
        page_no=asset["page_no"], relation_type=relation_type, evidence=evidence)
    metadata["image_bindings"].append(binding.model_dump(mode="json"))


def _derive_asset_refs(metadata):
    metadata["asset_ref"] = list(dict.fromkeys(
        item["asset_ref"] for item in metadata.get("image_bindings", [])))
    metadata["figure_ids"] = list(dict.fromkeys([
        *metadata.get("figure_ids", []),
        *(item["figure_id"] for item in metadata.get("image_bindings", []) if item["figure_id"])]))


def _asset_section(record, asset):
    return next((block.section_id for block in record.layout_blocks
                 if block.figure_id == asset.get("figure_id") and block.section_id), None)


def _asset_title(record, asset):
    if asset.get("figure_title"):
        return asset["figure_title"]
    return next((figure.caption or "" for figure in record.figures
                 if figure.figure_id == asset.get("figure_id")), "")


def _near_below(upper, lower):
    if not upper or not lower:
        return False
    overlap = min(upper[2], lower[2]) - max(upper[0], lower[0])
    width = min(upper[2] - upper[0], lower[2] - lower[0])
    return width > 0 and overlap / width >= 0.5 and 0 <= lower[1] - upper[3] <= _MAX_CAPTION_GAP


def _intervening_blocks(record, bbox, caption):
    if not bbox or not caption.bbox:
        return []
    return [block for block in record.layout_blocks
            if block.page_number == caption.page_number and block.block_id != caption.block_id
            and block.kind not in {"picture", "caption"} and block.bbox
            and bbox[3] < block.bbox[1] < caption.bbox[1]
            and min(bbox[2], block.bbox[2]) > max(bbox[0], block.bbox[0])]
