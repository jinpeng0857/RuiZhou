"""按物理阅读顺序生成可读的段落、整篇文本和单页文本。
尽可能处理软换行；不能据此修改解析引擎识别的原始单元格。

原有技术备注（保留供进一步查阅）：
Conservative line/paragraph reflow for technical PDF manuals.

This layer never modifies raw PDF text or original layout blocks. It merges
soft wraps and adjacent text blocks only when reading-order and geometry agree.
Cross-page joins are deliberately conservative to avoid hallucinating a single
sentence from two unrelated paragraphs.
"""
from __future__ import annotations

import re
from qy_rag.parsing.text_utils import clean_text, join_text as _join_text
from qy_rag.schemas.document import DocumentRecord, LayoutBlockRecord

_SENTENCE_END = re.compile(r"[。！？!?.；;][”’\"']?$")
_LIST_START = re.compile(
    r"^(?:[•●▪·*]|[-–—][ \t]|(?:\d+|[A-Za-z])[.)、][ \t]"
    r"|[一二两三四五六七八九十]+[、．.][ \t]*"
    r"|[（(](?:\d+|[一二两三四五六七八九十]+)[）)][ \t]*"
    r"|[①-⑳][ \t]*|第[一二两三四五六七八九十\d]+[步章节][：:、．.]?[ \t]*"
    r"|步骤[一二两三四五六七八九十\d]+[：:、．.][ \t]*)"
)


def _is_continuation(previous: str, following: str) -> bool:
    """根据标点与段首特征判断两行是否可能是软换行关系。
    """
    previous, following = previous.rstrip(), following.lstrip()
    if not previous or not following or _LIST_START.match(following):
        return False
    if previous.endswith((":", "：", "—", "|")):
        return False
    if _SENTENCE_END.search(previous):
        return False
    return True


def reflow_within_block(value: str) -> str:
    """只在单个文本块内部恢复明显软换行，保留真正的段落与列表边界。
    
    原有技术备注（保留供进一步查阅）：
    Join apparent soft wraps inside a parser text block, keep paragraphs/lists.
    """
    source = clean_text(value)
    if "\n" not in source:
        return source
    paragraphs = []
    for part in source.split("\n\n"):
        lines = [s.strip() for s in part.split("\n") if s.strip()]
        if not lines:
            continue
        merged = lines[0]
        for line in lines[1:]:
            if _is_continuation(merged, line):
                merged = _join_text(merged, line)
            else:
                merged += "\n" + line
        paragraphs.append(merged)
    return "\n\n".join(paragraphs)


def _caption_references(record: DocumentRecord) -> set[str]:
    references = {ref for table in record.tables for ref in table.caption_refs}
    references.update(ref for figure in record.figures for ref in figure.caption_refs)
    return references


def _table_reading_text(table, group, table_by_id: dict, seen_tables: set[str]) -> str | None:
    if table and group:
        if group.logical_table_id in seen_tables:
            return None
        seen_tables.add(group.logical_table_id)
        first = table_by_id[group.source_table_ids[0]]
        prefix = first.caption or f"表格 {group.logical_table_id}"
        lines = [f"R{cell.row_index+1}C{cell.column_index+1}: {cell.text}"
                 for cell in group.cells if cell.text]
        return prefix + ("\n" + "\n".join(lines) if lines else "")
    if table and table.table_id not in seen_tables:
        seen_tables.add(table.table_id)
        prefix = table.caption or f"表格 {table.table_id}"
        cells = [f"R{cell.row_index+1}C{cell.column_index+1}: {cell.normalized_text or cell.text}"
                 for cell in table.cells if cell.text]
        return prefix + ("\n" + "\n".join(cells) if cells else "")
    return None


def assemble_reading_text(record: DocumentRecord) -> str:
    """输出易阅读的整篇正文，表格单元格依旧是独立可追踪对象。
    
    原有技术备注（保留供进一步查阅）：
    Readable, ordered export. Table cells remain atomic and addressable.
    """
    paragraph_by_first = {p.source_block_ids[0]: p for p in record.paragraphs}
    used_paragraph_blocks = {bid for p in record.paragraphs for bid in p.source_block_ids}
    table_by_id = {t.table_id: t for t in record.tables}
    logical_by_physical = {tid: group for group in record.logical_tables
                           for tid in group.source_table_ids}
    figure_by_id = {f.figure_id: f for f in record.figures}
    out = []
    seen_tables = set()
    seen_picture_sources = set()
    caption_refs = _caption_references(record)
    for block in record.layout_blocks:
        if block.block_id in paragraph_by_first:
            out.append(paragraph_by_first[block.block_id].text)
        elif block.block_id in used_paragraph_blocks:
            continue
        elif block.kind == "table":
            table = table_by_id.get(block.table_id)
            group = logical_by_physical.get(block.table_id)
            table_text = _table_reading_text(table, group, table_by_id, seen_tables)
            if table_text is not None:
                out.append(table_text)
        elif block.kind == "picture":
            fig = figure_by_id.get(block.figure_id)
            key = block.source_ref or block.figure_id or block.block_id
            if key not in seen_picture_sources:
                for value in dict.fromkeys((block.text, (fig.caption or "") if fig else "")):
                    if value.strip():
                        out.append(value.strip())
                seen_picture_sources.add(key)
        elif block.kind == "caption" and block.source_ref in caption_refs:
            # Caption was already included alongside its referenced table/image.
            continue
        elif block.kind in ("title", "heading", "list_item", "caption", "code", "formula") and block.text:
            out.append(block.text)
    return "\n\n".join(out)


def _join_fragments(fragments: list[str]) -> str:
    joined = fragments[0]
    for fragment in fragments[1:]:
        joined = _join_text(joined, fragment)
    return joined


def _append_paragraph_text(parts: list[str], handled: set[str], page_number: int,
                           block: LayoutBlockRecord, by_block: dict[str, str],
                           paragraph_groups: dict[tuple[int, str], list[str]]) -> None:
    paragraph_id = by_block.get(block.block_id)
    if not paragraph_id or paragraph_id in handled:
        return
    handled.add(paragraph_id)
    fragments = paragraph_groups.get((page_number, paragraph_id), [])
    if fragments:
        parts.append(_join_fragments(fragments))


def _append_table_text(parts: list[str], block: LayoutBlockRecord, page_number: int,
                       by_table: dict) -> None:
    table = by_table.get(block.table_id)
    if table is None:
        return
    cells = [f"R{cell.row_index+1}C{cell.column_index+1}: {cell.normalized_text or cell.text}"
             for cell in table.cells
             if cell.text and cell.page_number in (None, page_number)]
    parts.append((table.caption or "表格") + ("\n" + "\n".join(cells) if cells else ""))


def _append_picture_text(parts: list[str], block: LayoutBlockRecord,
                         figure_by_id: dict) -> None:
    figure = figure_by_id.get(block.figure_id)
    for value in dict.fromkeys((block.text, (figure.caption or "") if figure else "")):
        value = value.strip()
        if value and value not in parts:
            parts.append(value)


def _assemble_page_text(page_number: int,
                        page_blocks: list[LayoutBlockRecord],
                        by_block: dict[str, str],
                        paragraph_groups: dict[tuple[int, str], list[str]],
                        by_table: dict,
                        figure_by_id: dict,
                        figures_by_page: dict[int, list],
                        caption_refs: set[str]) -> str:
    parts: list[str] = []
    handled: set[str] = set()
    for block in page_blocks:
        if block.kind == "paragraph":
            _append_paragraph_text(parts, handled, page_number, block, by_block, paragraph_groups)
        elif block.kind == "table":
            _append_table_text(parts, block, page_number, by_table)
        elif block.kind == "picture":
            _append_picture_text(parts, block, figure_by_id)
        elif block.kind == "caption" and block.source_ref in caption_refs:
            continue
        elif block.kind in ("title", "heading", "list_item", "caption", "code", "formula") and block.text:
            parts.append(reflow_within_block(block.text))
    for figure in figures_by_page.get(page_number, []):
        if figure.caption and figure.caption not in "\n".join(parts):
            parts.append(figure.caption)
    return "\n\n".join(parts)


def assemble_page_texts(record: DocumentRecord) -> dict[int, str]:
    """Build every page-local text view with one pass over document blocks."""
    page_numbers = list(dict.fromkeys(
        [page.page_number for page in record.pages]
        + [block.page_number for block in record.layout_blocks]))
    page_blocks: dict[int, list[LayoutBlockRecord]] = {number: [] for number in page_numbers}
    for block in record.layout_blocks:
        page_blocks.setdefault(block.page_number, []).append(block)

    by_block = {bid: paragraph.paragraph_id
                for paragraph in record.paragraphs for bid in paragraph.source_block_ids}
    paragraph_groups: dict[tuple[int, str], list[str]] = {}
    for block in record.layout_blocks:
        if block.kind == "paragraph":
            paragraph_id = by_block.get(block.block_id)
            if paragraph_id and block.text:
                paragraph_groups.setdefault((block.page_number, paragraph_id), []).append(
                    reflow_within_block(block.text))

    by_table = {table.table_id: table for table in record.tables}
    figure_by_id = {}
    figures_by_page: dict[int, list] = {}
    caption_refs = _caption_references(record)
    for figure in record.figures:
        figure_by_id.setdefault(figure.figure_id, figure)
        figures_by_page.setdefault(figure.page_number, []).append(figure)

    return {
        number: _assemble_page_text(
            number, blocks, by_block, paragraph_groups, by_table,
            figure_by_id, figures_by_page, caption_refs)
        for number, blocks in page_blocks.items()
    }


def assemble_page_text(record: DocumentRecord, page_number: int) -> str:
    """Return one page-local view without copying following-page text into it."""
    return assemble_page_texts(record).get(page_number, "")
