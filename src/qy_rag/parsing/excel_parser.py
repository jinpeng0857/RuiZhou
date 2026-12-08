"""Excel (.xlsx/.xls) 解析器：按工作表直接提取结构化表格与合并单元格为标准 DocumentRecord。"""
from __future__ import annotations

from html import escape
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from openpyxl import load_workbook

from qy_rag.schemas.document import (
    DocumentRecord,
    LayoutBlockRecord,
    PageRecord,
    SectionRecord,
    TableCellRecord,
    TableRecord,
)
from qy_rag.storage.stage_cache import file_sha256

EXCEL_SUFFIXES = frozenset({".xlsx", ".xls"})


def converted_xlsx_path(xls_path: str | Path, data_dir: str | Path) -> Path:
    """生成 .xls 转换后的 .xlsx 路径：<data_dir>/converted_excels/<stem>_xls.xlsx。"""
    return Path(data_dir) / "converted_excels" / f"{Path(xls_path).stem}_xls.xlsx"


def convert_xls_to_xlsx(xls_path: str | Path, output_xlsx: str | Path, *, timeout: int = 300) -> Path:
    """将旧版 .xls 转为 .xlsx（优先 LibreOffice，Windows 回退 Excel COM），原件未变时复用缓存。"""
    source = Path(xls_path).expanduser().resolve()
    target = Path(output_xlsx).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Excel file not found: {source}")
    if source.suffix.lower() != ".xls":
        raise ValueError(f"Expected .xls file: {source.suffix}")

    stamp = target.with_suffix(".source.sha256")
    src_hash = file_sha256(source)
    if target.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == src_hash:
        return target

    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        with tempfile.TemporaryDirectory() as tmp_dir:
            proc = subprocess.run(
                [soffice, "--headless", "--convert-to", "xlsx", "--outdir", tmp_dir, str(source)],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
            converted = Path(tmp_dir) / f"{source.stem}.xlsx"
            if proc.returncode != 0 or not converted.is_file():
                raise RuntimeError(f"LibreOffice 转换 .xls 失败（returncode={proc.returncode}）：{source.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(converted), str(target))
        stamp.write_text(src_hash, encoding="utf-8")
        return target

    if sys.platform == "win32":
        try:
            import win32com.client  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RuntimeError(".xls 转换失败：未安装 LibreOffice 且缺少 pywin32 (win32com)。") from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        excel = win32com.client.DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        wb = None
        try:
            wb = excel.Workbooks.Open(str(source), ReadOnly=True)
            wb.SaveAs(str(target), FileFormat=51)
        finally:
            if wb is not None:
                try:
                    wb.Close(False)
                except Exception:  # noqa: BLE001 - WPS/Excel COM teardown guard
                    pass
            try:
                excel.Quit()
            except Exception:  # noqa: BLE001 - WPS/Excel COM teardown guard
                pass
        if not target.is_file() or target.stat().st_size == 0:
            raise RuntimeError(f"Excel COM 未生成目标 .xlsx：{source.name}")
        stamp.write_text(src_hash, encoding="utf-8")
        return target

    raise RuntimeError(".xls 转换失败：未检测到 LibreOffice (soffice) 或 Microsoft Excel。")


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _sheet_to_table(ws, doc_id: str, sheet_idx: int, table_idx: int, order: int) -> TableRecord | None:
    max_row, max_col = ws.max_row or 0, ws.max_column or 0
    if max_row == 0 or max_col == 0:
        return None

    # 预处理合并单元格范围（1-based -> 0-based）
    span_by_origin: dict[tuple[int, int], tuple[int, int]] = {}
    covered: set[tuple[int, int]] = set()
    for rng in ws.merged_cells.ranges:
        r0, c0, r1, c1 = rng.min_row - 1, rng.min_col - 1, rng.max_row - 1, rng.max_col - 1
        span_by_origin[(r0, c0)] = (r1 - r0 + 1, c1 - c0 + 1)
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                if (r, c) != (r0, c0):
                    covered.add((r, c))

    # 裁剪全空尾部行/列
    raw_rows = [[_cell_text(ws.cell(r + 1, c + 1).value) for c in range(max_col)] for r in range(max_row)]
    non_empty_rows = [i for i, row in enumerate(raw_rows) if any(row)]
    if not non_empty_rows:
        return None
    last_row = non_empty_rows[-1] + 1
    non_empty_cols = [c for c in range(max_col) if any(raw_rows[r][c] for r in range(last_row))]
    last_col = (non_empty_cols[-1] + 1) if non_empty_cols else 0
    if last_col == 0:
        return None

    table_id = f"{doc_id}_table_{table_idx:04d}"
    # 若第 0 行存在纵向合并单元格，自动识别为多行复合表头
    header_rows = max((span_by_origin.get((0, c), (1, 1))[0] for c in range(last_col)), default=1)
    header_rows = min(header_rows, last_row)
    cells: list[TableCellRecord] = []
    html_rows: list[str] = []
    for r in range(last_row):
        row_html: list[str] = []
        for c in range(last_col):
            if (r, c) in covered:
                continue
            row_span, col_span = span_by_origin.get((r, c), (1, 1))
            text = raw_rows[r][c]
            norm = " ".join(text.split())
            is_header = r < header_rows
            cells.append(TableCellRecord(
                cell_id=f"{table_id}_r{r}_c{c}",
                table_id=table_id,
                page_number=sheet_idx,
                row_index=r,
                column_index=c,
                row_span=row_span,
                col_span=col_span,
                text=text,
                normalized_text=norm,
                column_header=is_header,
            ))
            tag = "th" if is_header else "td"
            attrs = ""
            if row_span > 1:
                attrs += f' rowspan="{row_span}"'
            if col_span > 1:
                attrs += f' colspan="{col_span}"'
            row_html.append(f"<{tag}{attrs}>{escape(text)}</{tag}>")
        if row_html:
            html_rows.append(f"<tr>{''.join(row_html)}</tr>")

    return TableRecord(
        table_id=table_id,
        page_numbers=[sheet_idx],
        num_rows=last_row,
        num_cols=last_col,
        caption=ws.title,
        raw_html=f"<table>{''.join(html_rows)}</table>" if html_rows else None,
        reading_order=order,
        engine="excel",
        cells=cells,
    )


def parse_excel(
    xlsx_path: str | Path,
    data_dir: str | Path,
    *,
    source_sha256: str | None = None,
) -> tuple[DocumentRecord, Path]:
    """解析 .xlsx 文件并写出 interim/<doc_id>_layout.json，返回 (DocumentRecord, layout_path)。"""
    source = Path(xlsx_path).expanduser().resolve()
    root = Path(data_dir).expanduser().resolve()
    digest = source_sha256 or file_sha256(source)
    doc_id = digest[:16]

    wb = load_workbook(str(source), data_only=True)
    record = DocumentRecord(
        doc_id=doc_id,
        source_path=str(source),
        title=source.stem,
        parser="excel",
    )

    order = 0
    page_no = 0
    heading_texts: list[str] = []
    for ws in wb.worksheets:
        table_rec = _sheet_to_table(ws, doc_id, page_no + 1, len(record.tables) + 1, order + 2)
        if table_rec is None:
            continue
        page_no += 1
        page = PageRecord(page_number=page_no, page_image="", raw_text=ws.title, clean_text=ws.title)
        record.pages.append(page)

        order += 1
        heading_block_id = f"{doc_id}_block_{order:05d}"
        section_id = f"{doc_id}_section_{len(record.sections) + 1:04d}"
        record.sections.append(SectionRecord(
            section_id=section_id, title=ws.title, level=1,
            page_number=page_no, heading_block_id=heading_block_id,
        ))
        record.layout_blocks.append(LayoutBlockRecord(
            block_id=heading_block_id, page_number=page_no, reading_order=order, page_order=1,
            kind="heading", label="sheet_title", text=ws.title, section_id=section_id,
            heading_level=1, engine="excel",
        ))
        page.block_ids.append(heading_block_id)
        heading_texts.append(ws.title)

        order += 1
        table_block_id = f"{doc_id}_block_{order:05d}"
        table_rec.reading_order = order
        record.tables.append(table_rec)
        record.layout_blocks.append(LayoutBlockRecord(
            block_id=table_block_id, page_number=page_no, reading_order=order, page_order=2,
            kind="table", label="table", text="", section_id=section_id,
            table_id=table_rec.table_id, engine="excel",
        ))
        page.block_ids.append(table_block_id)

    wb.close()
    if not record.pages:
        record.pages.append(PageRecord(page_number=1, page_image=""))
    record.reading_text = "\n\n".join(heading_texts)

    interim_dir = root / "interim"
    interim_dir.mkdir(parents=True, exist_ok=True)
    layout_path = interim_dir / f"{doc_id}_layout.json"
    layout_path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
    return record, layout_path
