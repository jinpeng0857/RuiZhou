"""自动回归测试：页面级双引擎路由与失败回退。
只检查函数输出和边界条件；注释不改变任何断言或测试数据。
"""

from __future__ import annotations
import hashlib
import json
from pathlib import Path
import zipfile

import pymupdf
import pytest

from qy_rag.parsing.normalize import ParserError, normalize_opendataloader
from qy_rag.parsing.engines import EngineRun, MineruEngine
from qy_rag.parsing.profiles import PageProfile, TableGeometry, profile_pdf
from qy_rag.parsing import router as router_module
from qy_rag.parsing.router import (
    PageDecision, PageRouter, _merge_records, _page_evidence, _mineru_regression_reason,
    _resolve_relative_assets, _source_alignment, _blocking_parser_warnings,
)
from qy_rag.parsing.table_assembly import detect_table_boundaries, rebuild_tables
from qy_rag.parsing import table_assembly as table_assembly_module
from qy_rag.schemas.document import (
    CellImageRecord, DocumentRecord, FigureRecord, LayoutBlockRecord, PageRecord,
    TableCellRecord, TableRecord,
)


def _doc(pages: int = 2) -> DocumentRecord:
    """测试辅助函数：为“页面级双引擎路由与失败回退”准备模拟数据或验证条件，不参与生产运行。
    """
    return DocumentRecord(doc_id="doc", source_path="manual.pdf", parser="opendataloader",
                          pages=[PageRecord(page_number=n, page_image="page.png")
                                 for n in range(1, pages + 1)])


def _block(block_id: str, page: int, order: int, kind: str, text: str,
           **extra) -> LayoutBlockRecord:
    """测试辅助函数：为“页面级双引擎路由与失败回退”准备模拟数据或验证条件，不参与生产运行。
    """
    return LayoutBlockRecord(block_id=block_id, page_number=page, reading_order=order,
                             page_order=order, kind=kind, label=kind, text=text, **extra)


def _table(table_id: str, page: int, rows: list[list[str]],
           bbox: list[float] | None = None) -> TableRecord:
    """测试辅助函数：为“页面级双引擎路由与失败回退”准备模拟数据或验证条件，不参与生产运行。
    """
    cells = [TableCellRecord(cell_id=f"{table_id}_{r}_{c}", table_id=table_id,
                             page_number=page, row_index=r, column_index=c, text=text)
             for r, row in enumerate(rows) for c, text in enumerate(row)]
    return TableRecord(table_id=table_id, page_numbers=[page], num_rows=len(rows),
                       num_cols=len(rows[0]), bbox=bbox, cells=cells)


def _odl_payload() -> dict:
    """测试辅助函数：为“页面级双引擎路由与失败回退”准备模拟数据或验证条件，不参与生产运行。
    """
    return {"file name": "x.pdf", "number of pages": 1, "title": "Manual",
            "kids": [{"type": "page", "page number": 1, "kids": [
                {"type": "heading", "id": 1, "page number": 1, "heading level": 1,
                 "content": "Setup"},
                {"type": "paragraph", "id": 2, "page number": 1,
                 "content": "click settings to open the panel"}]}]}


def _mineru_payload() -> dict:
    """测试辅助函数：为“页面级双引擎路由与失败回退”准备模拟数据或验证条件，不参与生产运行。
    """
    return {"schema": "docvortex.middle", "schema_version": "2.0",
            "pages": [{"page_idx": 0, "blocks": [
                {"type": "title", "index": 0,
                 "content": [{"type": "text", "content": "Setup"}]},
                {"type": "table", "index": 1, "content": [
                    {"type": "html", "content": "<table><tr><th>Field</th><th>Value</th></tr>"
                                                 "<tr><td>A</td><td>1</td></tr></table>"}]}]}]}


class _FakeEngine:
    """测试辅助函数：为“页面级双引擎路由与失败回退”准备模拟数据或验证条件，不参与生产运行。
    """
    def __init__(self, payload: dict, name: str, *, fail: bool = False):
        """测试辅助函数：为“页面级双引擎路由与失败回退”准备模拟数据或验证条件，不参与生产运行。
        """
        self.payload = payload
        self.name = name
        self.fail = fail

    def run(self, pdf, workspace):
        """测试辅助对象／方法：服务于“页面级双引擎路由与失败回退”场景，仅用于自动回归验证。
        """
        if self.fail:
            raise ParserError("engine unavailable")
        folder = Path(workspace) / self.name
        folder.mkdir(parents=True, exist_ok=True)
        raw = folder / "result.json"
        raw.write_text(json.dumps(self.payload), encoding="utf-8")
        return EngineRun(self.name, [self.name], self.payload, raw)


def _pdf(tmp_path: Path) -> Path:
    """测试辅助函数：为“页面级双引擎路由与失败回退”准备模拟数据或验证条件，不参与生产运行。
    """
    pdf = tmp_path / "manual.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), "Manual test")
        doc.save(pdf)
    return pdf


def test_decide_pages_flags_only_weak_pages():
    """回归测试：检查“decide 多页 flags 仅 weak 多页”这一情形，确保页面级双引擎路由与失败回退的处理结果符合断言。
    """
    record = _doc(3)
    record.layout_blocks = [_block("b1", 2, 1, "paragraph", "x" * 120)]
    profiles = {
        1: PageProfile(page_number=1, text_chars=120),
        2: PageProfile(page_number=2, text_chars=120),
        3: PageProfile(page_number=3, text_chars=120,
                       tables=[TableGeometry(3, 3, 3, [0, 0, 100, 100])]),
    }
    decisions = {item.page_number: item for item in
                 PageRouter(data_dir="data").decide_pages(record, profiles)}
    assert decisions[1].engine == "mineru"
    assert "text_layer_without_layout_blocks" in decisions[1].reasons
    assert decisions[2].engine == "opendataloader"
    assert decisions[3].engine == "mineru"
    assert "geometric_table_without_parsed_table" in decisions[3].reasons


def test_decide_pages_marks_scanned_and_forced():
    """回归测试：检查“decide 多页 标记 scanned 与 forced”这一情形，确保页面级双引擎路由与失败回退的处理结果符合断言。
    """
    record = _doc(2)
    profiles = {1: PageProfile(page_number=1, text_chars=0, image_area_ratio=0.9),
                2: PageProfile(page_number=2, text_chars=200)}
    record.layout_blocks = [_block("b1", 2, 1, "paragraph", "y" * 200)]
    router = PageRouter(data_dir="data")
    forced = router.decide_pages(record, profiles, force_mineru=True)
    assert all(item.engine == "mineru" for item in forced)
    assert all("forced_mineru" in item.reasons for item in forced)
    scanned = router.decide_pages(record, profiles)
    assert "image_only_page" in scanned[0].reasons


def test_decide_pages_reuses_parsed_text_once_per_page(monkeypatch):
    record = _doc(3)
    body = "检查供气压力并确认设备状态。"
    for page, page_record in enumerate(record.pages, start=1):
        page_record.raw_text = body
        record.layout_blocks.append(_block(f"body-{page}", page, page, "paragraph", body))
    profiles = {page: PageProfile(page_number=page, text_chars=80)
                for page in range(1, 4)}
    parsed_pages = []
    original = router_module._page_parsed_text

    def track_page_text(record_arg, page_number, **kwargs):
        parsed_pages.append(page_number)
        return original(record_arg, page_number, **kwargs)

    monkeypatch.setattr(router_module, "_page_parsed_text", track_page_text)
    decisions = PageRouter(data_dir="data").decide_pages(record, profiles)

    assert parsed_pages == [1, 2, 3]
    assert [item.page_number for item in decisions] == [1, 2, 3]
    assert [item.signals["source_alignment"]["alignment_ratio"] for item in decisions] == [1.0] * 3


def test_merge_records_keeps_provenance_and_renumbers():
    """回归测试：检查“合并 records 保留 provenance 与 renumbers”这一情形，确保页面级双引擎路由与失败回退的处理结果符合断言。
    """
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
    assert [block.engine for block in merged.layout_blocks] == ["mineru"] * 3 + ["opendataloader"]
    assert merged.layout_blocks[0].block_id == "d_block_00001"
    assert merged.layout_blocks[0].section_id is not None
    assert merged.layout_blocks[1].table_id == "d_table_0001"
    assert merged.layout_blocks[3].section_id == merged.layout_blocks[0].section_id
    assert merged.sections[0].title == "Setup"
    assert merged.warnings == [
        "OpenDataLoader: original layout warning",
        "MinerU: original OCR warning",
    ]


def test_cross_page_table_join_preserves_physical_evidence():
    """重复表头应只合并到逻辑视图；不得删除第 2 页的表和原始 cell_id。"""
    record = _doc(2)
    for page in record.pages:
        page.width, page.height = 600, 800
    first = _table("t1", 1, [["Field", "Value"], ["A", "1"]], bbox=[50, 220, 540, 760])
    second = _table("t2", 2, [["Field", "Value"], ["B", "2"]], bbox=[50, 50, 540, 300])
    for table in (first, second):
        for cell in table.cells[:2]:
            cell.column_header = True
    record.tables = [first, second]
    record.layout_blocks = [
        _block("b1", 1, 1, "table", "", table_id="t1"),
        _block("b2", 2, 2, "table", "", table_id="t2"),
    ]
    original_cell_ids = {c.cell_id for t in record.tables for c in t.cells}
    rebuild_tables(record)
    assert len(record.tables) == 2
    assert len(record.logical_tables) == 1
    group = record.logical_tables[0]
    assert group.source_table_ids == ["t1", "t2"]
    assert {c.cell_id for t in record.tables for c in t.cells} == original_cell_ids
    assert "t2_0_0" in group.ignored_repeated_header_cell_ids
    assert {c.text for c in group.cells} >= {"A", "B", "1", "2"}


def test_cross_page_tables_with_different_headers_not_forced_to_join():
    record = _doc(2)
    for page in record.pages:
        page.width, page.height = 600, 800
    record.tables = [
        _table("t1", 1, [["Field", "Value"]], bbox=[50, 200, 540, 760]),
        _table("t2", 2, [["Name", "Spec"]], bbox=[50, 40, 540, 200]),
    ]
    record.layout_blocks = [
        _block("b1", 1, 1, "table", "", table_id="t1"),
        _block("b2", 2, 2, "table", "", table_id="t2"),
    ]
    rebuild_tables(record)
    assert len(record.tables) == 2
    assert len(record.logical_tables) == 2


def test_three_page_table_reuses_first_verified_header_candidate():
    record = _doc(3)
    for page in record.pages:
        page.width, page.height = 600, 800
    tables = [
        _table(f"t{page}", page, [["Field", "Value"], [f"A{page}", str(page)]],
               bbox=([50, 220, 540, 760] if page == 1 else
                     [50, 50, 540, 760] if page == 2 else
                     [50, 50, 540, 300]))
        for page in range(1, 4)
    ]
    tables[0].caption = tables[1].caption = tables[2].caption = "Table 1"
    for cell in tables[0].cells[:2]:
        cell.column_header = True
    record.tables = tables
    record.layout_blocks = [
        _block(f"b{page}", page, page, "table", "", table_id=f"t{page}")
        for page in range(1, 4)
    ]

    rebuild_tables(record)

    assert [boundary.decision for boundary in record.table_boundaries] == ["join", "join"]
    assert len(record.logical_tables) == 1
    assert set(record.logical_tables[0].ignored_repeated_header_cell_ids) == {
        "t2_0_0", "t2_0_1", "t3_0_0", "t3_0_1",
    }
    assert [cell.text for cell in record.logical_tables[0].cells[:2]] == ["Field", "Value"]


def test_table_boundary_detection_reuses_physical_row_candidates(monkeypatch):
    record = _doc(2)
    for page in record.pages:
        page.width, page.height = 600, 800
    first = _table("t1", 1, [["Field", "Value"], ["A", "1"]],
                   bbox=[50, 220, 540, 760])
    second = _table("t2", 2, [["Field", "Value"], ["B", "2"]],
                    bbox=[50, 50, 540, 300])
    for table in (first, second):
        for cell in table.cells[:2]:
            cell.column_header = True
    record.tables = [first, second]
    record.layout_blocks = [
        _block("b1", 1, 1, "table", "", table_id="t1"),
        _block("b2", 2, 2, "table", "", table_id="t2"),
    ]
    original_row_builder = table_assembly_module._table_rows
    row_builds = []

    def count_row_builds(table):
        row_builds.append(table.table_id)
        return original_row_builder(table)

    monkeypatch.setattr(table_assembly_module, "_table_rows", count_row_builds)
    boundary, = detect_table_boundaries(record)

    assert row_builds == ["t1", "t2"]
    assert (boundary.previous_table_id, boundary.next_table_id) == ("t1", "t2")
    assert (boundary.decision, boundary.reason) == ("join", "identical_repeated_headers")
    assert (boundary.row_decision, boundary.row_reason) == ("review", "possible_split_row")
    assert [[cell.row_index for cell in table.cells] for table in record.tables] == [
        [0, 0, 1, 1], [0, 0, 1, 1],
    ]


def test_parse_merges_engine_pages_and_writes_manifest(tmp_path):
    """回归测试：检查“解析 merges engine 多页 与 writes manifest”这一情形，确保页面级双引擎路由与失败回退的处理结果符合断言。
    """
    pdf = _pdf(tmp_path)
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru"))
    result = router.parse(pdf, known_complex=True)
    assert result.parser == "mineru"  # the only page actually selected MinerU
    assert result.escalated_pages == [1]
    record = json.loads(result.layout_path.read_text(encoding="utf-8"))
    assert record["parser"] == "mineru"
    assert {block["engine"] for block in record["layout_blocks"]} == {"mineru"}
    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "2.1"
    assert manifest["routing"]["escalated_pages"] == [1]
    assert manifest["page_decisions"][0]["engine"] == "mineru"


def test_parse_reuses_artifacts_for_same_pdf_and_configuration(tmp_path):
    pdf = _pdf(tmp_path)
    odl = _FakeEngine(_odl_payload(), "opendataloader")
    mineru = _FakeEngine(_mineru_payload(), "mineru")
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=odl, mineru_engine=mineru)

    first = router.parse(pdf, known_complex=True)
    second = router.parse(pdf, known_complex=True)

    assert first.cache_hit is False
    assert second.cache_hit is True
    assert first.layout_path.read_bytes() == second.layout_path.read_bytes()


def test_parse_reuses_source_pdf_hash_for_fingerprint(tmp_path, monkeypatch):
    import qy_rag.parsing.router as router_module
    import qy_rag.storage.stage_cache as stage_cache

    pdf = _pdf(tmp_path)
    hash_calls = 0
    original_hash = stage_cache.file_sha256
    source_sha256 = original_hash(pdf)

    def count_source_hash(path):
        nonlocal hash_calls
        if Path(path).resolve() == pdf.resolve():
            hash_calls += 1
        return original_hash(path)

    monkeypatch.setattr(router_module, "file_sha256", count_source_hash)
    monkeypatch.setattr(stage_cache, "file_sha256", count_source_hash)
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru"))

    first = router.parse(pdf, known_complex=True)
    second = router.parse(pdf, known_complex=True, source_sha256=source_sha256)

    assert first.doc_id == source_sha256[:16]
    assert second.cache_hit is True
    assert hash_calls == 1


def test_parse_rebuilds_when_page_figure_or_cell_image_changes(tmp_path, monkeypatch):
    from qy_rag.storage.json_store import save_record

    pdf = _pdf(tmp_path)
    data_dir = tmp_path / "data"
    router = PageRouter(data_dir, check_pdf_geometry=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru"))
    original_save = router._save_selected_record
    assets = {
        "page": data_dir / "assets" / "page.png",
        "figure": data_dir / "assets" / "figure.png",
        "cell": data_dir / "assets" / "cell.png",
    }

    def save_record_with_assets(source_pdf, doc_id, active, route):
        record, joined, escalated = original_save(source_pdf, doc_id, active, route)
        for index, path in enumerate(assets.values()):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"asset-{index}".encode())
        record.pages[0].page_image = str(assets["page"])
        record.figures = [FigureRecord(
            figure_id="figure-1", page_number=1, image_path=str(assets["figure"]))]
        record.tables = [TableRecord(
            table_id="table-1", page_numbers=[1], num_rows=1, num_cols=1,
            cells=[TableCellRecord(
                cell_id="cell-1", table_id="table-1", row_index=0, column_index=0,
                images=[CellImageRecord(source_ref="cell-image", image_path=str(assets["cell"]))])])]
        save_record(record, active)
        return record, joined, escalated

    monkeypatch.setattr(router, "_save_selected_record", save_record_with_assets)
    assert router.parse(pdf).cache_hit is False

    for path in assets.values():
        path.write_bytes(path.read_bytes() + b"-changed")
        assert router.parse(pdf).cache_hit is False

    assert router.parse(pdf).cache_hit is True


def test_parse_rebuilds_artifacts_when_routing_configuration_changes(tmp_path):
    pdf = _pdf(tmp_path)
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru"))
    router.parse(pdf, known_complex=True)

    result = router.parse(pdf, force_mineru=True)

    assert result.cache_hit is False


def test_cached_parse_asset_paths_resolve_under_data_dir(tmp_path):
    data_dir = tmp_path / "data"
    asset = data_dir / "assets" / "page.png"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"page image")
    router = PageRouter(data_dir)

    assert router._cached_asset_path("assets/page.png") == asset


def test_parser_manifest_keeps_only_unresolved_warnings_as_blocking():
    warnings = [
        "Router page 3: missing_numbered_items, mineru_more_source_aligned",
        "Router: joined cross-page table t1 pages [6, 7]",
        "Page 1: verified font-specific glyph mapping {'U+F001': 'A'}",
        "MinerU table at page 6: cell grid unavailable; preserve raw output",
    ]

    assert _blocking_parser_warnings(warnings) == [
        "MinerU table at page 6: cell grid unavailable; preserve raw output",
    ]


def test_parse_degrades_when_mineru_fails(tmp_path):
    """回归测试：检查“解析 degrades when MinerU fails”这一情形，确保页面级双引擎路由与失败回退的处理结果符合断言。
    """
    pdf = _pdf(tmp_path)
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru", fail=True))
    result = router.parse(pdf, known_complex=True)
    assert result.parser == "opendataloader"
    assert result.mineru_error == "ParserError"
    record = json.loads(result.layout_path.read_text(encoding="utf-8"))
    assert any("MinerU failed" in warning for warning in record["warnings"])
    assert {block["engine"] for block in record["layout_blocks"]} == {"opendataloader"}
    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "2.1"
    assert manifest["processing_status"] == "REVIEW_REQUIRED"
    assert manifest["page_decisions"][0]["status"] == "REVIEW_REQUIRED"
    assert manifest["page_decisions"][0]["needs_review"] is True


def test_failed_reparse_keeps_previous_active_layout(tmp_path):
    pdf = _pdf(tmp_path)
    data_dir = tmp_path / "data"
    doc_id = hashlib.sha256(pdf.read_bytes()).hexdigest()[:16]
    active = data_dir / "interim" / f"{doc_id}_layout.json"
    active.parent.mkdir(parents=True)
    previous_layout = b'{"doc_id":"previous-layout"}'
    active.write_bytes(previous_layout)
    router = PageRouter(
        data_dir, check_pdf_geometry=False,
        odl_engine=_FakeEngine(_odl_payload(), "opendataloader", fail=True),
        mineru_engine=_FakeEngine(_mineru_payload(), "mineru"),
    )

    with pytest.raises(ParserError, match="engine unavailable"):
        router.parse(pdf)

    assert active.read_bytes() == previous_layout


def test_parse_degrades_when_mineru_archive_is_corrupt(tmp_path):
    pdf = _pdf(tmp_path)

    def write_corrupt_archive(command, *, env, timeout):
        Path(command[4]).write_bytes(b"not a zip archive")

    router = PageRouter(
        tmp_path / "data", check_pdf_geometry=False,
        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
        mineru_engine=MineruEngine(runner=write_corrupt_archive),
    )

    result = router.parse(pdf, known_complex=True)

    assert result.parser == "opendataloader"
    assert result.mineru_error == "ParserError"
    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["page_decisions"][0]["status"] == "REVIEW_REQUIRED"


def test_parse_raises_when_mineru_failure_is_fatal(tmp_path):
    """回归测试：检查“解析 raises when MinerU 失败 is fatal”这一情形，确保页面级双引擎路由与失败回退的处理结果符合断言。
    """
    pdf = _pdf(tmp_path)
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        allow_mineru_failure=False,
                        odl_engine=_FakeEngine(_odl_payload(), "opendataloader"),
                        mineru_engine=_FakeEngine(_mineru_payload(), "mineru", fail=True))
    with pytest.raises(ParserError):
        router.parse(pdf, force_mineru=True)


def test_parse_keeps_odl_when_mineru_severely_loses_text(tmp_path):
    """实际路由不应把能读 200 字的 ODL 页面换成只识别 2 字的 MinerU。"""
    pdf = _pdf(tmp_path)
    odl = _odl_payload()
    odl["kids"][0]["kids"][1]["content"] = "参数配置和设备操作说明" * 18
    mineru = {"schema": "docvortex.middle", "schema_version": "2.0",
              "pages": [{"page_idx": 0, "blocks": [{"type": "text", "index": 0,
                                                  "content": [{"type": "text", "content": "参数"}]}]},
                        {"page_idx": 1, "blocks": [{"type": "text", "index": 1,
                                                    "content": [{"type": "text", "content": "越界"}]}]}]}
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(odl, "opendataloader"),
                        mineru_engine=_FakeEngine(mineru, "mineru"))
    result = router.parse(pdf, known_complex=True)
    assert result.parser == "opendataloader"
    assert result.escalated_pages == []
    layout = json.loads(result.layout_path.read_text(encoding="utf-8"))
    assert "MinerU invalid page 2" in layout["warnings"]
    details = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert "mineru_severe_text_loss" in details["page_decisions"][0]["reasons"]
    assert details["page_decisions"][0]["signals"]["mineru_evidence"]["text_chars"] < 10


def test_real_gugao_page_three_flags_missing_numbered_body(tmp_path):
    """真实固高 P03 的 ODL 输出漏掉投影异常四条步骤，必须触发候选解析。"""
    root = Path(__file__).resolve().parents[1]
    pdf_path = root / "data/source_documents/固高常见问题解析.pdf"
    layout_path = root / "data/parser_runs/417ac9b898fe7e2f/opendataloader/固高常见问题解析.json"
    assert hashlib.sha256(pdf_path.read_bytes()).hexdigest() == (
        "417ac9b898fe7e2f1214c732dd115d85e423e3dc6083608b33a5e752a75adebe"
    )
    record = normalize_opendataloader(
        json.loads(layout_path.read_bytes()), pdf_path, tmp_path, "417ac9b898fe7e2f",
    )
    profiles = profile_pdf(pdf_path, detect_tables=False, page_numbers={3})
    decision = next(
        item for item in PageRouter(data_dir=root / "data").decide_pages(record, profiles)
        if item.page_number == 3
    )

    assert decision.engine == "mineru"
    assert "missing_numbered_items" in decision.reasons
    assert decision.signals["missing_numbered_items"] == [1, 2, 3, 4]


def test_source_alignment_detects_missing_step_after_nfkc_expansion():
    record = _doc(1)
    record.pages[0].raw_text = "\ufb03" * 10 + "\n1. A\n2. second step\n3. third step"
    record.layout_blocks = [
        _block("parsed", 1, 0, "paragraph",
               "ffi" * 10 + "\n2. second step\n3. third step")
    ]

    alignment = _source_alignment(record, 1)

    assert alignment["missing_numbered_items"] == [1]


def test_source_alignment_detects_missing_chinese_numbered_step():
    record = _doc(1)
    record.pages[0].raw_text = "操作步骤\n一、检查电源\n二、检查气路\n三、恢复运行"
    record.layout_blocks = [
        _block("parsed", 1, 0, "paragraph", "操作步骤\n二、检查气路\n三、恢复运行")
    ]

    alignment = _source_alignment(record, 1)

    assert alignment["missing_numbered_items"] == [1]


def test_parser_image_paths_must_stay_inside_engine_output(tmp_path):
    parser_dir = tmp_path / "data" / "parser_runs" / "doc" / "opendataloader"
    parser_dir.mkdir(parents=True)
    outside_image = tmp_path / "data" / "outside.png"
    outside_image.write_bytes(b"outside")
    inside_image = parser_dir / "figure.png"
    inside_image.write_bytes(b"inside")
    record = _doc(1)
    record.figures = [
        FigureRecord(figure_id="outside-relative", page_number=1,
                     image_path="../../../outside.png"),
        FigureRecord(figure_id="outside-absolute", page_number=1,
                     image_path=str(outside_image)),
        FigureRecord(figure_id="inside", page_number=1, image_path="figure.png"),
    ]

    _resolve_relative_assets(record, parser_dir)

    assert record.figures[0].image_path == ""
    assert record.figures[0].needs_review is True
    assert record.figures[1].image_path == ""
    assert record.figures[1].needs_review is True
    assert record.figures[2].image_path == str(inside_image.resolve())
    assert sum("escaped parser output" in warning for warning in record.warnings) == 2


def test_source_alignment_selects_clearly_more_complete_mineru_candidate():
    source = "步骤说明\n1. 检查气压。\n2. 检查气路。\n3. 检查压力表。\n4. 恢复运行。"
    odl = _doc(1)
    odl.pages[0].raw_text = source
    odl.layout_blocks = [_block("odl", 1, 0, "heading", "步骤说明")]
    mineru = _doc(1)
    mineru.pages[0].raw_text = source
    mineru.layout_blocks = [_block("mineru", 1, 0, "paragraph", source)]
    decision = PageDecision(
        page_number=1, engine="mineru", reasons=["missing_numbered_items"],
        signals={"source_alignment": _source_alignment(odl, 1)}, needs_review=True)

    PageRouter._select_legacy_mineru_pages([decision], odl, mineru)

    assert decision.engine == "mineru"
    assert decision.signals["selection_verdict"] == "mineru"
    assert decision.needs_review is False


def test_source_alignment_tie_keeps_odl_and_marks_page_for_review():
    source = "步骤说明\n1. 检查气压。\n2. 检查气路。\n3. 检查压力表。\n4. 恢复运行。"
    odl = _doc(1)
    odl.pages[0].raw_text = source
    odl.layout_blocks = [_block("odl", 1, 0, "heading", "步骤说明")]
    mineru = _doc(1)
    mineru.pages[0].raw_text = source
    mineru.layout_blocks = [_block("mineru", 1, 0, "heading", "步骤说明")]
    decision = PageDecision(
        page_number=1, engine="mineru", reasons=["missing_numbered_items"],
        signals={"source_alignment": _source_alignment(odl, 1)}, needs_review=True)

    PageRouter._select_legacy_mineru_pages([decision], odl, mineru)

    assert decision.engine == "opendataloader"
    assert "source_alignment_inconclusive_kept_opendataloader" in decision.reasons
    assert decision.needs_review is True


def test_table_triggered_candidate_tie_is_marked_for_review():
    source = "本页是一段没有漏项的简短说明。"
    odl = _doc(1)
    odl.pages[0].raw_text = source
    odl.layout_blocks = [_block("odl", 1, 0, "paragraph", source)]
    mineru = _doc(1)
    mineru.pages[0].raw_text = source
    mineru.layout_blocks = [_block("mineru", 1, 0, "paragraph", source)]
    decision = PageDecision(
        page_number=1, engine="mineru", reasons=["potential_cross_page_table"],
        signals={"source_alignment": _source_alignment(odl, 1)})

    PageRouter._select_legacy_mineru_pages([decision], odl, mineru)

    assert decision.engine == "mineru"
    assert "parser_completeness_inconclusive" in decision.reasons
    assert decision.needs_review is True


def test_force_mineru_still_obeys_explicit_user_choice(tmp_path):
    """显式 --force-mineru 应优先于自动保底规则。"""
    pdf = _pdf(tmp_path)
    odl = _odl_payload()
    odl["kids"][0]["kids"][1]["content"] = "长期描述" * 50
    mineru = {"schema": "docvortex.middle", "schema_version": "2.0",
              "pages": [{"page_idx": 0, "blocks": [{"type": "text", "index": 0,
                                                  "content": [{"type": "text", "content": "短"}]}]}]}
    router = PageRouter(tmp_path / "data", check_pdf_geometry=False,
                        odl_engine=_FakeEngine(odl, "opendataloader"),
                        mineru_engine=_FakeEngine(mineru, "mineru"))
    assert router.parse(pdf, force_mineru=True).parser == "mineru"
