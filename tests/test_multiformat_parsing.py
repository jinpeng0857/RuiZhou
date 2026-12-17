"""多格式文档（Excel、Word、PNG/JPG/SVG）解析与转 PDF 契约测试。"""
from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from PIL import Image
import pymupdf
import pytest

from qy_rag.ingestion.layout_cleaning import clean_layout_record
from qy_rag.ingestion.parser_provenance import ensure_supported_parser, source_pdf_path
from qy_rag.ingestion.pdf_discovery import discover_documents
from qy_rag.ingestion.structured_chunking import build_structured_documents
from qy_rag.parsing import pdf_converter
from qy_rag.parsing.excel_parser import parse_excel
from qy_rag.parsing.pdf_converter import convert_image_to_pdf, parse_via_pdf
from qy_rag.parsing.router import ParseResult
from qy_rag.schemas.document import DocumentRecord, PageRecord


class _FakeRouter:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.calls: list[tuple[Path, bool, bool, str | None]] = []

    def parse(
        self,
        pdf_path,
        *,
        known_complex: bool = False,
        force_mineru: bool = False,
        source_sha256: str | None = None,
    ) -> ParseResult:
        self.calls.append((Path(pdf_path), known_complex, force_mineru, source_sha256))
        doc_id = (source_sha256 or "convertedpdf0001")[:16]
        layout = self.data_dir / "interim" / f"{doc_id}_layout.json"
        layout.parent.mkdir(parents=True, exist_ok=True)
        rec = DocumentRecord(
            doc_id=doc_id,
            source_path=str(pdf_path),
            parser="mineru" if force_mineru else "opendataloader",
            pages=[PageRecord(page_number=1, page_image="")],
        )
        layout.write_text(rec.model_dump_json(), encoding="utf-8")
        return ParseResult(
            doc_id=rec.doc_id,
            parser=rec.parser,
            layout_path=layout,
            manifest_path=self.data_dir / "manifest.json",
            decisions=[],
            escalated_pages=[1] if force_mineru else [],
            mineru_error=None,
        )


def test_excel_parse_worksheets_and_merged_cells_end_to_end(tmp_path: Path):
    src_dir = tmp_path / "source_documents"
    src_dir.mkdir(parents=True)
    xlsx_path = src_dir / "specs.xlsx"

    wb = Workbook()
    ws1 = wb.active
    ws1.title = "技术参数"
    ws1.append(["项目", "指标", ""])
    ws1.merge_cells("B1:C1")
    ws1.append(["主轴系统", 120, "L/min"])
    ws1.append(["", 380, "V"])
    ws1.merge_cells("A2:A3")

    wb.create_sheet("空表")

    ws3 = wb.create_sheet("维护周期")
    ws3.append(["部件", "周期"])
    ws3.append(["滤芯", "500 小时"])
    wb.save(str(xlsx_path))
    wb.close()

    record, layout_path = parse_excel(xlsx_path, tmp_path)

    assert layout_path.is_file()
    assert record.parser == "excel"
    ensure_supported_parser(record.parser, source=layout_path)
    assert [s.title for s in record.sections] == ["技术参数", "维护周期"]
    assert len(record.tables) == 2

    t0 = record.tables[0]
    assert t0.num_rows == 3 and t0.num_cols == 3
    cells_by_pos = {(c.row_index, c.column_index): c for c in t0.cells}
    assert cells_by_pos[(0, 1)].col_span == 2
    assert (0, 2) not in cells_by_pos
    assert cells_by_pos[(1, 0)].row_span == 2
    assert (2, 0) not in cells_by_pos
    assert 'colspan="2"' in (t0.raw_html or "")
    assert 'rowspan="2"' in (t0.raw_html or "")
    assert source_pdf_path({"source_path": str(xlsx_path)}, tmp_path) == xlsx_path.resolve()

    cleaned, _report = clean_layout_record(record)
    docs = build_structured_documents(cleaned)
    all_text = "\n".join(c.page_content for c in docs)
    assert "主轴系统" in all_text
    assert "滤芯" in all_text


@pytest.mark.parametrize("ext,fmt", [(".png", "PNG"), (".jpg", "JPEG")])
def test_raster_image_converts_to_pdf_and_routes_to_mineru(tmp_path: Path, ext: str, fmt: str):
    img_path = tmp_path / "source_documents" / f"table_shot{ext}"
    img_path.parent.mkdir(parents=True)
    Image.new("RGB", (640, 480), "white").save(img_path, format=fmt)

    wrapped = convert_image_to_pdf(img_path, tmp_path / "wrapped.pdf")
    with pymupdf.open(str(wrapped)) as pdf:
        assert len(pdf) == 1
        assert int(pdf[0].rect.width) == 640 and int(pdf[0].rect.height) == 480

    router = _FakeRouter(tmp_path)
    result = parse_via_pdf(img_path, router)
    expected_pdf = (tmp_path / "converted_pdfs" / f"table_shot_{ext.lstrip('.')}.pdf").resolve()
    assert len(router.calls) == 1 and router.calls[0][2] is True
    assert router.calls[0][0].resolve() == expected_pdf
    saved = DocumentRecord.model_validate_json(Path(result.layout_path).read_text(encoding="utf-8"))
    assert saved.source_path == str(expected_pdf)
    assert source_pdf_path({"source_path": str(expected_pdf)}, tmp_path) == expected_pdf


def test_svg_converts_to_pdf_and_routes_to_mineru(tmp_path: Path):
    svg_path = tmp_path / "source_documents" / "diagram.svg"
    svg_path.parent.mkdir(parents=True)
    svg_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180">'
        '<rect width="320" height="180" fill="white"/></svg>',
        encoding="utf-8",
    )

    wrapped = convert_image_to_pdf(svg_path, tmp_path / "diagram.pdf")
    with pymupdf.open(str(wrapped)) as pdf:
        assert len(pdf) == 1
        assert pdf[0].rect.width > 0 and pdf[0].rect.height > 0

    router = _FakeRouter(tmp_path)
    result = parse_via_pdf(svg_path, router)
    expected_pdf = (tmp_path / "converted_pdfs" / "diagram_svg.pdf").resolve()
    assert len(router.calls) == 1 and router.calls[0][2] is True
    assert router.calls[0][0].resolve() == expected_pdf
    saved = DocumentRecord.model_validate_json(Path(result.layout_path).read_text(encoding="utf-8"))
    assert saved.source_path == str(expected_pdf)
    assert source_pdf_path({"source_path": str(expected_pdf)}, tmp_path) == expected_pdf


def test_word_converts_to_pdf_and_routes_through_router(tmp_path: Path, monkeypatch):
    docx_path = tmp_path / "source_documents" / "manual.docx"
    docx_path.parent.mkdir(parents=True)
    docx_path.write_bytes(b"fake-docx-content")

    def _fake_word_to_pdf(_src: Path, dst: Path, *, timeout: int = 300) -> Path:
        dst.parent.mkdir(parents=True, exist_ok=True)
        pdf = pymupdf.open()
        pdf.new_page(width=595, height=842)
        pdf.save(str(dst))
        pdf.close()
        return dst

    monkeypatch.setattr(pdf_converter, "convert_word_to_pdf", _fake_word_to_pdf)

    router = _FakeRouter(tmp_path)
    result = parse_via_pdf(docx_path, router)
    expected_pdf = (tmp_path / "converted_pdfs" / "manual_docx.pdf").resolve()
    assert len(router.calls) == 1
    assert router.calls[0][2] is False  # Word 默认走常规 ODL+MinerU 路由
    assert router.calls[0][0].resolve() == expected_pdf
    saved = DocumentRecord.model_validate_json(Path(result.layout_path).read_text(encoding="utf-8"))
    assert saved.source_path == str(expected_pdf)
    assert source_pdf_path({"source_path": str(expected_pdf)}, tmp_path) == expected_pdf


def test_discover_documents_finds_supported_formats(tmp_path: Path):
    src = tmp_path / "source_documents"
    src.mkdir()
    for name in ("a.pdf", "b.docx", "c.doc", "d.xlsx", "e.xls", "f.png", "g.jpg", "h.svg", "ignore.txt"):
        (src / name).write_bytes(b"x")
    found = [p.name for p in discover_documents(tmp_path)]
    assert found == ["a.pdf", "b.docx", "c.doc", "d.xlsx", "e.xls", "f.png", "g.jpg", "h.svg"]


def test_converted_pdf_path_avoids_same_stem_collision(tmp_path: Path):
    p_docx = pdf_converter.converted_pdf_path("manual.docx", tmp_path)
    p_png = pdf_converter.converted_pdf_path("manual.png", tmp_path)
    assert p_docx != p_png
    assert p_docx.name == "manual_docx.pdf"
    assert p_png.name == "manual_png.pdf"


def test_excel_multi_row_compound_header_marks_all_header_rows(tmp_path: Path):
    xlsx_path = tmp_path / "compound.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "参数"
    ws.append(["型号", "电气参数", ""])
    ws.append(["", "电压", "功率"])
    ws.merge_cells("A1:A2")
    ws.merge_cells("B1:C1")
    ws.append(["RZ-2516", "380V", "9kW"])
    wb.save(str(xlsx_path))
    wb.close()

    record, _ = parse_excel(xlsx_path, tmp_path)
    cells = {(c.row_index, c.column_index): c for c in record.tables[0].cells}
    assert cells[(0, 0)].column_header is True
    assert cells[(1, 1)].column_header is True
    assert cells[(2, 0)].column_header is False


def test_sidecar_notes_injected_during_cleaning(tmp_path: Path):
    src_dir = tmp_path / "source_documents"
    src_dir.mkdir()
    pdf_path = src_dir / "circuit.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")
    (src_dir / "circuit.notes.txt").write_text("振动刀电路：棕色线接24V正极，蓝色线接GND。", encoding="utf-8")

    rec = DocumentRecord(
        doc_id="deadbeef00000001",
        source_path=str(pdf_path),
        parser="mineru",
        pages=[PageRecord(page_number=1, page_image="")],
    )
    cleaned, _ = clean_layout_record(rec)
    assert any(b.label == "manual_notes" and "24V正极" in b.text for b in cleaned.layout_blocks)


def test_sync_active_documents_prunes_stale_disk_layouts(tmp_path: Path, monkeypatch):
    from contextlib import nullcontext
    from scripts import sync_active_documents as sync_mod
    from scripts.sync_active_documents import sync_active_documents
    from qy_rag.storage.stage_cache import file_sha256

    monkeypatch.setattr(sync_mod, "index_access", lambda *_a, **_k: nullcontext())

    src_dir = tmp_path / "source_documents"
    src_dir.mkdir()
    active_pdf = src_dir / "active.pdf"
    active_pdf.write_bytes(b"%PDF-active")
    active_id = file_sha256(active_pdf)[:16]

    for folder in ("interim", "cleaned"):
        d = tmp_path / folder
        d.mkdir()
        (d / f"{active_id}_layout.json").write_text("{}", encoding="utf-8")
        (d / "stale000000000001_layout.json").write_text("{}", encoding="utf-8")

    dry = sync_active_documents(tmp_path, apply=False, database_url=None)
    assert dry["stale_disk_ids"] == ["stale000000000001"]
    assert (tmp_path / "cleaned" / "stale000000000001_layout.json").is_file()

    applied = sync_active_documents(tmp_path, apply=True, database_url=None)
    assert applied["removed_disk_files"] == 2
    assert not (tmp_path / "cleaned" / "stale000000000001_layout.json").is_file()
    assert (tmp_path / "cleaned" / f"{active_id}_layout.json").is_file()
