"""Markdown Wiki (.md) 解析器：基于 markdown-it AST 提取 Frontmatter、标题层级、正文、列表、代码块、GFM 表格与图片为标准 DocumentRecord。"""
from __future__ import annotations

from html import escape
from pathlib import Path
from typing import Any

from markdown_it import MarkdownIt
import yaml

from qy_rag.schemas.document import (
    DocumentRecord,
    FigureRecord,
    LayoutBlockRecord,
    PageRecord,
    SectionRecord,
    TableCellRecord,
    TableRecord,
)
from qy_rag.storage.stage_cache import file_sha256

MARKDOWN_SUFFIXES = frozenset({".md"})
VERIFIED_WIKI_STATUS = "verified"
UNVERIFIED_WIKI_STATUS = "unverified"


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str, int]:
    """解析可选的顶部 YAML Frontmatter，返回 (metadata, body, body_line_offset)。"""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text, 0
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            raw_yaml = "".join(lines[1:idx])
            loaded = yaml.safe_load(raw_yaml) if raw_yaml.strip() else {}
            if loaded is None:
                loaded = {}
            if not isinstance(loaded, dict):
                raise ValueError("Markdown Frontmatter 必须是 YAML 映射对象")
            return loaded, "".join(lines[idx + 1 :]), idx + 1
    return {}, text, 0


def is_verified_markdown(md_path: str | Path) -> bool:
    """检查 Markdown 文档是否在 YAML Frontmatter 中声明 status: verified。"""
    source = Path(md_path)
    if not source.is_file() or source.suffix.lower() not in MARKDOWN_SUFFIXES:
        return False
    try:
        meta, _, _ = parse_frontmatter(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return False
    return str(meta.get("status", "")).strip().lower() == VERIFIED_WIKI_STATUS


def _line_ref(token: Any, line_offset: int) -> str | None:
    if not token.map:
        return None
    start = token.map[0] + 1 + line_offset
    end = max(start, token.map[1] + line_offset)
    return f"line:{start}-{end}"


def _extract_inline(inline_token: Any) -> tuple[str, list[tuple[str, str]]]:
    parts: list[str] = []
    images: list[tuple[str, str]] = []
    for child in inline_token.children or []:
        if child.type == "image":
            src = str(child.attrGet("src") or "").strip()
            alt = child.content.strip()
            if src:
                images.append((alt, src))
        elif child.type in {"text", "code_inline"}:
            parts.append(child.content)
        elif child.type == "softbreak":
            parts.append(" ")
        elif child.type == "hardbreak":
            parts.append("\n")
    return "".join(parts).strip(), images


def _normalize_image_path(raw_src: str, data_dir: Path) -> str | None:
    src = raw_src.strip().replace("\\", "/")
    if not src or "://" in src:
        return None
    candidate = (data_dir / src).resolve()
    try:
        rel = candidate.relative_to(data_dir.resolve())
    except ValueError:
        return None
    return rel.as_posix()


def _format_metadata_summary(meta: dict[str, Any]) -> str:
    items: list[str] = []
    if meta.get("wiki_id"):
        items.append(f"Wiki ID: {meta['wiki_id']}")
    models = meta.get("models")
    if isinstance(models, list) and models:
        items.append(f"适用机型: {', '.join(str(m) for m in models)}")
    elif isinstance(models, str) and models.strip():
        items.append(f"适用机型: {models.strip()}")
    if meta.get("category"):
        items.append(f"分类: {meta['category']}")
    refs = meta.get("source_refs")
    if isinstance(refs, list) and refs:
        items.append(f"参考资料: {', '.join(str(r) for r in refs)}")
    elif isinstance(refs, str) and refs.strip():
        items.append(f"参考资料: {refs.strip()}")
    return " | ".join(items)


def _parse_table_tokens(
    tokens: list[Any],
    start_idx: int,
    *,
    doc_id: str,
    table_idx: int,
    order: int,
    line_offset: int,
) -> tuple[TableRecord | None, int]:
    rows: list[tuple[bool, list[str]]] = []
    in_head = False
    current_row: list[str] = []
    idx = start_idx + 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.type == "table_close":
            break
        if tok.type == "thead_open":
            in_head = True
        elif tok.type == "thead_close":
            in_head = False
        elif tok.type == "tr_open":
            current_row = []
        elif tok.type == "tr_close":
            if current_row:
                rows.append((in_head, current_row))
        elif tok.type == "inline":
            text, _ = _extract_inline(tok)
            current_row.append(text)
        idx += 1

    if not rows:
        return None, idx
    num_cols = max(len(r) for _, r in rows)
    table_id = f"{doc_id}_table_{table_idx:04d}"
    cells: list[TableCellRecord] = []
    html_rows: list[str] = []
    for r_idx, (is_header, row_vals) in enumerate(rows):
        padded = row_vals + [""] * (num_cols - len(row_vals))
        row_html: list[str] = []
        for c_idx, cell_text in enumerate(padded):
            norm = " ".join(cell_text.split())
            cells.append(
                TableCellRecord(
                    cell_id=f"{table_id}_r{r_idx}_c{c_idx}",
                    table_id=table_id,
                    page_number=1,
                    row_index=r_idx,
                    column_index=c_idx,
                    row_span=1,
                    col_span=1,
                    text=cell_text,
                    normalized_text=norm,
                    column_header=is_header,
                )
            )
            tag = "th" if is_header else "td"
            row_html.append(f"<{tag}>{escape(cell_text)}</{tag}>")
        html_rows.append(f"<tr>{''.join(row_html)}</tr>")

    table = TableRecord(
        table_id=table_id,
        page_numbers=[1],
        num_rows=len(rows),
        num_cols=num_cols,
        raw_html=f"<table>{''.join(html_rows)}</table>",
        source_ref=_line_ref(tokens[start_idx], line_offset),
        reading_order=order,
        engine="markdown",
        cells=cells,
    )
    return table, idx


def _append_markdown_heading(
    record: DocumentRecord,
    section_stack: list[tuple[int, str]],
    tok: Any,
    inline_tok: Any,
    *,
    doc_id: str,
    line_offset: int,
    append_block: Any,
) -> None:
    level = int(tok.tag[1]) if len(tok.tag) > 1 and tok.tag[1].isdigit() else 1
    heading_text, _ = _extract_inline(inline_tok) if inline_tok else ("", [])
    if not heading_text:
        return
    while section_stack and section_stack[-1][0] >= level:
        section_stack.pop()
    parent_sec_id = section_stack[-1][1] if section_stack else None
    section_id = f"{doc_id}_section_{len(record.sections) + 1:04d}"
    block = append_block(
        kind="heading",
        label=tok.tag,
        text=heading_text,
        section_id=section_id,
        heading_level=level,
        source_ref=_line_ref(tok, line_offset),
    )
    record.sections.append(
        SectionRecord(
            section_id=section_id,
            title=heading_text,
            level=level,
            page_number=1,
            heading_block_id=block.block_id,
            parent_section_id=parent_sec_id,
        )
    )
    section_stack.append((level, section_id))


def _append_markdown_paragraph(
    record: DocumentRecord,
    tok: Any,
    inline_tok: Any,
    *,
    doc_id: str,
    root: Path,
    line_offset: int,
    list_depth: int,
    sec_id: str | None,
    next_order: int,
    append_block: Any,
) -> None:
    para_text, images = _extract_inline(inline_tok) if inline_tok else ("", [])
    line_ref = _line_ref(tok, line_offset)
    if para_text:
        kind = "list_item" if list_depth > 0 else "paragraph"
        append_block(
            kind=kind,
            label=kind,
            text=para_text,
            section_id=sec_id,
            source_ref=line_ref,
        )
    for alt, raw_src in images:
        rel_img = _normalize_image_path(raw_src, root)
        if rel_img is None:
            record.warnings.append(f"Markdown 图片路径无效或越界，已跳过：{raw_src}")
            continue
        fig_id = f"{doc_id}_figure_{len(record.figures) + 1:04d}"
        record.figures.append(FigureRecord(
            figure_id=fig_id,
            page_number=1,
            image_path=rel_img,
            caption=alt or None,
            source_ref=line_ref,
            reading_order=next_order,
            engine="markdown",
        ))
        append_block(
            kind="picture",
            label="image",
            text=alt,
            section_id=sec_id,
            source_ref=line_ref,
            figure_id=fig_id,
        )


def parse_markdown(
    md_path: str | Path,
    data_dir: str | Path,
    *,
    source_sha256: str | None = None,
) -> tuple[DocumentRecord, Path]:
    """解析 UTF-8 Markdown Wiki 文件并写出 interim/<doc_id>_layout.json，返回 (DocumentRecord, layout_path)。"""
    source = Path(md_path).expanduser().resolve()
    root = Path(data_dir).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Markdown file not found: {source}")

    raw_text = source.read_text(encoding="utf-8")
    meta, body, line_offset = parse_frontmatter(raw_text)
    digest = source_sha256 or file_sha256(source)
    doc_id = digest[:16]
    title = str(meta.get("title") or source.stem).strip() or source.stem

    raw_models = meta.get("models")
    if isinstance(raw_models, list):
        applicable_models = [str(m).strip() for m in raw_models if str(m).strip()]
    elif isinstance(raw_models, str) and raw_models.strip():
        applicable_models = [raw_models.strip()]
    else:
        applicable_models = []

    record = DocumentRecord(
        doc_id=doc_id,
        source_path=str(source),
        title=title,
        parser="markdown",
        applicable_models=applicable_models,
    )
    page = PageRecord(page_number=1, page_image="", raw_text=body, clean_text=body)
    record.pages.append(page)

    order = 0
    section_stack: list[tuple[int, str]] = []
    reading_parts: list[str] = []

    def _current_section_id() -> str | None:
        return section_stack[-1][1] if section_stack else None

    def _append_block(
        *,
        kind: str,
        label: str,
        text: str = "",
        section_id: str | None = None,
        heading_level: int | None = None,
        source_ref: str | None = None,
        table_id: str | None = None,
        figure_id: str | None = None,
    ) -> LayoutBlockRecord:
        nonlocal order
        order += 1
        block = LayoutBlockRecord(
            block_id=f"{doc_id}_block_{order:05d}",
            page_number=1,
            reading_order=order,
            page_order=order,
            kind=kind,
            label=label,
            text=text,
            source_ref=source_ref,
            section_id=section_id,
            heading_level=heading_level,
            table_id=table_id,
            figure_id=figure_id,
            engine="markdown",
        )
        record.layout_blocks.append(block)
        page.block_ids.append(block.block_id)
        if text:
            reading_parts.append(text)
        return block

    # 跨机型案例目录的机型清单不能作为整篇适用范围进入检索。
    meta_summary = "" if meta.get("case_catalog") is True else _format_metadata_summary(meta)
    if meta_summary:
        _append_block(
            kind="paragraph",
            label="wiki_metadata",
            text=meta_summary,
            source_ref=f"line:1-{line_offset}" if line_offset else None,
        )

    tokens = MarkdownIt("commonmark").enable("table").parse(body)
    list_depth = 0
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.type == "list_item_open":
            list_depth += 1
        elif tok.type == "list_item_close":
            list_depth = max(0, list_depth - 1)
        elif tok.type == "heading_open":
            inline_tok = tokens[idx + 1] if idx + 1 < len(tokens) else None
            _append_markdown_heading(
                record, section_stack, tok, inline_tok,
                doc_id=doc_id, line_offset=line_offset, append_block=_append_block,
            )
            idx += 2
        elif tok.type == "paragraph_open":
            inline_tok = tokens[idx + 1] if idx + 1 < len(tokens) else None
            _append_markdown_paragraph(
                record, tok, inline_tok,
                doc_id=doc_id, root=root, line_offset=line_offset,
                list_depth=list_depth, sec_id=_current_section_id(),
                next_order=order + 1, append_block=_append_block,
            )
            idx += 2
        elif tok.type in {"fence", "code_block"}:
            code_text = tok.content.rstrip("\n")
            if code_text:
                _append_block(
                    kind="code",
                    label=(tok.info.strip() if tok.info else "code"),
                    text=code_text,
                    section_id=_current_section_id(),
                    source_ref=_line_ref(tok, line_offset),
                )
        elif tok.type == "table_open":
            table_rec, next_idx = _parse_table_tokens(
                tokens,
                idx,
                doc_id=doc_id,
                table_idx=len(record.tables) + 1,
                order=order + 1,
                line_offset=line_offset,
            )
            if table_rec is not None:
                record.tables.append(table_rec)
                _append_block(
                    kind="table",
                    label="table",
                    text="",
                    section_id=_current_section_id(),
                    source_ref=table_rec.source_ref,
                    table_id=table_rec.table_id,
                )
            idx = next_idx
        idx += 1

    record.reading_text = "\n\n".join(reading_parts)
    interim_dir = root / "interim"
    interim_dir.mkdir(parents=True, exist_ok=True)
    layout_path = interim_dir / f"{doc_id}_layout.json"
    layout_path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
    return record, layout_path
