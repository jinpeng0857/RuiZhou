"""跨页表格及跨行单元格的确定性拼接。
先判断相邻物理表格是不是同一张，再判断边界行是不是同一个逻辑行。
生成 logical_tables 和 source_cell_ids，保留物理 table/cell 不变。

原有技术备注（保留供进一步查阅）：
Two-pass reconstruction of tables and cells split across PDF pages.

Physical OpenDataLoader/MinerU TableRecord/TableCellRecord objects are evidence:
this module only creates audited boundaries and separate logical tables/cells.
Ambiguous edges remain separate unless deterministically resolved or manually reviewed.
"""
from __future__ import annotations

import re
from collections import defaultdict

from qy_rag.parsing.text_utils import join_text as _join_text
from qy_rag.schemas.document import (
    DocumentRecord, LogicalTableCellRecord, LogicalTableRecord,
    TableBoundaryRecord, TableCellRecord, TableRecord,
)

_CONTINUED = re.compile(r"(续表|接上页|续上页|[（(]续[）)]|continued|\bcont\.?\b)", re.I)
_SPACE = re.compile(r"\s+")
_NUMBER = re.compile(r"(?:表|table)\s*([\d.\-]+)", re.I)
_OPEN_END = ("，", ",", "、", "（", "(", ";", "；", "-", "–")


def _norm(text: str) -> str:
    """规整比较用字符串（空白等），不直接覆盖原始单元格内容。
    """
    return _SPACE.sub("", text).strip().lower()


def _table_rows(table: TableRecord) -> dict[int, list[TableCellRecord]]:
    """按 row_index 把物理单元格分组，并在每行内按列排序。
    """
    rows: dict[int, list[TableCellRecord]] = defaultdict(list)
    for cell in table.cells:
        rows[cell.row_index].append(cell)
    return {row: sorted(cells, key=lambda c: (c.column_index, c.cell_id))
            for row, cells in sorted(rows.items())}


class _TableBoundaryAnalysis:
    """Reuse ordered physical rows and normalized row candidates during one pass."""

    def __init__(self, tables: list[TableRecord]):
        self.rows_by_table = {id(table): _table_rows(table) for table in tables}
        self.signatures_by_table: dict[int, dict[int, tuple]] = {}
        self.repeated_headers_by_pair: dict[tuple[int, int], set[int]] = {}

    def rows(self, table: TableRecord) -> dict[int, list[TableCellRecord]]:
        return self.rows_by_table[id(table)]

    def row_signature(self, table: TableRecord, row_number: int,
                      cells: list[TableCellRecord]) -> tuple:
        table_id = id(table)
        signatures = self.signatures_by_table.setdefault(table_id, {})
        if row_number not in signatures:
            signatures[row_number] = tuple(
                (cell.column_index, cell.col_span,
                 _norm(cell.normalized_text or cell.text)) for cell in cells)
        return signatures[row_number]

    def repeated_header_rows(self, a: TableRecord, b: TableRecord) -> set[int]:
        pair = (id(a), id(b))
        if pair in self.repeated_headers_by_pair:
            return self.repeated_headers_by_pair[pair]

        a_rows, b_rows = self.rows(a), self.rows(b)
        a_head = []
        for row_number, cells in a_rows.items():
            if not cells or not all(cell.column_header for cell in cells):
                break
            a_head.append(self.row_signature(a, row_number, cells))
        dropped: set[int] = set()
        for index, (row_number, cells) in enumerate(b_rows.items()):
            # Only exact text, column, and span matches count as a repeated header.
            if index >= len(a_head) or not cells:
                break
            if self.row_signature(b, row_number, cells) != a_head[index]:
                break
            dropped.add(row_number)
        self.repeated_headers_by_pair[pair] = dropped
        return dropped


def _repeated_header_rows(a: TableRecord, b: TableRecord,
                          analysis: _TableBoundaryAnalysis) -> set[int]:
    """识别下一页开头与上一页完全相同的表头行，避免逻辑表格重复表头。"""
    return analysis.repeated_header_rows(a, b)


def _bbox_points(bbox: list[float] | None, width: float, height: float) -> list[float] | None:
    """校验物理表格的 PDF point 坐标框。

    缺少页面尺寸时不猜测；无效或越界框直接返回 None，交由 review 机制处理。
    第三方解析器的归一化坐标已在解析适配层转换为 PDF point。
    """
    if bbox is None or len(bbox) != 4 or width <= 0 or height <= 0:
        return None
    x0, y0, x1, y1 = bbox
    if not (x0 < x1 and y0 < y1):
        return None
    if not (0 <= x0 < x1 <= width * 1.03 and 0 <= y0 < y1 <= height * 1.03):
        return None
    return list(bbox)


def _column_intervals(table: TableRecord, page_width: float, page_height: float) -> dict[int, tuple[float, float]]:
    """将单列单元格的水平坐标换算成页面宽度比例，用于不同页面对齐比较。
    
    原有技术备注（保留供进一步查阅）：
    Normalized x-ranges, only from physical single-column cells.
    """
    by_col: dict[int, list[tuple[float, float]]] = defaultdict(list)
    if page_width <= 0:
        return {}
    for cell in table.cells:
        if cell.col_span == 1:
            rect = _bbox_points(cell.bbox, page_width, page_height)
            if rect is not None:
                x0, _, x1, _ = rect
                by_col[cell.column_index].append((x0 / page_width, x1 / page_width))
    return {c: (min(a for a, _ in values), max(b for _, b in values))
            for c, values in by_col.items()}


def _matching_geometry(a: TableRecord, b: TableRecord, page_widths: dict[int, float],
                       page_heights: dict[int, float]) -> str:
    """比较两页表格外框和各列的横向位置；返回对齐、不匹配或无法判断。
    """
    if not a.page_numbers or not b.page_numbers:
        return "unknown"
    pa = a.page_numbers[-1]
    pb = b.page_numbers[0]
    wa, wb = page_widths.get(pa, 0), page_widths.get(pb, 0)
    ha, hb = page_heights.get(pa, 0), page_heights.get(pb, 0)
    rect_a, rect_b = _bbox_points(a.bbox, wa, ha), _bbox_points(b.bbox, wb, hb)
    if rect_a is None or rect_b is None:
        return "unknown"
    # 比较归一化横坐标，而不是 PDF 像素绝对值：不同页尺寸也能比较。
    # 宽度对不齐通常意味着新表格，而不是上一页的续表。
    # A continuation must occupy essentially the same horizontal table region.
    if max(abs(rect_a[0] / wa - rect_b[0] / wb),
           abs(rect_a[2] / wa - rect_b[2] / wb)) > 0.07:
        return "mismatch"
    ac, bc = _column_intervals(a, wa, ha), _column_intervals(b, wb, hb)
    shared = set(ac) & set(bc)
    if shared and any(max(abs(ac[i][0] - bc[i][0]), abs(ac[i][1] - bc[i][1])) > 0.065
                      for i in shared):
        return "mismatch"
    return "aligned" if shared else "table_edges_only"


def _boundary_adjacent(record: DocumentRecord, a: TableRecord, b: TableRecord) -> bool:
    """确认两表之间没有其他正文内容打断，降低误把两张独立表拼起来的风险。
    
    原有技术备注（保留供进一步查阅）：
    No intervening body item between physical table fragments.
    """
    orders = sorted(record.layout_blocks,
                    key=lambda block: (block.reading_order, block.page_order))
    selected = [block for block in orders if block.table_id in {a.table_id, b.table_id}
                and block.kind == "table"]
    if not selected:
        return True  # records loaded from an older layout, requires other evidence
    a_positions = [i for i, block in enumerate(orders)
                   if block.kind == "table" and block.table_id == a.table_id]
    b_positions = [i for i, block in enumerate(orders)
                   if block.kind == "table" and block.table_id == b.table_id]
    if not a_positions or not b_positions or min(b_positions) <= max(a_positions):
        return False
    for block in orders[max(a_positions) + 1:min(b_positions)]:
        if block.kind in ("page_header", "page_footer") or block.label in {
                "page_header", "page_footer", "page_number"}:
            continue
        if block.kind == "caption" and block.table_id in (a.table_id, b.table_id):
            continue
        return False
    return True


def _caption_state(a: TableRecord, b: TableRecord) -> str:
    """比较表格标题，识别“续表”、相同标题或明显不同标题。
    """
    previous = (a.caption or "").strip()
    following = (b.caption or "").strip()
    if not following:
        return "absent"
    na, nb = _NUMBER.search(previous), _NUMBER.search(following)
    if na and nb and na.group(1) != nb.group(1):
        return "distinct"
    if _CONTINUED.search(following):
        return "continued"
    if _norm(previous) == _norm(following) and previous:
        return "repeated"
    return "distinct"


def _blank_key_continuation(a: TableRecord, b: TableRecord,
                            analysis: _TableBoundaryAnalysis) -> bool:
    """下一页首行关键列为空而其他列继续时，认定这是续行的强证据。
    
    原有技术备注（保留供进一步查阅）：
    Strong evidence for a logical row continuing in the next table.
    
        The new table starts with an empty first-column identifier and substantive
        data in a non-key column already used in the preceding last row.
        
    """
    earlier, later = analysis.rows(a), analysis.rows(b)
    if not earlier or not later:
        return False
    last = {c.column_index: c for c in list(earlier.values())[-1] if c.col_span == 1}
    first = {c.column_index: c for c in list(later.values())[0] if c.col_span == 1}
    if not last or not first:
        return False
    key = min(set(last) & set(first)) if set(last) & set(first) else None
    if key is None or not _norm(last[key].text) or _norm(first[key].text):
        return False
    return any(col != key and _norm(cell.text) and col in last and _norm(last[col].text)
               for col, cell in first.items())


def _sequential_first_column_continuation(a: TableRecord, b: TableRecord,
                                         analysis: _TableBoundaryAnalysis) -> bool:
    """识别首列序号连续的跨页数据表，供后续行继承上一页的表头。

    只有相邻页、列数/位置匹配、无正文打断且页边位置合适时才会调用。
    这里再要求上一表末行与下一表首个非空数据行的首列都是短整数且相差 1，
    避免仅因列数相同就合并相邻的独立表格。
    """
    left_rows = analysis.rows(a)
    right_rows = analysis.rows(b)
    repeated_headers = _repeated_header_rows(a, b, analysis)

    def is_data_row(cells: list[TableCellRecord]) -> bool:
        return (any((cell.normalized_text or cell.text).strip() for cell in cells)
                and not all(cell.column_header for cell in cells))

    left_data = [cells for cells in left_rows.values() if is_data_row(cells)]
    right_data = [cells for row, cells in right_rows.items()
                  if row not in repeated_headers and is_data_row(cells)]
    if not left_data or not right_data:
        return False

    def first_column_number(cells: list[TableCellRecord]) -> int | None:
        first_column = [cell for cell in cells if cell.col_span == 1]
        if not first_column:
            return None
        first = min(first_column, key=lambda cell: (cell.column_index, cell.cell_id))
        value = (first.normalized_text or first.text).strip()
        if not re.fullmatch(r"\d{1,6}", value):
            return None
        return int(value)

    prior_number = first_column_number(left_data[-1])
    next_number = first_column_number(right_data[0])
    return prior_number is not None and next_number == prior_number + 1


def _same_table_edge(record: DocumentRecord, a: TableRecord, b: TableRecord,
                     heights: dict[int, float], widths: dict[int, float],
                     analysis: _TableBoundaryAnalysis) -> tuple[str, str]:
    """综合相邻页、列数、标题、页边位置和几何对齐，返回 join/separate/review 与原因。

    参数：a/b 是待比较的前后两个物理表格；heights/widths 为各页尺寸。
    返回：(决定, 原因代码)。这是“是否同一张表”，尚未判定是否同一行。
    """
    # 第一层判断“是不是同一张表”。必须严格相邻页，不能跨过其他页强行拼接。
    if not a.page_numbers or not b.page_numbers or b.page_numbers[0] != a.page_numbers[-1] + 1:
        return "separate", "nonconsecutive_pages"
    if a.num_cols != b.num_cols or a.num_cols <= 0:
        return "separate", "column_count_mismatch"
    if not _boundary_adjacent(record, a, b):
        return "separate", "intervening_body_content"
    caption_state = _caption_state(a, b)
    if caption_state == "distinct":
        return "separate", "new_caption"
    geometry = _matching_geometry(a, b, widths, heights)
    if geometry == "mismatch":
        return "separate", "column_alignment_mismatch"
    ha, hb = heights.get(a.page_numbers[-1], 0), heights.get(b.page_numbers[0], 0)
    rect_a = _bbox_points(a.bbox, widths.get(a.page_numbers[-1], 0), ha)
    rect_b = _bbox_points(b.bbox, widths.get(b.page_numbers[0], 0), hb)
    if rect_a is None or rect_b is None:
        return "review", "missing_page_geometry"
    close_to_page_break = rect_a[3] / ha >= 0.67 and rect_b[1] / hb <= 0.34
    if not close_to_page_break:
        return "review", "tables_not_near_page_break"
    if geometry == "unknown":
        return "review", "unknown_column_alignment"
    if b.continues_previous:
        return "join", "parser_explicit_continuation"
    # 第一列空而其余数据列仍延续，是比“两个表标题相似”更强的续表证据。
    if _blank_key_continuation(a, b, analysis):
        return "join", "blank_key_continuation_near_page_break"
    if caption_state == "continued":
        return "join", "explicit_continuation_caption"
    if _repeated_header_rows(a, b, analysis):
        return "join", "identical_repeated_headers"
    if caption_state == "repeated":
        return "join", "identical_caption"
    if _sequential_first_column_continuation(a, b, analysis):
        return "join", "sequential_first_column_key_near_page_break"
    return "review", "compatible_columns_without_explicit_continuation"


def _row_edge(a: TableRecord, b: TableRecord,
              analysis: _TableBoundaryAnalysis) -> tuple[str, str]:
    """进一步判断上一页末行与下一页首数据行是否属于同一逻辑行；尽量避免误合并。

    参数：a/b 分别是上一页表格与下一页表格。
    返回：(join/separate/review, 理由代码)。这个判断独立于是否同表。
    """
    ra, rb = analysis.rows(a), analysis.rows(b)
    if not ra or not rb:
        return "separate", "missing_rows"
    repeated = _repeated_header_rows(a, b, analysis)
    following = [cells for row, cells in rb.items() if row not in repeated]
    if not following:
        return "separate", "only_repeated_headers"
    prior = list(ra.values())[-1]
    next_row = following[0]
    p = {c.column_index: c for c in prior if c.col_span == 1}
    n = {c.column_index: c for c in next_row if c.col_span == 1}
    if not p or not n:
        return "review", "merged_cells_or_missing_columns"
    # 第二层判断“是不是同一逻辑行”。解析器可能把下页续行误标为表头，不能只看标签。
    # Some parsers mislabel the top *continuation* row as a header. Only
    # a non-empty identifier with multiple non-empty header fields can
    # reject a row continuation here.
    if all(c.column_header for c in next_row) and next_row[0].text.strip() \
            and sum(bool(c.text.strip()) for c in next_row) >= 2:
        return "separate", "next_table_header"
    # Different nonempty identifiers in the first column usually mean a new row,
    # not a cell spanning two pages. This avoids merging independent records.
    common_columns = set(p) & set(n)
    first = min(common_columns) if common_columns else None
    # 只有明确且互不相同的“行编号”才可直接判定为两条独立行；
    # 普通自然语言也可能跨页，不能只因首列文字不同就强行拆开。
    if first is not None:
        akey = (p[first].normalized_text or p[first].text).strip()
        bkey = (n[first].normalized_text or n[first].text).strip()
        # Only definite identifiers can reject a split-row hypothesis on
        # text alone. Prose in column 1 can itself span a page break, and
        # must be reviewed instead of being silently classified as new row.
        identifier = re.compile(r"^[A-Za-z0-9_./-]{2,32}$")
        if (akey and bkey and _norm(akey) != _norm(bkey)
                and identifier.fullmatch(akey) and identifier.fullmatch(bkey)):
            return "separate", "different_row_identifier"
    linked = []
    for col in common_columns:
        left = (p[col].normalized_text or p[col].text).strip()
        right = (n[col].normalized_text or n[col].text).strip()
        if left and right and left.endswith(_OPEN_END):
            linked.append(col)
    key_empty_on_next = first is not None and bool((p[first].normalized_text or p[first].text).strip()) \
        and not (n[first].normalized_text or n[first].text).strip()
    if key_empty_on_next and any(col != first and _norm(n[col].text) and _norm(p[col].text)
                                 for col in common_columns):
        return "join", "blank_identifier_with_continuing_cell"
    if linked and (key_empty_on_next or len(linked) >= 2 or len(p) == 1):
        return "join", "unfinished_cell_with_column_continuity"
    if any(p[col].text.strip() and n[col].text.strip()
           for col in common_columns):
            # 有续行迹象但缺乏足够证据时，保留 review，等待人工核对。
        return "review", "possible_split_row"
    return "separate", "no_cell_text_overlap"


def _detect_table_boundaries(record: DocumentRecord, tables: list[TableRecord],
                             analysis: _TableBoundaryAnalysis) -> list[TableBoundaryRecord]:
    widths = {p.page_number: float(p.width or 0) for p in record.pages}
    heights = {p.page_number: float(p.height or 0) for p in record.pages}
    edges = []
    for a, b in zip(tables, tables[1:]):
        decision, reason = _same_table_edge(record, a, b, heights, widths, analysis)
        row_decision, row_reason = (_row_edge(a, b, analysis) if decision != "separate"
                                    else ("separate", "independent_tables"))
        edges.append(TableBoundaryRecord(
            previous_table_id=a.table_id, next_table_id=b.table_id,
            previous_page=a.page_numbers[-1] if a.page_numbers else 1,
            next_page=b.page_numbers[0] if b.page_numbers else 1,
            decision=decision, reason=reason,
            row_decision=row_decision, row_reason=row_reason,
        ))
    return edges


def detect_table_boundaries(record: DocumentRecord) -> list[TableBoundaryRecord]:
    """建立跨页表格边界与跨页行边界记录，保留确定性规则及复核状态。"""
    tables = sorted(record.tables, key=lambda t: (t.reading_order if t.reading_order is not None else 1e9,
                                                  min(t.page_numbers) if t.page_numbers else 1e9))
    if len(tables) < 2:
        return []
    return _detect_table_boundaries(record, tables, _TableBoundaryAnalysis(tables))


def _logical_cell(table_id: str, cell: TableCellRecord, logical_row: int) -> LogicalTableCellRecord:
    """以物理单元格初始化逻辑单元格，建立来源 cell_id 和页码对应关系。
    """
    return LogicalTableCellRecord(
        logical_cell_id=f"{table_id}_row_{logical_row + 1:04d}_col_{cell.column_index + 1:03d}",
        row_index=logical_row, column_index=cell.column_index,
        col_span=cell.col_span, row_span=cell.row_span,
        text=cell.normalized_text or cell.text,
        source_cell_ids=[cell.cell_id],
        page_numbers=[cell.page_number] if cell.page_number is not None else [],
        across_pages=False,
    )


def _append_row(group: LogicalTableRecord, cells: list[TableCellRecord]) -> None:
    """将一组物理单元格作为新逻辑行加入结果，并分配逻辑行号。
    """
    row = (max((c.row_index for c in group.cells), default=-1) + 1)
    for cell in cells:
        group.cells.append(_logical_cell(group.logical_table_id, cell, row))


def _same_page_continuation(group: LogicalTableRecord,
                            cells: list[TableCellRecord]) -> bool:
    """在同一页内只按强证据识别分裂的续行（如空关键列），不随意拼接正常行。
    
    原有技术备注（保留供进一步查阅）：
    Only merge a split local row if its identifier is blank *and* a
        preceding cell ends in a continuation delimiter. This is conservative:
        blank first-column cells alone can represent legitimate grouped rows.
        
    """
    last_index = max((c.row_index for c in group.cells), default=-1)
    if last_index < 0:
        return False
    last = {c.column_index: c for c in group.cells if c.row_index == last_index
            and c.col_span == 1}
    new = {c.column_index: c for c in cells if c.col_span == 1}
    shared = set(last) & set(new)
    if not shared:
        return False
    key = min(shared)
    if not last[key].text.strip() or new[key].text.strip():
        return False
    return any(col != key and last[col].text.rstrip().endswith(_OPEN_END)
               and new[col].text.strip() for col in shared)



def _join_last_row(group: LogicalTableRecord, cells: list[TableCellRecord]) -> None:
    """把后续物理行连接到上一逻辑行，更新逻辑文本、跨页状态和来源 ID。
    """
    last = max((c.row_index for c in group.cells), default=-1)
    if last < 0:
        _append_row(group, cells)
        return
    prior = {c.column_index: c for c in group.cells if c.row_index == last}
    for cell in cells:
        previous = prior.get(cell.column_index)
        if previous and cell.col_span == previous.col_span:
            text = cell.normalized_text or cell.text
            if text:
                previous.text = _join_text(previous.text, text) if previous.text else text
            previous.source_cell_ids.append(cell.cell_id)
            if cell.page_number is not None and cell.page_number not in previous.page_numbers:
                previous.page_numbers.append(cell.page_number)
            # 聚合文本的同时记录每块原始 cell_id；检索命中逻辑单元格仍能回到原页。
            previous.across_pages = len(previous.page_numbers) > 1
        else:
            group.cells.append(_logical_cell(group.logical_table_id, cell, last))


def _make_logical_groups(record: DocumentRecord,
                         analysis: _TableBoundaryAnalysis) -> list[LogicalTableRecord]:
    """根据边界决定将物理表格分组，再构建逻辑行／逻辑单元格。
    """
    tables = sorted(record.tables, key=lambda t: (t.reading_order if t.reading_order is not None else 1e9,
                                                  min(t.page_numbers) if t.page_numbers else 1e9))
    edges = {(b.previous_table_id, b.next_table_id): b for b in record.table_boundaries}
    groups: list[LogicalTableRecord] = []
    prior: TableRecord | None = None
    header_source: TableRecord | None = None
    current: LogicalTableRecord | None = None
    for table in tables:
        edge = edges.get((prior.table_id, table.table_id)) if prior else None
        linked = edge is not None and edge.decision == "join"
        if current is None or not linked:
            current = LogicalTableRecord(
                logical_table_id=table.table_id + "_logical",
                source_table_ids=[], page_numbers=[], num_cols=table.num_cols,
            )
            groups.append(current)
            header_source = table
        current.source_table_ids.append(table.table_id)
        for page in table.page_numbers:
            if page not in current.page_numbers:
                current.page_numbers.append(page)
        repeated = (_repeated_header_rows(header_source, table, analysis)
                    if linked and header_source is not None else set())
        rows = analysis.rows(table)
        first_data_row = next((row for row in rows if row not in repeated), -1)
        for row, cells in rows.items():
            if row in repeated:
                current.ignored_repeated_header_cell_ids.extend(c.cell_id for c in cells)
                continue
            first_continuing_row = (linked and edge.row_decision == "join"
                                    and row == first_data_row)
            if first_continuing_row or (row > 0 and _same_page_continuation(current, cells)):
                _join_last_row(current, cells)
            else:
                _append_row(current, cells)
        prior = table
    return groups



def rebuild_tables(record: DocumentRecord, *, preserve_reviewed: bool = True) -> DocumentRecord:
    """执行检测与逻辑表格重建主流程。仅输出逻辑视图，不覆盖原始表格单元格。

    参数：record 是已有 DocumentRecord；preserve_reviewed 控制是否保留人工决定。
    返回：同一个 record，更新 table_boundaries 和 logical_tables。
    
    原有技术备注（保留供进一步查阅）：
    Detect table and row boundaries, then build non-destructive logical tables.
    """
    previous = {(b.previous_table_id, b.next_table_id): b for b in record.table_boundaries}
    tables = sorted(record.tables, key=lambda t: (t.reading_order if t.reading_order is not None else 1e9,
                                                  min(t.page_numbers) if t.page_numbers else 1e9))
    analysis = _TableBoundaryAnalysis(tables)
    candidates = (_detect_table_boundaries(record, tables, analysis)
                  if len(tables) > 1 else [])
    for boundary in candidates:
        old = previous.get((boundary.previous_table_id, boundary.next_table_id))
        if old and preserve_reviewed:
            if old.resolved_by == "manual":
                boundary.decision = old.decision
                boundary.reason = old.reason
                boundary.resolved_by = old.resolved_by
                boundary.reviewer_model_id = old.reviewer_model_id
                boundary.confidence = old.confidence
            if old.row_resolved_by == "manual":
                boundary.row_decision = old.row_decision
                boundary.row_reason = old.row_reason
                boundary.row_resolved_by = old.row_resolved_by
                boundary.row_confidence = old.row_confidence
                boundary.row_reviewer_model_id = old.row_reviewer_model_id
        if boundary.decision == "separate":
            boundary.row_decision = "separate"
    record.table_boundaries = candidates
    record.logical_tables = _make_logical_groups(record, analysis)
    return record
