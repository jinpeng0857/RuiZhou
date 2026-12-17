from __future__ import annotations

from dataclasses import dataclass
import json
import sys
from types import ModuleType

import pytest

from qy_rag.ingestion.assets import AssetBundle
from qy_rag.ingestion.chunk_pipeline import split_documents, write_documents_jsonl
from qy_rag.ingestion.paragraph_pipeline import rebuild_text_views
from qy_rag.ingestion.structured_chunking import build_structured_documents
from qy_rag.retrieval.qdrant_store import embedding_text_for
from qy_rag.schemas.document import (
    DocumentRecord,
    FigureRecord,
    LayoutBlockRecord,
    LogicalTableCellRecord,
    LogicalTableRecord,
    PageRecord,
    SectionRecord,
    TableCellRecord,
    TableRecord,
)


@dataclass
class FakeDocument:
    page_content: str
    metadata: dict


@pytest.fixture(autouse=True)
def fake_langchain(monkeypatch):
    core = ModuleType("langchain_core")
    docs = ModuleType("langchain_core.documents")
    docs.Document = FakeDocument
    monkeypatch.setitem(sys.modules, "langchain_core", core)
    monkeypatch.setitem(sys.modules, "langchain_core.documents", docs)


def b(block_id, order, *, kind, text="", sid=None, tid=None, fid=None, page=1):
    return LayoutBlockRecord(
        block_id=block_id, page_number=page, reading_order=order, page_order=order,
        kind=kind, label=kind, text=text, section_id=sid, table_id=tid, figure_id=fid,
    )


def record():
    return DocumentRecord(
        doc_id="doc", source_path="manual.pdf", title="设备说明", parser="mineru",
        pages=[PageRecord(page_number=1, page_image="page1.png"),
               PageRecord(page_number=2, page_image="page2.png")],
        sections=[
            SectionRecord(section_id="s1", title="总览", level=1, page_number=1, heading_block_id="h1"),
            SectionRecord(section_id="s2", title="故障排除", level=2, page_number=1, heading_block_id="h2", parent_section_id="s1"),
            SectionRecord(section_id="s3", title="日常保养", level=2, page_number=2, heading_block_id="h3", parent_section_id="s1"),
        ],
        layout_blocks=[
            b("h1", 0, kind="heading", text="总览", sid="s1"),
            b("intro", 1, kind="paragraph", text="基础说明。", sid="s1"),
            b("h2", 2, kind="heading", text="故障排除", sid="s2"),
            b("note1", 3, kind="paragraph", text="先检查电源。", sid="s2"),
            b("tab1", 4, kind="table", tid="t1", sid="s2"),
            b("tab2", 5, kind="table", tid="t2", sid="s2", page=2),
            b("note2", 6, kind="paragraph", text="然后检查电缆。", sid="s2", page=2),
            b("h3", 7, kind="heading", text="日常保养", sid="s3", page=2),
            b("service", 8, kind="paragraph", text="定期维护。", sid="s3", page=2),
            b("img", 9, kind="picture", fid="f-standalone", sid="s3", page=2),
        ],
        tables=[
            TableRecord(table_id="t1", page_numbers=[1], num_rows=2, num_cols=2, caption="常见故障", cells=[
                TableCellRecord(cell_id="c0", table_id="t1", row_index=0, column_index=0, text="现象", column_header=True, page_number=1),
                TableCellRecord(cell_id="c1", table_id="t1", row_index=0, column_index=1, text="处理", column_header=True, page_number=1),
                TableCellRecord(cell_id="c2", table_id="t1", row_index=1, column_index=0, text="黑屏", page_number=1),
                TableCellRecord(cell_id="c3", table_id="t1", row_index=1, column_index=1, text="检查接线", page_number=1, cell_image_path="cell_crop.png"),
            ]),
            TableRecord(table_id="t2", page_numbers=[2], num_rows=2, num_cols=2, cells=[
                TableCellRecord(cell_id="c4", table_id="t2", row_index=0, column_index=0, text="现象", column_header=True, page_number=2),
                TableCellRecord(cell_id="c5", table_id="t2", row_index=0, column_index=1, text="处理", column_header=True, page_number=2),
                TableCellRecord(cell_id="c6", table_id="t2", row_index=1, column_index=0, text="", page_number=2),
                TableCellRecord(cell_id="c7", table_id="t2", row_index=1, column_index=1, text="后重新启动。", page_number=2),
            ]),
        ],
        logical_tables=[LogicalTableRecord(
            logical_table_id="t1_logical", source_table_ids=["t1", "t2"], page_numbers=[1, 2], num_cols=2,
            ignored_repeated_header_cell_ids=["c4", "c5"],
            cells=[
                LogicalTableCellRecord(logical_cell_id="l0", row_index=0, column_index=0, text="现象", source_cell_ids=["c0"], page_numbers=[1]),
                LogicalTableCellRecord(logical_cell_id="l1", row_index=0, column_index=1, text="处理", source_cell_ids=["c1"], page_numbers=[1]),
                LogicalTableCellRecord(logical_cell_id="l2", row_index=1, column_index=0, text="黑屏", source_cell_ids=["c2", "c6"], page_numbers=[1, 2], across_pages=True),
                LogicalTableCellRecord(logical_cell_id="l3", row_index=1, column_index=1, text="检查接线后重新启动。", source_cell_ids=["c3", "c7"], page_numbers=[1, 2], across_pages=True),
            ],
        )],
        figures=[
            FigureRecord(figure_id="f-inline", page_number=1, image_path="wiring.png", caption="接线示意图"),
            FigureRecord(figure_id="f-standalone", page_number=2, image_path="service.png", caption="维修图片"),
        ],
    )


def test_image_embedding_preserves_title_text_regions_and_excludes_cad_noise():
    doc = record()
    doc.layout_blocks[-1].text = "断开电源后维修"
    units = build_structured_documents(doc)
    image = next(u for u in units if u.metadata["figure_ids"] == ["f-standalone"])
    assert image.metadata["figure_title"] == "维修图片"
    assert image.metadata["image_text"] == "断开电源后维修"
    assert embedding_text_for(image) == image.metadata["semantic_text"]
    assert "manual.pdf" in image.metadata["semantic_text"]

    region_doc = DocumentRecord(
        doc_id="drawing", source_path="manual.pdf", title="Model",
        pages=[PageRecord(page_number=1, width=900, height=600, page_image="page.png")],
        sections=[SectionRecord(section_id="s-m", title="Model", level=1, page_number=1, heading_block_id="h1")],
        figures=[
            FigureRecord(figure_id="left", page_number=1, image_path="l.png", bbox=[20, 20, 250, 180], caption="图 1"),
            FigureRecord(figure_id="right", page_number=1, image_path="r.png", bbox=[620, 400, 880, 580], caption="图 1"),
        ],
        layout_blocks=[
            b("h1", 0, kind="heading", text="Model", sid="s-m"),
            b("lb", 1, kind="picture", fid="left", sid="s-m"),
            b("rb", 2, kind="picture", fid="right", sid="s-m"),
        ],
    )
    imgs = {u.metadata["figure_ids"][0]: u for u in build_structured_documents(region_doc) if u.metadata["element_type"] == "image"}
    assert "图片位置：第1页左上区域" in imgs["left"].metadata["semantic_text"]
    assert "图片位置：第1页右下区域" in imgs["right"].metadata["semantic_text"]
    assert "文档标题：Model" not in imgs["left"].metadata["semantic_text"]


def test_table_embedding_text_preserves_structured_rows_and_html_fallback():
    from qy_rag.embedding.text_input import embedding_text_for as emb_text

    raw_html = "<table><tr><th>项目</th><th>出厂值</th><th>更改值</th></tr><tr><td>P0-17</td><td></td><td>10</td></tr></table>"
    doc = FakeDocument(page_content=raw_html, metadata={"element_type": "table", "raw_table_html": raw_html})
    text = emb_text(doc)
    assert "第2行：项目：P0-17；更改值：10" in text
    assert "<table" not in text and "出厂值：10" not in text


def test_multilevel_heading_section_isolation_and_atomic_table_boundary():
    units = build_structured_documents(record())
    texts = [u for u in units if u.metadata["element_type"] == "text"]
    assert [t.metadata["heading_path"] for t in texts] == [
        ["总览"], ["总览", "故障排除"], ["总览", "故障排除"], ["总览", "日常保养"],
    ]
    bundle = split_documents(units, chunk_size=500)
    text_children = [c for c in bundle.children if c.metadata["element_type"] == "text"]
    assert not any("先检查电源" in c.page_content and "然后检查电缆" in c.page_content for c in text_children)
    s2_chunks = [c for c in text_children if c.metadata["section_id"] == "s2"]
    assert s2_chunks[0].metadata["source_spans"][0] == {"element_id": "h2", "start": 0, "end": 4}
    assert {"element_id": "h2", "start": 0, "end": 4} not in s2_chunks[1].metadata["source_spans"]

    long_title = "超长标题" * 25
    src = FakeDocument("请依次检查电源和驱动器后重新启动。" * 5,
                       {"doc_id": "d", "section_id": "s", "heading_path": [long_title],
                        "element_type": "text", "block_ids": ["b1"], "page_numbers": [1]})
    long_bundle = split_documents([src], chunk_size=36)
    assert len(long_bundle.children) > 1
    assert all(len(c.page_content) <= 36 and c.metadata["heading_path"] == [long_title] for c in long_bundle.children)


def test_full_table_atomic_with_headers_cell_images_and_html_staleness():
    doc = record()
    doc.tables[0].raw_html = "<table><tr><td>黑屏</td><td>检查接线</td></tr></table>"
    units = build_structured_documents(doc)
    tables = [u for u in units if u.metadata["element_type"] == "table"]
    assert len(tables) == 1
    table = tables[0]
    assert "现象：黑屏" in table.page_content and "cell_crop.png" in table.page_content
    assert table.metadata["cell_ids"] == ["c0", "c1", "c2", "c6", "c3", "c7"]
    assert table.metadata["raw_table_html"] == doc.tables[0].raw_html

    bundle = split_documents(units, chunk_size=32)
    table_children = [c for c in bundle.children if c.metadata["element_type"] == "table"]
    assert len(table_children) == 1 and table_children[0].metadata["oversized_atomic"] is True

    # 清洗修改单元格后，旧 raw_html 必须排除
    doc.logical_tables.clear()
    doc.tables[0].cells[2].normalized_text = "人工复核后的内容"
    t1 = next(u for u in build_structured_documents(doc)
              if u.metadata["element_type"] == "table" and u.metadata["table_id"] == "t1")
    assert "人工复核后的内容" in t1.page_content and t1.metadata["raw_table_html"] is None


def test_table_header_inference_rowspan_and_missing_cells():
    # 1. 强表头词推断
    doc = record()
    doc.logical_tables.clear()
    t = doc.tables[0]
    t.cells[0].text, t.cells[0].column_header = "故障现象", False
    t.cells[1].text, t.cells[1].column_header = "排除方法", False
    inferred = next(u for u in build_structured_documents(doc) if u.metadata.get("table_id") == "t1")
    assert inferred.metadata["header_source"] == "inferred_from_header_terms"

    # 2. 误标首数据行不应作为表头
    t.cells[0].text, t.cells[0].column_header = "11", True
    t.cells[1].text, t.cells[1].column_header = "这是第11条问题的解决方案，不是真正的表头", True
    unknown = next(u for u in build_structured_documents(doc) if u.metadata.get("table_id") == "t1")
    assert unknown.metadata["header_row_indices"] == [] and "表头：" not in unknown.page_content

    # 3. rowspan 行标题延续
    t.cells = [
        TableCellRecord(cell_id="rh", table_id="t1", row_index=0, column_index=0, row_span=2, row_header=True, text="电源相关故障", page_number=1),
        TableCellRecord(cell_id="d1", table_id="t1", row_index=0, column_index=1, text="无法启动", page_number=1),
        TableCellRecord(cell_id="d2", table_id="t1", row_index=1, column_index=1, text="无指示灯", page_number=1),
    ]
    rspan = next(u for u in build_structured_documents(doc) if u.metadata.get("table_id") == "t1")
    assert "第2行：行标题=电源相关故障" in rspan.page_content

    # 4. 无单元格时保留原始文本
    t.cells.clear()
    doc.layout_blocks[4].text = "未能拆成单元格的原始表格文字"
    missing = next(u for u in build_structured_documents(doc) if u.metadata.get("table_id") == "t1")
    assert missing.metadata["table_structure_missing"] is True and "未能拆成单元格的原始表格文字" in missing.page_content


def test_oversized_table_splits_by_complete_rows_and_repeats_banner_and_header():
    doc = record()
    doc.tables[0].raw_html = "<table><tr><td>FULL_TABLE_ONLY " + "x " * 160 + "</td></tr></table>"
    doc.tables[0].cells.clear()
    doc.logical_tables[0].cells.clear()
    rows = [
        [(0, 4, "A轴 750W 驱动参数")],
        [(0, 1, "参数号"), (1, 1, "参数说明"), (2, 1, "设定值"), (3, 1, "备注")],
    ] + [
        [(0, 1, f"P8-{i:02d}"), (1, 1, f"增益控制参数项 {i}"), (2, 1, f"{i * 10}.0 Hz"), (3, 1, f"说明条目 {i} 用于多块拆分")]
        for i in range(1, 15)
    ]
    doc.tables[0].num_rows, doc.tables[0].num_cols = len(rows), 4
    doc.logical_tables[0].num_cols = 4
    for r, row in enumerate(rows):
        for c, span, text in row:
            cid = f"b-{r}-{c}"
            doc.tables[0].cells.append(TableCellRecord(cell_id=cid, table_id="t1", page_number=1, row_index=r, column_index=c, col_span=span, text=text))
            doc.logical_tables[0].cells.append(LogicalTableCellRecord(logical_cell_id=f"lb-{r}-{c}", row_index=r, column_index=c, col_span=span, text=text, source_cell_ids=[cid], page_numbers=[1]))

    table_doc = next(u for u in build_structured_documents(doc) if u.metadata["element_type"] == "table")
    chunks = split_documents([table_doc], chunk_size=350).children
    assert len(chunks) > 1
    assert all("表格标题：A轴 750W 驱动参数" in c.page_content for c in chunks)
    assert all("表头：1列=参数号；2列=参数说明；3列=设定值；4列=备注" in c.page_content for c in chunks)
    assert all(c.metadata["raw_table_html"] is None and "FULL_TABLE_ONLY" not in embedding_text_for(c) for c in chunks)


def test_picture_ocr_continuation_and_explicit_figure_ref_binding():
    doc = record()
    pic = next(bl for bl in doc.layout_blocks if bl.block_id == "img")
    pic.text, pic.bbox = "需要按照上面这几", [30, 160, 200, 190]
    cont = b("pic-cont", 10, kind="paragraph", text="个流程检查。", sid="s3", page=2)
    cont.bbox = [30, 194, 280, 220]
    doc.layout_blocks.append(cont)
    rebuild_text_views(doc)
    units = build_structured_documents(doc)
    merged = [u for u in units if u.metadata["element_type"] == "text" and "需要按照上面这几个流程检查。" in u.page_content]
    assert len(merged) == 1 and merged[0].metadata["figure_ids"] == ["f-standalone"]

    bom = DocumentRecord(
        doc_id="bom", source_path="BOM.pdf", title="BOM", parser="mineru",
        pages=[PageRecord(page_number=1, page_image="p1.png"), PageRecord(page_number=2, page_image="p2.png")],
        sections=[SectionRecord(section_id="s1", title="清单", level=1, page_number=1, heading_block_id="h1")],
        layout_blocks=[
            b("h1", 0, kind="heading", text="清单", sid="s1", page=1),
            b("p1", 1, kind="paragraph", text="件号 10 为轴承座。", sid="s1", page=1),
            b("p2", 2, kind="paragraph", text="装配步骤参见图 2。", sid="s1", page=2),
            b("img2", 3, kind="picture", fid="fig-2", sid="s1", page=2),
        ],
        figures=[FigureRecord(figure_id="fig-2", page_number=2, image_path="fig2.png", caption="图 2 轴承座安装示意图", reading_order=3)],
    )
    assets = AssetBundle(
        figure_refs={"bom_vec_p1": ["assets/bom/p1.png"], "fig-2": ["assets/bom/fig2.png"]},
        records=[
            {"doc_id": "bom", "figure_id": "bom_vec_p1", "element_id": "bom_vec_p1", "page_no": 1,
             "render_method": "pymupdf_page", "render_dpi": 300, "source_pdf_name": "BOM.pdf",
             "source_pdf_sha256": "sha-bom", "parser_name": "mineru", "asset_ref": "assets/bom/p1.png"},
            {"doc_id": "bom", "figure_id": "fig-2", "element_id": "fig-2", "page_no": 2,
             "source_pdf_name": "BOM.pdf", "source_pdf_sha256": "sha-bom", "asset_ref": "assets/bom/fig2.png"},
        ],
    )
    docs = build_structured_documents(bom, assets)
    p1 = next(d for d in docs if "件号 10" in d.page_content)
    p2 = next(d for d in docs if "参见图 2" in d.page_content)
    assert p1.metadata["image_bindings"] == [] and "fig-2" in p2.metadata["figure_ids"]


def test_jsonl_roundtrip_deterministic_ids_and_bge_missing_weights(tmp_path):
    from qy_rag.embedding.bge_m3 import BgeM3Embedder

    bundle = split_documents(build_structured_documents(record()), chunk_size=500)
    rerun = split_documents(build_structured_documents(record()), chunk_size=500)
    assert [c.metadata["chunk_id"] for c in bundle.children] == [c.metadata["chunk_id"] for c in rerun.children]

    out = write_documents_jsonl(bundle.children, tmp_path / "chunks.jsonl")
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == len(bundle.children)
    assert all(r["metadata"]["element_type"] in ("table", "text", "image") for r in rows)

    with pytest.raises(FileNotFoundError):
        BgeM3Embedder(tmp_path / "missing-model", model_server_url="")


def test_numbered_items_and_overlapping_source_span_offsets():
    num_src = FakeDocument(
        "1. 检查气压。\n续行。\n\n2. 检查阀门。\n\n3. 检查台面。",
        {"doc_id": "d", "section_id": "s", "heading_path": ["排查"], "element_type": "text", "block_ids": ["b"], "page_numbers": [3]},
    )
    assert len(split_documents([num_src], chunk_size=500).children) == 3

    cn_src = FakeDocument(
        "一、检查电源。\n二、检查气路。\n三、恢复运行。",
        {"doc_id": "d", "section_id": "s", "heading_path": ["步骤"], "element_type": "text", "block_ids": ["b"], "page_numbers": [1]},
    )
    assert len(split_documents([cn_src], chunk_size=500).children) == 3

    nonconsec = FakeDocument(
        "1. 第一项。\n\n3. 第三项。",
        {"doc_id": "d", "section_id": "s", "heading_path": ["说明"], "element_type": "text", "block_ids": ["b"], "page_numbers": [1]},
    )
    assert len(split_documents([nonconsec], chunk_size=500).children) == 1

    overlap_src = FakeDocument("abcabcabcabc", {
        "doc_id": "d", "section_id": "s", "element_type": "text", "page_numbers": [1],
        "block_ids": ["b1"], "source_unit_ids": ["p1"], "source_spans": [{"element_id": "p1", "start": 40, "end": 52}],
    })
    ov_children = split_documents([overlap_src], chunk_size=6, chunk_overlap=3).children
    assert [c.metadata["source_spans"] for c in ov_children] == [
        [{"element_id": "p1", "start": 40, "end": 46}],
        [{"element_id": "p1", "start": 43, "end": 49}],
        [{"element_id": "p1", "start": 46, "end": 52}],
    ]
