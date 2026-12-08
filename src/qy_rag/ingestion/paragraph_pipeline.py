"""段落跨块／跨页恢复的规则管线。
先记录每条相邻边界的“合并、分开、待复核”，再根据决定构建逻辑段落与章节文本。
原始物理块不被覆盖。

原有技术备注（保留供进一步查阅）：
Two-pass paragraph restoration: detect independently, decide boundaries, then merge.

No PDF text is modified. `review` means *do not merge yet*, and can later be
resolved by a manual review.
"""
from __future__ import annotations

from qy_rag.ingestion.text_assembly import _is_continuation, _join_text, reflow_within_block
from qy_rag.schemas.document import (
    DocumentRecord, LayoutBlockRecord, LogicalParagraphRecord, ParagraphBoundaryRecord,
    SectionContentRecord,
)


_PARAGRAPH_KINDS = {"paragraph", "list_item", "code", "formula", "caption"}


def _is_page_furniture(block: LayoutBlockRecord) -> bool:
    return block.kind in {"page_header", "page_footer", "page_number"} or block.label == "page_number"


def _between_blocks(record: DocumentRecord):
    """提取候选的相邻文字块边界，供段落连接规则逐个判断。
    """
    previous: LayoutBlockRecord | None = None
    for block in record.layout_blocks:
        if _is_page_furniture(block):
            continue  # these are not semantic boundaries
        if block.kind == "picture" and block.text.strip():
            previous = block
            continue
        if block.kind not in _PARAGRAPH_KINDS:
            previous = None
            continue
        if not block.text.strip():
            continue
        if previous is not None:
            yield previous, block
        previous = block


def _border_case(previous: LayoutBlockRecord, following: LayoutBlockRecord,
                 pages: dict[int, tuple[float, float]]) -> tuple[str, str]:
    """依据位置和文字证据判定两块应合并、分开还是待复核，并给出明确理由。
    
    原有技术备注（保留供进一步查阅）：
    Return join/separate/review with a traceable reason, not a hidden guess.
    """
    a, b = reflow_within_block(previous.text), reflow_within_block(following.text)
    if previous.source_ref and previous.source_ref == following.source_ref:
        return "join", "same_source_element"
    if previous.section_id != following.section_id:
        return "separate", "different_sections"
    if following.page_number < previous.page_number or following.page_number > previous.page_number + 1:
        return "separate", "nonconsecutive_pages"
    if not _is_continuation(a, b):
        return "separate", "sentence_end_or_new_item"
    if previous.bbox is None or following.bbox is None:
        return "review", "missing_coordinates"
    px0, py0, px1, py1 = previous.bbox
    nx0, ny0, nx1, ny1 = following.bbox
    if abs(px0 - nx0) > 35:
        return "separate", "column_or_indent_change"
    if following.page_number == previous.page_number:
        height = max(py1 - py0, ny1 - ny0, 1)
        gap = ny0 - py1
        if -3 <= gap <= max(18, height * 1.25):
            return "join", "same_page_line_wrap"
        return "separate", "paragraph_spacing"
    sizes_prev, sizes_next = pages.get(previous.page_number), pages.get(following.page_number)
    if not sizes_prev or not sizes_next or sizes_prev[1] <= 0 or sizes_next[1] <= 0:
        return "review", "unknown_page_dimensions"
    bottom_fraction = py1 / sizes_prev[1]
    top_fraction = ny0 / sizes_next[1]
    if bottom_fraction >= 0.68 and top_fraction <= 0.32:
        return "join", "cross_page_continuation"
    # Explicit unfinished punctuation is stronger than distance. Keep uncertain
    # cases separate until a model examines both page images and text fragments.
    if a.endswith(("，", ",", "、", "(", "（", "-", "–")) and top_fraction <= 0.40:
        return "join", "cross_page_open_clause"
    return "review", "cross_page_ambiguous"


def detect_paragraph_boundaries(record: DocumentRecord) -> list[ParagraphBoundaryRecord]:
    """建立所有相邻文本块的判定清单；不要在此步骤直接破坏物理块。
    """
    sizes = {p.page_number: (p.width or 0, p.height or 0) for p in record.pages}
    boundaries = []
    for previous, following in _between_blocks(record):
        decision, reason = _border_case(previous, following, sizes)
        boundaries.append(ParagraphBoundaryRecord(
            previous_block_id=previous.block_id, next_block_id=following.block_id,
            previous_page=previous.page_number, next_page=following.page_number,
            decision=decision, reason=reason,
        ))
    return boundaries


def _append_block_to_paragraph(paragraph: LogicalParagraphRecord,
                               block: LayoutBlockRecord, reason: str) -> None:
    paragraph.source_block_ids.append(block.block_id)
    if block.page_number not in paragraph.page_numbers:
        paragraph.page_numbers.append(block.page_number)
    paragraph.across_pages = len(paragraph.page_numbers) > 1
    paragraph.join_reasons.append(reason)


def restore_paragraphs(record: DocumentRecord, *, join_cross_page: bool = True,
                       join_same_page: bool = True,
                       preserve_reviewed: bool = True) -> list[LogicalParagraphRecord]:
    """根据已记录的边界决定组合逻辑段落，可跨越页面边界并保留来源。
    
    原有技术备注（保留供进一步查阅）：
    Pass 2: apply explicitly stored decisions and construct logical paragraphs.
    
        Preserve manual decisions only; automatic decisions are recomputed.
        
    """
    prior = {(b.previous_block_id, b.next_block_id): b for b in record.paragraph_boundaries}
    candidates = detect_paragraph_boundaries(record)
    for boundary in candidates:
        old = prior.get((boundary.previous_block_id, boundary.next_block_id))
        if preserve_reviewed and old and old.resolved_by == "manual":
            boundary.decision = old.decision
            boundary.reason = old.reason
            boundary.resolved_by = old.resolved_by
            boundary.confidence = old.confidence
            boundary.reviewer_model_id = old.reviewer_model_id
        if (boundary.previous_page != boundary.next_page and not join_cross_page
                or boundary.previous_page == boundary.next_page and not join_same_page):
            boundary.decision, boundary.reason = "separate", "disabled_by_config"
    record.paragraph_boundaries = candidates
    links = {(b.previous_block_id, b.next_block_id): b for b in candidates}
    block_kinds = {block.block_id: block.kind for block in record.layout_blocks}
    joinable_picture_ids = {
        boundary.previous_block_id for boundary in candidates
        if boundary.decision == "join"
        and block_kinds.get(boundary.previous_block_id) == "picture"
    }
    paragraphs: list[LogicalParagraphRecord] = []
    current = None
    previous = None
    for block in record.layout_blocks:
        if _is_page_furniture(block):
            continue
        is_joined_picture = block.kind == "picture" and block.block_id in joinable_picture_ids
        if block.kind not in _PARAGRAPH_KINDS and not is_joined_picture:
            previous = None
            current = None
            continue
        if not block.text.strip():
            # Preserve provenance-only regions that span pages.
            if current and previous and previous.source_ref and previous.source_ref == block.source_ref:
                _append_block_to_paragraph(current, block, "empty_multi_region")
                previous = block
            continue
        text = reflow_within_block(block.text)
        decision = links.get((previous.block_id, block.block_id)) if previous else None
        if current and decision and decision.decision == "join":
            # Some parsers blank overlapping source regions during extraction;
            # never drop legitimate repeated words from distinct fragments.
            current.text = _join_text(current.text, text)
            _append_block_to_paragraph(current, block, decision.reason)
        else:
            current = LogicalParagraphRecord(
                paragraph_id=f"{record.doc_id}_para_{len(paragraphs)+1:05d}",
                text=text,
                source_block_ids=[block.block_id],
                page_numbers=[block.page_number],
                section_id=block.section_id,
            )
            paragraphs.append(current)
        previous = block
    record.paragraphs = paragraphs
    return paragraphs


def assemble_section_contents(record: DocumentRecord) -> list[SectionContentRecord]:
    """把同一标题下的逻辑段落汇总为完整章节，不受换页限制。
    
    原有技术备注（保留供进一步查阅）：
    Build full heading contents independent of page boundaries.
    
        Each section includes all descendant subsections in `full_text`, while
        `direct_text` contains only content directly under this heading.
        
    """
    sections = {s.section_id: s for s in record.sections}
    parents = {s.section_id: s.parent_section_id for s in record.sections}
    by_first_block = {p.source_block_ids[0]: p for p in record.paragraphs if p.source_block_ids}
    consumed = {bid for p in record.paragraphs for bid in p.source_block_ids[1:]}
    figures = {f.figure_id: f for f in record.figures}
    tables = {t.table_id: t for t in record.tables}
    logical_by_physical = {tid: group for group in record.logical_tables
                           for tid in group.source_table_ids}
    seen_logical_table_ids: set[str] = set()
    result = {s.section_id: SectionContentRecord(section_id=s.section_id, title=s.title)
              for s in record.sections}
    direct_texts = {s.section_id: [] for s in record.sections}
    full_texts = {s.section_id: [s.title] for s in record.sections}

    for block in record.layout_blocks:
        sid = block.section_id
        if sid not in result or block.kind in ("page_header", "page_footer"):
            continue
        if block.kind == "heading":
            # A heading belongs to its section, but not to its direct body text.
            if block.block_id != sections[sid].heading_block_id and block.text:
                direct_texts[sid].append(block.text)
            item_text = ""  # this heading was added to full_text as title
        elif block.block_id in by_first_block:
            para = by_first_block[block.block_id]
            item_text = para.text
            # Propagate paragraph references to ancestor sections below.
        elif block.block_id in consumed:
            continue
        elif block.kind == "picture":
            fig = figures.get(block.figure_id)
            picture_text = [block.text, (fig.caption or "") if fig else ""]
            item_text = "\n".join(dict.fromkeys(text.strip() for text in picture_text if text.strip()))
            if fig and fig.figure_id not in result[sid].figure_ids:
                result[sid].figure_ids.append(fig.figure_id)
        elif block.kind == "table":
            tab = tables.get(block.table_id)
            group = logical_by_physical.get(block.table_id)
            if tab and group and group.logical_table_id not in seen_logical_table_ids:
                seen_logical_table_ids.add(group.logical_table_id)
                origin = tables[group.source_table_ids[0]]
                item_text = ((origin.caption or "") + "\n" + "\n".join(
                    f"R{c.row_index+1}C{c.column_index+1}: {c.text}"
                    for c in group.cells if c.text)).strip()
            elif tab and group:
                item_text = ""
            else:
                item_text = ((tab.caption or "") + "\n" + "\n".join(
                    f"R{c.row_index+1}C{c.column_index+1}: {c.normalized_text or c.text}"
                    for c in tab.cells if c.text)).strip() if tab else ""
            if tab and tab.table_id not in result[sid].table_ids:
                result[sid].table_ids.append(tab.table_id)
        elif block.kind == "caption":
            item_text = "" if block.figure_id or block.table_id else block.text
        elif block.kind in ("title", "list_item", "paragraph", "code", "formula"):
            item_text = block.text
        else:
            continue
        if item_text:
            direct_texts[sid].append(item_text)
        linked_sids = []
        current = sid
        while current in sections:
            linked_sids.append(current)
            current = parents.get(current)
        for ancestor in linked_sids:
            c = result[ancestor]
            pages_for_item = (by_first_block[block.block_id].page_numbers
                              if block.block_id in by_first_block else
                              logical_by_physical[block.table_id].page_numbers
                              if block.kind == "table" and block.table_id in logical_by_physical
                              else [block.page_number])
            ids_for_item = (by_first_block[block.block_id].source_block_ids
                            if block.block_id in by_first_block else [block.block_id])
            for num in pages_for_item:
                if num not in c.page_numbers:
                    c.page_numbers.append(num)
            for bid in ids_for_item:
                if bid not in c.block_ids:
                    c.block_ids.append(bid)
            if block.block_id in by_first_block:
                pid = by_first_block[block.block_id].paragraph_id
                if pid not in c.paragraph_ids:
                    c.paragraph_ids.append(pid)
            if block.kind == "picture" and block.figure_id and block.figure_id not in c.figure_ids:
                c.figure_ids.append(block.figure_id)
            if block.kind == "table" and block.table_id and block.table_id not in c.table_ids:
                c.table_ids.append(block.table_id)
            if ancestor != sid and block.kind == "heading" and block.text:
                full_texts[ancestor].append(block.text)
            elif item_text:
                full_texts[ancestor].append(item_text)
    for sid, item in result.items():
        item.direct_text = "\n\n".join(direct_texts[sid])
        item.full_text = "\n\n".join(full_texts[sid])
    record.section_contents = list(result.values())
    return record.section_contents


def rebuild_text_views(record: DocumentRecord, *, join_cross_page: bool = True,
                       join_same_page: bool = True,
                       overwrite_empty_pages: bool = False) -> DocumentRecord:
    """统一重建段落边界、逻辑段落和章节文本，避免旧视图与新判定不一致。
    
    原有技术备注（保留供进一步查阅）：
    Recompute all logical outputs after any boundary decision changes.
    """
    from qy_rag.ingestion.text_assembly import assemble_reading_text, assemble_page_texts
    restore_paragraphs(record, join_cross_page=join_cross_page, join_same_page=join_same_page)
    assemble_section_contents(record)
    record.reading_text = assemble_reading_text(record)
    page_texts = assemble_page_texts(record)
    for page in record.pages:
        page.paragraph_ids = [p.paragraph_id for p in record.paragraphs
                              if page.page_number in p.page_numbers]
        text = page_texts.get(page.page_number, "")
        if text or overwrite_empty_pages:
            page.clean_text = text
    return record
