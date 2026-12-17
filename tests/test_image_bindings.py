"""非 VLM 图文关系的来源和切片契约。"""
import pytest
import pymupdf

from langchain_core.documents import Document
from qy_rag.ingestion.assets import AssetBundle
from qy_rag.ingestion.structured_chunking import build_structured_documents
from qy_rag.ingestion.chunk_pipeline import split_documents
from qy_rag.schemas.document import DocumentRecord, FigureRecord, LayoutBlockRecord
from qy_rag.schemas.retrieval import select_image_bindings
from qy_rag.ingestion.image_binding import enrich_asset_sources


def test_same_page_image_is_not_bound_without_source_relation():
    record = DocumentRecord(doc_id="doc", source_path="manual.pdf", layout_blocks=[
        LayoutBlockRecord(block_id="text", page_number=1, reading_order=0, page_order=0,
            kind="paragraph", label="paragraph", text="无关的维护说明")])
    assets = AssetBundle(figure_refs={"page1": ["assets/doc/page.png"]}, records=[{"doc_id": "doc", "figure_id": "page1", "element_id": "page1",
        "page_no": 1, "asset_ref": "assets/doc/page.png", "render_method": "pymupdf_page",
        "source_pdf_sha256": "a" * 64, "source_pdf_name": "manual.pdf",
        "parser_name": "pymupdf", "render_dpi": 300}])
    docs = build_structured_documents(record, assets)
    text = next(doc for doc in docs if doc.metadata["element_type"] == "text")
    assert text.metadata["image_bindings"] == []


def test_explicit_hyphenated_figure_reference_binds_cross_page():
    record = DocumentRecord(doc_id="doc", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="fig", page_number=2, image_path="figure.png", caption="图 3-2 调压阀")],
        layout_blocks=[LayoutBlockRecord(block_id="text", page_number=1, reading_order=0,
            page_order=0, kind="paragraph", label="paragraph", text="结构见图 3-2。")])
    assets = AssetBundle(figure_refs={"fig": ["assets/doc/figure.png"]}, records=[{
        "doc_id": "doc", "figure_id": "fig", "element_id": "fig", "page_no": 2,
        "asset_ref": "assets/doc/figure.png", "figure_title": "图 3-2 调压阀"}])
    documents = build_structured_documents(record, assets)
    text = next(doc for doc in documents if doc.metadata["element_type"] == "text")
    bindings = text.metadata.get("image_bindings", [])
    assert len(bindings) == 1
    assert bindings[0]["page_no"] == 2
    assert bindings[0]["relation_type"] == "figure_reference"
    assert bindings[0]["source_unit_ids"] == ["text"]
    assert text.metadata["page_numbers"] == [1]


def test_parent_merges_bindings_while_children_keep_their_own_sources():
    documents = []
    for index in range(2):
        unit = f"unit-{index}"
        binding = {"source_unit_ids": [unit], "asset_ref": f"assets/doc/{index}.png",
                   "figure_id": None, "page_no": 1, "relation_type": "parser", "evidence": {}}
        documents.append(Document(page_content="操作说明" * 15,
            metadata={"doc_id": "doc", "element_type": "text", "section_id": "s",
                "page_numbers": [1], "source_unit_ids": [unit], "image_bindings": [binding]}))
    bundle = split_documents(documents, chunk_size=70, chunk_overlap=0)
    assert len(bundle.parents[0].metadata["image_bindings"]) == 2
    for child in bundle.children:
        assert all(set(item["source_unit_ids"]) <= set(child.metadata["source_unit_ids"])
                   for item in child.metadata["image_bindings"])


@pytest.mark.parametrize("spans,expected", [([], 0), ([{"element_id": "p", "start": 0, "end": 10}], 0),
    ([{"element_id": "p", "start": 10, "end": 20}], 1)])
def test_character_anchored_binding_requires_overlap(spans, expected):
    metadata = {"source_unit_ids": ["p"], "source_spans": spans, "image_bindings": [{
        "source_unit_ids": ["p"], "asset_ref": "assets/doc/f.png", "page_no": 2,
        "relation_type": "figure_reference", "evidence": {
            "source_spans": [{"element_id": "p", "start": 10, "end": 15}]}}]}
    assert len(select_image_bindings(metadata)) == expected


def test_duplicate_figure_numbers_are_reviewed_instead_of_arbitrarily_bound():
    record = DocumentRecord(doc_id="doc", source_path="manual.pdf", layout_blocks=[
        LayoutBlockRecord(block_id="p", page_number=1, reading_order=0, page_order=0,
            kind="paragraph", label="paragraph", text="见图 3-2。")])
    assets = AssetBundle(records=[{"asset_ref": f"assets/doc/{index}.png", "page_no": index + 1,
        "figure_id": f"figure-{index}", "figure_title": "图3-2"} for index in range(2)])
    doc, = build_structured_documents(record, assets)
    assert doc.metadata["image_bindings"] == []
    assert doc.metadata["image_binding_reviews"] == [{
        "reason": "ambiguous_figure_number", "figure_no": "3-2"}]


def test_geometric_caption_requires_unique_figure_and_no_intervening_text():
    caption = LayoutBlockRecord(block_id="caption", page_number=1, reading_order=2,
        page_order=2, kind="caption", label="caption", text="图2 阀门", bbox=[0, 110, 100, 125])
    record = DocumentRecord(doc_id="doc", source_path="manual.pdf", layout_blocks=[caption])
    sources = [{"asset_kind": "figure", "page_no": 1, "bbox": [0, 0, 100, 100]}]
    enrich_asset_sources(record, sources)
    assert sources[0]["caption"] == caption.text
    assert sources[0]["figure_no"] == ["2"]
    assert sources[0]["related_element_ids"] == ["caption"]
    competing = [{"asset_kind": "figure", "page_no": 1, "bbox": [0, 0, 100, 100]}
                 for _ in range(2)]
    enrich_asset_sources(record, competing)
    assert all(not source.get("caption") for source in competing)
    assert all(source["image_binding_reviews"] for source in competing)


def test_native_text_extraction_keeps_only_the_image_region(tmp_path):
    from qy_rag.ingestion.assets import extract_native_image_text
    pdf_path = tmp_path / "diagram.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=300)
        page.insert_text((20, 50), "VALVE-123")
        page.insert_text((250, 250), "UNRELATED")
        pdf.save(pdf_path)
    record = DocumentRecord(doc_id="doc", source_path=str(pdf_path))
    source = {"page_no": 1, "bbox": [0, 0, 200, 100]}
    extract_native_image_text(pdf_path, [source])
    assert source["image_text_status"] == "extracted"
    assert "VALVE-123" in source["image_text"]
    assert "UNRELATED" not in source["image_text"]


def test_bound_native_diagram_text_is_in_embedding_but_not_quoteable_content():
    from qy_rag.embedding.text_input import embedding_text_for
    doc = Document(page_content="设备结构见配图。", metadata={"element_type": "text",
        "source_unit_ids": ["p"], "image_bindings": [{"source_unit_ids": ["p"],
            "asset_ref": "assets/doc/f.png", "page_no": 1, "relation_type": "parser",
            "evidence": {"image_text": "FILTER-123 Servo motor"}}]})
    assert "FILTER-123" in embedding_text_for(doc)
    assert "FILTER-123" not in doc.page_content


def test_embedding_excludes_foreign_source_and_sliced_out_diagram_text():
    from qy_rag.embedding.text_input import embedding_text_for
    bindings = [{"source_unit_ids": ["other"], "asset_ref": "assets/doc/a.png", "page_no": 1,
        "relation_type": "parser", "evidence": {"image_text": "FOREIGN"}},
        {"source_unit_ids": ["p"], "asset_ref": "assets/doc/b.png", "page_no": 2,
         "relation_type": "figure_reference", "evidence": {"image_text": "SLICED",
            "source_spans": [{"element_id": "p", "start": 20, "end": 30}]}}]
    doc = Document(page_content="本段说明", metadata={"element_type": "text", "source_unit_ids": ["p"],
        "source_spans": [{"element_id": "p", "start": 0, "end": 10}], "image_bindings": bindings})
    assert embedding_text_for(doc) == doc.page_content


def test_embedding_without_native_text_does_not_add_empty_labels():
    from qy_rag.embedding.text_input import embedding_text_for
    doc = Document(page_content="维护步骤", metadata={"element_type": "text",
        "source_unit_ids": ["p"], "image_bindings": [{"source_unit_ids": ["p"],
            "asset_ref": "assets/doc/f.png", "page_no": 1, "relation_type": "parser", "evidence": {}}]})
    assert embedding_text_for(doc) == doc.page_content


def test_native_text_extraction_uses_unrotated_pdf_coordinate_bounds(tmp_path):
    from qy_rag.ingestion.assets import extract_native_image_text
    pdf_path = tmp_path / "rotated.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=300)
        page.insert_text((310, 50), "ROTATED-123")
        page.set_rotation(90)
        pdf.save(pdf_path)
    source = {"page_no": 1, "bbox": [300, 20, 390, 70]}
    extract_native_image_text(pdf_path, [source])
    assert source["image_text_status"] == "extracted"
    assert "ROTATED-123" in source["image_text"]


def test_native_full_page_diagram_has_searchable_text_source_with_own_image():
    record = DocumentRecord(doc_id="doc", source_path="diagram.pdf")
    assets = AssetBundle(figure_refs={"diagram": ["assets/doc/page.png"]}, records=[{
        "doc_id": "doc", "figure_id": "diagram", "element_id": "diagram", "page_no": 1,
        "asset_ref": "assets/doc/page.png", "render_method": "pymupdf_page", "render_dpi": 300,
        "source_pdf_name": "diagram.pdf", "parser_name": "pymupdf", "image_text": "MOTOR-123"}])
    diagram, = build_structured_documents(record, assets)
    assert diagram.metadata["element_type"] == "text"
    assert diagram.metadata["is_diagram_text"] is True
    assert "MOTOR-123" in diagram.page_content
    assert diagram.metadata["image_bindings"][0]["asset_ref"] == "assets/doc/page.png"
    assert diagram.metadata["source_unit_ids"] == ["diagram"]
    assert not diagram.metadata.get("source_spans")


def test_unresolved_figure_number_is_recorded_for_review():
    record = DocumentRecord(doc_id="doc", source_path="manual.pdf", layout_blocks=[
        LayoutBlockRecord(block_id="p", page_number=1, reading_order=0, page_order=0,
            kind="paragraph", label="paragraph", text="见图99。")])
    doc, = build_structured_documents(record, AssetBundle())
    assert doc.metadata["image_bindings"] == []
    assert doc.metadata["image_binding_reviews"] == [{
        "reason": "unresolved_figure_number", "figure_no": "99"}]


def test_cad_drawing_title_block_binds_same_page_pymupdf_page():
    record = DocumentRecord(
        doc_id="cad",
        source_path="data/2516C型机-外壳爆炸图.PDF",
        layout_blocks=[
            LayoutBlockRecord(
                block_id="title_text",
                page_number=1,
                reading_order=0,
                page_order=0,
                kind="paragraph",
                label="paragraph",
                text="图号 3.3.02.00205 零件名称 外壳",
            ),
        ],
    )
    assets = AssetBundle(
        figure_refs={"cad_p1": ["assets/cad/cad_p0001_vector_300dpi.png"]},
        records=[{
            "doc_id": "cad",
            "figure_id": "cad_p1",
            "element_id": "cad_p1",
            "page_no": 1,
            "asset_ref": "assets/cad/cad_p0001_vector_300dpi.png",
            "render_method": "pymupdf_page",
            "source_pdf_sha256": "b" * 64,
            "source_pdf_name": "2516C型机-外壳爆炸图.PDF",
            "parser_name": "pymupdf",
            "render_dpi": 300,
        }],
    )
    docs = build_structured_documents(record, assets)
    text_doc = next(doc for doc in docs if doc.metadata["element_type"] == "text")
    bindings = text_doc.metadata["image_bindings"]
    assert len(bindings) == 1
    assert bindings[0]["asset_ref"] == "assets/cad/cad_p0001_vector_300dpi.png"
    assert bindings[0]["relation_type"] == "parser"
    assert bindings[0]["evidence"] == {"drawing_page": True}


def test_multi_row_table_with_row_images_splits_per_image_row():
    from qy_rag.schemas.document import TableRecord, TableCellRecord

    record = DocumentRecord(
        doc_id="doc",
        source_path="manual.pdf",
        tables=[
            TableRecord(
                table_id="t1",
                page_numbers=[1],
                reading_order=0,
                page_order=0,
                num_rows=3,
                num_cols=2,
                cells=[
                    TableCellRecord(table_id="t1", cell_id="h1", row_index=0, column_index=0, text="问题"),
                    TableCellRecord(table_id="t1", cell_id="h2", row_index=0, column_index=1, text="方案"),
                    TableCellRecord(table_id="t1", cell_id="c1", row_index=1, column_index=0, text="现象1", image_paths=["a1.png"]),
                    TableCellRecord(table_id="t1", cell_id="c2", row_index=1, column_index=1, text="说明1"),
                    TableCellRecord(table_id="t1", cell_id="c3", row_index=2, column_index=0, text="现象2", image_paths=["a2.png"]),
                    TableCellRecord(table_id="t1", cell_id="c4", row_index=2, column_index=1, text="说明2"),
                ],
            ),
        ],
    )
    assets = AssetBundle(
        figure_refs={"c1": ["assets/doc/a1.png"], "c3": ["assets/doc/a2.png"]},
        records=[
            {"doc_id": "doc", "figure_id": "c1", "element_id": "c1", "cell_id": "c1", "page_no": 1, "asset_ref": "assets/doc/a1.png"},
            {"doc_id": "doc", "figure_id": "c3", "element_id": "c3", "cell_id": "c3", "page_no": 1, "asset_ref": "assets/doc/a2.png"},
        ],
    )
    docs = build_structured_documents(record, assets)
    table_docs = [doc for doc in docs if doc.metadata["element_type"] == "table"]
    children = split_documents(table_docs, chunk_size=500, chunk_overlap=0).children
    assert len(children) == 2
    assert children[0].metadata["asset_ref"] == ["assets/doc/a1.png"]
    assert children[1].metadata["asset_ref"] == ["assets/doc/a2.png"]
