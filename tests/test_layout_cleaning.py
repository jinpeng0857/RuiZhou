from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path

import pymupdf
import pytest

import qy_rag.ingestion.layout_cleaning as cleaning_module
from qy_rag.ingestion.layout_cleaning import (
    CleaningOptions,
    ReviewedTableCellCorrection,
    clean_layout_record,
    normalize_text,
)
from qy_rag.schemas.document import (
    DocumentRecord,
    LayoutBlockRecord,
    LogicalTableCellRecord,
    LogicalTableRecord,
    PageRecord,
    SectionRecord,
    TableCellRecord,
    TableRecord,
)


def _make_document():
    pages = [PageRecord(page_number=n, width=600, height=800, page_image=f"p{n}.png", clean_text="原始页码和页眉")
             for n in (1, 2, 3, 4)]
    blocks, order = [], 0
    for n in range(1, 5):
        for kind, text, bbox in [
            ("paragraph", "设备维护手册", [45, 15, 200, 30]),
            ("paragraph", f"第 {n} 页 / 4", [440, 760, 530, 780]),
            ("paragraph", "②⑤③④⑧   35 μm\u00a0\u200b", [45, 350, 400, 390]),
            ("paragraph", "重复但这是正文", [45, 420, 400, 440]),
        ]:
            order += 1
            blocks.append(LayoutBlockRecord(
                block_id=f"b{order}", page_number=n, reading_order=order, page_order=order,
                kind=kind, label=kind, text=text, bbox=bbox,
            ))
        pages[n - 1].block_ids = [b.block_id for b in blocks if b.page_number == n]
    table = TableRecord(table_id="table1", page_numbers=[1], num_rows=1, num_cols=1, cells=[
        TableCellRecord(cell_id="c1", table_id="table1", page_number=1, row_index=0, column_index=0, text="  固高  \t 35 μm "),
    ])
    logical = LogicalTableRecord(logical_table_id="lt1", source_table_ids=["table1"], page_numbers=[1], num_cols=1, cells=[
        LogicalTableCellRecord(logical_cell_id="lc1", row_index=0, column_index=0, text="  固高  \t 35 μm ",
                               source_cell_ids=["c1"], page_numbers=[1]),
    ])
    return DocumentRecord(doc_id="testdoc", source_path="test.pdf", parser="opendataloader",
                          pages=pages, layout_blocks=blocks, tables=[table], logical_tables=[logical])


def test_reviewed_table_cell_correction_updates_views_and_rejects_hash_mismatch(tmp_path):
    pdf_path = tmp_path / "reviewed.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(pdf_path)
    pdf_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    doc = _make_document()
    doc.tables[0].cells[0].text = doc.logical_tables[0].cells[0].text = "OCR duplicate"
    corr = ReviewedTableCellCorrection(
        doc_id="testdoc", source_pdf_sha256=pdf_sha, page_number=1, cell_id="c1",
        expected_text="OCR duplicate", corrected_text="reviewed value", evidence="人工核对源 PDF。",
    )
    cleaned, report = clean_layout_record(doc, options=CleaningOptions(manual_table_cell_corrections=[corr]), source_pdf=pdf_path)
    assert cleaned.tables[0].cells[0].text == "OCR duplicate"
    assert cleaned.tables[0].cells[0].normalized_text == "reviewed value"
    assert cleaned.logical_tables[0].cells[0].text == "reviewed value"
    assert any(item["source_type"] == "reviewed_table_cell_correction" for item in report.changed_text)

    bad_corr = ReviewedTableCellCorrection(
        doc_id="testdoc", source_pdf_sha256="0" * 64, page_number=1, cell_id="c1",
        expected_text="OCR duplicate", corrected_text="reviewed value", evidence="mismatch",
    )
    with pytest.raises(ValueError, match="来源 PDF 摘要不匹配"):
        clean_layout_record(_make_document(), options=CleaningOptions(manual_table_cell_corrections=[bad_corr]), source_pdf=pdf_path)


def test_repeated_headers_footers_removed_and_body_order_preserved():
    original = _make_document()
    result, audit = clean_layout_record(original, options=CleaningOptions())
    assert audit.schema_version == "1.5"
    assert len(audit.removed_blocks) == 4
    assert sum(b.text == "重复但这是正文" for b in result.layout_blocks) == 4
    assert "②⑤③④⑧ 35 μm" in next(b.text for b in result.layout_blocks if "②⑤③④⑧" in b.text)
    assert original.layout_blocks[0].text == "设备维护手册"
    assert result.tables[0].cells[0].text == "  固高  \t 35 μm "
    assert result.tables[0].cells[0].normalized_text == "固高 35 μm"

    # 单页不删重复；双栏保留解析顺序不按 bbox 排序
    single = _make_document()
    single.pages = single.pages[:1]
    single.layout_blocks = [
        LayoutBlockRecord(block_id="left", page_number=1, reading_order=1, page_order=1,
                          kind="paragraph", label="paragraph", text="先读左栏", bbox=[20, 300, 190, 360]),
        LayoutBlockRecord(block_id="right", page_number=1, reading_order=2, page_order=2,
                          kind="paragraph", label="paragraph", text="再读右栏", bbox=[400, 50, 550, 110]),
    ]
    single.pages[0].block_ids = ["left", "right"]
    cleaned_single, single_report = clean_layout_record(single)
    assert not single_report.removed_blocks
    assert [b.block_id for b in cleaned_single.layout_blocks] == ["left", "right"]


def test_physical_table_retrieval_text_and_critical_token_change_guard(monkeypatch):
    doc = _make_document()
    cell = doc.tables[0].cells[0]
    cell.text = "工作气压不得低于 0.5 MPa"
    cell.normalized_text = "工作气压低于 0.4 kPa"
    cleaned, report = clean_layout_record(doc)
    assert cleaned.tables[0].cells[0].normalized_text == cell.text
    cand = next(i for i in report.review_candidates if i.get("source_id") == cell.cell_id)
    assert cand["changed_categories"] == ["negation", "numeric_value", "unit"]

    # 关键语义 token 被篡改时保留原文并标记人工复核
    src_text = "工作气压不得低于 0.5 MPa；故障码 Err17。"
    doc2 = _make_document()
    doc2.pages = doc2.pages[:1]
    doc2.layout_blocks = [LayoutBlockRecord(block_id="crit", page_number=1, reading_order=1, page_order=1,
                                            kind="paragraph", label="paragraph", text=src_text)]
    monkeypatch.setattr(cleaning_module, "normalize_text",
                        lambda v: (v.replace("不得", "").replace("0.5", "0.4").replace("MPa", "kPa").replace("Err17", "Err18"), ["repaired_mojibake"]))
    c2, r2 = clean_layout_record(doc2)
    assert c2.layout_blocks[0].text == src_text
    assert any(i["code"] == "critical_content_changed" for i in r2.anomalies)


def test_normalize_whitespace_mojibake_fullwidth_unknown_glyphs_and_code():
    from qy_rag.parsing.text_utils import clean_text

    text, issues = normalize_text("  ①②  35\u00a0 μm\t\n\n\n\ufffd\uf081  ")
    assert text == "①② 35 μm\n\n\ufffd\uf081"
    assert {"unresolved_replacement_character", "unresolved_private_use_character"} <= set(issues)
    assert normalize_text("Ã©")[0] == "é"
    assert clean_text("LM8（φ8Xφ15Ｘ24） ＡＴ３１０ 35 μm") == "LM8（φ8Xφ15X24） AT310 35 μm"

    code_src = "if ready:\n    run(  first)\x1b[31m"
    doc = _make_document()
    doc.pages = doc.pages[:1]
    doc.layout_blocks = [LayoutBlockRecord(block_id="code", page_number=1, reading_order=1, page_order=1,
                                           kind="code", label="code", text=code_src)]
    cleaned, report = clean_layout_record(doc)
    assert cleaned.layout_blocks[0].text == code_src
    assert any(i["code"] == "unresolved_control_character" for i in report.anomalies)


def test_ingestion_prefers_current_cleaned_layout_and_rejects_stale_report(tmp_path, monkeypatch, stub_postgres_state):
    from qy_rag.ingestion import pipeline
    from qy_rag.ingestion.assets import AssetBundle

    interim, cleaned = tmp_path / "interim", tmp_path / "cleaned"
    interim.mkdir(); cleaned.mkdir()
    orig, final, audit = interim / "abc_layout.json", cleaned / "abc_layout.json", cleaned / "abc_clean_report.json"
    payload = json.dumps({"doc_id": "abc", "source_path": "abc.pdf", "parser": "opendataloader"})
    orig.write_text(payload, encoding="utf-8")
    final.write_text(payload, encoding="utf-8")
    os.utime(orig, ns=(1_000_000_000, 1_000_000_000))
    os.utime(final, ns=(2_000_000_000, 2_000_000_000))
    audit.write_text(json.dumps({
        "schema_version": "1.5", "source_parser": "opendataloader",
        "source_layout_sha256": pipeline.file_sha256(orig),
        "cleaned_layout_sha256": pipeline.file_sha256(final), "config_sha256": "fixture",
    }), encoding="utf-8")

    loaded = []
    monkeypatch.setattr(pipeline, "load_documents_with_assets", lambda p, **kw: (loaded.append(p) or [], AssetBundle()))
    monkeypatch.setattr(pipeline, "split_documents", lambda docs, **kw: pipeline.DocumentBundle([], []))
    assert pipeline.run_ingestion(data_dir=tmp_path, require_cleaned=True, database_url=stub_postgres_state)["documents"] == 1
    assert loaded == [final]

    audit.write_text(json.dumps({"schema_version": "1.1"}), encoding="utf-8")
    with pytest.raises(ValueError, match="来源审计"):
        pipeline.run_ingestion(data_dir=tmp_path, require_cleaned=True, database_url=stub_postgres_state)

    loaded.clear()
    with pytest.warns(UserWarning, match="清洗来源审计"):
        pipeline.run_ingestion(data_dir=tmp_path, database_url=stub_postgres_state)
    assert loaded == [orig]


def test_cli_clean_layouts_and_external_corrections_fingerprint(tmp_path):
    from qy_rag.cli_support import load_pipeline_config
    from qy_rag.storage.stage_cache import stage_fingerprint
    from scripts import clean_layouts

    interim = tmp_path / "interim"
    interim.mkdir()
    doc = _make_document()
    (interim / f"{doc.doc_id}_layout.json").write_text(doc.model_dump_json(), encoding="utf-8")
    assert clean_layouts.main(["--data-dir", str(tmp_path), "--config", str(tmp_path / "missing.yml")]) == 0
    rep = json.loads((tmp_path / "cleaned" / f"{doc.doc_id}_clean_report.json").read_text(encoding="utf-8"))
    assert rep["schema_version"] == "1.5" and len(rep["removed_blocks"]) == 4

    patch_path = tmp_path / "patches.yaml"
    patch_path.write_text(
        f"manual_table_cell_corrections:\n  - doc_id: d1\n    source_pdf_sha256: {'a' * 64}\n"
        "    page_number: 1\n    cell_id: c1\n    expected_text: old\n    corrected_text: new\n    evidence: ok\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "pipeline.yaml"
    cfg.write_text("cleaning:\n  manual_table_cell_corrections_file: patches.yaml\n", encoding="utf-8")
    layout_f = tmp_path / "d1_layout.json"
    layout_f.write_text("{}", encoding="utf-8")
    fp_a = stage_fingerprint([layout_f], {"options": asdict(clean_layouts._cleaning_options(load_pipeline_config(cfg), join_paragraphs=True, config_path=cfg))})
    patch_path.write_text(patch_path.read_text(encoding="utf-8").replace("new", "newer"), encoding="utf-8")
    fp_b = stage_fingerprint([layout_f], {"options": asdict(clean_layouts._cleaning_options(load_pipeline_config(cfg), join_paragraphs=True, config_path=cfg))})
    assert fp_a != fp_b

    cfg.write_text("cleaning:\n  manual_table_cell_corrections_file: ../outside.yaml\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid or missing"):
        clean_layouts._cleaning_options(load_pipeline_config(cfg), join_paragraphs=True, config_path=cfg)


def test_missing_text_recovery_and_ambiguity_or_table_guards():
    rec = DocumentRecord(
        doc_id="rec", source_path="rec.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=1, page_image="p1.png", width=600, height=800,
                          clean_text="一、标题甲\n\n原页面仍保留的正文内容。\n\n二、标题乙")],
        layout_blocks=[
            LayoutBlockRecord(block_id="h1", page_number=1, reading_order=0, page_order=0, kind="heading", label="heading", text="一、标题甲", bbox=[45, 100, 200, 120], section_id="s1"),
            LayoutBlockRecord(block_id="h2", page_number=1, reading_order=1, page_order=1, kind="heading", label="heading", text="二、标题乙", bbox=[45, 300, 200, 320], section_id="s2"),
        ],
        sections=[
            SectionRecord(section_id="s1", title="一、标题甲", level=1, page_number=1, heading_block_id="h1"),
            SectionRecord(section_id="s2", title="二、标题乙", level=1, page_number=1, heading_block_id="h2"),
        ],
    )
    cleaned, report = clean_layout_record(rec)
    recovered = [b for b in cleaned.layout_blocks if b.label == "recovered_text"]
    assert len(recovered) == 1 and recovered[0].text == "原页面仍保留的正文内容。"
    assert report.recovered_texts[0]["bbox_status"] == "source_pdf_unavailable"

    # 重复标题锚点不盲目恢复
    ambig = rec.model_copy(deep=True)
    ambig.pages[0].clean_text = "一、标题甲\n\n第一段。\n\n一、标题甲\n\n二、标题乙"
    c_amb, r_amb = clean_layout_record(ambig)
    assert not any(b.label == "recovered_text" for b in c_amb.layout_blocks)
    assert any(i.get("reason") == "current_heading_not_unique" for i in r_amb.review_candidates)


def test_cad_titles_stamp_labels_printed_page_numbers_and_floating_textbox_order():
    doc = DocumentRecord(
        doc_id="cad01", source_path="data/E型机安全保护装置组.pdf", title="Model", parser="mineru",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="p1.png")],
        sections=[
            SectionRecord(section_id="s-m", title="Model", level=1, page_number=1, heading_block_id="h1"),
            SectionRecord(section_id="s-r", title="安全保护装置", level=2, page_number=1, heading_block_id="h2"),
        ],
        layout_blocks=[
            LayoutBlockRecord(block_id="h1", page_number=1, reading_order=1, page_order=1, kind="heading", label="title", text="Model", heading_level=1, section_id="s-m"),
            LayoutBlockRecord(block_id="h2", page_number=1, reading_order=2, page_order=2, kind="heading", label="paragraph_title", text="安全保护装置", heading_level=2, section_id="s-r"),
            LayoutBlockRecord(block_id="stamp", page_number=1, reading_order=3, page_order=3, kind="paragraph", label="text", text="设计 制图"),
            LayoutBlockRecord(block_id="keep", page_number=1, reading_order=4, page_order=4, kind="paragraph", label="text", text="2.1.09.00087 直线轴承 LM8"),
            LayoutBlockRecord(block_id="pno", page_number=1, reading_order=5, page_order=5, kind="paragraph", label="page_number", text="197", bbox=[290, 710, 310, 730]),
            LayoutBlockRecord(block_id="body_num", page_number=1, reading_order=6, page_order=6, kind="paragraph", label="page_number", text="8", bbox=[290, 580, 310, 600]),
        ],
    )
    cleaned, report = clean_layout_record(doc)
    assert cleaned.title == "E型机安全保护装置组"
    assert [s.title for s in cleaned.sections] == ["安全保护装置"]
    assert {r["block_id"] for r in report.removed_blocks} == {"stamp", "pno"}
    assert "body_num" in {b.block_id for b in cleaned.layout_blocks}

    # 浮动文本框阅读顺序修正
    tb_doc = DocumentRecord(
        doc_id="tb", source_path="delta.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=1, width=595, height=842, page_image="p1.png")],
        layout_blocks=[
            LayoutBlockRecord(block_id="b3", page_number=1, reading_order=1, page_order=1, kind="paragraph", label="paragraph", text="Pro Set", bbox=[242.4, 190.2, 256.9, 217.4]),
            LayoutBlockRecord(block_id="b4", page_number=1, reading_order=2, page_order=2, kind="paragraph", label="paragraph", text="按住 SET 键 6 秒左右会出现 后松开.", bbox=[99.0, 199.1, 309.2, 210.6]),
        ],
    )
    assert [b.text for b in clean_layout_record(tb_doc)[0].layout_blocks] == [
        "按住 SET 键 6 秒左右会出现 后松开.", "Pro Set",
    ]
