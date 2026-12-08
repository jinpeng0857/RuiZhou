"""读取最终统一布局并对照可选的原始解析候选。"""
from __future__ import annotations

from collections.abc import Mapping
from typing import TypeVar

from evaluation.parsing.text_metrics import normalize_text
from qy_rag.schemas.document import DocumentRecord, LayoutBlockRecord, TableRecord
from qy_rag.schemas.parsing_evaluation import (
    AdapterLoss,
    AdapterTextElement,
    AdapterTransferAudit,
    CandidateDiagnostic,
    CandidatePageDiagnostic,
    ParsedElement,
    ParsingPrediction,
    SelectedTextElement,
)


ELEMENT_CATEGORIES = ("title", "list_item", "table")
_TextElement = TypeVar("_TextElement", SelectedTextElement, AdapterTextElement)
ODL_TEXT_TYPES = {
    "heading", "title", "paragraph", "caption", "list_item",
    "list_item_text", "text", "code",
}
ODL_CONTAINERS = {"page", "document", "header", "footer", "text_block"}
VISUAL_TYPES = {"image", "figure", "picture", "chart"}


def adapt_selected_prediction(
    payload: Mapping[str, object],
    candidate_payload: Mapping[str, object] | None = None,
    *,
    page_no: int | None = None,
) -> ParsingPrediction:
    """把保存的 DocumentRecord JSON 转为评估器使用的统一元素。"""
    document = DocumentRecord.model_validate(payload)
    elements = _adapt_document_elements(document)
    audit = audit_adapter_transfer(
        _selected_text_elements(payload),
        _adapter_text_elements(document, elements),
        page_no=page_no,
    )
    candidate = None
    if candidate_payload is not None and page_no is not None:
        candidate = _diagnose_candidate(candidate_payload, document, elements, page_no)
    return ParsingPrediction(
        doc_id=document.doc_id,
        parser=document.parser,
        elements=elements,
        transfer_audit=audit,
        candidate=candidate,
    )


def _adapter_text_elements(
    document: DocumentRecord,
    elements: list[ParsedElement],
) -> list[AdapterTextElement]:
    block_texts = [
        AdapterTextElement(
            element_id=element.element_id,
            text=element.text,
            page_no=element.page_no,
            source_ref=element.source_ref,
        )
        for element in elements if element.text.strip()
    ]
    cell_texts = [
        AdapterTextElement(
            element_id=cell.cell_id,
            text=cell.text,
            page_no=cell.page_number,
            source_ref=cell.content_ref,
        )
        for table in document.tables for cell in table.cells if cell.text.strip()
    ]
    return block_texts + cell_texts


def audit_adapter_transfer(
    selected_texts: list[SelectedTextElement],
    adapter_texts: list[AdapterTextElement],
    *,
    page_no: int | None = None,
) -> AdapterTransferAudit:
    """按源元素 ID 核对最终解析文字是否被评估器读到且保持不变。"""
    selected_texts = _select_audit_page(selected_texts, page_no)
    adapter_texts = _select_audit_page(adapter_texts, page_no)
    selected_by_id = _text_by_id(selected_texts)
    adapter_by_id = _text_by_id(adapter_texts)
    page_by_id = _page_by_id(selected_texts)
    source_ref_by_id = _source_ref_by_id(selected_texts)
    losses = [
        AdapterLoss(
            element_id=element_id,
            selected_text=text,
            adapter_text=adapter_by_id.get(element_id),
            page_no=page_by_id.get(element_id),
            source_ref=source_ref_by_id.get(element_id),
        )
        for element_id, text in selected_by_id.items()
        if normalize_text(text) != normalize_text(adapter_by_id.get(element_id, ""))
    ]
    return AdapterTransferAudit(
        status="data_loss" if losses else "ok",
        page_no=page_no,
        selected_text_count=len(selected_by_id),
        adapter_text_count=len(adapter_by_id),
        losses=losses,
    )


def _select_audit_page(
    elements: list[_TextElement],
    page_no: int | None,
) -> list[_TextElement]:
    if page_no is None:
        return elements
    return [element for element in elements
            if element.page_no is None or element.page_no == page_no]


def _text_by_id(elements: list[SelectedTextElement] | list[AdapterTextElement]) -> dict[str, str]:
    text_by_id = {element.element_id: element.text for element in elements if element.text.strip()}
    if len(text_by_id) != sum(bool(element.text.strip()) for element in elements):
        raise ValueError("text elements must have unique source IDs")
    return text_by_id


def _page_by_id(elements: list[SelectedTextElement]) -> dict[str, int | None]:
    return {element.element_id: element.page_no for element in elements}


def _source_ref_by_id(elements: list[SelectedTextElement]) -> dict[str, str | None]:
    return {element.element_id: element.source_ref for element in elements}


def _adapt_document_elements(document: DocumentRecord) -> list[ParsedElement]:
    tables_by_id = {table.table_id: table for table in document.tables}
    represented_tables: set[str] = set()
    elements = [
        _adapt_layout_block(block, tables_by_id, represented_tables)
        for block in document.layout_blocks
    ]
    elements.extend(
        _adapt_standalone_table(table)
        for table in document.tables if table.table_id not in represented_tables
    )
    return elements


def _adapt_layout_block(
    block: LayoutBlockRecord,
    tables_by_id: Mapping[str, TableRecord],
    represented_tables: set[str],
) -> ParsedElement:
    table = tables_by_id.get(block.table_id or "")
    if table is not None:
        represented_tables.add(table.table_id)
    text = (_table_text(table) or block.text) if table is not None else block.text
    return ParsedElement(
        element_id=block.block_id,
        page_no=block.page_number,
        category=_element_category(block.kind, block.label),
        kind=block.kind,
        label=block.label,
        text=text,
        source_ref=block.source_ref,
        bbox=_usable_bbox(block.bbox),
        reading_order=block.reading_order,
        page_order=block.page_order,
        engine=block.engine,
    )


def _adapt_standalone_table(table: TableRecord) -> ParsedElement:
    if not table.page_numbers:
        raise ValueError(f"standalone table {table.table_id} has no page number")
    page_no = table.page_numbers[0]
    return ParsedElement(
        element_id=table.table_id,
        page_no=page_no,
        category="table",
        kind="table",
        label="table",
        text=_table_text(table),
        source_ref=table.source_ref,
        bbox=_usable_bbox(table.bbox),
        reading_order=table.reading_order or 0,
    )


def _element_category(kind: str, label: str) -> str:
    labels = {value.strip().lower().replace("-", "_") for value in (kind, label)}
    if labels.intersection({"table", "table_body"}):
        return "table"
    if labels.intersection({"list_item", "list_item_text"}):
        return "list_item"
    if labels.intersection({"title", "heading", "doc_title", "paragraph_title", "chapter"}):
        return "title"
    return "other"


def _table_text(table: TableRecord | None) -> str:
    if table is None:
        return ""
    ordered_cells = sorted(table.cells, key=lambda cell: (cell.row_index, cell.column_index))
    return "\n".join(cell.text for cell in ordered_cells if cell.text.strip())


def _usable_bbox(bbox: list[float] | None) -> tuple[float, float, float, float] | None:
    if bbox is None or len(bbox) != 4:
        return None
    left, top, right, bottom = bbox
    if left >= right or top >= bottom:
        return None
    return left, top, right, bottom


def _selected_text_elements(payload: Mapping[str, object]) -> list[SelectedTextElement]:
    raw_blocks = payload.get("layout_blocks", [])
    raw_tables = payload.get("tables", [])
    if not isinstance(raw_blocks, list) or not isinstance(raw_tables, list):
        raise ValueError("prediction layout_blocks and tables must be arrays")
    raw_table_by_id = _raw_tables_by_id(raw_tables)
    table_text_by_id = _raw_table_text_by_id(raw_table_by_id)
    selected, represented_tables = _read_block_text_elements(
        raw_blocks, table_text_by_id,
    )
    selected.extend(_unrepresented_table_text_elements(
        raw_table_by_id, table_text_by_id, represented_tables,
    ))
    selected.extend(_raw_table_cell_elements(raw_table_by_id))
    return selected


def _read_block_text_elements(
    raw_blocks: list[object],
    table_text_by_id: Mapping[str, str],
) -> tuple[list[SelectedTextElement], set[str]]:
    represented_tables: set[str] = set()
    selected: list[SelectedTextElement] = []
    for raw_block in raw_blocks:
        if not isinstance(raw_block, Mapping):
            raise ValueError("prediction layout_blocks entries must be objects")
        element_id = _required_string(raw_block, "block_id")
        table_id = raw_block.get("table_id")
        if isinstance(table_id, str):
            represented_tables.add(table_id)
        text = raw_block.get("text")
        if not isinstance(text, str):
            raise ValueError(f"prediction block {element_id} text must be a string")
        selected_text = text or table_text_by_id.get(table_id, "")
        if selected_text.strip():
            selected.append(SelectedTextElement(
                element_id=element_id,
                text=selected_text,
                page_no=_optional_page_number(raw_block.get("page_number")),
                source_ref=_optional_string(raw_block.get("source_ref")),
            ))
    return selected, represented_tables


def _unrepresented_table_text_elements(
    raw_tables: Mapping[str, Mapping[str, object]],
    table_text_by_id: Mapping[str, str],
    represented_tables: set[str],
) -> list[SelectedTextElement]:
    return [
        SelectedTextElement(
            element_id=table_id,
            text=text,
            page_no=_raw_table_page_number(raw_tables[table_id]),
            source_ref=_optional_string(raw_tables[table_id].get("source_ref")),
        )
        for table_id, text in table_text_by_id.items()
        if table_id not in represented_tables and text.strip()
    ]


def _raw_table_cell_elements(
    raw_tables: Mapping[str, Mapping[str, object]],
) -> list[SelectedTextElement]:
    cells: list[SelectedTextElement] = []
    for table in raw_tables.values():
        raw_cells = table.get("cells", [])
        if not isinstance(raw_cells, list):
            raise ValueError("prediction table cells must be an array")
        cells.extend(_raw_table_cells(raw_cells))
    return cells


def _raw_table_cells(raw_cells: list[object]) -> list[SelectedTextElement]:
    selected: list[SelectedTextElement] = []
    for raw_cell in raw_cells:
        if not isinstance(raw_cell, Mapping):
            raise ValueError("prediction table cells must be objects")
        cell_id = _required_string(raw_cell, "cell_id")
        text = raw_cell.get("text", "")
        if not isinstance(text, str):
            raise ValueError(f"prediction cell {cell_id} text must be a string")
        if not text.strip():
            continue
        selected.append(SelectedTextElement(
            element_id=cell_id,
            text=text,
            page_no=_optional_page_number(raw_cell.get("page_number")),
            source_ref=_optional_string(raw_cell.get("content_ref")),
        ))
    return selected


def _raw_tables_by_id(raw_tables: list[object]) -> dict[str, Mapping[str, object]]:
    tables_by_id: dict[str, Mapping[str, object]] = {}
    for raw_table in raw_tables:
        if not isinstance(raw_table, Mapping):
            raise ValueError("prediction tables entries must be objects")
        table_id = _required_string(raw_table, "table_id")
        if table_id in tables_by_id:
            raise ValueError(f"prediction table ID is duplicated: {table_id}")
        tables_by_id[table_id] = raw_table
    return tables_by_id


def _raw_table_text_by_id(
    raw_tables: Mapping[str, Mapping[str, object]],
) -> dict[str, str]:
    text_by_id: dict[str, str] = {}
    for table_id, raw_table in raw_tables.items():
        raw_cells = raw_table.get("cells", [])
        if not isinstance(raw_cells, list):
            raise ValueError(f"prediction table {table_id} cells must be an array")
        cells = [cell for cell in raw_cells if isinstance(cell, Mapping)]
        cells.sort(key=lambda cell: (cell.get("row_index", 0), cell.get("column_index", 0)))
        text_by_id[table_id] = "\n".join(
            cell["text"] for cell in cells
            if isinstance(cell.get("text"), str) and cell["text"].strip()
        )
    return text_by_id


def _raw_table_page_number(raw_table: Mapping[str, object]) -> int | None:
    page_numbers = raw_table.get("page_numbers")
    if not isinstance(page_numbers, list) or not page_numbers:
        return None
    return _optional_page_number(page_numbers[0])


def _optional_page_number(value: object) -> int | None:
    try:
        page_no = int(value)
    except (TypeError, ValueError):
        return None
    return page_no if page_no >= 1 else None


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _required_string(payload: Mapping[str, object], field_name: str) -> str:
    value = payload.get(field_name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"prediction element requires a non-empty {field_name}")
    return value


def _diagnose_candidate(
    payload: Mapping[str, object],
    document: DocumentRecord,
    elements: list[ParsedElement],
    page_no: int,
) -> CandidateDiagnostic:
    candidate_engine, candidate_counts = _candidate_counts(payload)
    selected_counts = sum(
        element.page_no == page_no and bool(element.text.strip()) for element in elements
    )
    candidate_count = candidate_counts.get(page_no, 0)
    selected_engine = _selected_engine(document, elements, page_no)
    return CandidateDiagnostic(
        engine=candidate_engine,
        page=CandidatePageDiagnostic(
            page_no=page_no,
            candidate_text_count=candidate_count,
            selected_text_count=selected_counts,
            count_difference=candidate_count - selected_counts,
            candidate_engine_selected=(
                candidate_engine in selected_engine if selected_engine is not None else None
            ),
        ),
    )


def _selected_engine(
    document: DocumentRecord,
    elements: list[ParsedElement],
    page_no: int,
) -> set[str] | None:
    engines = {element.engine for element in elements
               if element.page_no == page_no and element.engine}
    if engines:
        return engines
    if document.parser in {"opendataloader", "mineru"}:
        return {document.parser}
    return None


def _candidate_counts(payload: Mapping[str, object]) -> tuple[str, dict[int, int]]:
    if payload.get("schema") == "docvortex.middle":
        return "mineru", _mineru_candidate_counts(payload)
    if isinstance(payload.get("kids"), list):
        return "opendataloader", _odl_candidate_counts(payload)
    raise ValueError("candidate must be OpenDataLoader JSON or MinerU MiddleJson")


def _mineru_candidate_counts(payload: Mapping[str, object]) -> dict[int, int]:
    pages = payload.get("pages")
    if not isinstance(pages, list):
        raise ValueError("MinerU candidate pages must be an array")
    counts: dict[int, int] = {}
    for fallback_index, raw_page in enumerate(pages):
        if not isinstance(raw_page, Mapping):
            continue
        page_no = _candidate_page_number(raw_page.get("page_idx"), fallback_index) + 1
        blocks = raw_page.get("blocks", [])
        if not isinstance(blocks, list):
            raise ValueError(f"MinerU candidate page {page_no} blocks must be an array")
        counts[page_no] = sum(_is_text_block(block) for block in blocks)
    return counts


def _is_text_block(block: object) -> bool:
    if not isinstance(block, Mapping):
        return False
    block_type = str(block.get("type", "")).lower()
    if block_type in VISUAL_TYPES:
        return False
    return bool(_candidate_text(block.get("content")).strip())


def _odl_candidate_counts(payload: Mapping[str, object]) -> dict[int, int]:
    counts: dict[int, int] = {}
    roots = payload.get("kids")
    if not isinstance(roots, list):
        raise ValueError("OpenDataLoader candidate kids must be an array")
    _count_odl_nodes(roots, 1, counts)
    return counts


def _count_odl_nodes(nodes: list[object], inherited_page: int, counts: dict[int, int]) -> None:
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        page_no = _candidate_page_number(node.get("page number"), inherited_page)
        kind = str(node.get("type", "")).lower().replace(" ", "_")
        if kind in ODL_CONTAINERS:
            _count_odl_nodes(_mapping_list(node.get("kids")), page_no, counts)
            continue
        if kind == "table":
            text = _candidate_table_text(node)
        elif kind in ODL_TEXT_TYPES:
            text = _candidate_text(node.get("content")) or _candidate_text(node.get("kids"))
        else:
            _count_odl_nodes(_mapping_list(node.get("kids")), page_no, counts)
            continue
        if text.strip():
            counts[page_no] = counts.get(page_no, 0) + 1


def _candidate_page_number(value: object, fallback: int) -> int:
    try:
        page_no = int(value) if value is not None else fallback
    except (TypeError, ValueError):
        page_no = fallback
    return page_no if page_no >= 1 else fallback


def _candidate_table_text(node: Mapping[str, object]) -> str:
    rows = node.get("rows")
    if isinstance(rows, list):
        return _candidate_text(rows)
    return _candidate_text(node.get("content"))


def _candidate_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(text for text in (_candidate_text(item) for item in value) if text)
    if not isinstance(value, Mapping):
        return ""
    for field_name in ("content", "text", "value", "list items", "kids"):
        text = _candidate_text(value.get(field_name))
        if text:
            return text
    return ""


def _mapping_list(value: object) -> list[object]:
    return value if isinstance(value, list) else []

