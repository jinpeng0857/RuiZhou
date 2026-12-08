"""将清洗前后 DocumentRecord 转为带来源的文字元素。"""
from __future__ import annotations

from typing import Literal

from qy_rag.schemas.cleaning_evaluation import AlignmentMethod, CleaningSourceElement, CleaningSourceType
from qy_rag.schemas.document import DocumentRecord


def adapt_document_elements(document: DocumentRecord) -> list[CleaningSourceElement]:
    """提取清洗直接处理的物理块、表格文字和图片图题。"""
    page_sizes = _page_sizes(document)
    elements = _adapt_layout_blocks(document, page_sizes)
    elements.extend(_adapt_table_elements(document, page_sizes))
    elements.extend(_adapt_figure_captions(document, page_sizes))
    _ensure_unique_source_ids(elements, document.doc_id)
    return elements


def find_cleaned_element(
    source: CleaningSourceElement,
    output_elements: list[CleaningSourceElement],
    output_by_id: dict[str, CleaningSourceElement],
    stable_source_types: set[CleaningSourceType],
) -> tuple[CleaningSourceElement | None, AlignmentMethod]:
    """优先按源 ID 对齐；无 ID 映射时仅接受唯一元数据或文本匹配。"""
    output = output_by_id.get(source.source_id)
    if output is not None:
        if output.source_type == source.source_type:
            return output, "source_id"
        return None, "unaligned"
    if source.source_type in stable_source_types:
        return None, "removed"
    candidates = _same_type_and_page(source, output_elements)
    if not candidates:
        return None, "removed"
    return _unique_fallback(source, candidates)


def _page_sizes(document: DocumentRecord) -> dict[int, tuple[float | None, float | None]]:
    return {
        page.page_number: (page.width, page.height)
        for page in document.pages
    }


def _adapt_layout_blocks(
    document: DocumentRecord,
    page_sizes: dict[int, tuple[float | None, float | None]],
) -> list[CleaningSourceElement]:
    return [
        CleaningSourceElement(
            source_id=block.block_id,
            source_type="layout_block",
            text=block.text,
            page_no=block.page_number,
            bbox=_normalized_bbox(block.bbox, block.page_number, page_sizes),
            charspan=_valid_charspan(block.charspan),
            source_ref=block.source_ref,
        )
        for block in document.layout_blocks
    ]


def _adapt_table_elements(
    document: DocumentRecord,
    page_sizes: dict[int, tuple[float | None, float | None]],
) -> list[CleaningSourceElement]:
    elements = []
    for table in document.tables:
        page_no = table.page_numbers[0] if table.page_numbers else None
        elements.append(CleaningSourceElement(
            source_id=table.table_id,
            source_type="table_caption",
            text=table.caption or "",
            page_no=page_no,
            bbox=_normalized_bbox(table.bbox, page_no, page_sizes),
            source_ref=table.source_ref,
        ))
        elements.extend(CleaningSourceElement(
            source_id=cell.cell_id,
            source_type="table_cell",
            text=cell.normalized_text or cell.text,
            page_no=cell.page_number,
            bbox=_normalized_bbox(cell.bbox, cell.page_number, page_sizes),
            source_ref=cell.content_ref,
        ) for cell in table.cells)
    return elements


def _adapt_figure_captions(
    document: DocumentRecord,
    page_sizes: dict[int, tuple[float | None, float | None]],
) -> list[CleaningSourceElement]:
    return [
        CleaningSourceElement(
            source_id=figure.figure_id,
            source_type="figure_caption",
            text=figure.caption or "",
            page_no=figure.page_number,
            bbox=_normalized_bbox(figure.bbox, figure.page_number, page_sizes),
            source_ref=figure.source_ref,
        )
        for figure in document.figures
    ]


def _normalized_bbox(
    bbox: list[float] | None,
    page_no: int | None,
    page_sizes: dict[int, tuple[float | None, float | None]],
) -> tuple[float, float, float, float] | None:
    if bbox is None or len(bbox) != 4:
        return None
    left, top, right, bottom = bbox
    if left >= right or top >= bottom:
        return None
    width, height = page_sizes.get(page_no, (None, None))
    is_unit_bbox = all(0 <= coordinate <= 1.001 for coordinate in bbox)
    if is_unit_bbox and width is not None and height is not None and width > 10 and height > 10:
        return left * width, top * height, right * width, bottom * height
    return left, top, right, bottom


def _valid_charspan(charspan: list[int] | None) -> tuple[int, int] | None:
    if charspan is None or len(charspan) != 2 or charspan[0] > charspan[1]:
        return None
    return charspan[0], charspan[1]


def _ensure_unique_source_ids(elements: list[CleaningSourceElement], doc_id: str) -> None:
    source_ids = [element.source_id for element in elements]
    if len(source_ids) != len(set(source_ids)):
        raise ValueError(f"document {doc_id!r} has duplicate cleaning source IDs")


def _same_type_and_page(
    source: CleaningSourceElement,
    output_elements: list[CleaningSourceElement],
) -> list[CleaningSourceElement]:
    return [
        output for output in output_elements
        if output.source_type == source.source_type
        and (source.page_no is None or output.page_no == source.page_no)
    ]


def _unique_fallback(
    source: CleaningSourceElement,
    candidates: list[CleaningSourceElement],
) -> tuple[CleaningSourceElement | None, AlignmentMethod]:
    match_sets = []
    match_methods: list[tuple[AlignmentMethod, set[int]]] = []
    for method, field_name in (
        ("charspan", "charspan"), ("source_ref", "source_ref"), ("bbox", "bbox"),
    ):
        value = getattr(source, field_name)
        if value is None:
            continue
        positions = _matching_positions(candidates, field_name, value)
        if positions:
            match_sets.append(positions)
            match_methods.append((method, positions))
    text_positions = _matching_positions(candidates, "text", source.text)
    if text_positions:
        match_sets.append(text_positions)
        match_methods.append(("unique_text", text_positions))
    if not match_sets:
        return None, "unaligned"
    matched_positions = set.intersection(*match_sets)
    if len(matched_positions) != 1:
        return None, "unaligned"
    position = next(iter(matched_positions))
    unique_methods = [name for name, positions in match_methods if len(positions) == 1]
    method = unique_methods[0] if unique_methods else "combined_range"
    return candidates[position], method


def _matching_positions(
    candidates: list[CleaningSourceElement],
    field_name: Literal["charspan", "source_ref", "bbox", "text"],
    value: object,
) -> set[int]:
    return {
        position for position, candidate in enumerate(candidates)
        if getattr(candidate, field_name) == value
    }
