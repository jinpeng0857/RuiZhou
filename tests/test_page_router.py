from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest

from qy_rag.parsing.engines import EngineRun
from qy_rag.parsing.normalize import ParserError
from qy_rag.parsing.profiles import PageProfile, TableGeometry, profile_pdf
from qy_rag.parsing.router import (
    PageDecision,
    PageRouter,
    _blocking_parser_warnings,
    _merge_records,
    _resolve_relative_assets,
    _source_alignment,
)
from qy_rag.parsing.table_assembly import rebuild_tables
from qy_rag.schemas.document import (
    DocumentRecord,
    FigureRecord,
    LayoutBlockRecord,
    PageRecord,
    TableCellRecord,
    TableRecord,
)


def _doc(pages: int = 2) -> DocumentRecord:
    return DocumentRecord(
        doc_id="doc", source_path="manual.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=n, page_image="page.png") for n in range(1, pages + 1)],
    )


def _block(block_id: str, page: int, order: int, kind: str, text: str, **extra) -> LayoutBlockRecord:
    return LayoutBlockRecord(
        block_id=block_id, page_number=page, reading_order=order, page_order=order,
        kind=kind, label=kind, text=text, **extra,
    )


def _table(table_id: str, page: int, rows: list[list[str]], bbox: list[float] | None = None) -> TableRecord:
    cells = [
        TableCellRecord(cell_id=f"{table_id}_{r}_{c}", table_id=table_id,
                        page_number=page, row_index=r, column_index=c, text=text)
        for r, row in enumerate(rows) for c, text in enumerate(row)
    ]
    return TableRecord(table_id=table_id, page_numbers=[page], num_rows=len(rows),
                       num_cols=len(rows[0]), bbox=bbox, cells=cells)


def _odl_payload() -> dict:
    return {
        "file name": "x.pdf", "number of pages": 1, "title": "Manual",
        "kids": [{"type": "page", "page number": 1, "kids": [
            {"type": "heading", "id": 1, "page number": 1, "heading level": 1, "content": "Setup"},
            {"type": "paragraph", "id": 2, "page number": 1, "content": "click settings to open the panel"},
        ]}],
    }


def _mineru_payload() -> dict:
    return {
        "schema": "docvortex.middle", "schema_version": "2.0",
        "pages": [{"page_idx": 0, "blocks": [
            {"type": "title", "index": 0, "content": [{"type": "text", "content": "Setup"}]},
            {"type": "table", "index": 1, "content": [
                {"type": "html", "content": "<table><tr><th>Field</th><th>Value</th></tr><tr><td>A</td><td>1</td></tr></table>"}
            ]},
        ]}],
    }


class _FakeEngine:
    def __init__(self, payload: dict, name: str, *, fail: bool = False):
        self.payload, self.name, self.fail = payload, name, fail

    def run(self, pdf, workspace):
        if self.fail:
            raise ParserError("engine unavailable")
        folder = Path(workspace) / self.name
        folder.mkdir(parents=True, exist_ok=True)
        raw = folder / "result.json"
        raw.write_text(json.dumps(self.payload), encoding="utf-8")
        return EngineRun(self.name, [self.name], self.payload, raw)


def _pdf(tmp_path: Path) -> Path:
    pdf = tmp_path / "manual.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 50), "Manual test")
        doc.save(pdf)
    return pdf


@pytest.mark.parametrize("mode", [None, "json_object"])
def test_cad_request_uses_json_object_only_when_configured(tmp_path, monkeypatch, mode):
    from qy_rag.parsing import vlm_cad_extractor as cad

    endpoint = {"VLM_API_URL": "https://example.test/v1", "VLM_API_KEY": "fixture-key", "VLM_MODEL_ID": "fixture-model"}
    if mode:
        endpoint["VLM_RESPONSE_FORMAT"] = mode
    calls = []
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **req: (calls.append(req), SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"title":"零件图","bom_rows":[{"part_number":"P-12","quantity":"2"}]}'
        ))]))[1]
    )))
    monkeypatch.setattr(cad, "render_cad_page_images", lambda *_a, **_kw: [("page", b"fake png")])
    result = cad.extract_cad_page_with_vlm(tmp_path / "cad.pdf", config=cad.load_vlm_config(endpoint), client=client)

    assert result.extraction.bom_rows[0].part_number == "P-12"
    if mode:
        assert calls[0]["response_format"] == {"type": mode}
    else:
        assert set(calls[0]) == {"model", "messages", "temperature"}


@pytest.mark.parametrize(("method", "signal", "error", "missing"), [
    ("get_image_info", "images", RuntimeError, "image_area_ratio"),
    ("get_drawings", "vectors", ValueError, "vector_paths"),
    ("find_tables", "tables", AttributeError, "tables_detected"),
])
def test_failed_page_detection_requires_review(tmp_path, monkeypatch, method, signal, error, missing):
    pdf = tmp_path / "two-pages.pdf"
    text = "Read this page before servicing the equipment. " * 2
    with pymupdf.open() as document:
        for _ in range(2):
            document.new_page().insert_textbox(pymupdf.Rect(25, 25, 550, 125), text)
        document.save(pdf)
    original = getattr(pymupdf.Page, method)
    monkeypatch.setattr(pymupdf.Page, method,
                        lambda page, *a, **kw: (_ for _ in ()).throw(error("fail")) if page.number == 1 else original(page, *a, **kw))
    profiles = profile_pdf(pdf)
    record = _doc(2)
    for page in record.pages:
        page.raw_text = text
        record.layout_blocks.append(_block(f"b{page.page_number}", page.page_number, 1, "paragraph", text))
    decisions = PageRouter(tmp_path).decide_pages(record, profiles)

    assert decisions[0].needs_review is False
    assert profiles[2].as_dict()[missing] is None
    assert decisions[1].needs_review is True
    assert "page_profile_detection_failed" in decisions[1].reasons
    assert decisions[1].signals["profile_detection_errors"].get(signal) == error.__name__


@pytest.mark.parametrize("endpoint", [
    "https://user:secret@gateway.test/v1",
    "https://gateway.test/v1?api_key=secret",
    "https://gateway.test/v1/fixture-key",
])
def test_vlm_endpoint_rejects_credentials_in_url(endpoint):
    from qy_rag.parsing.vlm_cad_extractor import VlmConfig

    with pytest.raises(ValueError, match="credentials") as err:
        VlmConfig(endpoint, "fixture-key", "fixture-model")
    assert "secret" not in str(err.value)


def test_decide_pages_flags_weak_scanned_and_forced():
    record = _doc(3)
    record.layout_blocks = [_block("b1", 2, 1, "paragraph", "x" * 120)]
    profiles = {
        1: PageProfile(page_number=1, text_chars=120),
        2: PageProfile(page_number=2, text_chars=120),
        3: PageProfile(page_number=3, text_chars=120, tables=[TableGeometry(3, 3, 3, [0, 0, 100, 100])]),
    }
    router = PageRouter(data_dir="data")
    decisions = {item.page_number: item for item in router.decide_pages(record, profiles)}
    assert decisions[1].engine == "mineru" and "text_layer_without_layout_blocks" in decisions[1].reasons
    assert decisions[2].engine == "opendataloader"
    assert decisions[3].engine == "mineru" and "geometric_table_without_parsed_table" in decisions[3].reasons

    scanned_profiles = {1: PageProfile(page_number=1, text_chars=0, image_area_ratio=0.9), 2: PageProfile(page_number=2, text_chars=200)}
    forced = router.decide_pages(_doc(2), scanned_profiles, force_mineru=True)
    assert all(item.engine == "mineru" and "forced_mineru" in item.reasons for item in forced)
    assert "image_only_page" in router.decide_pages(_doc(2), scanned_profiles)[0].reasons


def test_merge_records_keeps_provenance_and_renumbers():
    base = _doc(2)
    base.warnings = ["OpenDataLoader: original layout warning"]
    base.layout_blocks = [_block("h1", 1, 1, "heading", "Setup", heading_level=1),
                          _block("p1", 1, 2, "paragraph", "intro", section_id="s"),
                          _block("p2", 2, 3, "paragraph", "from odl")]
    base.tables = [_table("t_old", 2, [["H", "V"]])]
    mineru = _doc(1)
    mineru.parser = "mineru"
    mineru.warnings = ["MinerU: original OCR warning"]
    mineru.layout_blocks = [_block("m1", 1, 1, "heading", "Setup", heading_level=1),
                            _block("m2", 1, 2, "table", "", table_id="t_m"),
                            _block("m3", 1, 3, "paragraph", "from mineru")]
    mineru.tables = [_table("t_m", 1, [["Field", "Value"], ["A", "1"]])]

    merged = _merge_records(doc_id="d", pdf=Path("manual.pdf"), base=base,
                            page_records={1: mineru}, engines={1: "mineru", 2: "opendataloader"})
    assert merged.parser == "opendataloader+mineru"
    assert [b.engine for b in merged.layout_blocks] == ["mineru"] * 3 + ["opendataloader"]
    assert merged.layout_blocks[0].block_id == "d_block_00001"
    assert merged.layout_blocks[1].table_id == "d_table_0001"
    assert merged.sections[0].title == "Setup"
    assert merged.warnings == ["OpenDataLoader: original layout warning", "MinerU: original OCR warning"]


def test_cross_page_table_join_and_non_join():
    record = _doc(2)
    for page in record.pages:
        page.width, page.height = 600, 800
    first = _table("t1", 1, [["Field", "Value"], ["A", "1"]], bbox=[50, 220, 540, 760])
    second = _table("t2", 2, [["Field", "Value"], ["B", "2"]], bbox=[50, 50, 540, 300])
    for t in (first, second):
        for cell in t.cells[:2]:
            cell.column_header = True
    record.tables = [first, second]
    record.layout_blocks = [_block("b1", 1, 1, "table", "", table_id="t1"), _block("b2", 2, 2, "table", "", table_id="t2")]
    orig_ids = {c.cell_id for t in record.tables for c in t.cells}
    rebuild_tables(record)
    assert len(record.tables) == 2 and len(record.logical_tables) == 1
    assert {c.cell_id for t in record.tables for c in t.cells} == orig_ids
    assert "t2_0_0" in record.logical_tables[0].ignored_repeated_header_cell_ids

    diff = _doc(2)
    for page in diff.pages:
        page.width, page.height = 600, 800
    diff.tables = [_table("t1", 1, [["Field", "Value"]], bbox=[50, 200, 540, 760]),
                   _table("t2", 2, [["Name", "Spec"]], bbox=[50, 40, 540, 200])]
    diff.layout_blocks = [_block("b1", 1, 1, "table", "", table_id="t1"), _block("b2", 2, 2, "table", "", table_id="t2")]
    rebuild_tables(diff)
    assert len(diff.logical_tables) == 2


def test_parse_merges_engine_pages_caches_and_invalidates_on_config_change(tmp_path):
    pdf = _pdf(tmp_path)
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru"))
    first = router.parse(pdf, known_complex=True)
    assert first.parser == "mineru" and first.escalated_pages == [1] and first.cache_hit is False
    manifest = json.loads(first.manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "2.1" and manifest["routing"]["escalated_pages"] == [1]

    second = router.parse(pdf, known_complex=True)
    assert second.cache_hit is True and first.layout_path.read_bytes() == second.layout_path.read_bytes()
    assert router.parse(pdf, force_mineru=True).cache_hit is False


def test_parse_degrades_or_raises_when_mineru_fails_and_preserves_active_layout(tmp_path):
    pdf = _pdf(tmp_path)
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru", fail=True))
    res = router.parse(pdf, known_complex=True)
    assert res.parser == "opendataloader" and res.mineru_error == "ParserError"
    manifest = json.loads(res.manifest_path.read_text(encoding="utf-8"))
    assert manifest["processing_status"] == "REVIEW_REQUIRED"

    fatal = PageRouter(tmp_path / "fatal", check_pdf_geometry=False, allow_mineru_failure=False,
                       odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                       mineru_engine=_FakeEngine(_mineru_payload(), "mineru", fail=True))
    with pytest.raises(ParserError):
        fatal.parse(pdf, force_mineru=True)

    data_dir = tmp_path / "keep"
    doc_id = hashlib.sha256(pdf.read_bytes()).hexdigest()[:16]
    active = data_dir / "interim" / f"{doc_id}_layout.json"
    active.parent.mkdir(parents=True)
    active.write_bytes(b'{"doc_id":"previous-layout"}')
    broken = PageRouter(data_dir, check_pdf_geometry=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader", fail=True),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru"))
    with pytest.raises(ParserError, match="engine unavailable"):
        broken.parse(pdf)
    assert active.read_bytes() == b'{"doc_id":"previous-layout"}'


def test_parse_keeps_odl_on_mineru_text_loss_unless_forced(tmp_path):
    pdf = _pdf(tmp_path)
    odl = _odl_payload()
    odl["kids"][0]["kids"][1]["content"] = "参数配置和设备操作说明" * 18
    mineru = {"schema": "docvortex.middle", "schema_version": "2.0",
              "pages": [{"page_idx": 0, "blocks": [{"type": "text", "index": 0, "content": [{"type": "text", "content": "参数"}]}]},
                        {"page_idx": 1, "blocks": [{"type": "text", "index": 1, "content": [{"type": "text", "content": "越界"}]}]}]}
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(odl, "opendataloader"),
                        mineru_engine=_FakeEngine(mineru, "mineru"))
    res = router.parse(pdf, known_complex=True)
    assert res.parser == "opendataloader" and res.escalated_pages == []
    assert "mineru_severe_text_loss" in json.loads(res.manifest_path.read_text(encoding="utf-8"))["page_decisions"][0]["reasons"]
    assert router.parse(pdf, force_mineru=True).parser == "mineru"


def test_source_alignment_missing_steps_and_selection():
    rec = _doc(1)
    rec.pages[0].raw_text = "操作步骤\n一、检查电源\n二、检查气路\n三、恢复运行"
    rec.layout_blocks = [_block("p", 1, 0, "paragraph", "操作步骤\n二、检查气路\n三、恢复运行")]
    assert _source_alignment(rec, 1)["missing_numbered_items"] == [1]

    source = "步骤说明\n1. 检查气压。\n2. 检查气路。\n3. 检查压力表。\n4. 恢复运行。"
    odl, mineru = _doc(1), _doc(1)
    odl.pages[0].raw_text = mineru.pages[0].raw_text = source
    odl.layout_blocks = [_block("odl", 1, 0, "heading", "步骤说明")]
    mineru.layout_blocks = [_block("mineru", 1, 0, "paragraph", source)]
    dec = PageDecision(page_number=1, engine="mineru", reasons=["missing_numbered_items"],
                       signals={"source_alignment": _source_alignment(odl, 1)}, needs_review=True)
    PageRouter._select_mineru_pages([dec], odl, mineru)
    assert dec.engine == "mineru" and dec.needs_review is False

    mineru.layout_blocks = [_block("mineru", 1, 0, "heading", "步骤说明")]
    tie = PageDecision(page_number=1, engine="mineru", reasons=["missing_numbered_items"],
                       signals={"source_alignment": _source_alignment(odl, 1)}, needs_review=True)
    PageRouter._select_mineru_pages([tie], odl, mineru)
    assert tie.engine == "opendataloader" and tie.needs_review is True


def test_parser_image_paths_stay_inside_engine_output_and_blocking_warnings(tmp_path):
    parser_dir = tmp_path / "data" / "parser_runs" / "doc" / "opendataloader"
    parser_dir.mkdir(parents=True)
    outside = tmp_path / "data" / "outside.png"
    outside.write_bytes(b"outside")
    inside = parser_dir / "figure.png"
    inside.write_bytes(b"inside")
    record = _doc(1)
    record.figures = [
        FigureRecord(figure_id="out-rel", page_number=1, image_path="../../../outside.png"),
        FigureRecord(figure_id="out-abs", page_number=1, image_path=str(outside)),
        FigureRecord(figure_id="in", page_number=1, image_path="figure.png"),
    ]
    _resolve_relative_assets(record, parser_dir)
    assert record.figures[0].image_path == "" and record.figures[0].needs_review is True
    assert record.figures[1].image_path == "" and record.figures[1].needs_review is True
    assert record.figures[2].image_path == str(inside.resolve())

    warnings = [
        "Router page 3: missing_numbered_items",
        "MinerU table at page 6: cell grid unavailable; preserve raw output",
    ]
    assert _blocking_parser_warnings(warnings) == [warnings[1]]
