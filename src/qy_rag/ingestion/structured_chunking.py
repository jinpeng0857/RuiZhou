"""结构化分块的数据准备模块：将清洗后的 DocumentRecord 转为结构化 LangChain Document。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Any

from qy_rag.ingestion.assets import AssetBundle
from qy_rag.ingestion.image_binding import attach_image_bindings
from qy_rag.schemas.document import DocumentRecord, FigureRecord, LayoutBlockRecord, TableCellRecord, TableRecord
from qy_rag.storage.asset_manifest import source_pdf_name

_ASSET_MARKDOWN = re.compile(r"!\[asset\]\(([^)]+)\)")
_NOISE_CAD_TITLE = re.compile(r"^(?:model|layout\s*\d*|模型|布局\s*\d*)$", re.I)
_HEADER_VOCAB = re.compile(
    r"序号|编号|名称|类别|字段|项目|参数|型号|问题|故障|现象|原因|方案|方法|排除|处理|"
    r"措施|内容|说明|备注|类型|单位|结果|操作|状态|描述|数值|位置|时间"
)


def _unique(items):
    return list(dict.fromkeys(x for x in items if x is not None and x != ""))


def _asset_failures(assets: AssetBundle | None, element_ids: list[str]) -> list[dict[str, Any]]:
    if assets is None:
        return []
    wanted = set(element_ids)
    return [
        {k: f[k] for k in ("element_id", "cell_id", "doc_id", "page_no", "error_type", "failure_reason") if f.get(k) is not None}
        for f in assets.failures if f.get("element_id") in wanted or f.get("cell_id") in wanted
    ]


def _append_asset_markdown(text: str, asset_refs: list[str]) -> str:
    existing = set(_ASSET_MARKDOWN.findall(text))
    missing = [r for r in asset_refs if r not in existing]
    return text if not missing else text + (" " if text else "") + " ".join(f"![asset]({r})" for r in missing)


def _document(text: str, **metadata):
    from langchain_core.documents import Document
    return Document(page_content=text, metadata=metadata)


@dataclass
class _CellView:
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
    figure: FigureRecord
    anchor: LayoutBlockRecord
    block_text: str
    figure_title: str
    section_id: str
    headings: list[str]
    levels: list[int]
    has_layout_block: bool
    related_figures: list[FigureRecord]


def _trimmed_span(element_id: str, text: str, **extra) -> dict[str, Any]:
    return {"element_id": element_id, "start": len(text) - len(text.lstrip()), "end": len(text.rstrip()), **extra}


def _dedupe_spans(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return list({(s["element_id"], s["start"], s["end"]): s for s in spans}.values())


def _section_ancestry(by_id: dict[str, Any], section: Any) -> list[Any]:
    family, seen, cur = [], set(), section
    while cur and cur.section_id not in seen:
        seen.add(cur.section_id)
        family.append(cur)
        cur = by_id.get(cur.parent_section_id)
    family.reverse()
    return family


def _section_info(record: DocumentRecord, block: LayoutBlockRecord, stack: list[tuple[int, str, str]]):
    by_id = {s.section_id: s for s in record.sections}
    sec = by_id.get(block.section_id)
    if sec:
        for i, (_, sid, _) in enumerate(stack):
            if sid == sec.section_id:
                sel = stack[:i + 1]
                return sec.section_id, [t for _, _, t in sel], [lv for lv, _, _ in sel]
        fam = _section_ancestry(by_id, sec)
        return sec.section_id, [s.title for s in fam], [s.level for s in fam]
    if stack:
        return stack[-1][1], [item[2] for item in stack], [item[0] for item in stack]
    return "__document__", ([record.title] if record.title else []), []


def _page_section_info(record: DocumentRecord, page_no: int) -> tuple[str, list[str], list[int], list[str]]:
    h_order = {b.block_id: b.reading_order for b in record.layout_blocks}
    sec = max((s for s in record.sections if s.page_number <= page_no),
              key=lambda s: (s.page_number, h_order.get(s.heading_block_id, -1)), default=None)
    if sec is None:
        return "__document__", ([record.title] if record.title else []), [], []
    fam = _section_ancestry({s.section_id: s for s in record.sections}, sec)
    b_ids = {b.block_id for b in record.layout_blocks}
    return sec.section_id, [s.title for s in fam], [s.level for s in fam], [s.heading_block_id for s in fam if s.heading_block_id in b_ids]


def _image_location_text(record: DocumentRecord, page_no: int, bbox: list[float] | None) -> str:
    page = next((p for p in record.pages if p.page_number == page_no), None)
    if not page or not bbox or len(bbox) != 4 or not page.width or not page.height or page.width <= 0 or page.height <= 0:
        return f"图片位置：第{page_no}页"
    left, top, right, bottom = bbox
    if right <= left or bottom <= top:
        return f"图片位置：第{page_no}页"
    if (right - left) * (bottom - top) >= page.width * page.height * 0.8:
        return f"图片位置：第{page_no}页整页"
    col = min(2, max(0, int(((left + right) / 2) / page.width * 3)))
    row = min(2, max(0, int(((top + bottom) / 2) / page.height * 3)))
    pos = (("左上", "上中", "右上"), ("左中", "中心", "右中"), ("左下", "下中", "右下"))
    return f"图片位置：第{page_no}页{pos[row][col]}区域"


def _image_search_text(record: DocumentRecord, *, headings: list[str], figure_title: str,
                       image_text: str, page_no: int | None, bbox: list[float] | None) -> str:
    parts = []
    if pdf_name := source_pdf_name(record.source_path):
        parts.append(f"PDF 文件名：{pdf_name}")
    title = (record.title or "").strip()
    if title and not _NOISE_CAD_TITLE.fullmatch(title):
        parts.append(f"文档标题：{title}")
    if clean_h := [h for h in headings if h and not _NOISE_CAD_TITLE.fullmatch(h.strip())]:
        parts.append("章节路径：" + " > ".join(clean_h))
    if page_no is not None:
        parts.append(_image_location_text(record, page_no, bbox))
    if figure_title:
        parts.append("图片说明：" + figure_title)
    if image_text:
        parts.append("图片文字：" + image_text)
    return "\n".join(_unique(parts))


def _base_metadata(record: DocumentRecord, *, pages: list[int], section_id: str,
                   headings: list[str], levels: list[int], element_type: str, **extra):
    page_images = {p.page_number: p.page_image for p in record.pages}
    meta = dict(
        doc_id=record.doc_id, source=record.source_path, title=record.title or "",
        element_type=element_type, node_type="figure" if element_type == "image" else element_type,
        section_id=section_id, heading_path=list(headings), headings=list(headings),
        heading_levels=list(levels), page_numbers=_unique(pages),
        page_image_paths=_unique(page_images.get(p) for p in pages),
        block_ids=[], cell_ids=[], figure_ids=[], source_refs=[], image_paths=[],
        asset_ref=[], bboxes=[], reading_orders=[],
    )
    meta.update(extra)
    return meta


def _render_figure_document(record: DocumentRecord, view: _FigureView, assets: AssetBundle | None):
    fig, anchor = view.figure, view.anchor
    figs = [fig, *view.related_figures]
    fboxes = [f.bbox for f in figs if f.bbox]
    loc_bbox = ([min(b[0] for b in fboxes), min(b[1] for b in fboxes),
                 max(b[2] for b in fboxes), max(b[3] for b in fboxes)] if fboxes else None)
    fids = [f.figure_id for f in figs]
    refs = assets.resolve(figure_ids=fids) if assets else []
    native_pages = ([a for a in assets.records if a.get("asset_ref") in refs
                     and a.get("render_method") == "pymupdf_page" and a.get("image_text")] if assets else [])
    img_text = "\n".join(_unique([view.block_text, *(a["image_text"] for a in native_pages)]))
    sem_text = _image_search_text(record, headings=view.headings, figure_title=view.figure_title,
                                  image_text=img_text, page_no=fig.page_number, bbox=loc_bbox)
    meta = _base_metadata(
        record, pages=[fig.page_number], section_id=view.section_id, headings=view.headings, levels=view.levels,
        element_type="text" if native_pages else "image", is_atomic=True, figure_ids=fids,
        image_paths=refs if assets else [fig.image_path], asset_ref=refs, bbox=fig.bbox,
        bboxes=[{"page_no": f.page_number, "bbox": f.bbox} for f in figs if f.bbox],
        caption=None, figure_title=view.figure_title or None, semantic_text=sem_text,
        source_pdf_name=source_pdf_name(record.source_path), image_text=img_text or None,
        is_diagram_text=bool(native_pages), reading_order=anchor.reading_order, reading_orders=[anchor.reading_order],
        parser_name=fig.engine or record.parser, asset_persist_failures=_asset_failures(assets, [fig.figure_id]),
        block_ids=[anchor.block_id] if view.has_layout_block else [],
        source_refs=_unique([anchor.source_ref, *(f.source_ref for f in figs)]),
        source_unit_ids=_unique([*fids, *([anchor.block_id] if view.has_layout_block else [])]),
    )
    if view.has_layout_block and view.block_text:
        meta["source_spans"] = [_trimmed_span(anchor.block_id, anchor.text)]
    content = _append_asset_markdown(sem_text, refs)
    if not assets and not sem_text:
        content = f"图片：{fig.figure_id}"
    return _document(content, **meta)


def _vector_page_documents(record: DocumentRecord, assets: AssetBundle | None) -> list:
    if assets is None:
        return []
    rep_ids = {f.figure_id for f in record.figures}
    docs = []
    for a in assets.records:
        fid = a.get("figure_id")
        if a.get("render_method") != "pymupdf_page" or fid in rep_ids:
            continue
        pno = a["page_no"]
        sid, headings, levels, h_bids = _page_section_info(record, pno)
        refs = assets.resolve(figure_ids=[fid])
        ftitle = a.get("figure_title") or ""
        sem = _image_search_text(record, headings=headings, figure_title=ftitle,
                                 image_text=a.get("image_text") or "", page_no=pno, bbox=a.get("bbox"))
        meta = _base_metadata(
            record, pages=[pno], section_id=sid, headings=headings, levels=levels,
            element_type="text" if a.get("image_text") else "image", is_atomic=True,
            is_diagram_text=bool(a.get("image_text")), image_text=a.get("image_text") or None,
            figure_ids=[fid], image_paths=refs, asset_ref=refs, block_ids=h_bids,
            bbox=a.get("bbox"), bboxes=[{"page_no": pno, "bbox": a.get("bbox")}],
            caption=None, figure_title=ftitle or None, semantic_text=sem,
            source_pdf_name=a["source_pdf_name"], parser_name=a["parser_name"],
            render_method=a["render_method"], render_dpi=a["render_dpi"],
            source_unit_ids=[fid], asset_persist_failures=_asset_failures(assets, [fid]),
        )
        docs.append(_document(_append_asset_markdown(sem, refs), **meta))
    return docs


def _table_views(record: DocumentRecord):
    phys_tables = {t.table_id: t for t in record.tables}
    phys_cells = {c.cell_id: c for t in record.tables for c in t.cells}
    covered: set[str] = set()
    result: list[tuple[str, list[str], list[int], list[_CellView], TableRecord]] = []
    for logical in record.logical_tables:
        srcs = [phys_tables[k] for k in logical.source_table_ids if k in phys_tables]
        if not srcs:
            continue
        covered.update(t.table_id for t in srcs)
        ignored = set(logical.ignored_repeated_header_cell_ids)
        cells = []
        for c in logical.cells:
            sids = [cid for cid in c.source_cell_ids if cid not in ignored]
            if not sids and c.source_cell_ids:
                continue
            srecs = [phys_cells[cid] for cid in sids if cid in phys_cells]
            cells.append(_CellView(
                row=c.row_index, col=c.column_index, row_span=c.row_span, col_span=c.col_span,
                text=c.text, cell_ids=sids, pages=c.page_numbers or _unique(s.page_number for s in srecs),
                is_header=any(s.column_header for s in srecs), is_row_header=any(s.row_header for s in srecs),
            ))
        result.append((logical.logical_table_id, list(logical.source_table_ids), list(logical.page_numbers), cells, srcs[0]))
    for t in record.tables:
        if t.table_id in covered:
            continue
        cells = [
            _CellView(row=c.row_index, col=c.column_index, row_span=c.row_span, col_span=c.col_span,
                      text=(c.normalized_text or c.text), cell_ids=[c.cell_id],
                      pages=([c.page_number] if c.page_number is not None else t.page_numbers),
                      is_header=c.column_header, is_row_header=c.row_header)
            for c in t.cells
        ]
        result.append((t.table_id, [t.table_id], list(t.page_numbers), cells, t))
    return result, phys_cells


def _table_headers(rows: dict[int, list[_CellView]], ncols: int) -> tuple[dict[int, list[str]], list[int], bool, str | None]:
    col_headers: dict[int, list[str]] = defaultdict(list)
    header_rows: list[int] = []
    inferred = False
    nonempty_rows = [r for r, rc in sorted(rows.items()) if any(c.text.strip() for c in rc)]
    first_row = nonempty_rows[0] if nonempty_rows else min(rows, default=0)
    banner_row, banner_cand, cand_row = None, None, first_row
    first_ne = [c for c in rows.get(first_row, []) if c.text.strip()]
    if (ncols >= 2 and len(first_ne) == 1 and len(nonempty_rows) >= 2
            and len(first_ne[0].text.strip()) <= 40 and not re.fullmatch(r"[0-9０-９]+[.)、．]?", first_ne[0].text.strip())):
        banner_row, banner_cand, cand_row = first_row, first_ne[0].text.strip(), nonempty_rows[1]
    for row, rcells in sorted(rows.items()):
        if not rcells:
            continue
        ne = [c for c in rcells if c.text.strip()]
        if len(ne) < min(2, ncols) or re.fullmatch(r"[0-9０-９]+[.)、．]?", min(ne, key=lambda c: c.col).text.strip()):
            continue
        if all(c.is_header for c in rcells):
            if any(len(c.text.strip()) > 48 for c in ne):
                continue
        else:
            covered = {col for c in ne for col in range(c.col, c.col + c.col_span)}
            if (row != cand_row or any(c.is_header for c in rcells) or len(covered) < ncols
                    or any(len(c.text.strip()) > 20 for c in ne)
                    or sum(bool(_HEADER_VOCAB.search(c.text)) for c in ne) < 2):
                continue
            inferred = True
        header_rows.append(row)
        for c in ne:
            for col in range(c.col, c.col + c.col_span):
                if c.text not in col_headers[col]:
                    col_headers[col].append(c.text)
    banner_title = None
    if header_rows and banner_row is not None and banner_row not in header_rows:
        header_rows, banner_title = [banner_row, *header_rows], banner_cand
    return col_headers, header_rows, inferred, banner_title


def _render_table(record: DocumentRecord, *, view, physical_cells: dict[str, TableCellRecord],
                  headings: list[str], levels: list[int], section_id: str, assets: AssetBundle | None = None):
    table_id, table_ids, pages, cells, first_table = view
    ncols = max(max((t.num_cols for t in record.tables if t.table_id in table_ids), default=0),
                max((c.col + c.col_span for c in cells), default=0))
    rows: dict[int, list[_CellView]] = defaultdict(list)
    for c in cells:
        rows[c.row].append(c)
    col_headers, header_rows, inferred, banner_title = _table_headers(rows, ncols)
    lines = []
    if headings:
        lines.append("章节路径：" + " > ".join(headings))
    lines.append(f"表格：{first_table.caption or table_id}")
    if banner_title:
        lines.append(f"表格标题：{banner_title}")
    if col_headers:
        lines.append("表头：" + "；".join(f"{col + 1}列={' / '.join(col_headers[col])}" for col in sorted(col_headers)))
    static_header_lines = list(lines)

    all_cids, all_imgs, all_refs, all_srefs = [], [], [], []
    row_img_refs, cell_prov, row_segs, header_segs = [], [], [], []
    src_tables = [t for t in record.tables if t.table_id in table_ids]
    for r_idx, rcells in sorted(rows.items()):
        r_cids, r_spans, r_imgs, r_refs, r_srefs, cur_img_refs, r_prov = [], [], [], [], [], [], []
        for c in rcells:
            all_cids.extend(c.cell_ids)
            r_cids.extend(c.cell_ids)
            prov = {"row_index": c.row, "column_index": c.col, "row_span": c.row_span,
                    "col_span": c.col_span, "source_cell_ids": list(c.cell_ids)}
            cell_prov.append(prov)
            r_prov.append(prov)
        active_rh = _unique(p.text for p in cells if p.is_row_header and p.text.strip() and p.row <= r_idx < p.row + p.row_span)
        cells_text = []
        for c in sorted(rcells, key=lambda x: x.col):
            names = [n for col in range(c.col, c.col + c.col_span) for n in col_headers.get(col, [])]
            label = " / ".join(_unique(names)) if names else f"第{c.col + 1}列"
            if c.is_row_header:
                label = f"行标题（{label}）"
            imgs = []
            for cid in c.cell_ids:
                if sc := physical_cells.get(cid):
                    imgs.extend([i.image_path for i in sc.images if i.image_path] if sc.images
                                else ([sc.cell_image_path] if sc.cell_image_path else []))
                    if sc.content_ref:
                        all_srefs.append(sc.content_ref)
                        r_srefs.append(sc.content_ref)
            imgs = _unique(imgs)
            refs = assets.resolve(element_ids=list(c.cell_ids)) if assets else []
            if assets:
                all_refs.extend(refs)
                all_imgs.extend(refs)
                r_refs.extend(refs)
                r_imgs.extend(refs)
            else:
                all_imgs.extend(imgs)
                r_imgs.extend(imgs)
            if imgs:
                ref_obj = {"row_index": r_idx, "column_index": c.col, "cell_ids": list(c.cell_ids),
                           "figure_ids": [], "image_paths": refs if assets else imgs}
                if assets:
                    ref_obj["asset_ref"] = refs
                row_img_refs.append(ref_obj)
                cur_img_refs.append(ref_obj)
            body = c.text.strip()
            for cid in c.cell_ids:
                sc = physical_cells.get(cid)
                if sc and sc.text.strip():
                    s, e = len(sc.text) - len(sc.text.lstrip()), len(sc.text.rstrip())
                    if sc.text[s:e] and sc.text[s:e] in body:
                        r_spans.append({"element_id": cid, "start": s, "end": e})
            if assets and refs:
                body = _append_asset_markdown(body, refs)
            elif not assets and imgs:
                body += (" " if body else "") + "[图片引用：" + "、".join(imgs) + "]"
            if body:
                cells_text.append(f"{label}：{body}")
        if cells_text:
            rlabel = f"第{r_idx + 1}行（表头）：" if r_idx in header_rows else f"第{r_idx + 1}行："
            if active_rh and r_idx not in header_rows:
                rlabel += "行标题=" + " / ".join(active_rh) + "；"
            rtext = rlabel + "；".join(cells_text)
            lines.append(rtext)
            rpages = _unique(p for c in rcells for p in c.pages)
            rmeta: dict[str, Any] = {
                "cell_ids": _unique(r_cids), "source_unit_ids": _unique(r_cids), "page_numbers": rpages,
                "figure_ids": [], "image_paths": _unique(r_imgs), "asset_ref": _unique(r_refs),
                "source_refs": _unique(r_srefs), "row_image_refs": cur_img_refs, "cell_provenance": r_prov,
                "bboxes": [{"page_no": pno, "bbox": t.bbox} for t in src_tables if t.bbox for pno in t.page_numbers if pno in rpages],
                "asset_persist_failures": _asset_failures(assets, r_cids),
            }
            if r_spans:
                rmeta["source_spans"] = _dedupe_spans(r_spans)
            (header_segs if r_idx in header_rows else row_segs).append({"row_index": r_idx, "text": rtext, "metadata": rmeta})

    missing = not any(c.text.strip() for c in cells)
    if missing:
        raw_texts = _unique(b.text.strip() for b in record.layout_blocks if b.table_id in table_ids and b.text.strip())
        if raw_texts:
            lines.append("原始表格文本（单元格结构缺失，待复核）：" + " ".join(raw_texts))
    all_cids = _unique(all_cids + [cid for c in cells for cid in c.cell_ids])
    meta = _base_metadata(
        record, pages=_unique(pages + [p for c in cells for p in c.pages]), section_id=section_id,
        headings=headings, levels=levels, element_type="table", table_id=table_id, source_table_ids=table_ids,
        table_row_count=len(rows), table_column_count=ncols, header_row_indices=header_rows,
        header_source="inferred_from_header_terms" if inferred else ("verified_parser_flags" if header_rows else "unknown"),
        row_image_refs=row_img_refs, cell_provenance=cell_prov, source_unit_ids=all_cids,
        has_embedded_images=bool(row_img_refs), table_structure_missing=missing, is_atomic=True,
        cell_ids=all_cids, figure_ids=[], image_paths=_unique(all_imgs), asset_ref=_unique(all_refs),
        bbox=first_table.bbox,
        bboxes=[{"page_no": pno, "bbox": t.bbox} for t in src_tables if t.bbox for pno in t.page_numbers],
        raw_table_html=first_table.raw_html, source_refs=_unique(all_srefs),
        asset_persist_failures=_asset_failures(assets, all_cids),
        _table_header_text="\n".join(static_header_lines + [s["text"] for s in header_segs]),
        _table_header_segments=header_segs, _table_row_segments=row_segs,
    )
    tspans = [sp for seg in [*header_segs, *row_segs] for sp in seg["metadata"].get("source_spans", [])]
    if tspans:
        meta["source_spans"] = _dedupe_spans(tspans)
    has_changes = any(c.normalized_text and c.normalized_text != c.text for t in src_tables for c in t.cells)
    raw_html = "" if has_changes else "\n".join(_unique(t.raw_html for t in src_tables if t.raw_html))
    rendered = "\n".join([*lines[:2], raw_html, *lines[2:]]) if raw_html else "\n".join(lines)
    meta["raw_table_html"] = raw_html or None
    return _document(rendered, **meta)


def build_structured_documents(record: DocumentRecord, assets: AssetBundle | None = None) -> list:
    """按版面顺序建立结构化单元：正文段落、完整逻辑表格与独立图片。"""
    vector_docs = _vector_page_documents(record, assets)
    by_heading = {s.heading_block_id: s for s in record.sections}
    table_views, phys_cells = _table_views(record)
    table_by_id = {sid: v for v in table_views for sid in v[1]}
    figures = {f.figure_id: f for f in record.figures}
    cap_figs_by_ref: dict[str, list[str]] = defaultdict(list)
    for f in record.figures:
        for ref in f.caption_refs:
            cap_figs_by_ref[ref].append(f.figure_id)
    emitted_tables, emitted_figs, emitted_fgroups = set(), set(), set()
    out, stack = [], []
    blocks = sorted(record.layout_blocks, key=lambda b: (b.reading_order, b.page_number, b.page_order))
    block_by_id = {b.block_id: b for b in blocks}
    hblocks_by_sec = {s.section_id: block_by_id[s.heading_block_id] for s in record.sections if s.heading_block_id in block_by_id}
    para_by_first, consumed_pblocks = {}, set()
    for p in record.paragraphs:
        ex = [block_by_id[b] for b in p.source_block_ids if b in block_by_id]
        if not ex or not p.text.strip() or any(b.block_id in consumed_pblocks for b in ex):
            continue
        ex.sort(key=lambda b: b.reading_order)
        para_by_first[ex[0].block_id] = p
        consumed_pblocks.update(b.block_id for b in ex)

    seen_tids = {b.table_id for b in blocks if b.table_id}
    seen_fids = {b.figure_id for b in blocks if b.figure_id}
    events: list[tuple[int, int, int, str, Any]] = [(b.reading_order, b.page_number, i, "block", b) for i, b in enumerate(blocks)]
    fb = 1_000_000
    for v in table_views:
        if not any(s in seen_tids for s in v[1]):
            a = LayoutBlockRecord(block_id="synthetic:" + v[0], page_number=(v[2] or [1])[0],
                                  reading_order=v[4].reading_order if v[4].reading_order is not None else fb,
                                  page_order=0, kind="table", label="table", table_id=v[1][0])
            events.append((a.reading_order, a.page_number, fb, "block", a))
            fb += 1
    for f in record.figures:
        if f.figure_id not in seen_fids:
            a = LayoutBlockRecord(block_id="synthetic:" + f.figure_id, page_number=f.page_number,
                                  reading_order=f.reading_order if f.reading_order is not None else fb,
                                  page_order=0, kind="picture", label="picture", figure_id=f.figure_id)
            events.append((a.reading_order, a.page_number, fb, "block", a))
            fb += 1

    for _, _, _, _, block in sorted(events):
        if block.kind in {"heading", "title"}:
            sec = by_heading.get(block.block_id)
            lvl = max(1, sec.level if sec else (block.heading_level or 1))
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            stack.append((lvl, sec.section_id if sec else (block.section_id or block.block_id),
                          (sec.title if sec else block.text).strip()))
            continue
        if block.table_id and block.table_id in table_by_id:
            v = table_by_id[block.table_id]
            if v[0] not in emitted_tables:
                sid, titles, lvls = _section_info(record, block, stack)
                out.append(_render_table(record, view=v, physical_cells=phys_cells, headings=titles,
                                         levels=lvls, section_id=sid, assets=assets))
                emitted_tables.add(v[0])
            continue
        if block.figure_id and block.figure_id in figures and block.block_id not in para_by_first and block.block_id not in consumed_pblocks:
            fig = figures[block.figure_id]
            comp = next((a for a in assets.records if a.get("figure_id") == fig.figure_id and a.get("related_figure_ids")), None) if assets else None
            rel_ids = comp.get("related_figure_ids", []) if comp else []
            gids = (fig.figure_id, *rel_ids)
            btext = block.text.strip() if block.kind == "picture" else ""
            if btext or (gids not in emitted_fgroups and not any(m in emitted_figs for m in gids)):
                rel_figs = [f for f in record.figures if f.figure_id in rel_ids]
                ftitle = "；".join(f.caption.strip() for f in [fig, *rel_figs] if f.caption and f.caption.strip())
                if not ftitle and assets:
                    ftitle = next((a["figure_title"] for a in assets.records if a.get("figure_id") == fig.figure_id and a.get("figure_title")), "")
                emitted_figs.update((fig.figure_id, *rel_ids))
                emitted_fgroups.add(gids)
                sid, headings, lvls = _section_info(record, block, stack)
                out.append(_render_figure_document(record, _FigureView(
                    figure=fig, anchor=block, block_text=btext, figure_title=ftitle, section_id=sid,
                    headings=headings, levels=lvls, has_layout_block=block.block_id in block_by_id,
                    related_figures=rel_figs), assets))
            continue
        para_anchor = block.block_id in para_by_first
        if (block.kind not in {"paragraph", "list_item", "code", "formula", "caption"} and not para_anchor) or (
            block.block_id in consumed_pblocks and not para_anchor
        ):
            continue
        para = para_by_first.get(block.block_id)
        text = para.text if para else block.text
        if not text.strip():
            continue
        rblocks = [block_by_id[b] for b in para.source_block_ids if b in block_by_id] if para else [block]
        sid, headings, lvls = _section_info(record, block, stack)
        assoc_figs = _unique(
            fid for b in rblocks
            for fid in (([b.figure_id] if b.figure_id else []) + (cap_figs_by_ref.get(b.source_ref, []) if b.kind == "caption" else []))
        )
        src_imgs = _unique(figures[fid].image_path for fid in assoc_figs if fid in figures)
        refs = assets.resolve(figure_ids=assoc_figs) if assets else []
        if assoc_figs and assets and refs:
            emitted_figs.update(assoc_figs)
        elif assoc_figs and not assets:
            text += "\n[图片引用：" + "、".join(assoc_figs) + "]"
            emitted_figs.update(assoc_figs)
        src_uid = para.paragraph_id if para else block.block_id
        meta = _base_metadata(
            record, pages=_unique(b.page_number for b in rblocks), section_id=sid, headings=headings, levels=lvls,
            element_type="text", block_ids=[b.block_id for b in rblocks], source_unit_ids=[src_uid],
            source_spans=[_trimmed_span(src_uid, para.text if para else block.text)], figure_ids=assoc_figs,
            image_paths=refs if assets else src_imgs, asset_ref=refs,
            bboxes=[{"page_no": b.page_number, "bbox": b.bbox} for b in rblocks if b.bbox],
            reading_order=min(b.reading_order for b in rblocks), reading_orders=[b.reading_order for b in rblocks],
            source_refs=_unique(b.source_ref for b in rblocks),
            asset_persist_failures=_asset_failures(assets, assoc_figs),
        )
        if (h := hblocks_by_sec.get(sid)) and headings and headings[-1] and h.text.strip() == headings[-1]:
            meta["_heading_source"] = _trimmed_span(h.block_id, h.text, page_no=h.page_number)
        out.append(_document(text.strip(), **meta))
    out.extend(vector_docs)
    norm_models = _unique(str(m).strip() for m in (record.applicable_models or []))
    for doc in out:
        case = re.match(r"^案例编号：\d+；机型：([^；]+)；主题：", doc.page_content)
        doc.metadata["applicable_models"] = [case[1]] if case else list(norm_models)
    attach_image_bindings(record, out, assets)
    return out
