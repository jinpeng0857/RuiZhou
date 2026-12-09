"""结构化分块的数据准备模块（v0.9.0）。

本模块只读取 OpenDataLoader/MinerU + 清洗阶段留下的 DocumentRecord，绝不再次解析 PDF。

核心规则：
1. 正文遵守标题层级，生成 heading_path，例如 ["设备", "报警", "解决方案"]。
2. 优先使用 logical_tables；一个逻辑表格先保留为完整结构单元，不按单元格切块。
3. 超限表格按完整逻辑行拆分，每个检索块重复表头。
4. 图文混合单元格的图片路径、figure_id 与行文本一起保存，同时保留 source_cell_ids。
5. 解析事实和清洗顺序来自布局，视觉关联仅由调用方显式提供。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Any

from qy_rag.ingestion.assets import AssetBundle
from qy_rag.ingestion.image_binding import attach_image_bindings
from qy_rag.schemas.document import (
    DocumentRecord, FigureRecord, LayoutBlockRecord, TableRecord, TableCellRecord,
)
from qy_rag.storage.asset_manifest import source_pdf_name

_ASSET_MARKDOWN = re.compile(r"!\[asset\]\(([^)]+)\)")


def _unique(items):
    """按输入顺序去重，不丢掉有意义的零值。"""
    return list(dict.fromkeys(x for x in items if x is not None and x != ""))


def _asset_failures(assets: AssetBundle | None, element_ids: list[str]) -> list[dict[str, Any]]:
    if assets is None:
        return []
    wanted = set(element_ids)
    return [
        {key: failure[key] for key in (
            "element_id", "cell_id", "doc_id", "page_no", "error_type", "failure_reason"
        ) if failure.get(key) is not None}
        for failure in assets.failures
        if failure.get("element_id") in wanted or failure.get("cell_id") in wanted
    ]


def _append_asset_markdown(text: str, asset_refs: list[str]) -> str:
    existing = set(_ASSET_MARKDOWN.findall(text))
    missing = [ref for ref in asset_refs if ref not in existing]
    if not missing:
        return text
    return text + (" " if text else "") + " ".join(f"![asset]({ref})" for ref in missing)


def _document(text: str, **metadata):
    """真正的检索文档仍使用 LangChain Document，不另造存储格式。"""
    from langchain_core.documents import Document
    return Document(page_content=text, metadata=metadata)


@dataclass
class _CellView:
    """渲染时临时使用的单元格视图；源数据本身保持原样。"""
    row: int
    col: int
    row_span: int
    col_span: int
    text: str
    cell_ids: list[str]
    pages: list[int]
    is_header: bool
    is_row_header: bool


@dataclass
class _FigureView:
    """保存独立图片检索块渲染所需的来源与章节信息。"""
    figure: FigureRecord
    anchor: LayoutBlockRecord
    block_text: str
    figure_title: str
    section_id: str
    headings: list[str]
    levels: list[int]
    has_layout_block: bool
    related_figures: list[FigureRecord]


def _section_info(record: DocumentRecord, block: LayoutBlockRecord, stack: list[tuple[int, str, str]]):
    """确定当前块所属的最具体标题路径，不只记录最后一级标题。"""
    by_id = {s.section_id: s for s in record.sections}
    section = by_id.get(block.section_id)
    if section:
        # 如果清洗阶段已明确写了所属章节，优先沿栈定位它；标题 parent_id 不完整时也能工作。
        for index, (_, section_id, _) in enumerate(stack):
            if section_id == section.section_id:
                selected = stack[:index + 1]
                return section.section_id, [title for _, _, title in selected], [lv for lv, _, _ in selected]
        # 当某些解析块无对应的标题事件时，沿 parent_section_id 链补全。
        family, seen = [], set()
        current = section
        while current and current.section_id not in seen:
            seen.add(current.section_id)
            family.append(current)
            current = by_id.get(current.parent_section_id)
        family.reverse()
        if len(family) > 1:
            return section.section_id, [item.title for item in family], [item.level for item in family]
    if section:
        # 哪怕缺少标题事件，也不能把明确归属 s3 的正文错误塞进上一个 s2。
        return section.section_id, [section.title], [section.level]
    if stack:
        return stack[-1][1], [item[2] for item in stack], [item[0] for item in stack]
    return "__document__", ([record.title] if record.title else []), []


def _page_section_info(record: DocumentRecord, page_no: int
                       ) -> tuple[str, list[str], list[int], list[str]]:
    heading_order = {block.block_id: block.reading_order for block in record.layout_blocks}
    section = max((item for item in record.sections if item.page_number <= page_no),
                  key=lambda item: (item.page_number,
                                   heading_order.get(item.heading_block_id, -1)),
                  default=None)
    if section is None:
        return "__document__", ([record.title] if record.title else []), [], []
    anchor = LayoutBlockRecord(
        block_id=f"vector-page:{page_no}", page_number=page_no,
        reading_order=0, page_order=0, kind="picture", label="picture",
        section_id=section.section_id)
    section_id, headings, levels = _section_info(record, anchor, [])
    sections_by_id = {item.section_id: item for item in record.sections}
    layout_block_ids = {block.block_id for block in record.layout_blocks}
    family = []
    current = section
    seen: set[str] = set()
    while current and current.section_id not in seen:
        seen.add(current.section_id)
        family.append(current)
        current = sections_by_id.get(current.parent_section_id)
    heading_block_ids = [item.heading_block_id for item in reversed(family)
                         if item.heading_block_id in layout_block_ids]
    return section_id, headings, levels, heading_block_ids


_NOISE_CAD_TITLE = re.compile(r"^(?:model|layout\s*\d*|模型|布局\s*\d*)$", re.IGNORECASE)


def _clean_headings(headings: list[str]) -> list[str]:
    return [h for h in headings if h and not _NOISE_CAD_TITLE.fullmatch(h.strip())]


def _image_search_text(record: DocumentRecord, *, headings: list[str],
                       figure_title: str, image_text: str,
                       page_no: int | None, bbox: list[float] | None) -> str:
    pdf_name = source_pdf_name(record.source_path)
    parts = []
    if pdf_name:
        parts.append(f"PDF 文件名：{pdf_name}")
    title = (record.title or "").strip()
    if title and not _NOISE_CAD_TITLE.fullmatch(title):
        parts.append(f"文档标题：{title}")
    clean_headings = _clean_headings(headings)
    if clean_headings:
        parts.append("章节路径：" + " > ".join(clean_headings))
    if page_no is not None:
        parts.append(_image_location_text(record, page_no, bbox))
    if figure_title:
        parts.append("图片说明：" + figure_title)
    if image_text:
        parts.append("图片文字：" + image_text)
    return "\n".join(_unique(parts))


def _image_location_text(record: DocumentRecord, page_no: int,
                         bbox: list[float] | None) -> str:
    """Add a page and region label derived from the source PDF coordinates."""
    page = next((item for item in record.pages if item.page_number == page_no), None)
    if (page is None or not bbox or len(bbox) != 4 or not page.width or not page.height
            or page.width <= 0 or page.height <= 0):
        return f"图片位置：第{page_no}页"

    left, top, right, bottom = bbox
    if right <= left or bottom <= top:
        return f"图片位置：第{page_no}页"
    if (right - left) * (bottom - top) >= page.width * page.height * 0.8:
        return f"图片位置：第{page_no}页整页"

    column = min(2, max(0, int(((left + right) / 2) / page.width * 3)))
    row = min(2, max(0, int(((top + bottom) / 2) / page.height * 3)))
    positions = (("左上", "上中", "右上"),
                 ("左中", "中心", "右中"),
                 ("左下", "下中", "右下"))
    return f"图片位置：第{page_no}页{positions[row][column]}区域"


def _base_metadata(record: DocumentRecord, *, pages: list[int], section_id: str,
                   headings: list[str], levels: list[int], element_type: str, **extra):
    """集中填写元数据，保证正文、表格、图片拥有同样的公共字段。"""
    page_images = {page.page_number: page.page_image for page in record.pages}
    metadata = dict(
        doc_id=record.doc_id, source=record.source_path, title=record.title or "",
        element_type=element_type,
        node_type="figure" if element_type == "image" else element_type,
        section_id=section_id, heading_path=list(headings), headings=list(headings),
        heading_levels=list(levels),
        page_numbers=_unique(pages),
        page_image_paths=_unique(page_images.get(p) for p in pages),
        block_ids=[], cell_ids=[], figure_ids=[], source_refs=[], image_paths=[],
        asset_ref=[], bboxes=[], reading_orders=[],
    )
    metadata.update(extra)
    return metadata


def _render_figure_document(record: DocumentRecord, view: _FigureView,
                            assets: AssetBundle | None):
    figure = view.figure
    anchor = view.anchor
    figures = [figure, *view.related_figures]
    figure_bboxes = [item.bbox for item in figures if item.bbox]
    location_bbox = ([min(box[0] for box in figure_bboxes),
                      min(box[1] for box in figure_bboxes),
                      max(box[2] for box in figure_bboxes),
                      max(box[3] for box in figure_bboxes)]
                     if figure_bboxes else None)
    figure_ids = [item.figure_id for item in figures]
    asset_refs = assets.resolve(figure_ids=figure_ids) if assets else []
    native_pages = [asset for asset in assets.records
                    if asset.get("asset_ref") in asset_refs
                    and asset.get("render_method") == "pymupdf_page"
                    and asset.get("image_text")] if assets else []
    image_text = "\n".join(_unique([view.block_text, *(asset["image_text"] for asset in native_pages)]))
    semantic_text = _image_search_text(
        record, headings=view.headings, figure_title=view.figure_title,
        image_text=image_text, page_no=figure.page_number, bbox=location_bbox)
    metadata = _base_metadata(
        record, pages=[figure.page_number], section_id=view.section_id,
        headings=view.headings, levels=view.levels, element_type="text" if native_pages else "image",
        is_atomic=True, figure_ids=figure_ids,
        image_paths=asset_refs if assets else [figure.image_path],
        asset_ref=asset_refs, bbox=figure.bbox,
        bboxes=[{"page_no": item.page_number, "bbox": item.bbox} for item in figures
                if item.bbox],
        caption=None, figure_title=view.figure_title or None, semantic_text=semantic_text,
        source_pdf_name=source_pdf_name(record.source_path),
        image_text=image_text or None, is_diagram_text=bool(native_pages),
        reading_order=anchor.reading_order, reading_orders=[anchor.reading_order],
        parser_name=figure.engine or record.parser,
        asset_persist_failures=_asset_failures(assets, [figure.figure_id]),
        block_ids=[anchor.block_id] if view.has_layout_block else [],
        source_refs=_unique([anchor.source_ref, *(item.source_ref for item in figures)]))
    metadata["source_unit_ids"] = _unique([
        *figure_ids, *([anchor.block_id] if view.has_layout_block else [])])
    if view.has_layout_block and view.block_text:
        metadata["source_spans"] = [{
            "element_id": anchor.block_id,
            "start": len(anchor.text) - len(anchor.text.lstrip()),
            "end": len(anchor.text.rstrip()),
        }]
    content_text = _append_asset_markdown(semantic_text, asset_refs)
    if not assets and not semantic_text:
        content_text = f"图片：{figure.figure_id}"
    return _document(content_text, **metadata)


def _vector_page_documents(record: DocumentRecord, assets: AssetBundle | None) -> list:
    if assets is None:
        return []
    represented_ids = {figure.figure_id for figure in record.figures}
    vector_ids = [asset["figure_id"] for asset in assets.records
                  if asset.get("render_method") == "pymupdf_page"
                  and asset.get("figure_id") not in represented_ids]
    documents = []
    assets_by_id = {asset["figure_id"]: asset for asset in assets.records
                    if asset.get("figure_id") in vector_ids}
    for figure_id in vector_ids:
        asset = assets_by_id[figure_id]
        documents.append(_vector_page_document(record, assets, figure_id))
    return documents


def _vector_page_document(record: DocumentRecord, assets: AssetBundle,
                          figure_id: str, *, source_title: str = ""):
    asset = next(item for item in assets.records if item.get("figure_id") == figure_id)
    page_no = asset["page_no"]
    section_id, headings, levels, heading_block_ids = _page_section_info(record, page_no)
    asset_refs = assets.resolve(figure_ids=[figure_id])
    figure_title = source_title or asset.get("figure_title") or ""
    semantic_text = _image_search_text(
        record, headings=headings, figure_title=figure_title,
        image_text=asset.get("image_text") or "", page_no=page_no, bbox=asset.get("bbox"))
    metadata = _base_metadata(
        record, pages=[page_no], section_id=section_id, headings=headings,
        levels=levels, element_type="text" if asset.get("image_text") else "image", is_atomic=True,
        is_diagram_text=bool(asset.get("image_text")), image_text=asset.get("image_text") or None,
        figure_ids=[figure_id], image_paths=asset_refs, asset_ref=asset_refs,
        block_ids=heading_block_ids,
        bbox=asset.get("bbox"), bboxes=[{"page_no": page_no, "bbox": asset.get("bbox")}],
        caption=None, figure_title=figure_title or None, semantic_text=semantic_text,
        source_pdf_name=asset["source_pdf_name"], parser_name=asset["parser_name"],
        render_method=asset["render_method"], render_dpi=asset["render_dpi"])
    if source_title:
        metadata["source_spans"] = [{"element_id": figure_id, "start": 0,
                                     "end": len(source_title)}]
    metadata["source_unit_ids"] = [figure_id]
    metadata["asset_persist_failures"] = _asset_failures(assets, [figure_id])
    return _document(_append_asset_markdown(semantic_text, asset_refs), **metadata)


def _table_views(record: DocumentRecord):
    """将逻辑表格或旧版物理表格变为可统一渲染的单元格视图。

    特别注意：如果 logical_tables 存在，不得额外索引其来源物理表，
    否则同一表格会重复出现在向量索引里。
    """
    physical_tables = {t.table_id: t for t in record.tables}
    physical_cells = {c.cell_id: c for t in record.tables for c in t.cells}
    covered_tables: set[str] = set()
    result: list[tuple[str, list[str], list[int], list[_CellView], TableRecord]] = []

    for logical in record.logical_tables:
        sources = [physical_tables[k] for k in logical.source_table_ids if k in physical_tables]
        if not sources:
            continue
        covered_tables.update(t.table_id for t in sources)
        ignored = set(logical.ignored_repeated_header_cell_ids)
        cells = []
        for cell in logical.cells:
            source_ids = [cid for cid in cell.source_cell_ids if cid not in ignored]
            if not source_ids and cell.source_cell_ids:
                continue
            source_records = [physical_cells[cid] for cid in source_ids if cid in physical_cells]
            cells.append(_CellView(
                row=cell.row_index, col=cell.column_index,
                row_span=cell.row_span, col_span=cell.col_span,
                text=cell.text, cell_ids=source_ids,
                pages=cell.page_numbers or _unique(s.page_number for s in source_records),
                is_header=any(s.column_header for s in source_records),
                is_row_header=any(s.row_header for s in source_records),
            ))
        result.append((logical.logical_table_id, list(logical.source_table_ids),
                       list(logical.page_numbers), cells, sources[0]))
    for table in record.tables:
        if table.table_id in covered_tables:
            continue
        cells = [
            _CellView(
                row=c.row_index, col=c.column_index,
                row_span=c.row_span, col_span=c.col_span,
                text=(c.normalized_text or c.text), cell_ids=[c.cell_id],
                pages=([c.page_number] if c.page_number is not None else table.page_numbers),
                is_header=c.column_header, is_row_header=c.row_header,
            ) for c in table.cells
        ]
        result.append((table.table_id, [table.table_id], list(table.page_numbers), cells, table))
    return result, physical_cells


def _table_headers(rows: dict[int, list[_CellView]], ncols: int
                   ) -> tuple[dict[int, list[str]], list[int], bool, str | None]:
    # 同一列可能包含多层表头；跨列标题按 col_span 传播到所覆盖的列。
    # 只有无表头标记的起始行（跳过前导空行及单单元格分组标题行），并且满足短词 + 多列明确表头词时才保守推断。
    header_vocabulary = re.compile(
        r"序号|编号|名称|类别|字段|项目|参数|型号|问题|故障|现象|原因|方案|方法|排除|处理|"
        r"措施|内容|说明|备注|类型|单位|结果|操作|状态|描述|数值|位置|时间"
    )
    # 注意：部分解析器错误地把「续表第一页的第一条数据行」标为 column_header。
    # 如首列是编号 2/5/11，或者单元格过长，很可能不是表头。
    # 宁可使用“第N列”这样的中性标识，也不能让第 2 条故障成为错误的全表标题。
    column_headers: dict[int, list[str]] = defaultdict(list)
    header_rows = []
    header_inferred = False
    nonempty_rows = [r for r, rc in sorted(rows.items()) if any(c.text.strip() for c in rc)]
    effective_first_row = nonempty_rows[0] if nonempty_rows else min(rows, default=0)
    banner_row: int | None = None
    banner_candidate: str | None = None
    header_candidate_row = effective_first_row
    first_nonempty = [c for c in rows.get(effective_first_row, []) if c.text.strip()]
    if (ncols >= 2 and len(first_nonempty) == 1 and len(nonempty_rows) >= 2
            and len(first_nonempty[0].text.strip()) <= 40
            and not re.fullmatch(r"[0-9０-９]+[.)、．]?", first_nonempty[0].text.strip())):
        banner_row = effective_first_row
        banner_candidate = first_nonempty[0].text.strip()
        header_candidate_row = nonempty_rows[1]
    for row, row_cells in sorted(rows.items()):
        if not row_cells:
            continue
        verified = all(c.is_header for c in row_cells)
        nonempty = [c for c in row_cells if c.text.strip()]
        if len(nonempty) < min(2, ncols):
            continue
        leftmost = min(nonempty, key=lambda c: c.col)
        if re.fullmatch(r"[0-9０-９]+[.)、．]?", leftmost.text.strip()):
            continue
        if verified:
            if any(len(c.text.strip()) > 48 for c in nonempty):
                continue
        else:
            # 推断仅限于起始候选行、所有列均有内容、短标签且至少两个字段词。
            # 这些都是降低误判的必要条件，不满足就使用中性“第N列”。
            covered_cols = {col for c in nonempty for col in range(c.col, c.col + c.col_span)}
            if (row != header_candidate_row or any(c.is_header for c in row_cells)
                    or len(covered_cols) < ncols
                    or any(len(c.text.strip()) > 20 for c in nonempty)
                    or sum(bool(header_vocabulary.search(c.text)) for c in nonempty) < 2):
                continue
            header_inferred = True
        header_rows.append(row)
        for cell in nonempty:
            for col in range(cell.col, cell.col + cell.col_span):
                if cell.text not in column_headers[col]:
                    column_headers[col].append(cell.text)
    banner_title: str | None = None
    if header_rows and banner_row is not None and banner_row not in header_rows:
        header_rows = [banner_row, *header_rows]
        banner_title = banner_candidate
    return column_headers, header_rows, header_inferred, banner_title


def _render_table(record: DocumentRecord, *, view, physical_cells: dict[str, TableCellRecord],
                  headings: list[str], levels: list[int],
                  section_id: str, assets: AssetBundle | None = None):
    """渲染一个完整逻辑表，并为后续按完整行拆分保留来源信息。"""
    table_id, table_ids, pages, cells, first_table = view
    ncols = max((t.num_cols for t in record.tables if t.table_id in table_ids), default=0)
    ncols = max(ncols, max((c.col + c.col_span for c in cells), default=0))
    rows: dict[int, list[_CellView]] = defaultdict(list)
    for c in cells:
        rows[c.row].append(c)

    column_headers, header_rows, header_inferred, banner_title = _table_headers(rows, ncols)

    caption = first_table.caption or table_id
    lines = []
    if headings:
        lines.append("章节路径：" + " > ".join(headings))
    lines.append(f"表格：{caption}")
    if banner_title:
        lines.append(f"表格标题：{banner_title}")
    if column_headers:
        lines.append("表头：" + "；".join(
            f"{col+1}列={' / '.join(column_headers[col])}"
            for col in sorted(column_headers)))

    all_cell_ids: list[str] = []
    all_image_paths: list[str] = []
    all_asset_refs: list[str] = []
    all_source_refs: list[str] = []
    row_image_refs: list[dict[str, Any]] = []
    cell_provenance: list[dict[str, Any]] = []
    row_segments: list[dict[str, Any]] = []
    header_segments: list[dict[str, Any]] = []
    source_tables = [table for table in record.tables if table.table_id in table_ids]
    static_header_lines = list(lines)
    for row_index, row_cells in sorted(rows.items()):
        row_cell_ids: list[str] = []
        row_source_spans: list[dict[str, Any]] = []
        row_image_paths: list[str] = []
        row_asset_refs: list[str] = []
        row_source_refs: list[str] = []
        current_row_image_refs: list[dict[str, Any]] = []
        row_provenance: list[dict[str, Any]] = []
        for cell in row_cells:
            all_cell_ids.extend(cell.cell_ids)
            row_cell_ids.extend(cell.cell_ids)
            provenance = {
                "row_index": cell.row, "column_index": cell.col,
                "row_span": cell.row_span, "col_span": cell.col_span,
                "source_cell_ids": list(cell.cell_ids),
            }
            cell_provenance.append(provenance)
            row_provenance.append(provenance)
        # 被 rowspan 占据的“行标题”应延续到后面的行，提供完整的行语境。
        active_row_headers = _unique(
            prior.text for prior in cells
            if prior.is_row_header and prior.text.strip()
            and prior.row <= row_index < prior.row + prior.row_span)
        # 表头行也要保留原始文本与图片引用；只给它特殊标记，不丢弃。
        cells_text = []
        for cell in sorted(row_cells, key=lambda c: c.col):
            names = []
            for col in range(cell.col, cell.col + cell.col_span):
                names.extend(column_headers.get(col, []))
            label = " / ".join(_unique(names)) if names else f"第{cell.col+1}列"
            if cell.is_row_header:
                label = "行标题（" + label + "）"
            images = []
            cell_ids = list(cell.cell_ids)
            for cell_id in cell.cell_ids:
                source_cell = physical_cells.get(cell_id)
                if source_cell:
                    if source_cell.images:
                        images.extend(image.image_path for image in source_cell.images if image.image_path)
                    elif source_cell.cell_image_path:
                        images.append(source_cell.cell_image_path)
                    if source_cell.content_ref:
                        all_source_refs.append(source_cell.content_ref)
                        row_source_refs.append(source_cell.content_ref)
            images = _unique(images)
            asset_refs = assets.resolve(element_ids=cell_ids) if assets else []
            if assets:
                all_asset_refs.extend(asset_refs)
                all_image_paths.extend(asset_refs)
                row_asset_refs.extend(asset_refs)
                row_image_paths.extend(asset_refs)
            else:
                all_image_paths.extend(images)
                row_image_paths.extend(images)
            if images:
                # 保留解析器直接提供的单元格图片来源。
                row_image_ref = {
                    "row_index": row_index, "column_index": cell.col,
                    "cell_ids": list(cell.cell_ids),
                    "figure_ids": [],
                    "image_paths": asset_refs if assets else images,
                }
                if assets:
                    row_image_ref["asset_ref"] = asset_refs
                row_image_refs.append(row_image_ref)
                current_row_image_refs.append(row_image_ref)
            body = cell.text.strip()
            for cell_id in cell.cell_ids:
                source_cell = physical_cells.get(cell_id)
                if source_cell is None or not source_cell.text.strip():
                    continue
                start = len(source_cell.text) - len(source_cell.text.lstrip())
                end = len(source_cell.text.rstrip())
                source_text = source_cell.text[start:end]
                if source_text and source_text in body:
                    row_source_spans.append({
                        "element_id": cell_id, "start": start, "end": end,
                    })
            if assets and asset_refs:
                body = _append_asset_markdown(body, asset_refs)
            elif not assets and images:
                body += (" " if body else "") + "[图片引用：" + "、".join(
                    images) + "]"
            if body:
                cells_text.append(f"{label}：{body}")
        if cells_text:
            row_label = f"第{row_index+1}行（表头）：" if row_index in header_rows else f"第{row_index+1}行："
            if active_row_headers and row_index not in header_rows:
                row_label += "行标题=" + " / ".join(active_row_headers) + "；"
            row_text = row_label + "；".join(cells_text)
            lines.append(row_text)
            row_pages = _unique(page for cell in row_cells for page in cell.pages)
            row_metadata = {
                "cell_ids": _unique(row_cell_ids),
                "source_unit_ids": _unique(row_cell_ids),
                "page_numbers": row_pages,
                "figure_ids": [],
                "image_paths": _unique(row_image_paths),
                "asset_ref": _unique(row_asset_refs),
                "source_refs": _unique(row_source_refs),
                "row_image_refs": current_row_image_refs,
                "cell_provenance": row_provenance,
                "bboxes": [
                    {"page_no": page_no, "bbox": table.bbox}
                    for table in source_tables if table.bbox
                    for page_no in table.page_numbers if page_no in row_pages
                ],
                "asset_persist_failures": _asset_failures(assets, row_cell_ids),
            }
            if row_source_spans:
                row_metadata["source_spans"] = list({
                    (span["element_id"], span["start"], span["end"]): span
                    for span in row_source_spans
                }.values())
            segment = {"row_index": row_index, "text": row_text, "metadata": row_metadata}
            (header_segments if row_index in header_rows else row_segments).append(segment)
    # 表格结构完全缺失时，至少保留解析器已有的表格文字，不能只剩一个表名。
    # 这里不根据扁平文本臆造行列号；后续可由质量评估/人工复核。
    table_structure_missing = not any(cell.text.strip() for cell in cells)
    if table_structure_missing:
        raw_texts = _unique(b.text.strip() for b in record.layout_blocks
                            if b.table_id in table_ids and b.text.strip())
        if raw_texts:
            lines.append("原始表格文本（单元格结构缺失，待复核）：" + " ".join(raw_texts))

    all_cell_ids = _unique(all_cell_ids + [cid for cell in cells for cid in cell.cell_ids])
    all_pages = _unique(pages + [page for cell in cells for page in cell.pages])
    meta = _base_metadata(record, pages=all_pages, section_id=section_id,
                          headings=headings, levels=levels, element_type="table",
                          table_id=table_id, source_table_ids=table_ids,
                          table_row_count=len(rows), table_column_count=ncols,
                          header_row_indices=header_rows,
                          header_source=("inferred_from_header_terms" if header_inferred else
                                         "verified_parser_flags" if header_rows else "unknown"),
                          row_image_refs=row_image_refs,
                          cell_provenance=cell_provenance,
                          source_unit_ids=all_cell_ids,
                          has_embedded_images=bool(row_image_refs),
                          table_structure_missing=table_structure_missing,
                          is_atomic=True, cell_ids=all_cell_ids,
                          figure_ids=[],
                          image_paths=_unique(all_image_paths),
                          asset_ref=_unique(all_asset_refs),
                          bbox=first_table.bbox,
                          bboxes=[{"page_no": page_no, "bbox": table.bbox}
                                  for table in source_tables if table.bbox
                                  for page_no in table.page_numbers],
                          raw_table_html=first_table.raw_html,
                          source_refs=_unique(all_source_refs))
    table_source_spans = [
        span for segment in [*header_segments, *row_segments]
        for span in segment["metadata"].get("source_spans", [])
    ]
    if table_source_spans:
        meta["source_spans"] = list({
            (span["element_id"], span["start"], span["end"]): span
            for span in table_source_spans
        }.values())
    rendered = "\n".join(lines)
    has_cleaned_cell_changes = any(
        cell.normalized_text and cell.normalized_text != cell.text
        for table in source_tables for cell in table.cells
    )
    raw_html = "" if has_cleaned_cell_changes else "\n".join(
        _unique(table.raw_html for table in source_tables if table.raw_html))
    if raw_html:
        rendered = "\n".join([*lines[:2], raw_html, *lines[2:]])
    meta["raw_table_html"] = raw_html or None
    meta["asset_persist_failures"] = _asset_failures(assets, all_cell_ids)
    meta["_table_header_text"] = "\n".join(
        static_header_lines + [segment["text"] for segment in header_segments])
    meta["_table_header_segments"] = header_segments
    meta["_table_row_segments"] = row_segments
    return _document(rendered, **meta)


def build_structured_documents(record: DocumentRecord,
                               assets: AssetBundle | None = None) -> list:
    """按版面顺序建立结构化单元：正文段落、完整逻辑表格、独立图片。

    标题仅作为路径信息，不再独立索引一次；否则会产生大量内容很少的重复块。
    """
    vector_page_documents = _vector_page_documents(record, assets)
    by_heading = {s.heading_block_id: s for s in record.sections}
    table_views, physical_cells = _table_views(record)
    table_by_id = {source_id: view for view in table_views for source_id in view[1]}
    emitted_tables: set[str] = set()
    figures = {f.figure_id: f for f in record.figures}
    caption_figures_by_ref: dict[str, list[str]] = defaultdict(list)
    for figure in record.figures:
        for reference in figure.caption_refs:
            caption_figures_by_ref[reference].append(figure.figure_id)
    emitted_figures: set[str] = set()
    emitted_figure_groups: set[tuple[str, ...]] = set()
    out = []
    stack: list[tuple[int, str, str]] = []
    blocks = sorted(record.layout_blocks, key=lambda b: (b.reading_order, b.page_number, b.page_order))
    block_by_id = {b.block_id: b for b in blocks}
    heading_blocks_by_section = {
        section.section_id: block_by_id[section.heading_block_id]
        for section in record.sections if section.heading_block_id in block_by_id
    }
    paragraph_by_first = {}
    consumed_paragraph_blocks: set[str] = set()
    for paragraph in record.paragraphs:
        existing = [block_by_id[b] for b in paragraph.source_block_ids if b in block_by_id]
        if not existing or not paragraph.text.strip():
            continue
        # 避免一个块被多个重叠逻辑段落重复索引。
        if any(b.block_id in consumed_paragraph_blocks for b in existing):
            continue
        existing.sort(key=lambda b: b.reading_order)
        paragraph_by_first[existing[0].block_id] = paragraph
        consumed_paragraph_blocks.update(b.block_id for b in existing)

    def add_table(view, anchor):
        table_id = view[0]
        if table_id in emitted_tables:
            return
        sid, titles, levels = _section_info(record, anchor, stack)
        out.append(_render_table(record, view=view, physical_cells=physical_cells,
                                 headings=titles, levels=levels,
                                 section_id=sid, assets=assets))
        emitted_tables.add(table_id)

    def add_figure(figure, anchor):
        composite = next((asset for asset in assets.records
                          if asset.get("figure_id") == figure.figure_id and
                          asset.get("related_figure_ids")), None) if assets else None
        related_ids = composite.get("related_figure_ids", []) if composite else []
        group_ids = tuple([figure.figure_id, *related_ids])
        block_text = anchor.text.strip() if anchor.kind == "picture" else ""
        # 图引用去重不能吞掉图片块承载的独立编号步骤或 OCR 正文。
        if not block_text and (group_ids in emitted_figure_groups or any(
                member_id in emitted_figures for member_id in group_ids)):
            return
        related_figures = [item for item in record.figures if item.figure_id in related_ids]
        figure_title = "；".join(
            item.caption.strip() for item in [figure, *related_figures]
            if item.caption and item.caption.strip()
        )
        if not figure_title and assets:
            figure_title = next((asset["figure_title"] for asset in assets.records
                                 if asset.get("figure_id") == figure.figure_id
                                 and asset.get("figure_title")), "")
        emitted_figures.add(figure.figure_id)
        emitted_figures.update(related_ids)
        emitted_figure_groups.add(group_ids)
        section_id, headings, levels = _section_info(record, anchor, stack)
        view = _FigureView(
            figure=figure, anchor=anchor, block_text=block_text,
            figure_title=figure_title, section_id=section_id,
            headings=headings, levels=levels,
            has_layout_block=anchor.block_id in block_by_id,
            related_figures=related_figures)
        out.append(_render_figure_document(record, view, assets))

    # 少数解析器结果没有对应 table/picture 布局块；补充虚拟事件，避免漏索引。
    seen_table_ids = {b.table_id for b in blocks if b.table_id}
    seen_figure_ids = {b.figure_id for b in blocks if b.figure_id}
    events: list[tuple[int, int, int, str, Any]] = [
        (b.reading_order, b.page_number, i, "block", b) for i, b in enumerate(blocks)]
    fallback = 1000000
    for view in table_views:
        if any(source in seen_table_ids for source in view[1]):
            continue
        first = view[4]
        anchor = LayoutBlockRecord(
            block_id="synthetic:" + view[0], page_number=(view[2] or [1])[0],
            reading_order=first.reading_order if first.reading_order is not None else fallback,
            page_order=0, kind="table", label="table", table_id=view[1][0])
        events.append((anchor.reading_order, anchor.page_number, fallback, "block", anchor))
        fallback += 1
    for figure in record.figures:
        if figure.figure_id in seen_figure_ids:
            continue
        anchor = LayoutBlockRecord(
            block_id="synthetic:" + figure.figure_id, page_number=figure.page_number,
            reading_order=figure.reading_order if figure.reading_order is not None else fallback,
            page_order=0, kind="picture", label="picture", figure_id=figure.figure_id)
        events.append((anchor.reading_order, anchor.page_number, fallback, "block", anchor))
        fallback += 1

    for _, _, _, _, block in sorted(events):
        if block.kind in {"heading", "title"}:
            section = by_heading.get(block.block_id)
            level = section.level if section else (block.heading_level or 1)
            level = max(1, level)
            # 下一个同级或更高级标题到来时，关闭当前章节（保留上级标题）。
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, section.section_id if section else (block.section_id or block.block_id),
                          (section.title if section else block.text).strip()))
            continue
        if block.table_id and block.table_id in table_by_id:
            add_table(table_by_id[block.table_id], block)
            continue
        if (block.figure_id and block.figure_id in figures
                and block.block_id not in paragraph_by_first
                and block.block_id not in consumed_paragraph_blocks):
            add_figure(figures[block.figure_id], block)
            continue
        paragraph_anchor = block.block_id in paragraph_by_first
        if block.kind not in {"paragraph", "list_item", "code", "formula", "caption"} and not paragraph_anchor:
            continue
        if block.block_id in consumed_paragraph_blocks and block.block_id not in paragraph_by_first:
            continue
        paragraph = paragraph_by_first.get(block.block_id)
        text = paragraph.text if paragraph else block.text
        if not text.strip():
            continue
        related_blocks = [block_by_id[b] for b in paragraph.source_block_ids
                          if b in block_by_id] if paragraph else [block]
        # 标题归属取逻辑段落首块；跨页段落仍作为一个文本单元。
        section_id, headings, levels = _section_info(record, block, stack)
        associated_figures = _unique(
            fid for b in related_blocks
            for fid in (([b.figure_id] if b.figure_id else [])
                        + (caption_figures_by_ref.get(b.source_ref, []) if b.kind == "caption" else [])))
        source_image_paths = _unique(figures[fid].image_path for fid in associated_figures if fid in figures)
        asset_refs = assets.resolve(figure_ids=associated_figures) if assets else []
        # 若图与正文明确关联，通过结构化元数据保留在同一文本块，不再往正文追加 Markdown 图片标记。
        if associated_figures and assets and asset_refs:
            emitted_figures.update(associated_figures)
        elif associated_figures and not assets:
            text += "\n[图片引用：" + "、".join(associated_figures) + "]"
            emitted_figures.update(associated_figures)
        pages = _unique(b.page_number for b in related_blocks)
        source_text = paragraph.text if paragraph else block.text
        source_start = len(source_text) - len(source_text.lstrip())
        source_end = len(source_text.rstrip())
        meta = _base_metadata(record, pages=pages, section_id=section_id,
                              headings=headings, levels=levels, element_type="text",
                              block_ids=[b.block_id for b in related_blocks],
                              source_unit_ids=[paragraph.paragraph_id] if paragraph else [block.block_id],
                              source_spans=[{
                                  "element_id": paragraph.paragraph_id if paragraph else block.block_id,
                                  "start": source_start,
                                  "end": source_end,
                              }],
                              figure_ids=associated_figures,
                              image_paths=asset_refs if assets else source_image_paths,
                              asset_ref=asset_refs,
                              bboxes=[{"page_no": b.page_number, "bbox": b.bbox}
                                      for b in related_blocks if b.bbox],
                              reading_order=min(b.reading_order for b in related_blocks),
                              reading_orders=[b.reading_order for b in related_blocks],
                              source_refs=_unique(b.source_ref for b in related_blocks))
        meta["asset_persist_failures"] = _asset_failures(assets, associated_figures)
        heading = heading_blocks_by_section.get(section_id)
        if heading and headings and headings[-1] and heading.text.strip() == headings[-1]:
            meta["_heading_source"] = {
                "element_id": heading.block_id,
                "page_no": heading.page_number,
                "start": len(heading.text) - len(heading.text.lstrip()),
                "end": len(heading.text.rstrip()),
            }
        out.append(_document(text.strip(), **meta))
    out.extend(vector_page_documents)
    if record.applicable_models:
        models_copy = list(record.applicable_models)
        for doc in out:
            doc.metadata["applicable_models"] = list(models_copy)
    attach_image_bindings(record, out, assets)
    return out
