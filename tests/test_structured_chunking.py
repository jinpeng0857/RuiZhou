"""v0.9.0 结构化切块回归：标题树、整表原子性、表头随行与图文单元格。

用假 LangChain 模块隔离大模型依赖，专门验证真实的记录到元数据的转换。
"""
from __future__ import annotations

from dataclasses import dataclass
from types import ModuleType
from pathlib import Path
import json
import sys

import pytest

from qy_rag.schemas.document import (
    DocumentRecord, LayoutBlockRecord, PageRecord, SectionRecord,
    TableRecord, TableCellRecord, LogicalTableRecord, LogicalTableCellRecord,
    FigureRecord, LogicalParagraphRecord,
)
from qy_rag.ingestion.assets import AssetBundle
from qy_rag.ingestion.structured_chunking import build_structured_documents
from qy_rag.ingestion.chunk_pipeline import split_documents, write_documents_jsonl
from qy_rag.ingestion.paragraph_pipeline import rebuild_text_views
from qy_rag.retrieval.qdrant_store import embedding_text_for


@dataclass
class FakeDocument:
    page_content: str
    metadata: dict


@pytest.fixture(autouse=True)
def fake_langchain(monkeypatch):
    """用轻量 Document 测试项目的结构化分块。"""
    core = ModuleType("langchain_core")
    docs = ModuleType("langchain_core.documents")
    docs.Document = FakeDocument
    monkeypatch.setitem(sys.modules, "langchain_core", core)
    monkeypatch.setitem(sys.modules, "langchain_core.documents", docs)


def b(block_id, order, *, kind, text="", sid=None, tid=None, fid=None, page=1):
    return LayoutBlockRecord(block_id=block_id, page_number=page,
                             reading_order=order, page_order=order,
                             kind=kind, label=kind, text=text,
                             section_id=sid, table_id=tid, figure_id=fid)


def record():
    """构造两级标题、跨页逻辑表、图文单元格及下一章节。"""
    return DocumentRecord(
        doc_id="doc", source_path="manual.pdf", title="设备说明", parser="mineru",
        pages=[PageRecord(page_number=1, page_image="page1.png"),
               PageRecord(page_number=2, page_image="page2.png")],
        sections=[SectionRecord(section_id="s1", title="总览", level=1,
                                page_number=1, heading_block_id="h1"),
                  SectionRecord(section_id="s2", title="故障排除", level=2,
                                page_number=1, heading_block_id="h2", parent_section_id="s1"),
                  SectionRecord(section_id="s3", title="日常保养", level=2,
                                page_number=2, heading_block_id="h3", parent_section_id="s1")],
        layout_blocks=[b("h1", 0, kind="heading", text="总览", sid="s1"),
                       b("intro", 1, kind="paragraph", text="基础说明。", sid="s1"),
                       b("h2", 2, kind="heading", text="故障排除", sid="s2"),
                       b("note1", 3, kind="paragraph", text="先检查电源。", sid="s2"),
                       b("tab1", 4, kind="table", tid="t1", sid="s2"),
                       b("tab2", 5, kind="table", tid="t2", sid="s2", page=2),
                       b("note2", 6, kind="paragraph", text="然后检查电缆。", sid="s2", page=2),
                       b("h3", 7, kind="heading", text="日常保养", sid="s3", page=2),
                       b("service", 8, kind="paragraph", text="定期维护。", sid="s3", page=2),
                       b("img", 9, kind="picture", fid="f-standalone", sid="s3", page=2)],
        tables=[
            TableRecord(table_id="t1", page_numbers=[1], num_rows=2, num_cols=2,
                        caption="常见故障", cells=[
                TableCellRecord(cell_id="c0", table_id="t1", row_index=0, column_index=0,
                                text="现象", column_header=True, page_number=1),
                TableCellRecord(cell_id="c1", table_id="t1", row_index=0, column_index=1,
                                text="处理", column_header=True, page_number=1),
                TableCellRecord(cell_id="c2", table_id="t1", row_index=1, column_index=0,
                                text="黑屏", page_number=1),
                TableCellRecord(cell_id="c3", table_id="t1", row_index=1, column_index=1,
                                text="检查接线", page_number=1, cell_image_path="cell_crop.png")]),
            TableRecord(table_id="t2", page_numbers=[2], num_rows=2, num_cols=2,
                        cells=[
                TableCellRecord(cell_id="c4", table_id="t2", row_index=0, column_index=0,
                                text="现象", column_header=True, page_number=2),
                TableCellRecord(cell_id="c5", table_id="t2", row_index=0, column_index=1,
                                text="处理", column_header=True, page_number=2),
                TableCellRecord(cell_id="c6", table_id="t2", row_index=1, column_index=0,
                                text="", page_number=2),
                TableCellRecord(cell_id="c7", table_id="t2", row_index=1, column_index=1,
                                text="后重新启动。", page_number=2)]),
        ],
        logical_tables=[LogicalTableRecord(
            logical_table_id="t1_logical", source_table_ids=["t1", "t2"],
            page_numbers=[1, 2], num_cols=2,
            ignored_repeated_header_cell_ids=["c4", "c5"],
            cells=[LogicalTableCellRecord(logical_cell_id="l0", row_index=0,
                                          column_index=0, text="现象", source_cell_ids=["c0"], page_numbers=[1]),
                   LogicalTableCellRecord(logical_cell_id="l1", row_index=0,
                                          column_index=1, text="处理", source_cell_ids=["c1"], page_numbers=[1]),
                   LogicalTableCellRecord(logical_cell_id="l2", row_index=1,
                                          column_index=0, text="黑屏", source_cell_ids=["c2", "c6"],
                                          page_numbers=[1, 2], across_pages=True),
                   LogicalTableCellRecord(logical_cell_id="l3", row_index=1,
                                          column_index=1, text="检查接线后重新启动。",
                                          source_cell_ids=["c3", "c7"],
                                          page_numbers=[1, 2], across_pages=True)]
        )],
        figures=[FigureRecord(figure_id="f-inline", page_number=1,
                              image_path="wiring.png", caption="接线示意图"),
                 FigureRecord(figure_id="f-standalone", page_number=2,
                              image_path="service.png", caption="维修图片")],
    )


def test_image_embedding_preserves_native_title_and_picture_block_text():
    doc = record()
    doc.layout_blocks[-1].text = "断开电源后维修"

    units = build_structured_documents(doc)
    image = next(unit for unit in units if unit.metadata["figure_ids"] == ["f-standalone"])

    assert image.metadata["caption"] is None
    assert image.metadata["figure_title"] == "维修图片"
    assert image.metadata["image_text"] == "断开电源后维修"
    assert {"f-standalone", "img"}.issubset(image.metadata["source_unit_ids"])
    assert "manual.pdf" in image.metadata["semantic_text"]
    assert image.metadata["figure_title"] in image.metadata["semantic_text"]
    assert image.metadata["image_text"] in image.metadata["semantic_text"]
    assert embedding_text_for(image) == image.metadata["semantic_text"]
    assert image.metadata["image_paths"] == ["service.png"]


def test_same_page_figure_embedding_text_includes_distinct_source_regions():
    doc = DocumentRecord(
        doc_id="drawing", source_path="manual.pdf", title="Assembly drawing",
        pages=[PageRecord(page_number=1, width=900, height=600, page_image="page.png")],
        figures=[
            FigureRecord(figure_id="left", page_number=1, image_path="left.png",
                         bbox=[20, 20, 250, 180], caption="Assembly"),
            FigureRecord(figure_id="right", page_number=1, image_path="right.png",
                         bbox=[620, 400, 880, 580], caption="Assembly"),
        ],
        layout_blocks=[
            b("left-block", 0, kind="picture", fid="left"),
            b("right-block", 1, kind="picture", fid="right"),
        ],
    )

    images = build_structured_documents(doc)
    left = next(image for image in images if image.metadata["figure_ids"] == ["left"])
    right = next(image for image in images if image.metadata["figure_ids"] == ["right"])

    assert "图片位置：第1页左上区域" in left.metadata["semantic_text"]
    assert "图片位置：第1页右下区域" in right.metadata["semantic_text"]
    assert embedding_text_for(left) != embedding_text_for(right)
    assert "left" in left.metadata["source_unit_ids"]
    assert "source_spans" not in left.metadata


def test_table_embedding_text_preserves_structured_rows_and_header_labels():
    from qy_rag.embedding.text_input import embedding_text_for

    raw_html = (
        "<table><tr><td>项目</td><td>出厂值</td><td>更改值</td><td>说明</td></tr>"
        "<tr><td>P0-17</td><td></td><td>10</td><td>加速时间</td></tr></table>"
    )
    structured = (
        "表头：1列=项目；2列=出厂值；3列=更改值；4列=说明\n"
        "第2行：项目：P0-17；更改值：10；说明：加速时间"
    )
    document = FakeDocument(
        page_content=f"表格：变频器参数\n{raw_html}\n{structured}",
        metadata={"element_type": "table", "raw_table_html": raw_html},
    )

    text = embedding_text_for(document)

    assert "第2行：项目：P0-17；更改值：10；说明：加速时间" in text
    assert "<table" not in text
    assert "出厂值：10" not in text


def test_raw_html_table_fallback_labels_cells_by_column():
    from qy_rag.embedding.text_input import embedding_text_for

    raw_html = (
        "<table><tr><th>项目</th><th>出厂值</th><th>更改值</th></tr>"
        "<tr><td>P0-17</td><td></td><td>10</td></tr></table>"
    )
    document = FakeDocument(page_content=raw_html,
                            metadata={"element_type": "table", "raw_table_html": raw_html})

    text = embedding_text_for(document)

    assert "第2行：项目：P0-17；更改值：10" in text
    assert "出厂值：10" not in text


def test_vector_page_image_tracks_the_heading_source_in_its_semantic_text():
    doc = DocumentRecord(
        doc_id="vector-doc", source_path="manual.pdf", title="Manual", parser="pymupdf",
        pages=[PageRecord(page_number=1, page_image="page1.png")],
        sections=[SectionRecord(
            section_id="section-1", title="(400W)", level=1, page_number=1,
            heading_block_id="heading-1",
        )],
        layout_blocks=[b("heading-1", 0, kind="heading", text="(400W)", sid="section-1")],
    )
    assets = AssetBundle(
        figure_refs={"vector-page-1": ["assets/page.png"]},
        records=[{
            "figure_id": "vector-page-1", "page_no": 1, "bbox": [0, 0, 100, 100],
            "asset_ref": "assets/page.png", "figure_title": None,
            "source_pdf_name": "manual.pdf", "parser_name": "pymupdf",
            "render_method": "pymupdf_page", "render_dpi": 300,
        }],
    )

    image, = [unit for unit in build_structured_documents(doc, assets)
              if unit.metadata["figure_ids"] == ["vector-page-1"]]

    assert "(400W)" in image.page_content
    assert image.metadata["block_ids"] == ["heading-1"]
    assert image.metadata["source_unit_ids"] == ["vector-page-1"]
    assert "source_spans" not in image.metadata


def test_multilevel_heading_and_no_cross_section_merge():
    units = build_structured_documents(record())
    texts = [u for u in units if u.metadata["element_type"] == "text"]
    assert [t.metadata["heading_path"] for t in texts] == [
        ["总览"], ["总览", "故障排除"], ["总览", "故障排除"], ["总览", "日常保养"]]
    bundle = split_documents(units, chunk_size=100)
    parents = [p for p in bundle.parents if p.metadata["element_type"] == "text"]
    assert len(parents) == 3
    assert all("先检查电源" not in p.page_content for p in parents if p.metadata["section_id"] == "s3")
    assert all("日常保养" not in c.page_content for c in bundle.children
               if c.metadata["element_type"] == "text" and c.metadata["section_id"] == "s2")


def test_emitted_heading_has_one_same_page_source_span_per_section():
    bundle = split_documents(build_structured_documents(record()), chunk_size=100)
    text_chunks = [chunk for chunk in bundle.children
                   if chunk.metadata["section_id"] == "s2" and chunk.metadata["element_type"] == "text"]
    assert len(text_chunks) == 2
    heading_span = {"element_id": "h2", "start": 0, "end": 4}
    first, second = text_chunks
    assert "故障排除" in first.page_content
    assert first.metadata["source_spans"][0] == heading_span
    assert first.metadata["source_unit_ids"][0] == "h2"
    assert heading_span not in second.metadata["source_spans"]


def test_full_table_atomic_with_headers_and_parser_cell_images():
    units = build_structured_documents(record())
    tables = [u for u in units if u.metadata["element_type"] == "table"]
    assert len(tables) == 1  # 两个物理表没有重复索引
    table = tables[0]
    assert "表头：" in table.page_content
    assert "现象：黑屏" in table.page_content
    assert "处理：检查接线后重新启动。" in table.page_content
    assert "cell_crop.png" in table.page_content
    assert table.metadata["cell_ids"] == ["c0", "c1", "c2", "c6", "c3", "c7"]
    assert table.metadata["source_unit_ids"] == table.metadata["cell_ids"]
    assert table.metadata["source_spans"] == [
        {"element_id": "c0", "start": 0, "end": 2},
        {"element_id": "c1", "start": 0, "end": 2},
        {"element_id": "c2", "start": 0, "end": 2},
        {"element_id": "c3", "start": 0, "end": 4},
        {"element_id": "c7", "start": 0, "end": 6},
    ]
    assert "c4" not in table.metadata["cell_ids"]
    assert table.metadata["source_table_ids"] == ["t1", "t2"]
    assert table.metadata["page_numbers"] == [1, 2]
    assert "cell_crop.png" in table.metadata["image_paths"]
    assert table.metadata["figure_ids"] == []
    assert table.metadata["row_image_refs"] == [
        {"row_index": 1, "column_index": 1, "cell_ids": ["c3", "c7"],
         "figure_ids": [], "image_paths": ["cell_crop.png"]}]
    assert any(u.metadata.get("figure_ids") == ["f-inline"] and
               u.metadata["element_type"] == "image" for u in units)

    bundle = split_documents(units, chunk_size=32)
    table_children = [c for c in bundle.children if c.metadata["element_type"] == "table"]
    assert len(table_children) == 1  # 长表也不得拆碎
    assert table_children[0].page_content == table.page_content
    assert table_children[0].metadata["is_atomic"] is True
    assert table_children[0].metadata["oversized_atomic"] is True
    assert "处理：检查接线后重新启动。" in table_children[0].page_content


def test_oversized_table_splits_by_complete_rows_and_repeats_header():
    doc = record()
    table = doc.tables[0]
    logical = doc.logical_tables[0]
    for row_index in range(2, 7):
        for column_index, text in enumerate((
            f"故障{row_index}" + "甲" * 110,
            f"处理{row_index}" + "乙" * 110,
        )):
            cell_id = f"large-c{row_index}-{column_index}"
            table.cells.append(TableCellRecord(
                cell_id=cell_id, table_id="t1", page_number=1,
                row_index=row_index, column_index=column_index, text=text,
            ))
            logical.cells.append(LogicalTableCellRecord(
                logical_cell_id=f"large-l{row_index}-{column_index}",
                row_index=row_index, column_index=column_index, text=text,
                source_cell_ids=[cell_id], page_numbers=[1],
            ))

    table_unit = next(unit for unit in build_structured_documents(doc)
                      if unit.metadata["element_type"] == "table")
    bundle = split_documents([table_unit], chunk_size=500)
    chunks = [chunk for chunk in bundle.children if chunk.metadata["element_type"] == "table"]

    assert len(chunks) > 1
    assert 1 <= len(bundle.parents) <= len(chunks)
    parent_ids = {parent.metadata["parent_id"] for parent in bundle.parents}
    assert all(chunk.metadata["parent_id"] in parent_ids for chunk in chunks)
    for chunk in chunks:
        assert set(chunk.metadata["source_unit_ids"]) == set(chunk.metadata["cell_ids"])
        assert {span["element_id"] for span in chunk.metadata["source_spans"]} <= set(
            chunk.metadata["cell_ids"])
    assert all("表头：" in chunk.page_content for chunk in chunks)
    assert all(chunk.metadata["table_part_count"] == len(chunks) for chunk in chunks)
    assert all(chunk.metadata["oversized_atomic"] is False for chunk in chunks)
    for chunk in chunks:
        assert chunk.metadata["raw_table_html"] is None
        assert "FULL_TABLE_ONLY" not in embedding_text_for(chunk)
        row_indices = chunk.metadata["table_row_indices"]
        assert len(row_indices) == chunk.metadata["table_part_row_count"]
        for row_index in row_indices:
            if row_index >= 2:
                assert f"故障{row_index}" in chunk.page_content
                assert f"处理{row_index}" in chunk.page_content
        assert chunk.metadata["parent_id"] in {
            parent.metadata["parent_id"] for parent in bundle.parents
        }


def test_oversized_html_table_parts_embed_only_their_rows():
    doc = record()
    doc.tables[0].raw_html = (
        "<table><tr><td>FULL_TABLE_ONLY " + "placeholder " * 160 + "</td></tr></table>")
    for row_index in range(2, 7):
        for column_index, text in enumerate((f"故障{row_index}" + "甲" * 110,
                                             f"处理{row_index}" + "乙" * 110)):
            cell_id = f"html-c{row_index}-{column_index}"
            doc.tables[0].cells.append(TableCellRecord(
                cell_id=cell_id, table_id="t1", page_number=1,
                row_index=row_index, column_index=column_index, text=text))
            doc.logical_tables[0].cells.append(LogicalTableCellRecord(
                logical_cell_id=f"html-l{row_index}-{column_index}",
                row_index=row_index, column_index=column_index, text=text,
                source_cell_ids=[cell_id], page_numbers=[1]))
    source = next(unit for unit in build_structured_documents(doc)
                  if unit.metadata["element_type"] == "table")

    chunks = split_documents([source], chunk_size=500).children

    assert len(chunks) > 1
    assert all("FULL_TABLE_ONLY" not in embedding_text_for(chunk) for chunk in chunks)
    assert all(chunk.metadata["raw_table_html"] is None for chunk in chunks)
    assert all(chunk.metadata["embedding_input_sha256"] for chunk in chunks)


def test_picture_ocr_continuation_is_indexed_with_its_figure():
    doc = record()
    picture = next(block for block in doc.layout_blocks if block.block_id == "img")
    picture.text = "需要按照上面这几"
    picture.bbox = [30, 160, 200, 190]
    doc.layout_blocks.append(b("picture-continuation", 10, kind="paragraph",
                               text="个流程检查。", sid="s3", page=2))
    doc.layout_blocks[-1].bbox = [30, 194, 280, 220]
    rebuild_text_views(doc)

    units = build_structured_documents(doc)
    merged = [unit for unit in units if unit.metadata["element_type"] == "text"
              and "需要按照上面这几个流程检查。" in unit.page_content]

    assert len(merged) == 1
    assert merged[0].metadata["block_ids"] == ["img", "picture-continuation"]
    assert merged[0].metadata["figure_ids"] == ["f-standalone"]
    assert not any(unit.metadata["element_type"] == "image"
                   and "f-standalone" in unit.metadata["figure_ids"] for unit in units)


def test_physical_tables_fallback_without_logical():
    doc = record()
    doc.logical_tables.clear()
    tables = [u for u in build_structured_documents(doc)
              if u.metadata["element_type"] == "table"]
    assert {u.metadata["table_id"] for u in tables} == {"t1", "t2"}
    assert all(u.metadata["is_atomic"] for u in tables)
    assert all(u.metadata["cell_ids"] for u in tables)


def test_source_html_table_is_retained_in_chunk_content():
    doc = record()
    source_html = "<table><tr><td>压力</td><td>20 MPa</td></tr></table>"
    doc.tables[0].raw_html = source_html

    table = next(unit for unit in build_structured_documents(doc)
                 if unit.metadata["element_type"] == "table")

    assert source_html in table.page_content
    assert table.metadata["raw_table_html"] == source_html


def test_stale_source_html_is_excluded_when_cleaned_cells_change():
    doc = record()
    doc.logical_tables.clear()
    source_html = "<table><tr><td>黑屏</td><td>检查接线</td></tr></table>"
    doc.tables[0].raw_html = source_html
    changed_cell = next(cell for cell in doc.tables[0].cells if cell.cell_id == "c2")
    changed_cell.normalized_text = "人工复核后的内容"

    table = next(unit for unit in build_structured_documents(doc)
                 if unit.metadata["element_type"] == "table"
                 and unit.metadata["table_id"] == "t1")

    assert "人工复核后的内容" in table.page_content
    assert "黑屏" not in table.page_content
    assert source_html not in table.page_content
    assert table.metadata["raw_table_html"] is None
    assert "人工复核后的内容" in embedding_text_for(table)


def test_standalone_image_and_jsonl_metadata(tmp_path):
    units = build_structured_documents(record())
    pics = [u for u in units if u.metadata["element_type"] == "image"]
    assert {tuple(picture.metadata["figure_ids"]) for picture in pics} == {
        ("f-inline",), ("f-standalone",)}
    standalone = next(picture for picture in pics
                      if picture.metadata["figure_ids"] == ["f-standalone"])
    assert standalone.metadata["image_paths"] == ["service.png"]
    assert standalone.metadata["heading_path"] == ["总览", "日常保养"]
    bundle = split_documents(units, chunk_size=500)
    file = write_documents_jsonl(bundle.children, tmp_path / "chunks.jsonl")
    rows = [json.loads(line) for line in file.read_text(encoding="utf8").splitlines()]
    assert all(row["metadata"]["element_type"] in ("table", "text", "image") for row in rows)
    assert all("heading_path" in row["metadata"] for row in rows)
    assert any(row["metadata"].get("row_image_refs") for row in rows)
    rerun = split_documents(build_structured_documents(record()), chunk_size=500)
    assert [c.metadata["chunk_id"] for c in bundle.children] == [c.metadata["chunk_id"] for c in rerun.children]


def test_cross_page_logical_paragraph_preserves_source_ids():
    doc = record()
    doc.paragraphs = [LogicalParagraphRecord(
        paragraph_id="p1", text="先检查电源，然后检查电缆。",
        source_block_ids=["note1", "note2"], page_numbers=[1, 2],
        section_id="s2", across_pages=True)]
    units = build_structured_documents(doc)
    text = [u for u in units if u.metadata["element_type"] == "text"
            and "先检查电源" in u.page_content]
    assert len(text) == 1
    assert text[0].metadata["block_ids"] == ["note1", "note2"]
    assert text[0].metadata["page_numbers"] == [1, 2]


def test_header_only_table_keeps_mixed_cell_image():
    doc = record()
    doc.tables[0].cells[0].cell_image_path = "heading_icon.png"
    unit = [u for u in build_structured_documents(doc)
            if u.metadata["element_type"] == "table"][0]
    assert "第1行（表头）" in unit.page_content
    assert "heading_icon.png" in unit.page_content
    assert any(ref["row_index"] == 0 for ref in unit.metadata["row_image_refs"])


def test_parser_mislabeled_first_data_row_is_not_global_header():
    """真实 ODL 样例会把每页第一行编号 2/5/11 错标为列标题，不能照单全收。"""
    doc = record()
    doc.logical_tables.clear()
    for cell in doc.tables[0].cells:
        if cell.row_index == 0 and cell.column_index == 0:
            cell.text = "11"
    for cell in doc.tables[0].cells:
        if cell.row_index == 0 and cell.column_index == 1:
            cell.text = "这是第11条问题的解决方案，不是真正的表头"
    table = next(u for u in build_structured_documents(doc)
                 if u.metadata["element_type"] == "table" and u.metadata["table_id"] == "t1")
    assert table.metadata["header_row_indices"] == []
    assert table.metadata["header_source"] == "unknown"
    assert "第1行：第1列：11" in table.page_content
    assert "表头：" not in table.page_content


def test_merged_rowspan_header_context_repeated():
    """rowspan 行标题延续到后续行，保留上一行的语义上下文。"""
    doc = record()
    doc.logical_tables.clear()
    table = doc.tables[0]
    table.cells = [
        TableCellRecord(cell_id="rowhead", table_id="t1", row_index=0, column_index=0,
                        row_span=2, row_header=True, text="电源相关故障", page_number=1),
        TableCellRecord(cell_id="detail1", table_id="t1", row_index=0, column_index=1,
                        text="无法启动", page_number=1),
        TableCellRecord(cell_id="detail2", table_id="t1", row_index=1, column_index=1,
                        text="无指示灯", page_number=1),
    ]
    unit = next(u for u in build_structured_documents(doc)
                if u.metadata["element_type"] == "table" and u.metadata["table_id"] == "t1")
    assert "第2行：行标题=电源相关故障" in unit.page_content
    assert {x["source_cell_ids"][0] for x in unit.metadata["cell_provenance"]} == {
        "rowhead", "detail1", "detail2"}


def test_table_without_cells_keeps_parser_raw_text():
    """表格单元格完全缺失时，允许扁平解析原文兜底但不伪造行列。"""
    doc = record()
    doc.logical_tables.clear()
    doc.tables[0].cells.clear()
    doc.layout_blocks[4].text = "未能拆成单元格的原始表格文字"
    table = next(u for u in build_structured_documents(doc)
                 if u.metadata["element_type"] == "table" and u.metadata["table_id"] == "t1")
    assert table.metadata["table_structure_missing"] is True
    assert "未能拆成单元格的原始表格文字" in table.page_content
    assert table.metadata["cell_ids"] == []


def test_atomic_table_is_a_hard_boundary_for_nearby_text():
    """同一章节中表格前后的短句不能合为一个子块，否则会污染上下文。"""
    units = build_structured_documents(record())
    bundle = split_documents(units, chunk_size=500)
    text_children = [c for c in bundle.children if c.metadata["element_type"] == "text"]
    assert any("先检查电源" in c.page_content for c in text_children)
    assert any("然后检查电缆" in c.page_content for c in text_children)
    assert not any("先检查电源" in c.page_content and "然后检查电缆" in c.page_content
                   for c in text_children)
    parent = next(p for p in bundle.parents if p.metadata["section_id"] == "s2"
                  and p.metadata["element_type"] == "text")
    assert "先检查电源" in parent.page_content and "然后检查电缆" in parent.page_content


def test_long_heading_metadata_preserved_without_overflowing_text_chunk():
    """标题过长时不应挤占正文的全部嵌入窗口，标题路径仍在 metadata。"""
    title = "超长标题" * 25
    source = FakeDocument("请依次检查电源和驱动器后重新启动。" * 5,
                          {"doc_id": "d", "section_id": "s", "heading_path": [title],
                           "element_type": "text", "block_ids": ["b1"], "page_numbers": [1]})
    bundle = split_documents([source], chunk_size=36)
    assert len(bundle.children) > 1
    assert all(len(c.page_content) <= 36 for c in bundle.children)
    assert all(c.metadata["heading_path"] == [title] for c in bundle.children)


def test_consecutive_numbered_items_keep_boundaries_and_continuation_text():
    source = FakeDocument(
        "1. 检查气压是否正常，范围为 0.4-0.8 MPa。\n续行仍属于项目一。\n\n"
        "2. 检查阀门。\n\n"
        "3. 检查台面。",
        {"doc_id": "d", "section_id": "s", "heading_path": ["故障排查"],
         "element_type": "text", "block_ids": ["recovered"], "page_numbers": [3]},
    )

    bundle = split_documents([source], chunk_size=500)
    children = [child for child in bundle.children if child.metadata["element_type"] == "text"]

    assert len(children) == 3
    assert "续行仍属于项目一" in children[0].page_content
    assert "0.4-0.8 MPa" in children[0].page_content
    assert all(
        f"\n{number}. " in child.page_content
        for number, child in enumerate(children, start=1)
    )
    assert "检查气压" in bundle.parents[0].page_content
    assert "检查台面" in bundle.parents[0].page_content


def test_consecutive_chinese_numbered_steps_keep_chunk_boundaries():
    source = FakeDocument(
        "一、检查电源。\n此行仍属于第一步。\n二、检查气路。\n三、恢复运行。",
        {"doc_id": "d", "section_id": "s", "heading_path": ["操作步骤"],
         "element_type": "text", "block_ids": ["steps"], "page_numbers": [1]},
    )

    bundle = split_documents([source], chunk_size=500)
    children = [child for child in bundle.children if child.metadata["element_type"] == "text"]

    assert len(children) == 3
    assert "此行仍属于第一步" in children[0].page_content
    assert [f"{number}、" in child.page_content
            for number, child in zip(("一", "二", "三"), children)] == [True, True, True]


def test_repeated_text_chunks_keep_ordered_source_spans():
    text = "重复段。重复段。重复段。"
    source = FakeDocument(text, {
        "doc_id": "d", "section_id": "s", "element_type": "text",
        "page_numbers": [1], "block_ids": ["b1"], "source_unit_ids": ["p1"],
        "source_spans": [{"element_id": "p1", "start": 10, "end": 22}],
    })

    children = split_documents([source], chunk_size=4).children

    assert [child.page_content for child in children] == [
        "重复段", "。重复段", "。重复段", "。",
    ]
    assert [child.metadata["source_spans"] for child in children] == [
        [{"element_id": "p1", "start": 10, "end": 13}],
        [{"element_id": "p1", "start": 13, "end": 17}],
        [{"element_id": "p1", "start": 17, "end": 21}],
        [{"element_id": "p1", "start": 21, "end": 22}],
    ]


def test_overlapping_repeated_chunks_keep_direct_source_offsets():
    text = "abcabcabcabc"
    source = FakeDocument(text, {
        "doc_id": "d", "section_id": "s", "element_type": "text",
        "page_numbers": [1], "block_ids": ["b1"], "source_unit_ids": ["p1"],
        "source_spans": [{"element_id": "p1", "start": 40, "end": 52}],
    })

    children = split_documents([source], chunk_size=6, chunk_overlap=3).children

    assert [child.page_content for child in children] == ["abcabc"] * 3
    assert [child.metadata["source_spans"] for child in children] == [
        [{"element_id": "p1", "start": 40, "end": 46}],
        [{"element_id": "p1", "start": 43, "end": 49}],
        [{"element_id": "p1", "start": 46, "end": 52}],
    ]


def test_consecutive_numbered_items_across_source_blocks_keep_boundaries():
    metadata = {"doc_id": "d", "section_id": "s", "heading_path": ["故障排查"],
                "element_type": "text", "page_numbers": [4]}
    sources = [
        FakeDocument("3. 检查材料。", {**metadata, "block_ids": ["item3"]}),
        FakeDocument("4. 检查台面。", {**metadata, "block_ids": ["item4"]}),
    ]

    bundle = split_documents(sources, chunk_size=500)
    children = [child for child in bundle.children if child.metadata["element_type"] == "text"]

    assert len(children) == 2
    assert [child.metadata["block_ids"] for child in children] == [["item3"], ["item4"]]
    assert "3. 检查材料。" in bundle.parents[0].page_content
    assert "4. 检查台面。" in bundle.parents[0].page_content


def test_nonconsecutive_numbers_remain_in_one_text_source():
    source = FakeDocument(
        "1. 第一项。\n\n3. 第三项。",
        {"doc_id": "d", "section_id": "s", "heading_path": ["说明"],
         "element_type": "text", "block_ids": ["nonconsecutive"], "page_numbers": [1]},
    )

    bundle = split_documents([source], chunk_size=500)
    children = [child for child in bundle.children if child.metadata["element_type"] == "text"]

    assert len(children) == 1
    assert "1. 第一项。" in children[0].page_content
    assert "3. 第三项。" in children[0].page_content


def test_missing_parser_header_inferred_only_from_strong_header_terms():
    """真实故障表首行“故障现象/排除方法”即使未标 th，也应给数据行带表头。"""
    doc = record()
    doc.logical_tables.clear()
    table = doc.tables[0]
    table.cells[0].text = "故障现象"
    table.cells[1].text = "排除方法"
    table.cells[0].column_header = False
    table.cells[1].column_header = False
    table.cells[2].text = "黑屏"
    table.cells[3].text = "检查电源"
    chunks = build_structured_documents(doc)
    target = next(x for x in chunks if x.metadata["element_type"] == "table"
                  and x.metadata["table_id"] == "t1")
    assert target.metadata["header_row_indices"] == [0]
    assert target.metadata["header_source"] == "inferred_from_header_terms"
    assert "故障现象：黑屏" in target.page_content
    assert "排除方法：检查电源" in target.page_content

def test_real_single_page_drawing_uses_general_layout_content():
    root = Path(__file__).resolve().parents[1] / "data"
    doc_id = "25628df08cdf340c"
    record = DocumentRecord.model_validate_json(
        (root / "cleaned" / f"{doc_id}_layout.json").read_bytes())
    source_id = f"{doc_id}_vector_page_0001"
    asset = next(
        row for line in (root / "assets" / doc_id / "assets.jsonl").read_text(
            encoding="utf-8").splitlines()
        if (row := json.loads(line)).get("figure_id") == source_id
    )
    assets = AssetBundle(figure_refs={source_id: [asset["asset_ref"]]}, records=[asset])

    def child_content(document, document_assets):
        bundle = split_documents(build_structured_documents(document, document_assets), chunk_size=500)
        return [
            (chunk.metadata["element_type"], chunk.page_content,
             chunk.metadata["source_unit_ids"])
            for chunk in bundle.children
        ]

    original = child_content(record, assets)
    # 文档身份与资产身份同步替换，保持同文档图文关系及计长输入一致。
    renamed_assets = AssetBundle(
        figure_refs=assets.figure_refs, records=[{**asset, "doc_id": "another-document"}])
    other_id = child_content(
        record.model_copy(update={"doc_id": "another-document"}), renamed_assets)

    assert original == other_id
    assert any(kind == "text" and "3032滚筒装配图" in content
               and source_id in source_ids for kind, content, source_ids in original)
    assert any(kind == "text" and "传动辊" in content
               for kind, content, _ in original)
    assert any(kind == "table" for kind, _, _ in original)


def test_real_417_p04_keeps_numbered_ocr_when_figure_is_already_linked():
    root = Path(__file__).resolve().parents[1] / "data"
    doc_id = "417ac9b898fe7e2f"
    record = DocumentRecord.model_validate_json(
        (root / "cleaned" / f"{doc_id}_layout.json").read_bytes())
    source_id = f"{doc_id}_block_00030"
    source = next(block for block in record.layout_blocks if block.block_id == source_id)
    figure_id = source.figure_id
    assets = AssetBundle(figure_refs={figure_id: ["assets/p04.jpg"]})

    bundle = split_documents(build_structured_documents(record, assets), chunk_size=500)

    matching = [chunk for chunk in bundle.children if source.text in chunk.page_content]
    assert len(matching) == 1
    chunk = matching[0]
    assert chunk.metadata["page_numbers"] == [4]
    assert figure_id in chunk.metadata["figure_ids"]
    assert chunk.metadata["source_spans"] == [
        {"element_id": source_id, "start": 0, "end": 30}]


def test_recursive_chunking_preserves_parent_and_child_ids(tmp_path):
    """正文递归分块后保留父子 ID，并支持写出与读回 JSONL。"""
    doc = FakeDocument("修改板层设置" * 40, {"doc_id": "sample", "section_id": "s", "node_type": "text"})
    result = split_documents([doc], chunk_size=20)
    assert len(result.parents) == 1
    assert len(result.children) > 1
    assert all(c.metadata["parent_id"] == result.parents[0].metadata["parent_id"] for c in result.children)
    assert all(c.metadata["chunk_id"] for c in result.children)
    file = write_documents_jsonl(result.children, tmp_path / "chunks.jsonl")
    assert file.exists()
    rows = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == len(result.children)
    for row, child in zip(rows, result.children, strict=True):
        assert row["page_content"] == child.page_content
        assert row["metadata"]["chunk_id"] == child.metadata["chunk_id"]
        assert row["metadata"]["parent_id"] == child.metadata["parent_id"]
        assert row["metadata"]["doc_id"] == "sample"


def test_bge_requires_local_weights(tmp_path):
    """BGE-M3 缺少本地权重目录时抛出 FileNotFoundError。"""
    from qy_rag.embedding.bge_m3 import BgeM3Embedder

    with pytest.raises(FileNotFoundError):
        BgeM3Embedder(tmp_path / "missing-model", model_server_url="")


def test_explicit_figure_ref_binds_without_attaching_unrelated_same_page_render():
    """正文只继承明确图号关系，不因同页存在整图而建立关联。"""
    doc = DocumentRecord(
        doc_id="bom-doc",
        source_path="BOM.pdf",
        title="BOM清单",
        parser="mineru",
        pages=[PageRecord(page_number=1, page_image="p1.png"), PageRecord(page_number=2, page_image="p2.png")],
        sections=[SectionRecord(section_id="s1", title="零件清单", level=1, page_number=1, heading_block_id="h1")],
        layout_blocks=[
            b("h1", 0, kind="heading", text="零件清单", sid="s1", page=1),
            b("p1", 1, kind="paragraph", text="件号 10 为轴承座。", sid="s1", page=1),
            b("p2", 2, kind="paragraph", text="装配步骤参见图 2。", sid="s1", page=2),
            b("img2", 3, kind="picture", fid="fig-2", sid="s1", page=2),
        ],
        figures=[
            FigureRecord(figure_id="fig-2", page_number=2, image_path="fig2.png", caption="图 2 轴承座安装示意图", reading_order=3),
        ],
    )
    assets = AssetBundle(
        figure_refs={"bom_vec_p1": ["assets/bom-doc/p1_vec.png"], "fig-2": ["assets/bom-doc/fig2.png"]},
        records=[
            {
                "doc_id": "bom-doc",
                "figure_id": "bom_vec_p1",
                "element_id": "bom_vec_p1",
                "page_no": 1,
                "render_method": "pymupdf_page",
                "render_dpi": 300,
                "source_pdf_name": "BOM.pdf",
                "source_pdf_sha256": "sha-bom",
                "parser_name": "mineru",
                "asset_ref": "assets/bom-doc/p1_vec.png",
            },
            {
                "doc_id": "bom-doc",
                "figure_id": "fig-2",
                "element_id": "fig-2",
                "page_no": 2,
                "source_pdf_name": "BOM.pdf",
                "source_pdf_sha256": "sha-bom",
                "asset_ref": "assets/bom-doc/fig2.png",
            },
        ],
    )

    docs = build_structured_documents(doc, assets)
    p1_doc = next(d for d in docs if "件号 10 为轴承座" in d.page_content)
    p2_doc = next(d for d in docs if "装配步骤参见图 2" in d.page_content)

    assert "bom_vec_p1" not in p1_doc.metadata["figure_ids"]
    assert p1_doc.metadata["image_bindings"] == []
    assert "![asset]" not in p1_doc.page_content
    assert "fig-2" in p2_doc.metadata["figure_ids"]
    assert "![asset]" not in p2_doc.page_content


def test_image_search_text_excludes_cad_model_noise_and_embedding_synthesizes_fallback():
    """图片语义文本排除 Model 噪声并保留图名/图注/图内文字，缺 semantic_text 时由元数据合成。"""
    doc = DocumentRecord(
        doc_id="cad-img",
        source_path="3032滚筒装配图.pdf",
        title="Model",
        parser="mineru",
        pages=[PageRecord(page_number=1, page_image="p1.png")],
        sections=[SectionRecord(section_id="s-model", title="Model", level=1, page_number=1, heading_block_id="h1")],
        layout_blocks=[
            b("h1", 0, kind="heading", text="Model", sid="s-model", page=1),
            b("img1", 1, kind="picture", text="10 滚筒轴 3032-A-01", fid="f1", sid="s-model", page=1),
        ],
        figures=[
            FigureRecord(figure_id="f1", page_number=1, image_path="f1.png", caption="图 1 滚筒总成", reading_order=1),
        ],
    )
    docs = build_structured_documents(doc)
    img_doc = next(d for d in docs if d.metadata["element_type"] == "image")
    sem = img_doc.metadata["semantic_text"]

    assert "文档标题：Model" not in sem
    assert "章节路径：Model" not in sem
    assert "3032滚筒装配图.pdf" in sem
    assert "图 1 滚筒总成" in sem
    assert "10 滚筒轴 3032-A-01" in sem

    fallback_doc = FakeDocument(
        "![asset](assets/cad-img/f1.png)",
        {
            "element_type": "image",
            "source_pdf_name": "3032滚筒装配图.pdf",
            "figure_title": "图 1 滚筒总成",
            "heading_path": ["Model", "滚筒组件"],
            "image_text": "10 滚筒轴",
        },
    )
    encoded = embedding_text_for(fallback_doc)
    assert encoded is not None
    assert "3032滚筒装配图.pdf" in encoded
    assert "图 1 滚筒总成" in encoded
    assert "滚筒组件" in encoded
    assert "10 滚筒轴" in encoded
    assert "Model" not in encoded


def test_table_banner_title_and_headers_repeat_across_split_chunks():
    doc = record()
    doc.tables[0].cells.clear()
    doc.logical_tables[0].cells.clear()
    rows = [
        [(0, 4, "A轴 750W 驱动参数")],
        [(0, 1, "参数号"), (1, 1, "参数说明"), (2, 1, "设定值"), (3, 1, "备注")],
    ]
    for idx in range(1, 15):
        rows.append([
            (0, 1, f"P8-{idx:02d}"),
            (1, 1, f"增益控制参数项 {idx}"),
            (2, 1, f"{idx * 10}.0 Hz"),
            (3, 1, f"说明内容与出厂核对条目 {idx}，用于触发多块拆分"),
        ])
    doc.tables[0].num_rows = len(rows)
    doc.tables[0].num_cols = 4
    doc.logical_tables[0].num_cols = 4
    for row_index, row in enumerate(rows):
        for col_index, col_span, text in row:
            cell_id = f"b-{row_index}-{col_index}"
            doc.tables[0].cells.append(TableCellRecord(
                cell_id=cell_id, table_id="t1", page_number=1,
                row_index=row_index, column_index=col_index, col_span=col_span, text=text))
            doc.logical_tables[0].cells.append(LogicalTableCellRecord(
                logical_cell_id=f"lb-{row_index}-{col_index}",
                row_index=row_index, column_index=col_index, col_span=col_span, text=text,
                source_cell_ids=[cell_id], page_numbers=[1]))

    table_doc = next(u for u in build_structured_documents(doc) if u.metadata["element_type"] == "table")
    chunks = split_documents([table_doc], chunk_size=350).children

    assert len(chunks) > 1
    assert all("表格标题：A轴 750W 驱动参数" in c.page_content for c in chunks)
    assert all("表头：1列=参数号；2列=参数说明；3列=设定值；4列=备注" in c.page_content for c in chunks)


def test_table_leading_empty_row_still_infers_column_headers():
    doc = record()
    doc.tables[0].cells.clear()
    doc.logical_tables[0].cells.clear()
    rows = [
        [(0, 2, ""), (2, 1, "")],
        [(0, 1, "参数号"), (1, 1, "参数说明"), (2, 1, "设定值")],
        [(0, 1, "P1-37"), (1, 1, "惯量比"), (2, 1, "2.8")],
    ]
    doc.tables[0].num_rows = len(rows)
    doc.tables[0].num_cols = 3
    doc.logical_tables[0].num_cols = 3
    for row_index, row in enumerate(rows):
        for col_index, col_span, text in row:
            cell_id = f"e-{row_index}-{col_index}"
            doc.tables[0].cells.append(TableCellRecord(
                cell_id=cell_id, table_id="t1", page_number=1,
                row_index=row_index, column_index=col_index, col_span=col_span, text=text))
            doc.logical_tables[0].cells.append(LogicalTableCellRecord(
                logical_cell_id=f"le-{row_index}-{col_index}",
                row_index=row_index, column_index=col_index, col_span=col_span, text=text,
                source_cell_ids=[cell_id], page_numbers=[1]))

    table_doc = next(u for u in build_structured_documents(doc) if u.metadata["element_type"] == "table")

    assert "表头：1列=参数号；2列=参数说明；3列=设定值" in table_doc.page_content
    assert "参数号：P1-37；参数说明：惯量比；设定值：2.8" in table_doc.page_content
