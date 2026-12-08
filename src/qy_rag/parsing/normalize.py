"""双解析器结果标准化。
把 OpenDataLoader JSON 与 MinerU 的结构／表格转换成统一 DocumentRecord。
处理坐标转换、表格行列跨度、图片裁剪、圈号字体映射和来源 ID。

"""

from __future__ import annotations

from html.parser import HTMLParser
import json
import math
import re
import subprocess
import zipfile
from pathlib import Path
from typing import Any

from qy_rag.schemas.document import (
    CellImageRecord, DocumentRecord, LayoutBlockRecord, SectionRecord,
    TableCellRecord, TableRecord, FigureRecord,
)
from qy_rag.storage.stage_cache import file_sha256
from qy_rag.parsing.pymupdf_pages import extract_pdf_pages
from qy_rag.parsing.symbols import pdf_page_symbol_maps, resolve_symbols


MAX_TABLE_SPAN = 256
MAX_TABLE_GRID_SLOTS = 100_000
MAX_ZIP_MEMBERS = 100_000
MAX_ZIP_MEMBER_UNCOMPRESSED_BYTES = 1024 ** 3
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 4 * 1024 ** 3
_EXPLICIT_FIGURE_REFERENCE = re.compile(r"(?:见下图|如下图|如图|见图)")

class ParserError(RuntimeError):
    """解析引擎执行、输出格式或文件操作异常时使用的统一异常类型。
    """
    pass


def _digest(pdf: Path) -> str:
    """返回 PDF 全量 SHA-256 的前 16 位作为缓存目录名。"""
    return file_sha256(pdf)[:16]


def _run(command: list[str], *, env: dict[str, str] | None = None, timeout: int = 3600) -> None:
    """运行外部本地命令；捕获超时、退出码及错误尾部并转为 ParserError。
    """
    if not command:
        raise ParserError('Parser command cannot be empty')
    try:
        proc = subprocess.run(command, capture_output=True, text=True, encoding='utf-8',
                              errors='replace', timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ParserError(
            f"Cannot execute {Path(command[0]).name} ({type(exc).__name__})"
        ) from exc
    if proc.returncode:
        raise ParserError(f"{Path(command[0]).name} returned exit code {proc.returncode}")


def _load_json(path: Path) -> dict[str, Any]:
    """从 UTF-8 文件读取 JSON，要求根节点是对象，避免后续字段访问异常。
    """
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ParserError(f'Cannot read parser JSON ({type(exc).__name__})') from exc
    if not isinstance(value, dict):
        raise ParserError('Expected parser JSON object')
    return value


def _bbox(value: Any) -> list[float] | None:
    """统一接收左上角坐标；拒绝非有限、倒置、退化矩形。"""
    if isinstance(value, dict):
        try:
            value = [value[key] for key in ('left', 'top', 'right', 'bottom')]
        except KeyError:
            return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if any(isinstance(v, bool) for v in value):
        return None
    try:
        coords = [float(v) for v in value]
    except (TypeError, ValueError, OverflowError):
        return None
    x0, y0, x1, y1 = coords
    if not all(math.isfinite(v) for v in coords) or x0 >= x1 or y0 >= y1:
        return None
    return coords


def _parser_integer(value: Any, field: str) -> int:
    """把解析器的整数值转换失败统一成可回退的 ParserError。"""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ParserError(f'Invalid parser integer field {field}: {value!r}') from exc


def _bbox_inside_page(bbox: list[float], width: float, height: float) -> bool:
    return (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0
            and bbox[0] >= 0 and bbox[1] >= 0
            and bbox[2] <= width and bbox[3] <= height)


def _bbox_warning(engine: str, page: int, element: str,
                  raw_bbox: Any, normalized_bbox: list[float] | None) -> str | None:
    if raw_bbox is None or normalized_bbox is not None:
        return None
    return f'{engine} {element} on page {page}: invalid bbox'


def _link_explicit_figure_references(record: DocumentRecord) -> None:
    """把紧邻图片前、明确写有看图提示的正文块连到图片 ID。"""
    pictures_by_page: dict[int, list[LayoutBlockRecord]] = {}
    for block in record.layout_blocks:
        if block.kind == "picture" and block.figure_id:
            pictures_by_page.setdefault(block.page_number, []).append(block)
    for block in record.layout_blocks:
        if (block.kind not in {"paragraph", "list_item"}
                or not _EXPLICIT_FIGURE_REFERENCE.search(block.text)):
            continue
        following = [picture for picture in pictures_by_page.get(block.page_number, [])
                     if picture.reading_order > block.reading_order
                     and picture.reading_order - block.reading_order <= 2]
        if len(following) == 1:
            block.figure_id = following[0].figure_id


def _odl_image_nodes(node: dict, inherited_page=1):
    page = node.get("page number") or inherited_page
    if str(node.get("type", "")).lower() in {"image", "picture", "figure"}:
        yield node, page
    for key in ("kids", "rows", "cells", "list items"):
        for child in node.get(key) or []:
            if isinstance(child, dict):
                yield from _odl_image_nodes(child, page)


class _ImageTagCounter(HTMLParser):
    count = 0

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.count += 1


def _all_text(node: Any) -> str:
    """提取结构节点文本；保留互补字段，避免重复存储造成重复文本。

    content/text/value 是同一位置的候选表示；list items 与 kids
    可能另有独立内容。仅在文本确实互补时追加，不将结构转成 Python repr。
    """
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return ' '.join(filter(None, (_all_text(item) for item in node))).strip()
    if not isinstance(node, dict):
        return ''

    primary = ''
    for key in ('content', 'text', 'value'):
        candidate = _all_text(node.get(key))
        if candidate.strip():
            primary = candidate.strip()
            break

    parts = [primary] if primary else []
    for key, separator in (('list items', '\n'), ('kids', ' ')):
        items = node.get(key)
        if not isinstance(items, list):
            continue
        extra = separator.join(filter(None, (_all_text(item) for item in items))).strip()
        if not extra:
            continue
        normalized_extra = ' '.join(extra.split())
        normalized_existing = ' '.join('\n'.join(parts).split())
        if normalized_extra not in normalized_existing:
            if normalized_existing not in normalized_extra or not normalized_existing:
                parts.append(extra)
            else:
                parts = [extra]
    return '\n'.join(parts).strip()


class _HTMLPlainText(HTMLParser):
    """在无法生成表格网格时，仅用于保留 HTML 中的人类可读文本。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {'br', 'p', 'tr', 'li'}:
            self.parts.append('\n')
        elif tag in {'td', 'th'}:
            self.parts.append('\t')

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_plain_text(html: str) -> str:
    parser = _HTMLPlainText()
    parser.feed(html)
    return '\n'.join(
        line.strip() for line in ''.join(parser.parts).splitlines() if line.strip()
    )


class _HTMLCells(HTMLParser):
    """MinerU HTML 表格辅助解析器：按行提取 th/td 内容及 rowspan/colspan。
    """
    def __init__(self):
        """初始化 HTML 表格解析状态，例如当前行、单元格内容和跨行列跨度。
        """
        super().__init__()
        self.rows: list[list[tuple[str, int, int, bool, list[str]]]] = []
        self.in_cell = False
        self.current: list[str] = []
        self.image_paths: list[str] = []
        self.colspan = 1
        self.rowspan = 1
        self.header = False
        self.table_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """遇到 tr/td/th 时记录行和跨度；遇到换行标签时保留单元格段落分界。
        """
        d = dict(attrs)
        if tag == 'table':
            self.table_depth += 1
            if self.table_depth > 1:
                raise ParserError('Nested HTML table cannot be mapped to a flat cell grid')
        if tag == 'tr':
            self.rows.append([])
        if tag in {'br', 'p', 'li'} and self.in_cell and self.current:
            self.current.append('\n')
        if tag == "img" and self.in_cell:
            self.image_paths.append(d.get("src") or "")
        if tag in {'td', 'th'}:
            self.image_paths = []
            self.in_cell = True
            self.current = []
            self.colspan = _bounded_table_span(d.get('colspan'), 'colspan')
            self.rowspan = _bounded_table_span(d.get('rowspan'), 'rowspan')
            self.header = tag == 'th'

    def handle_data(self, data: str) -> None:
        """仅在单元格内部收集原始文本，避免混入表格外部内容。
        """
        if self.in_cell:
            self.current.append(data)

    def handle_endtag(self, tag: str) -> None:
        """结束单元格时保存文字、rowspan、colspan 和表头标记。
        """
        if tag == 'table':
            self.table_depth = max(0, self.table_depth - 1)
        if tag in {'p', 'li'} and self.in_cell:
            self.current.append('\n')
        if tag in {'td', 'th'} and self.in_cell:
            if not self.rows:
                self.rows.append([])
            self.rows[-1].append(('\n'.join(x.strip() for x in ''.join(self.current).splitlines()
                                             if x.strip()), self.rowspan, self.colspan, self.header, self.image_paths))
            self.in_cell = False


def _bounded_table_span(value: str | None, name: str) -> int:
    """Parse a table span and bound the later occupied-grid expansion."""
    try:
        span = int(value or 1)
    except (TypeError, ValueError) as exc:
        raise ParserError(f'Invalid table {name}: {value!r}') from exc
    if not 1 <= span <= MAX_TABLE_SPAN:
        raise ParserError(f'Table {name} exceeds span limit {MAX_TABLE_SPAN}: {span}')
    return span


def _materialize_figure_crops(record: DocumentRecord, pdf: Path, data_dir: Path) -> None:
    """依照已解析出的图片位置裁剪 PNG；无有效 bbox 就标记待复核，不作视觉猜测。
        
    """
    if not record.figures:
        return
    import pymupdf
    output = data_dir / 'assets' / 'figures' / record.doc_id
    with pymupdf.open(pdf) as document:
        for figure in record.figures:
            if figure.image_path and Path(figure.image_path).is_file():
                continue
            if not figure.bbox or not 1 <= figure.page_number <= len(document):
                figure.needs_review = True
                continue
            page = document[figure.page_number - 1]
            left, top, right, bottom = figure.bbox
            rectangle = pymupdf.Rect(left, top, right, bottom) & page.rect
            if rectangle.is_empty or rectangle.width < 2 or rectangle.height < 2:
                figure.needs_review = True
                continue
            try:
                output.mkdir(parents=True, exist_ok=True)
                destination = output / f'{figure.figure_id}.png'
                page.get_pixmap(clip=rectangle, matrix=pymupdf.Matrix(2, 2), alpha=False).save(destination)
                figure.image_path = str(destination)
            except (RuntimeError, OSError, ValueError):
                figure.needs_review = True


def _make_base(pdf: Path, data_dir: Path, doc_id: str) -> DocumentRecord:
    """生成包含真实页面尺寸、截图与基本来源的 DocumentRecord 基础壳。
    """
    base = extract_pdf_pages(pdf, data_dir, scale=1.75)
    base.doc_id = doc_id
    import pymupdf
    with pymupdf.open(pdf) as source:
        if len(base.pages) != len(source):
            raise ParserError(
                f'Page count mismatch for {pdf}: base={len(base.pages)} pdf={len(source)}')
        for p, page in zip(base.pages, source):
            p.width, p.height = float(page.rect.width), float(page.rect.height)
    return base


def _odl_bbox(value: Any, width: float | None,
              height: float | None) -> list[float] | None:
    """ODL 左下原点的矩形 [left,bottom,right,top] 转为左上原点。"""
    if width is None or height is None or not _bbox_inside_page([0, 0, width, height], width, height):
        return None
    if isinstance(value, dict):
        try:
            value = [value[key] for key in ("left", "bottom", "right", "top")]
        except KeyError:
            return None
    raw = _bbox(value)
    if raw is None:
        return None
    left, bottom, right, top = raw
    bbox = [left, height - top, right, height - bottom]
    return bbox if _bbox_inside_page(bbox, width, height) else None


def normalize_opendataloader(payload: dict[str, Any], pdf: Path, data_dir: Path, doc_id: str) -> DocumentRecord:
    """遍历 ODL JSON，把标题、正文、表格行列、图片转为统一记录，并修复验证过的圈号。

    参数：payload 为 ODL 原始 JSON；pdf 为原 PDF；data_dir 保存页图；doc_id 标识文档。
    返回：解析来源为 opendataloader 的 DocumentRecord。
    注意：这里仅做结构转换，不决定最终采用哪一页。
    """
    try:
        return _normalize_opendataloader(payload, pdf, data_dir, doc_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ParserError(f'Invalid OpenDataLoader output ({type(exc).__name__})') from exc


def _normalize_opendataloader(
        payload: dict[str, Any], pdf: Path, data_dir: Path, doc_id: str
) -> DocumentRecord:
    if not isinstance(payload, dict):
        raise ParserError('OpenDataLoader JSON root must be an object')
    if not isinstance(payload.get('kids'), list):
        raise ParserError('OpenDataLoader JSON missing root kids array')
    record = _make_base(pdf, data_dir, doc_id)
    # 先从真实 PDF 字体读取可验证的圈号映射，不能把所有私有区字符都当成圈号。
    symbol_maps = pdf_page_symbol_maps(pdf)
    record.parser = 'opendataloader'
    record.title = payload.get('title') or pdf.stem
    sections: list[SectionRecord] = []
    active_section: str | None = None
    pending_captions: list[tuple[str, int, str]] = []
    figures_by_source: dict[str, FigureRecord] = {}
    tables_by_source: dict[str, TableRecord] = {}
    order = 0
    page_order: dict[int, int] = {}

    def walk(node: dict, inherited_page: int | None = None,
             inherited_furniture: str | None = None) -> None:
        """递归读取 OpenDataLoader 树状节点；表格单元格由 table 分支统一提取并记录来源。
        """
        nonlocal order, active_section
        kind = str(node.get('type') or '').lower().replace(' ', '_')
        page = _parser_integer(
            node.get('page number') or inherited_page or 1, 'OpenDataLoader page number')
        children = node.get('kids') or []
        if kind in {'header', 'footer'}:
            inherited_furniture = 'page_header' if kind == 'header' else 'page_footer'
            if any(isinstance(child, dict) for child in children):
                for child in children:
                    if isinstance(child, dict):
                        walk(child, page, inherited_furniture)
                return
            if _all_text(node).strip():
                kind = 'paragraph'
            else:
                return
        if kind in {'page', 'document', 'text_block'}:
            if kind == 'text_block' and not any(isinstance(child, dict) for child in children):
                # 叶子 text_block 可能直接携带正文，不能作为空容器丢弃。
                if _all_text(node).strip():
                    kind = 'paragraph'
                else:
                    return
            else:
                for child in children:
                    if isinstance(child, dict):
                        walk(child, page, inherited_furniture)
                return
        # 只有 table 分支读取单元格：这样 row_index、column_index 和跨行/跨列信息不会丢。
        # Cells are read inside their table to retain row/col provenance.
        source_ref = str(node.get('id')) if node.get('id') is not None else None
        if not 1 <= page <= len(record.pages):
            record.warnings.append(f'Element on out-of-range page {page}: {kind}')
            return
        if kind == 'table':
            table_id = f'{doc_id}_table_{len(record.tables)+1:04d}'
            page_record = record.pages[page-1]
            raw_bbox = node.get('bounding box')
            table_bbox = _odl_bbox(raw_bbox, page_record.width, page_record.height)
            warning = _bbox_warning('OpenDataLoader', page, 'table', raw_bbox, table_bbox)
            if warning:
                record.warnings.append(warning)
            table = TableRecord(table_id=table_id, page_numbers=[page],
                                num_rows=_parser_integer(
                                    node.get('number of rows') or 0, 'OpenDataLoader number of rows'),
                                num_cols=_parser_integer(
                                    node.get('number of columns') or 0,
                                    'OpenDataLoader number of columns'),
                                bbox=table_bbox,
                                source_ref=source_ref, reading_order=order + 1)
            for ri, row in enumerate(node.get('rows') or []):
                cells = row.get('cells', []) if isinstance(row, dict) else []
                for ci, cell in enumerate(cells):
                    if not isinstance(cell, dict):
                        continue
                    r = max(0, _parser_integer(
                        cell.get('row number') or ri+1, 'OpenDataLoader row number')-1)
                    c = max(0, _parser_integer(
                        cell.get('column number') or ci+1, 'OpenDataLoader column number')-1)
                    value = resolve_symbols(_all_text(cell), page, symbol_maps)
                    raw_cell_bbox = cell.get('bounding box')
                    cell_bbox = _odl_bbox(
                        raw_cell_bbox, page_record.width, page_record.height)
                    warning = _bbox_warning(
                        'OpenDataLoader', page, 'table cell', raw_cell_bbox, cell_bbox)
                    if warning:
                        record.warnings.append(warning)
                    table.cells.append(TableCellRecord(
                        cell_id=f'{table_id}_cell_{len(table.cells)+1:04d}',table_id=table_id,
                        page_number=page,row_index=r,column_index=c,
                        row_span=max(1, _parser_integer(
                            cell.get('row span') or 1, 'OpenDataLoader row span')),
                        col_span=max(1, _parser_integer(
                            cell.get('column span') or 1, 'OpenDataLoader column span')),
                        text=value,normalized_text=' '.join(value.split()),
                        bbox=cell_bbox,
                        images=[
                            CellImageRecord(
                                source_ref=str(image.get('id', image.get('source') or '')),
                                image_path=str(image.get('source') or ''),
                                bbox=_odl_bbox(image.get('bounding box'),
                                               page_record.width, page_record.height))
                            for image, _ in _odl_image_nodes(cell, page)
                        ],
                        column_header=(r == 0 and str(cell.get('pdfua_tag') or '').upper() == 'TH'
                                       and bool(value.strip())),
                    ))
            table.num_rows = max(table.num_rows, max((c.row_index+c.row_span for c in table.cells),default=0))
            table.num_cols = max(table.num_cols, max((c.column_index+c.col_span for c in table.cells),default=0))
            record.tables.append(table)
            if source_ref:
                tables_by_source[source_ref] = table
            block_kind = 'table'
            text = ' '.join(c.text for c in table.cells)
        elif kind in {'image','picture','figure'}:
            page_record = record.pages[page-1]
            raw_bbox = node.get('bounding box')
            figure_bbox = _odl_bbox(raw_bbox, page_record.width, page_record.height)
            warning = _bbox_warning('OpenDataLoader', page, 'figure', raw_bbox, figure_bbox)
            if warning:
                record.warnings.append(warning)
            figure = FigureRecord(figure_id=f'{doc_id}_fig_{len(record.figures)+1:04d}',
                page_number=page, image_path=str(node.get('source') or ''),
                bbox=figure_bbox,source_ref=source_ref,
                reading_order=order + 1)
            record.figures.append(figure)
            if source_ref:
                figures_by_source[source_ref] = figure
            block_kind = 'picture'
            text = ''
        elif kind in {'heading','title','paragraph','caption','list_item','list_item_text','text','code'}:
            text = resolve_symbols(_all_text(node).strip(), page, symbol_maps)
            block_kind = ('heading' if kind in {'heading','title'} else 'list_item' if kind.startswith('list_') else kind)
        else:
            for child in children:
                if isinstance(child,dict):
                    walk(child, page, inherited_furniture)
            return
        if inherited_furniture and block_kind not in {'table', 'picture'}:
            block_kind = inherited_furniture
        order += 1
        page_order[page] = page_order.get(page,0)+1
        block_id = f'{doc_id}_block_{order:05d}'
        raw_block_bbox = node.get('bounding box')
        block_bbox = _odl_bbox(
            raw_block_bbox, record.pages[page-1].width, record.pages[page-1].height)
        if block_kind not in {'table', 'picture'}:
            warning = _bbox_warning(
                'OpenDataLoader', page, 'layout element', raw_block_bbox, block_bbox)
            if warning:
                record.warnings.append(warning)
        block = LayoutBlockRecord(block_id=block_id,page_number=page,reading_order=order,
            page_order=page_order[page],kind=block_kind,
            label=(inherited_furniture if block_kind == inherited_furniture else kind),
            text=text,
            bbox=block_bbox,source_ref=source_ref,section_id=active_section)
        if block_kind == 'heading':
            sid = f'{doc_id}_section_{len(sections)+1:04d}'
            heading_level = _parser_integer(
                node.get('heading level') or 1, 'OpenDataLoader heading level')
            sections.append(SectionRecord(section_id=sid,title=text,level=heading_level,
                                          page_number=page,heading_block_id=block_id))
            active_section = sid
            block.section_id = sid
            block.heading_level = heading_level
        if block_kind == 'table':
            block.table_id = table_id
        if block_kind == 'picture':
            block.figure_id = figure.figure_id
        if kind == 'caption':
            pending_captions.append((str(node.get('linked content id') or ''),page,text))
        record.layout_blocks.append(block)
        record.pages[page-1].block_ids.append(block_id)
        if block_kind not in {'table', 'picture'}:
            for child in children:
                if isinstance(child, dict):
                    for image, _ in _odl_image_nodes(child, page):
                        walk(image, page, inherited_furniture)

    for _, raw_page in _odl_image_nodes(payload):
        page = _parser_integer(raw_page, 'OpenDataLoader image page')
        record.parser_image_counts[page] = record.parser_image_counts.get(page, 0) + 1

    for root in payload['kids']:
        if isinstance(root,dict):
            walk(root)
    for target, page, text in pending_captions:
        if target in figures_by_source:
            figures_by_source[target].caption = text
        elif target in tables_by_source:
            tables_by_source[target].caption = text
        elif target:
            record.warnings.append(
                f'Caption target {target!r} on page {page} not found')
    record.sections = sections
    for page_index, pdf_page in enumerate(record.pages, start=1):
        if not pdf_page.block_ids:
            record.warnings.append(
                f'ODL page {page_index}: no layout blocks (verify blank page or parsing loss)')
    _link_explicit_figure_references(record)
    for page, replacements in symbol_maps.items():
        record.warnings.append(
            f'Page {page}: verified font-specific glyph mapping {replacements!r}')
    record.reading_text = '\n\n'.join(b.text for b in record.layout_blocks
                                  if b.kind in {'heading','paragraph','caption','list_item'} and b.text)
    return record


def _mineru_blocks(payload: dict) -> list[tuple[int,dict]]:
    """兼容不同 MinerU 输出结构，取出标准页面块集合。
    """
    if not isinstance(payload, dict):
        raise ParserError('MinerU MiddleJson root must be an object')
    pages = payload.get('pages')
    if not isinstance(pages,list):
        raise ParserError('MinerU MiddleJson missing pages array')
    result=[]
    for idx,p in enumerate(pages):
        if not isinstance(p,dict):
            continue
        page = _parser_integer(p.get('page_idx', idx), 'MinerU page_idx') + 1
        for b in p.get('blocks') or []:
            if isinstance(b,dict):
                result.append((page,b))
    return result


def _mineru_bbox(value: Any, width: float | None, height: float | None) -> list[float] | None:
    """按 MinerU 坐标与真实页面宽高换算标准矩形，缺失坐标时不推断。
    """
    bbox = _bbox(value)
    if bbox is None:
        return None
    if width is None or height is None:
        return bbox
    if not _bbox_inside_page([0, 0, width, height], width, height):
        return None
    # MinerU MiddleJson 的坐标可能是 0~1 的相对位置；乘真实页宽/页高才能归一化。
    # DocVortex MiddleJson uses normalized (0..1) page coordinates.
    if all(0 <= number <= 1 for number in bbox):
        bbox = [bbox[0] * width, bbox[1] * height,
                bbox[2] * width, bbox[3] * height]
    return bbox if _bbox_inside_page(bbox, width, height) else None


def _mineru_table_html(block: dict[str, Any]) -> str | None:
    content = block.get('content')
    items = content if isinstance(content, list) else []
    candidates = [
        item.get('content') for item in items
        if isinstance(item, dict)
        and item.get('type') in {'html', 'table_html', 'table_body'}
        and isinstance(item.get('content'), str)
    ]
    if isinstance(block.get('html'), str):
        candidates.append(block['html'])
    return next((candidate for candidate in candidates
                 if candidate and '<table' in candidate.lower()),
                next((candidate for candidate in candidates if candidate), None))


def _append_mineru_table_cell(table: TableRecord, page: int, row_index: int,
                              column: int, cell_data: tuple[str, int, int, bool, list[str]],
                              symbol_maps: dict, occupied: set[tuple[int, int]]) -> int:
    value, row_span, col_span, header, image_paths = cell_data
    # rowspan/colspan 要检查整个矩形，而不只检查左上角。
    while any((r, c) in occupied
              for r in range(row_index, row_index + row_span)
              for c in range(column, column + col_span)):
        column += 1
        if column + col_span > MAX_TABLE_GRID_SLOTS:
            raise ParserError(f'MinerU table at page {page}: no valid column slot')
    if len(occupied) + row_span * col_span > MAX_TABLE_GRID_SLOTS:
        raise ParserError(
            f'MinerU table at page {page}: occupied grid exceeds limit {MAX_TABLE_GRID_SLOTS}')
    text = resolve_symbols(value, page, symbol_maps)
    table.cells.append(TableCellRecord(
        cell_id=f'{table.table_id}_cell_{len(table.cells)+1:04d}',
        table_id=table.table_id, page_number=page, row_index=row_index,
        column_index=column, row_span=row_span, col_span=col_span, text=text,
        normalized_text=' '.join(text.split()), column_header=header,
        images=[CellImageRecord(source_ref=path, image_path=path) for path in image_paths]))
    occupied.update((r, c) for r in range(row_index, row_index + row_span)
                    for c in range(column, column + col_span))
    return column + col_span


def _parse_mineru_table_grid(table: TableRecord, html: str, page: int,
                             symbol_maps: dict) -> None:
    parser = _HTMLCells()
    parser.feed(html)
    occupied: set[tuple[int, int]] = set()
    for row_index, row in enumerate(parser.rows):
        column = 0
        for cell_data in row:
            column = _append_mineru_table_cell(
                table, page, row_index, column, cell_data, symbol_maps, occupied)
    table.num_rows = max((cell.row_index + cell.row_span for cell in table.cells), default=0)
    table.num_cols = max((cell.column_index + cell.col_span for cell in table.cells), default=0)


def _append_mineru_table(record: DocumentRecord, layout_block: LayoutBlockRecord,
                         block: dict[str, Any], page: int, order: int, doc_id: str,
                         symbol_maps: dict) -> None:
    page_record = record.pages[page - 1]
    table_id = f'{doc_id}_table_{len(record.tables)+1:04d}'
    table = TableRecord(
        table_id=table_id, page_numbers=[page], num_rows=0, num_cols=0,
        reading_order=order,
        bbox=_mineru_bbox(block.get('bbox'), page_record.width, page_record.height),
        continues_previous=bool(block.get('continues_prev')))
    html = _mineru_table_html(block)
    table.raw_html = html
    if html and '<table' in html.lower():
        try:
            _parse_mineru_table_grid(table, html, page, symbol_maps)
        except ParserError as exc:
            if 'Nested HTML table' not in str(exc):
                raise
            record.warnings.append(
                f'MinerU table at page {page}: nested HTML table is unsupported')
    else:
        record.warnings.append(
            f'MinerU table at page {page}: cell grid unavailable; preserve raw output')
    record.tables.append(table)
    cell_text = ' '.join(cell.text for cell in table.cells).strip()
    if cell_text:
        layout_block.text = cell_text
    else:
        # 上游可能没有 HTML 网格；保留可读文本，不能以空单元格覆盖正文。
        fallback = _html_plain_text(html) if html else layout_block.text
        layout_block.text = fallback.strip()
        if layout_block.text:
            record.warnings.append(
                f'MinerU table at page {page}: preserved text without cell grid')
    layout_block.table_id = table_id


def _append_mineru_heading(record: DocumentRecord, layout_block: LayoutBlockRecord,
                           doc_id: str, level: int = 1) -> str:
    section_id = f'{doc_id}_section_{len(record.sections)+1:04d}'
    record.sections.append(SectionRecord(
        section_id=section_id, title=layout_block.text, level=level,
        page_number=layout_block.page_number, heading_block_id=layout_block.block_id))
    layout_block.heading_level = level
    layout_block.section_id = section_id
    return section_id


def _append_mineru_figure(record: DocumentRecord, layout_block: LayoutBlockRecord,
                          block: dict[str, Any], page: int, order: int,
                          doc_id: str) -> None:
    page_record = record.pages[page - 1]
    figure = FigureRecord(
        figure_id=f'{doc_id}_fig_{len(record.figures)+1:04d}', page_number=page,
        image_path=next((item['image_path'] for item in (block.get('content') or [])
                         if isinstance(item, dict) and isinstance(item.get('image_path'), str)),
                        str(block.get('image_path') or '')),
        source_ref=layout_block.source_ref,
        bbox=_mineru_bbox(block.get('bbox'), page_record.width,
                                         page_record.height), reading_order=order)
    record.figures.append(figure)
    layout_block.figure_id = figure.figure_id


def _append_mineru_block(record: DocumentRecord, page: int, block: dict[str, Any],
                         order: int, page_order: int, active_section: str | None,
                         symbol_maps: dict, doc_id: str) -> str | None:
    page_record = record.pages[page - 1]
    kind_label = str(block.get('type') or 'unknown').lower()
    text = resolve_symbols(_all_text(block.get('content', [])).strip(), page, symbol_maps)
    raw_bbox = block.get('bbox')
    bbox = _mineru_bbox(raw_bbox, page_record.width, page_record.height)
    warning = _bbox_warning('MinerU', page, 'layout element', raw_bbox, bbox)
    if warning:
        record.warnings.append(warning)
    kind = ('heading' if kind_label in {'title', 'chapter', 'heading', 'section_title'}
            else 'table' if 'table' in kind_label
            else 'picture' if kind_label in {'image', 'figure', 'chart'} else 'paragraph')
    block_id = f'{doc_id}_block_{order:05d}'
    layout_block = LayoutBlockRecord(
        block_id=block_id, page_number=page, reading_order=order,
        page_order=page_order, kind=kind, label=kind_label, text=text,
        bbox=bbox,
        section_id=active_section,
        source_ref=f'mineru://page/{page}/block/{block.get("index", order)}')
    if kind == 'heading':
        raw_level = block.get('heading_level', block.get('level', 1))
        try:
            level = int(raw_level)
        except (TypeError, ValueError):
            level = 1
        if level < 1:
            level = 1
        active_section = _append_mineru_heading(record, layout_block, doc_id, level)
    elif kind == 'table':
        _append_mineru_table(record, layout_block, block, page, order, doc_id, symbol_maps)
    elif kind == 'picture':
        _append_mineru_figure(record, layout_block, block, page, order, doc_id)
    record.layout_blocks.append(layout_block)
    page_record.block_ids.append(block_id)
    return active_section


def normalize_mineru(payload: dict[str,Any], pdf:Path, data_dir:Path, doc_id:str) -> DocumentRecord:
    """把 MinerU 布局、table_body 和 HTML 单元格转为与 ODL 相同的数据模型。

    参数：payload 为 MinerU 原始结构化 JSON，其他参数与 ODL 标准化一致。
    返回：解析来源为 mineru 的 DocumentRecord；保留各单元格的行列跨度。
    """
    try:
        return _normalize_mineru(payload, pdf, data_dir, doc_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ParserError(f'Invalid MinerU output ({type(exc).__name__})') from exc


def _normalize_mineru(
        payload: dict[str, Any], pdf: Path, data_dir: Path, doc_id: str
) -> DocumentRecord:
    if not isinstance(payload, dict) or payload.get('schema') != 'docvortex.middle':
        raise ParserError('MinerU output is not MiddleJson 2.x (schema=docvortex.middle)')
    record = _make_base(pdf, data_dir, doc_id)
    symbol_maps = pdf_page_symbol_maps(pdf)
    record.parser = 'mineru'
    record.title = pdf.stem
    order, per_page, active_section = 0, {}, None
    for page, block in _mineru_blocks(payload):
        kind = str(block.get('type') or '').lower()
        image_count = int(kind in {'image', 'figure', 'chart'})
        if 'table' in kind:
            counter = _ImageTagCounter()
            counter.feed(_mineru_table_html(block) or "")
            image_count += counter.count
        if image_count:
            record.parser_image_counts[page] = record.parser_image_counts.get(page, 0) + image_count
        if page < 1 or page > len(record.pages):
            record.warnings.append(f'MinerU invalid page {page}')
            continue
        order += 1
        per_page[page] = per_page.get(page, 0) + 1
        active_section = _append_mineru_block(
            record, page, block, order, per_page[page], active_section, symbol_maps, doc_id)
    for page_index, pdf_page in enumerate(record.pages, start=1):
        if not pdf_page.block_ids:
            record.warnings.append(
                f'MinerU page {page_index}: no layout blocks (verify blank page or parsing loss)')
    _link_explicit_figure_references(record)
    for page, replacements in symbol_maps.items():
        record.warnings.append(
            f'Page {page}: verified font-specific glyph mapping {replacements!r}')
    record.reading_text = '\n\n'.join(
        block.text for block in record.layout_blocks
        if block.kind in {'heading', 'paragraph'} and block.text)
    return record

def safe_extract(zip_file:Path,root:Path, *, max_members: int | None = None,
                 max_member_uncompressed_bytes: int | None = None,
                 max_total_uncompressed_bytes: int | None = None) -> None:
    """Safely extract a bounded MinerU ZIP after validating every member path."""
    root=root.resolve()
    with zipfile.ZipFile(zip_file) as z:
        infos = z.infolist()
        max_members = MAX_ZIP_MEMBERS if max_members is None else max_members
        max_member_uncompressed_bytes = (
            MAX_ZIP_MEMBER_UNCOMPRESSED_BYTES
            if max_member_uncompressed_bytes is None else max_member_uncompressed_bytes)
        max_total_uncompressed_bytes = (
            MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES
            if max_total_uncompressed_bytes is None else max_total_uncompressed_bytes)
        if len(infos) > max_members:
            raise ParserError(f'ZIP member-count limit exceeded: {len(infos)} > {max_members}')
        total_uncompressed_bytes = sum(info.file_size for info in infos)
        if total_uncompressed_bytes > max_total_uncompressed_bytes:
            raise ParserError('ZIP total uncompressed-size limit exceeded')
        for info in infos:
            if info.file_size > max_member_uncompressed_bytes:
                raise ParserError(
                    f'ZIP member uncompressed-size limit exceeded: {info.filename}')
            target=(root / info.filename).resolve()
            if not target.is_relative_to(root):
                raise ParserError(f'Unsafe ZIP entry: {info.filename}')
        z.extractall(root)
