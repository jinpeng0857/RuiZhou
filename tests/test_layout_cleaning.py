"""清洗与来源回溯的回归测试。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import pymupdf

import qy_rag.ingestion.layout_cleaning as cleaning_module
from qy_rag.ingestion.layout_cleaning import (
    CleaningOptions, ReviewedTableCellCorrection, _bbox_in_points,
    clean_layout_record, normalize_text,
)
from qy_rag.schemas.document import (
    DocumentRecord, FigureRecord, LayoutBlockRecord, LogicalTableCellRecord, LogicalTableRecord,
    PageRecord, SectionRecord, TableCellRecord, TableRecord,
)


def _make_document():
    pages = [PageRecord(page_number=n, width=600, height=800, page_image=f"p{n}.png",
                        clean_text="原始页码和页眉") for n in (1, 2, 3, 4)]
    blocks = []
    order = 0
    for n in range(1, 5):
        for kind, text, bbox in [
            ("paragraph", "设备维护手册", [45, 15, 200, 30]),
            ("paragraph", f"第 {n} 页 / 4", [440, 760, 530, 780]),
            ("paragraph", "②⑤③④⑧   35 μm\u00a0\u200b", [45, 350, 400, 390]),
            ("paragraph", "重复但这是正文", [45, 420, 400, 440]),
        ]:
            order += 1
            blocks.append(LayoutBlockRecord(block_id=f"b{order}", page_number=n,
                                            reading_order=order, page_order=order,
                                            kind=kind, label=kind, text=text, bbox=bbox))
        pages[n-1].block_ids = [b.block_id for b in blocks if b.page_number == n]
    # 物理单元格不能被覆盖；逻辑单元格用标准化后的检索内容。
    table = TableRecord(table_id="table1", page_numbers=[1], num_rows=1, num_cols=1,
                        cells=[TableCellRecord(cell_id="c1", table_id="table1", page_number=1,
                                               row_index=0, column_index=0, text="  固高  \t 35 μm ")])
    logical = LogicalTableRecord(logical_table_id="lt1", source_table_ids=["table1"],
                                 page_numbers=[1], num_cols=1,
                                 cells=[LogicalTableCellRecord(logical_cell_id="lc1", row_index=0,
                                                               column_index=0, text="  固高  \t 35 μm ",
                                                               source_cell_ids=["c1"], page_numbers=[1])])
    return DocumentRecord(doc_id="testdoc", source_path="test.pdf", parser="opendataloader", pages=pages,
                          layout_blocks=blocks, tables=[table], logical_tables=[logical])


def test_reviewed_table_cell_correction_updates_retrieval_views_and_keeps_raw_text(tmp_path):
    pdf_path = tmp_path / "reviewed.pdf"
    source_pdf = pymupdf.open()
    source_pdf.new_page()
    source_pdf.save(pdf_path)
    source_pdf.close()
    pdf_sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    document = _make_document()
    cell = document.tables[0].cells[0]
    cell.text = "OCR duplicate"
    document.logical_tables[0].cells[0].text = "OCR duplicate"
    correction = ReviewedTableCellCorrection(
        doc_id="testdoc", source_pdf_sha256=pdf_sha256, page_number=1,
        cell_id="c1", expected_text="OCR duplicate", corrected_text="reviewed value",
        evidence="人工核对源 PDF 第 1 页表格。",
    )

    cleaned, report = clean_layout_record(
        document,
        options=CleaningOptions(manual_table_cell_corrections=[correction]),
        source_pdf=pdf_path,
    )

    corrected_cell = cleaned.tables[0].cells[0]
    assert corrected_cell.text == "OCR duplicate"
    assert corrected_cell.normalized_text == "reviewed value"
    assert cleaned.logical_tables[0].cells[0].text == "reviewed value"
    audit = next(item for item in report.changed_text
                 if item["source_type"] == "reviewed_table_cell_correction")
    assert audit["source_id"] == "c1"
    assert audit["source_pdf_sha256"] == pdf_sha256
    assert audit["evidence"] == correction.evidence


def test_reviewed_table_cell_correction_fails_closed_on_source_hash_mismatch(tmp_path):
    pdf_path = tmp_path / "reviewed.pdf"
    pdf_path.write_bytes(b"different source PDF")
    correction = ReviewedTableCellCorrection(
        doc_id="testdoc", source_pdf_sha256="0" * 64, page_number=1,
        cell_id="c1", expected_text="OCR duplicate", corrected_text="reviewed value",
        evidence="人工核对源 PDF 第 1 页表格。",
    )

    with pytest.raises(ValueError, match="来源 PDF 摘要不匹配"):
        clean_layout_record(
            _make_document(),
            options=CleaningOptions(manual_table_cell_corrections=[correction]),
            source_pdf=pdf_path,
        )


def test_repeated_headers_footers_removed_but_body_and_circle_digits_kept():
    original = _make_document()
    result, audit = clean_layout_record(original, options=CleaningOptions())
    assert len(audit.removed_blocks) == 4
    assert all("设备维护手册" in p.clean_text for p in result.pages)
    assert all("第 " not in p.clean_text for p in result.pages)
    assert sum(b.text == "重复但这是正文" for b in result.layout_blocks) == 4
    assert len(getattr(audit, "review_candidates", [])) == 4
    assert "②⑤③④⑧ 35 μm" in next(
        block.text for block in result.layout_blocks if "②⑤③④⑧" in block.text)
    assert original.layout_blocks[0].text == "设备维护手册"  # 原 interim 对象不被修改
    assert result.tables[0].cells[0].text == "  固高  \t 35 μm "
    assert result.tables[0].cells[0].normalized_text == "固高 35 μm"
    assert (result.tables[0].cells[0].cell_id,
            result.tables[0].cells[0].row_index,
            result.tables[0].cells[0].column_index) == ("c1", 0, 0)
    assert result.logical_tables[0].cells[0].text == "固高 35 μm"
    assert result.logical_tables[0].cells[0].source_cell_ids == ["c1"]
    assert all(p.block_ids == [b.block_id for b in result.layout_blocks
                               if b.page_number == p.page_number] for p in result.pages)


def test_page_edge_candidates_are_compared_within_matching_groups(monkeypatch):
    document = _make_document()
    compared_group_sizes = []
    original = cleaning_module._aligned_neighbor_pages

    def track_group(candidate, candidates, options):
        compared_group_sizes.append(len(candidates))
        return original(candidate, candidates, options)

    monkeypatch.setattr(cleaning_module, "_aligned_neighbor_pages", track_group)
    removed, reviewed = cleaning_module._detect_repeated_furniture(
        document, CleaningOptions())

    assert compared_group_sizes == [4] * 8
    assert len(removed) == 4
    assert len(reviewed) == 4


def test_physical_table_retrieval_text_is_derived_from_raw_cell_text():
    document = _make_document()
    cell = document.tables[0].cells[0]
    cell.text = "工作气压不得低于 0.5 MPa"
    cell.normalized_text = "工作气压低于 0.4 kPa"
    original_text = cell.text

    cleaned, report = clean_layout_record(document)

    cleaned_cell = cleaned.tables[0].cells[0]
    assert cleaned_cell.text == original_text
    assert cleaned_cell.normalized_text == original_text
    assert (cleaned_cell.cell_id, cleaned_cell.row_index, cleaned_cell.column_index) == (
        cell.cell_id, cell.row_index, cell.column_index,
    )
    assert any(item["source_id"] == cell.cell_id for item in report.changed_text)
    assert any(
        item["source_type"] == "table_cell_existing_normalized_text"
        and item["before"] == "工作气压低于 0.4 kPa"
        and item["after"] == original_text
        for item in report.changed_text
    )
    candidate = next(item for item in report.review_candidates
                     if item.get("source_id") == cell.cell_id)
    assert candidate["candidate_type"] == "critical_content_change"
    assert candidate["changed_categories"] == ["negation", "numeric_value", "unit"]


def test_normalize_whitespace_mojibake_and_dont_invent_unknown_chars():
    text, issues = normalize_text("  ①②  35\u00a0 μm\t\n\n\n\ufffd\uf081  ")
    assert text == "①② 35 μm\n\n\ufffd\uf081"
    assert "unresolved_replacement_character" in issues
    assert "unresolved_private_use_character" in issues
    fixed, _ = normalize_text("Ã©")
    assert fixed == "é"


def test_furniture_requires_page_edge_and_repetition():
    doc = _make_document()
    # 把重复页眉挪入中部，此时只能删除页脚。
    for block in doc.layout_blocks:
        if block.text == "设备维护手册":
            block.bbox = [45, 220, 200, 245]
    result, report = clean_layout_record(doc, options=CleaningOptions())
    assert len(report.removed_blocks) == 4
    assert "设备维护手册" in result.pages[0].clean_text


def test_single_page_no_repeat_deletion():
    doc = _make_document()
    doc.pages = doc.pages[:1]
    doc.layout_blocks = [b for b in doc.layout_blocks if b.page_number == 1]
    result, report = clean_layout_record(doc, options=CleaningOptions())
    assert not report.removed_blocks
    assert "设备维护手册" in result.reading_text


def test_normalized_mineru_coords_correctly_scaled():
    assert _bbox_in_points([.1, .916, .3, .927], 600, 800) == [60, 732.8000000000001, 180, 741.6]


def test_default_cleaning_preserves_parser_order():
    """清洗默认沿用解析器顺序，并生成当前审计格式。"""
    doc = _make_document()
    original_ids = [b.block_id for b in doc.layout_blocks if '页 /' not in b.text]
    clean, report = clean_layout_record(doc)
    assert [b.block_id for b in clean.layout_blocks] == original_ids
    assert report.schema_version == '1.5'
    assert len(report.removed_blocks) == 4
    assert len(getattr(report, "review_candidates", [])) == 4
    # 不能覆盖用户原始记录中的文字，也不能清空旧 record 的页面列表。
    assert len(doc.layout_blocks) == 16
    assert doc.pages[0].block_ids == ['b1','b2','b3','b4']


def test_parser_order_does_not_sort_by_bbox():
    """双栏或混排时不能按 y 坐标进行推断：保留解析器已经给出的次序。"""
    doc = _make_document()
    doc.pages = doc.pages[:1]
    doc.layout_blocks = [
        LayoutBlockRecord(block_id='left', page_number=1, reading_order=1, page_order=1,
                          kind='paragraph', label='paragraph', text='先读左栏', bbox=[20,300,190,360]),
        LayoutBlockRecord(block_id='right', page_number=1, reading_order=2, page_order=2,
                          kind='paragraph', label='paragraph', text='再读右栏', bbox=[400,50,550,110]),
    ]
    doc.pages[0].block_ids = ['left','right']
    clean, report = clean_layout_record(doc)
    assert [b.block_id for b in clean.layout_blocks] == ['left','right']
    assert clean.pages[0].block_ids == ['left','right']
    assert clean.reading_text.index('先读左栏') < clean.reading_text.index('再读右栏')


def test_suspected_unknown_glyph_is_reported_not_deleted():
    doc = _make_document()
    doc.layout_blocks[2].text = "圈号② 未知\ue222 标记�"
    cleaned, report = clean_layout_record(doc, options=CleaningOptions())
    glyph_block = next(block for block in cleaned.layout_blocks if "圈号②" in block.text)
    assert "\ue222" in glyph_block.text
    codes = {v["code"] for v in report.anomalies}
    assert "unresolved_private_use_character" in codes
    assert "unresolved_replacement_character" in codes


def test_ingestion_prefers_current_cleaned_layout_and_rejects_stale_report(tmp_path, monkeypatch):
    """只有当前版本且哈希匹配的 cleaned 布局可进入严格分块。"""
    import json
    import os
    from qy_rag.ingestion import pipeline
    interim = tmp_path / 'interim'
    cleaned = tmp_path / 'cleaned'
    interim.mkdir(); cleaned.mkdir()
    original = interim / 'abc_layout.json'
    final = cleaned / 'abc_layout.json'
    audit = cleaned / 'abc_clean_report.json'
    original.write_text(json.dumps({'doc_id': 'abc', 'source_path': 'abc.pdf', 'parser': 'opendataloader'}), encoding='utf8')
    final.write_text(json.dumps({'doc_id': 'abc', 'source_path': 'abc.pdf', 'parser': 'opendataloader'}), encoding='utf8')
    os.utime(original, ns=(1_000_000_000, 1_000_000_000))
    os.utime(final, ns=(2_000_000_000, 2_000_000_000))
    audit.write_text(json.dumps({'schema_version': '1.5', 'source_parser': 'opendataloader', 'source_layout_sha256': pipeline.file_sha256(original), 'cleaned_layout_sha256': pipeline.file_sha256(final), 'config_sha256': 'fixture-config'}), encoding='utf8')
    loaded = []
    from qy_rag.ingestion.assets import AssetBundle
    monkeypatch.setattr(pipeline, 'load_documents_with_assets',
                        lambda path, **kwargs: (loaded.append(path) or [], AssetBundle()))
    monkeypatch.setattr(pipeline, 'split_documents', lambda docs, **kwargs: pipeline.DocumentBundle([], []))
    result = pipeline.run_ingestion(data_dir=tmp_path, require_cleaned=True)
    assert result['documents'] == 1
    assert loaded == [final]
    audit.write_text(json.dumps({'schema_version': '1.5', 'source_parser': 'opendataloader', 'source_layout_sha256': pipeline.file_sha256(original), 'cleaned_layout_sha256': pipeline.file_sha256(final), 'config_sha256': 'fixture-config'}), encoding='utf8')
    loaded.clear()
    assert pipeline.run_ingestion(data_dir=tmp_path, require_cleaned=True)['chunk_recomputations'] == 1
    assert loaded == [final]
    audit.write_text(json.dumps({'schema_version': '1.1'}), encoding='utf8')
    with pytest.raises(ValueError, match='来源审计'):
        pipeline.run_ingestion(data_dir=tmp_path, require_cleaned=True)
    loaded.clear()
    with pytest.warns(UserWarning, match='清洗来源审计'):
        pipeline.run_ingestion(data_dir=tmp_path)
    assert loaded == [original]
    audit.unlink()
    with pytest.raises(ValueError, match='审计'):
        pipeline.run_ingestion(data_dir=tmp_path, require_cleaned=True)
    audit.write_text(json.dumps({'schema_version': '1.3', 'source_parser': 'opendataloader', 'source_layout_sha256': pipeline.file_sha256(original), 'cleaned_layout_sha256': pipeline.file_sha256(final)}), encoding='utf8')
    os.utime(original, ns=(3_000_000_000, 3_000_000_000))
    with pytest.raises(ValueError, match='清洗文件或来源审计过期'):
        pipeline.run_ingestion(data_dir=tmp_path, require_cleaned=True)


def test_chunk_cache_fingerprint_includes_parser_manifest(tmp_path):
    from qy_rag.ingestion.pipeline import _chunk_stage_fingerprint

    layout = tmp_path / "cleaned" / "doc001_layout.json"
    layout.parent.mkdir(parents=True)
    layout.write_text(json.dumps({"doc_id": "doc001", "source_path": "missing.pdf",
                                 "parser": "opendataloader"}), encoding="utf-8")
    manifest = tmp_path / "parser_runs" / "doc001" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"parser_versions": {"opendataloader": "1.0"}}), encoding="utf-8")

    first = _chunk_stage_fingerprint(layout, tmp_path, json.loads(layout.read_text()),
                                     tmp_path / "missing-model", {})
    manifest.write_text(json.dumps({"parser_versions": {"opendataloader": "2.0"}}),
                        encoding="utf-8")
    second = _chunk_stage_fingerprint(layout, tmp_path, json.loads(layout.read_text()),
                                      tmp_path / "missing-model", {})

    assert first != second


def test_repeat_top_heading_not_deleted_even_if_identical():
    doc = _make_document()
    for block in doc.layout_blocks:
        if block.text == '设备维护手册':
            block.kind = 'heading'
            block.label = 'page_header'
    cleaned, report = clean_layout_record(doc, options=CleaningOptions())
    assert sum(block.text == '设备维护手册' for block in cleaned.layout_blocks) == 4
    assert len(report.removed_blocks) == 4  # 只清理页脚


def test_repeated_edge_paragraph_is_reviewed_and_numbered_items_are_kept():
    doc = _make_document()
    for page in doc.pages:
        body = LayoutBlockRecord(
            block_id=f"edge_body_{page.page_number}", page_number=page.page_number,
            reading_order=100 + page.page_number * 2, page_order=5,
            kind="paragraph", label="paragraph", text="检查气压后恢复运行",
            bbox=[250, 15, 390, 30],
        )
        step = LayoutBlockRecord(
            block_id=f"edge_step_{page.page_number}", page_number=page.page_number,
            reading_order=101 + page.page_number * 2, page_order=6,
            kind="list_item", label="list_item", text="1. 检查气压",
            bbox=[250, 35, 390, 50],
        )
        doc.layout_blocks.extend((body, step))

    cleaned, report = clean_layout_record(doc)
    retained_ids = {block.block_id for block in cleaned.layout_blocks}
    reviewed_ids = {item.get("block_id") for item in report.review_candidates}
    removed_ids = {item["block_id"] for item in report.removed_blocks}
    assert all(item["reason"] and item["block_id"] for item in report.removed_blocks)

    assert {f"edge_body_{page.page_number}" for page in doc.pages} <= retained_ids
    assert {f"edge_step_{page.page_number}" for page in doc.pages} <= retained_ids
    assert {f"edge_body_{page.page_number}" for page in doc.pages} <= reviewed_ids
    assert not ({f"edge_body_{page.page_number}" for page in doc.pages} & removed_ids)
    assert not ({f"edge_step_{page.page_number}" for page in doc.pages} & removed_ids)


def test_critical_token_change_keeps_source_text_and_requests_review(monkeypatch):
    source_text = "工作气压不得低于 0.5 MPa；故障码 Err17。"
    document = _make_document()
    document.pages = document.pages[:1]
    document.layout_blocks = [LayoutBlockRecord(
        block_id="critical", page_number=1, reading_order=1, page_order=1,
        kind="paragraph", label="paragraph", text=source_text,
    )]

    def unsafe_normalizer(value):
        changed = value.replace("不得", "").replace("0.5", "0.4")
        changed = changed.replace("MPa", "kPa").replace("Err17", "Err18")
        return changed, ["repaired_mojibake"]

    monkeypatch.setattr(cleaning_module, "normalize_text", unsafe_normalizer)
    cleaned, report = clean_layout_record(document)
    retained = next(block for block in cleaned.layout_blocks if block.block_id == "critical")
    candidate = next(item for item in report.review_candidates
                     if item.get("candidate_type") == "critical_content_change")

    assert retained.text == source_text
    assert candidate["source_id"] == "critical"
    assert candidate["changed_categories"] == ["fault_code", "negation", "numeric_value", "unit"]
    assert candidate["proposed_after"] == "工作气压低于 0.4 kPa；故障码 Err18。"
    assert any(item["code"] == "critical_content_changed" for item in report.anomalies)


def _clean_real_gugao_sample(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    pdf_path = root / "data/source_documents/固高常见问题解析.pdf"
    layout_path = root / "data/interim/417ac9b898fe7e2f_layout.json"
    data_dir = tmp_path / "data"
    interim_dir = data_dir / "interim"
    interim_dir.mkdir(parents=True)
    copied_layout = interim_dir / layout_path.name
    from qy_rag.parsing.normalize import normalize_opendataloader

    raw_path = root / "data/parser_runs/417ac9b898fe7e2f/opendataloader/固高常见问题解析.json"
    record = normalize_opendataloader(
        json.loads(raw_path.read_bytes()), pdf_path, data_dir, "417ac9b898fe7e2f",
    )
    copied_layout.write_text(record.model_dump_json(), encoding="utf-8")
    from scripts.clean_layouts import main

    assert main([
        "--data-dir", str(data_dir), "--config", str(tmp_path / "missing.yaml"),
        "--database-url", "",
    ]) == 0
    cleaned_path = data_dir / "cleaned" / layout_path.name
    report_path = data_dir / "cleaned" / "417ac9b898fe7e2f_clean_report.json"
    return pdf_path, layout_path, copied_layout, cleaned_path, report_path


def test_real_gugao_page_three_recovery_keeps_text_source_bbox_and_report(tmp_path, monkeypatch):
    pdf_path, _, copied_layout, cleaned_path, report_path = (
        _clean_real_gugao_sample(tmp_path, monkeypatch)
    )
    expected_pdf_hash = "417ac9b898fe7e2f1214c732dd115d85e423e3dc6083608b33a5e752a75adebe"
    assert hashlib.sha256(pdf_path.read_bytes()).hexdigest() == expected_pdf_hash

    cleaned = DocumentRecord.model_validate_json(cleaned_path.read_bytes())
    report = json.loads(report_path.read_text(encoding="utf-8"))
    recovered = [block for block in cleaned.layout_blocks
                 if block.label == "recovered_text" and block.page_number == 3]
    assert len(recovered) == 1
    block = recovered[0]
    for step in ("1. 检查投影高清线", "2. 开机顺序", "3. 投影架", "4. 鼠标桌面"):
        assert step in block.text
    assert block.bbox == pytest.approx([122.06, 174.20, 505.37, 640.72], abs=0.5)
    assert block.engine == "pymupdf_text_layer"
    assert block.source_ref.startswith("pdf_text_layer://page/3/")
    recovery = next(item for item in report["recovered_texts"]
                    if item["block_id"] == block.block_id)
    assert recovery["source_type"] == "pdf_text_layer"
    assert recovery["bbox_status"] == "located_unique_word_sequence"
    assert recovery["matched_word_count"] == 10
    assert report["schema_version"] == "1.5"
    original = DocumentRecord.model_validate_json(copied_layout.read_bytes())
    removed_ids = {item["block_id"] for item in report["removed_blocks"]}
    original_ids = {block.block_id for block in original.layout_blocks}
    cleaned_ids = {block.block_id for block in cleaned.layout_blocks}
    recovered_ids = {block.block_id for block in cleaned.layout_blocks
                     if block.label == "recovered_text"}
    assert original_ids - removed_ids <= cleaned_ids
    assert recovered_ids == cleaned_ids - original_ids
    assert all(item.get("block_id") and item.get("reason")
               for item in report["removed_blocks"])
    source_cells = {cell.cell_id: cell for table in original.tables for cell in table.cells}
    cleaned_cells = {cell.cell_id: cell for table in cleaned.tables for cell in table.cells}
    assert source_cells.keys() == cleaned_cells.keys()
    for cell_id, source_cell in source_cells.items():
        cleaned_cell = cleaned_cells[cell_id]
        assert cleaned_cell.text == source_cell.text
        assert cleaned_cell.row_index == source_cell.row_index
        assert cleaned_cell.column_index == source_cell.column_index


def test_no_bbox_still_can_clean():
    """OCR 页面无 bbox 仍能执行文本清洗。"""
    doc = _make_document()
    for block in doc.layout_blocks:
        block.bbox = None
    clean, report = clean_layout_record(doc)
    assert len(clean.layout_blocks) == 16
    assert report.schema_version == '1.5'


def test_ambiguous_pdf_text_match_keeps_recovered_bbox_null(tmp_path):
    words = [
        cleaning_module._PdfWord("repeated", (10.0, 10.0, 40.0, 20.0)),
        cleaning_module._PdfWord("phrase", (42.0, 10.0, 65.0, 20.0)),
        cleaning_module._PdfWord("other", (10.0, 30.0, 35.0, 40.0)),
        cleaning_module._PdfWord("repeated", (10.0, 50.0, 40.0, 60.0)),
        cleaning_module._PdfWord("phrase", (42.0, 50.0, 65.0, 60.0)),
    ]

    bbox, matched_word_count, status = cleaning_module._unique_pdf_word_bbox(
        "repeated phrase", words, 600, 800,
    )

    assert bbox is None
    assert matched_word_count == 0
    assert status == "ambiguous_text_match"


def test_cli_clean_parser_from_config(tmp_path):
    """真实脚本将清洗布局与审计保存到独立目录。"""
    import json
    from scripts import clean_layouts
    interim = tmp_path / 'interim'; interim.mkdir()
    doc = _make_document()
    (interim / f'{doc.doc_id}_layout.json').write_text(doc.model_dump_json(), encoding='utf8')
    assert clean_layouts.main(['--data-dir', str(tmp_path), '--config', str(tmp_path/'missing.yml')]) == 0
    report = json.loads((tmp_path/'cleaned'/f'{doc.doc_id}_clean_report.json').read_text(encoding='utf8'))
    assert report['schema_version'] == '1.5'
    assert report['config_sha256']
    assert len(report['removed_blocks']) == 4
    assert len(report['review_candidates']) == 4
    assert (tmp_path/'cleaned'/f'{doc.doc_id}_layout.json').exists()
    first_cleaned = json.loads((tmp_path/'cleaned'/f'{doc.doc_id}_layout.json').read_text(encoding='utf8'))
    assert clean_layouts.main(['--data-dir', str(tmp_path), '--config', str(tmp_path/'missing.yml')]) == 0
    assert json.loads((tmp_path/'cleaned'/f'{doc.doc_id}_layout.json').read_text(encoding='utf8')) == first_cleaned
    changed_config = tmp_path / 'changed.yml'
    changed_config.write_text('cleaning:\n  header_ratio: 0.2\n', encoding='utf8')
    assert clean_layouts.main(['--data-dir', str(tmp_path), '--config', str(changed_config)]) == 0
    changed_report = json.loads((tmp_path/'cleaned'/f'{doc.doc_id}_clean_report.json').read_text(encoding='utf8'))
    assert changed_report['config_sha256'] != report['config_sha256']


def test_missing_text_between_existing_headings_is_recovered_from_page_text():
    record = DocumentRecord(
        doc_id="recovery", source_path="recovery.pdf", parser="opendataloader",
        pages=[PageRecord(
            page_number=1, page_image="p1.png", width=600, height=800,
            clean_text="一、标题甲\n\n原页面仍保留的正文内容。\n\n二、标题乙",
        )],
        layout_blocks=[
            LayoutBlockRecord(block_id="h1", page_number=1, reading_order=0, page_order=0,
                              kind="heading", label="heading", text="一、标题甲",
                              bbox=[45, 100, 200, 120], section_id="s1"),
            LayoutBlockRecord(block_id="h2", page_number=1, reading_order=1, page_order=1,
                              kind="heading", label="heading", text="二、标题乙",
                              bbox=[45, 300, 200, 320], section_id="s2"),
        ],
        sections=[
            SectionRecord(section_id="s1", title="一、标题甲", level=1,
                          page_number=1, heading_block_id="h1"),
            SectionRecord(section_id="s2", title="二、标题乙", level=1,
                          page_number=1, heading_block_id="h2"),
        ],
    )

    cleaned, report = clean_layout_record(record)
    recovered = [block for block in cleaned.layout_blocks if block.label == "recovered_text"]

    assert len(recovered) == 1
    assert recovered[0].text == "原页面仍保留的正文内容。"
    assert recovered[0].section_id == "s1"
    assert recovered[0].bbox is None
    assert cleaned.section_contents[0].direct_text == recovered[0].text
    assert any(item["source_type"] == "pdf_text_layer"
               for item in report.changed_text)
    assert recovered[0].bbox is None
    assert recovered[0].engine == "pymupdf_text_layer"
    assert report.recovered_texts[0]["bbox_status"] == "source_pdf_unavailable"
    bbox_issue = next(item for item in report.anomalies
                      if item["source_id"] == recovered[0].block_id)
    assert bbox_issue["code"] == "recovered_text_bbox_unavailable"
    assert bbox_issue["page_number"] == "1"
    assert not any(block.label == "recovered_text" for block in record.layout_blocks)


def test_rebuilt_page_text_change_is_recorded():
    record = DocumentRecord(
        doc_id="page-view", source_path="page-view.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=1, page_image="p1.png", width=600, height=800,
                          clean_text="stale page text")],
        layout_blocks=[LayoutBlockRecord(
            block_id="body", page_number=1, reading_order=0, page_order=0,
            kind="paragraph", label="paragraph", text="cleaned body text",
        )],
    )

    cleaned, report = clean_layout_record(record)

    assert cleaned.pages[0].clean_text == "cleaned body text"
    assert {
        "source_type": "page_clean_text_view",
        "source_id": "page:1",
        "before": "stale page text",
        "after": "cleaned body text",
    } in report.changed_text


def test_repeated_heading_anchor_is_reviewed_and_source_page_text_is_kept():
    source_text = "一、标题甲\n\n第一段正文。\n\n一、标题甲\n\n二、标题乙"
    record = DocumentRecord(
        doc_id="ambiguous-recovery", source_path="recovery.pdf",
        parser="opendataloader",
        pages=[PageRecord(page_number=1, page_image="p1.png", width=600, height=800,
                          clean_text=source_text)],
        layout_blocks=[
            LayoutBlockRecord(block_id="h1", page_number=1, reading_order=0,
                              page_order=0, kind="heading", label="heading",
                              text="一、标题甲", bbox=[45, 100, 200, 120]),
            LayoutBlockRecord(block_id="h2", page_number=1, reading_order=1,
                              page_order=1, kind="heading", label="heading",
                              text="二、标题乙", bbox=[45, 300, 200, 320]),
        ],
    )

    cleaned, report = clean_layout_record(record)

    assert cleaned.pages[0].clean_text == source_text
    assert not any(block.label == "recovered_text" for block in cleaned.layout_blocks)
    candidate = next(item for item in report.review_candidates
                     if item.get("candidate_type") == "text_recovery")
    assert candidate["reason"] == "current_heading_not_unique"
    assert candidate["page_number"] == 1


def test_missing_text_recovery_does_not_copy_table_text_as_paragraph():
    record = DocumentRecord(
        doc_id="recovery-table", source_path="recovery.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=1, page_image="p1.png", width=600, height=800,
                          clean_text="一、标题甲\n\n参数\t数值\n\n二、标题乙")],
        layout_blocks=[
            LayoutBlockRecord(block_id="h1", page_number=1, reading_order=0, page_order=0,
                              kind="heading", label="heading", text="一、标题甲",
                              bbox=[45, 100, 200, 120]),
            LayoutBlockRecord(block_id="table-block", page_number=1, reading_order=1,
                              page_order=1, kind="table", label="table", text="参数 数值",
                              bbox=[45, 180, 400, 250], table_id="table1"),
            LayoutBlockRecord(block_id="h2", page_number=1, reading_order=2, page_order=2,
                              kind="heading", label="heading", text="二、标题乙",
                              bbox=[45, 300, 200, 320]),
        ],
        tables=[TableRecord(
            table_id="table1", page_numbers=[1], num_rows=1, num_cols=2,
            cells=[TableCellRecord(cell_id="c1", table_id="table1", page_number=1,
                                   row_index=0, column_index=0, text="参数"),
                   TableCellRecord(cell_id="c2", table_id="table1", page_number=1,
                                   row_index=0, column_index=1, text="数值")],
        )],
        sections=[
            SectionRecord(section_id="s1", title="一、标题甲", level=1,
                          page_number=1, heading_block_id="h1"),
            SectionRecord(section_id="s2", title="二、标题乙", level=1,
                          page_number=1, heading_block_id="h2"),
        ],
    )

    cleaned, _ = clean_layout_record(record)

    assert not any(block.label == "recovered_text" for block in cleaned.layout_blocks)
    assert sum("参数" in paragraph.text for paragraph in cleaned.paragraphs) == 0


def test_code_blocks_keep_indentation_and_spacing():
    source = "if ready:\n    run(  first,  second)\n\treturn  1"
    doc = _make_document()
    doc.pages = doc.pages[:1]
    doc.layout_blocks = [LayoutBlockRecord(
        block_id="code", page_number=1, reading_order=1, page_order=1,
        kind="code", label="code", text=source,
    )]

    cleaned, _ = clean_layout_record(doc)

    assert cleaned.layout_blocks[0].text == source


def test_code_control_characters_are_preserved_and_reported():
    source = "run()\x1b[31m"
    doc = _make_document()
    doc.pages = doc.pages[:1]
    doc.layout_blocks = [LayoutBlockRecord(
        block_id="code", page_number=1, reading_order=1, page_order=1,
        kind="code", label="code", text=source,
    )]

    cleaned, report = clean_layout_record(doc)

    assert cleaned.layout_blocks[0].text == source
    assert any(item["code"] == "unresolved_control_character" for item in report.anomalies)


def test_non_block_text_changes_are_audited():
    doc = _make_document()
    doc.tables[0].caption = "  表  \t名称 "
    doc.tables[0].cells[0].normalized_text = "固高  35 μm"
    doc.logical_tables[0].cells[0].text = "  逻辑  \t 值 "
    doc.figures.append(FigureRecord(
        figure_id="fig1", page_number=1, image_path="", caption="  图  \t标题 "))

    cleaned, report = clean_layout_record(doc)
    changed = {(item["source_type"], item["source_id"]): item
               for item in report.changed_text}

    assert ("table_caption", "table1") in changed
    assert ("table_cell_normalized_text", "c1") in changed
    assert ("logical_table_cell", "lc1") in changed
    assert ("figure_caption", "fig1") in changed


def test_cad_path_title_uses_source_pdf_name():
    record = DocumentRecord(
        doc_id="cad-title", source_path="data/2516E-platform.pdf",
        parser="opendataloader",
        title=r"Z:\旧目录\乱码目录\assembly.DWG",
        pages=[PageRecord(page_number=1, page_image="p.png",
                          width=600, height=800)],
    )

    cleaned, report = clean_layout_record(record)

    assert cleaned.title == "2516E-platform"
    assert {
        "source_type": "document_title",
        "source_id": "cad-title",
        "before": record.title,
        "after": "2516E-platform",
    } in report.changed_text


def test_labeled_printed_page_number_is_removed_only_in_footer():
    record = DocumentRecord(
        doc_id="printed-page-number", source_path="manual.pdf",
        parser="opendataloader",
        pages=[PageRecord(page_number=1, page_image="p.png",
                          width=600, height=800)],
        layout_blocks=[
            LayoutBlockRecord(block_id="printed", page_number=1,
                              reading_order=1, page_order=1,
                              kind="paragraph", label="page_number",
                              text="197", bbox=[290, 710, 310, 730]),
            LayoutBlockRecord(block_id="body-number", page_number=1,
                              reading_order=2, page_order=2,
                              kind="paragraph", label="page_number",
                              text="8", bbox=[290, 580, 310, 600]),
            LayoutBlockRecord(block_id="printed-kind", page_number=1,
                              reading_order=3, page_order=3,
                              kind="page_number", label="paragraph",
                              text="198", bbox=[290, 710, 310, 730]),
        ],
    )

    cleaned, report = clean_layout_record(record)

    assert [item["block_id"] for item in report.removed_blocks] == [
        "printed", "printed-kind",
    ]
    assert [block.block_id for block in cleaned.layout_blocks] == ["body-number"]


def test_clean_layouts_loads_external_table_cell_corrections_and_tracks_fingerprint(tmp_path):
    from dataclasses import asdict
    from qy_rag.cli_support import load_pipeline_config
    from qy_rag.storage.stage_cache import stage_fingerprint
    from scripts.clean_layouts import _cleaning_options

    repo_config_path = Path(__file__).resolve().parents[1] / "config" / "pipeline.yaml"
    repo_options = _cleaning_options(
        load_pipeline_config(repo_config_path), join_paragraphs=True, config_path=repo_config_path,
    )
    assert len(repo_options.manual_table_cell_corrections) == 7

    patch_path = tmp_path / "patches.yaml"
    patch_path.write_text(
        "manual_table_cell_corrections:\n"
        "  - doc_id: d1\n"
        f"    source_pdf_sha256: {'a' * 64}\n"
        "    page_number: 1\n"
        "    cell_id: c1\n"
        "    expected_text: old\n"
        "    corrected_text: new\n"
        "    evidence: checked\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "pipeline.yaml"
    cfg_path.write_text(
        "cleaning:\n  manual_table_cell_corrections_file: patches.yaml\n",
        encoding="utf-8",
    )
    layout_file = tmp_path / "d1_layout.json"
    layout_file.write_text("{}", encoding="utf-8")

    options_a = _cleaning_options(
        load_pipeline_config(cfg_path), join_paragraphs=True, config_path=cfg_path,
    )
    fp_a = stage_fingerprint([layout_file], {"options": asdict(options_a)})

    patch_path.write_text(
        patch_path.read_text(encoding="utf-8").replace("corrected_text: new", "corrected_text: newer"),
        encoding="utf-8",
    )
    options_b = _cleaning_options(
        load_pipeline_config(cfg_path), join_paragraphs=True, config_path=cfg_path,
    )
    fp_b = stage_fingerprint([layout_file], {"options": asdict(options_b)})
    assert fp_a != fp_b

    patch_path.unlink()
    with pytest.raises(ValueError, match="missing"):
        _cleaning_options(
            load_pipeline_config(cfg_path), join_paragraphs=True, config_path=cfg_path,
        )

    cfg_path.write_text(
        "cleaning:\n  manual_table_cell_corrections_file: ../outside.yaml\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid or missing"):
        _cleaning_options(
            load_pipeline_config(cfg_path), join_paragraphs=True, config_path=cfg_path,
        )


def test_preserve_ui_and_units():
    """空白与文本清理保留符号与单位并折叠连续空行。"""
    from qy_rag.ingestion.cleaner import clean_text

    raw = "Step 3:  Add Layer  →  Signal Layer\r\n Copper  Thickness: 35 μm\n\n\n"
    result = clean_text(raw)
    assert "Add Layer" in result
    assert "Signal Layer" in result
    assert "35 μm" in result
    assert "\n\n\n" not in result


def test_clean_layout_drops_cad_noise_titles_like_model_and_layout():
    """CAD 默认导出标题 Model/Layout1 不得污染文档标题或章节标题。"""
    doc = DocumentRecord(
        doc_id="cad01",
        source_path="E型机安全保护装置组.pdf",
        title="Model",
        parser="mineru",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="p1.png")],
        sections=[
            SectionRecord(section_id="s-model", title="Model", level=1, page_number=1, heading_block_id="h1"),
            SectionRecord(section_id="s-real", title="安全保护装置", level=2, page_number=1, heading_block_id="h2"),
        ],
        layout_blocks=[
            LayoutBlockRecord(block_id="h1", page_number=1, reading_order=1, page_order=1,
                              kind="heading", label="title", text="Model", heading_level=1, section_id="s-model"),
            LayoutBlockRecord(block_id="h2", page_number=1, reading_order=2, page_order=2,
                              kind="heading", label="paragraph_title", text="安全保护装置", heading_level=2, section_id="s-real"),
            LayoutBlockRecord(block_id="p1", page_number=1, reading_order=3, page_order=3,
                              kind="paragraph", label="text", text="安装要求如下。", section_id="s-real"),
        ],
    )

    cleaned, _ = clean_layout_record(doc)

    assert cleaned.title == "E型机安全保护装置组"
    assert [s.title for s in cleaned.sections] == ["安全保护装置"]
    h1 = next(b for b in cleaned.layout_blocks if b.block_id == "h1")
    assert h1.kind != "heading"


def test_normalize_fullwidth_alnum_preserves_chinese_punctuation_and_units():
    """全角英数字应转为半角以提升检索召回，同时保留中文标点与单位符号。"""
    from qy_rag.ingestion.cleaner import clean_text

    raw = "2.1.09.00087 直线轴承 LM8（φ8Xφ15Ｘ24） ＡＴ３１０ 精度 35 μm"
    expected = "2.1.09.00087 直线轴承 LM8（φ8Xφ15X24） AT310 精度 35 μm"
    assert clean_text(raw) == expected

    doc = DocumentRecord(
        doc_id="fw01",
        source_path="bearing.pdf",
        parser="mineru",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="p1.png")],
        layout_blocks=[
            LayoutBlockRecord(
                block_id="b1", page_number=1, reading_order=1, page_order=1,
                kind="paragraph", label="text", text=raw,
            ),
        ],
    )
    cleaned, report = clean_layout_record(doc)
    assert cleaned.layout_blocks[0].text == expected
    assert not any(a.get("code") == "critical_content_changed" for a in report.anomalies)


def test_clean_layout_removes_single_page_cad_title_block_labels():
    """单页或多页图纸中的纯签审图框标签应被清理，且不误删 BOM/零件字段。"""
    doc = DocumentRecord(
        doc_id="cad-stamp-01",
        source_path="explosion.pdf",
        parser="mineru",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="p1.png")],
        layout_blocks=[
            LayoutBlockRecord(block_id="c1", page_number=1, reading_order=1, page_order=1,
                              kind="paragraph", label="text", text="版本 更改描述 签名 年、月、日"),
            LayoutBlockRecord(block_id="c2", page_number=1, reading_order=2, page_order=2,
                              kind="paragraph", label="text", text="设计 制图"),
            LayoutBlockRecord(block_id="c3", page_number=1, reading_order=3, page_order=3,
                              kind="paragraph", label="text", text="审核"),
            LayoutBlockRecord(block_id="keep1", page_number=1, reading_order=4, page_order=4,
                              kind="paragraph", label="text", text="图号 零件名称"),
            LayoutBlockRecord(block_id="keep2", page_number=1, reading_order=5, page_order=5,
                              kind="paragraph", label="text", text="2.1.09.00087 直线轴承 LM8"),
        ],
    )

    cleaned, report = clean_layout_record(doc)

    assert [b.block_id for b in cleaned.layout_blocks] == ["keep1", "keep2"]
    assert [r["block_id"] for r in report.removed_blocks] == ["c1", "c2", "c3"]
    assert all(r["reason"] == "cad_title_block_label" for r in report.removed_blocks)
