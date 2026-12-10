"""Regression tests for validation, deduplication and post-split image links."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from qy_rag.ingestion.post_chunk_cleaning import clean_chunk_documents, validate_chunk_documents
from qy_rag.schemas.deduplication import PageEquivalenceGroup


def _chunk(text, **metadata):
    base = {
        "doc_id": "doc001", "chunk_id": "chunk-1", "parent_id": "parent-1",
        "chunk_index": 0, "element_type": "text", "section_id": "section-1",
        "heading_path": ["二、无法回零"], "page_numbers": [3], "asset_ref": [],
        "image_paths": [], "block_ids": ["block-17"], "source_refs": [],
        "bboxes": [{"page_no": 3, "bbox": [10, 20, 30, 40]}],
    }
    return SimpleNamespace(page_content=text, metadata={**base, **metadata})




def test_exact_duplicate_chunks_merge_provenance_instead_of_losing_citations(tmp_path):
    first = _chunk(
        "重复正文", chunk_id="first", page_numbers=[1], block_ids=["block-1"],
        source_spans=[{"element_id": "p1", "start": 0, "end": 4}],
    )
    second = _chunk("重复正文", chunk_id="second", page_numbers=[2], block_ids=["block-2"],
                    bboxes=[{"page_no": 2, "bbox": [10, 20, 30, 40]}],
                    source_spans=[{"element_id": "p2", "start": 8, "end": 12}])

    cleaned, report = clean_chunk_documents([first, second], data_dir=tmp_path)

    assert report["duplicate_chunks_removed"] == 1
    assert len(cleaned) == 1
    assert cleaned[0].metadata["page_numbers"] == [1, 2]
    assert cleaned[0].metadata["block_ids"] == ["block-1", "block-2"]
    assert len(cleaned[0].metadata["bboxes"]) == 2
    assert cleaned[0].metadata["source_spans"] == [
        {"element_id": "p1", "start": 0, "end": 4},
        {"element_id": "p2", "start": 8, "end": 12},
    ]


def test_repeated_tables_on_verified_duplicate_pages_keep_both_source_records(tmp_path):
    document_id = "8c33f917fb892650"
    table_text = "表头：故障现象；处理方法\n故障现象：Err17；处理方法：检查接触器"
    first = _chunk(
        f"表格：{document_id}_table_0004_logical\n{table_text}",
        doc_id=document_id, chunk_id="page-4-table", parent_id="page-4-parent",
        element_type="table", page_numbers=[4], table_id=f"{document_id}_table_0004_logical",
        source_unit_ids=["page-4-unit"],
        source_table_ids=[f"{document_id}_table_0004"],
        cell_ids=[f"{document_id}_table_0004_cell_0001"],
        cell_provenance=[{"source_cell_ids": [f"{document_id}_table_0004_cell_0001"]}],
    )
    second = _chunk(
        f"表格：{document_id}_table_0005_logical\n{table_text}",
        doc_id=document_id, chunk_id="page-5-table", parent_id="page-5-parent",
        element_type="table", page_numbers=[5], table_id=f"{document_id}_table_0005_logical",
        source_unit_ids=["page-5-unit"],
        source_table_ids=[f"{document_id}_table_0005"],
        cell_ids=[f"{document_id}_table_0005_cell_0001"],
        cell_provenance=[{"source_cell_ids": [f"{document_id}_table_0005_cell_0001"]}],
    )
    page_group = PageEquivalenceGroup(
        group_id="duplicate-pages-4-5", doc_id=document_id,
        canonical_page_no=4, page_numbers=[4, 5], pixel_sha256="a" * 64,
    )

    cleaned, report = clean_chunk_documents(
        [first, second], data_dir=tmp_path, duplicate_page_groups=[page_group])

    assert report["duplicate_chunks_removed"] == 1
    assert len(cleaned) == 1
    metadata = cleaned[0].metadata
    assert metadata["page_numbers"] == [4, 5]
    assert metadata["page_equivalence_groups"] == [page_group.model_dump(mode="json")]
    assert metadata["duplicate_group_id"]
    assert [source["page_numbers"] for source in metadata["duplicate_sources"]] == [[4], [5]]
    assert [source["table_id"] for source in metadata["duplicate_sources"]] == [
        f"{document_id}_table_0004_logical", f"{document_id}_table_0005_logical",
    ]
    assert metadata["source_table_ids"] == [
        f"{document_id}_table_0004", f"{document_id}_table_0005",
    ]
    assert metadata["source_unit_ids"] == ["page-4-unit", "page-5-unit"]
    assert [source["source_unit_ids"] for source in metadata["duplicate_sources"]] == [
        ["page-4-unit"], ["page-5-unit"],
    ]
    assert cleaned[0].page_content.startswith(f"表格：{document_id}_table_0004_logical")


def test_page_local_table_ids_are_kept_without_pixel_verified_page_group(tmp_path):
    document_id = "8c33f917fb892650"
    body = "表头：故障现象；处理方法\n故障现象：Err17；处理方法：检查接触器"
    first = _chunk(f"表格：{document_id}_table_0004_logical\n{body}",
                   doc_id=document_id, chunk_id="page-4-table", element_type="table",
                   page_numbers=[4])
    second = _chunk(f"表格：{document_id}_table_0005_logical\n{body}",
                    doc_id=document_id, chunk_id="page-5-table", element_type="table",
                    page_numbers=[5])

    cleaned, report = clean_chunk_documents([first, second], data_dir=tmp_path)

    assert len(cleaned) == 2
    assert report["duplicate_chunks_removed"] == 0


def test_missing_asset_reference_is_removed_and_reported_as_binding_failure(tmp_path):
    missing = "assets/doc001/missing.png"
    chunk = _chunk(f"正文 ![asset]({missing})", asset_ref=[missing], image_paths=[missing])

    cleaned, report = clean_chunk_documents([chunk], data_dir=tmp_path)

    assert cleaned[0].metadata["asset_ref"] == []
    assert cleaned[0].metadata["image_paths"] == []
    assert "![asset]" not in cleaned[0].page_content
    assert report["binding_failures"] == [{
        "doc_id": "doc001", "chunk_id": cleaned[0].metadata["chunk_id"],
        "asset_ref": [missing], "failure_reason": "Asset reference does not resolve to a local file",
    }]




def test_json_validation_rejects_non_serializable_chunk_metadata():
    chunk = _chunk("正文", invalid_value={"not-json"})

    with pytest.raises(ValueError, match="chunk-1.*JSON"):
        validate_chunk_documents([chunk])


def test_exact_duplicate_merges_formal_image_bindings_from_both_sources(tmp_path):
    asset = "assets/doc001/image.png"
    path = tmp_path / asset
    path.parent.mkdir(parents=True)
    path.write_bytes(b"image")
    documents = []
    for index in range(2):
        unit = f"p{index}"
        binding = {"source_unit_ids": [unit], "asset_ref": asset, "page_no": 1,
                   "relation_type": "parser", "evidence": {}}
        documents.append(_chunk("重复正文", chunk_id=f"chunk-{index}", source_unit_ids=[unit],
            asset_ref=[asset], image_bindings=[binding]))
    cleaned, report = clean_chunk_documents(documents, data_dir=tmp_path)
    assert len(cleaned) == 1
    assert [b["source_unit_ids"] for b in cleaned[0].metadata["image_bindings"]] == [["p0"], ["p1"]]
    assert report["linked_image_text"] == 2


def test_missing_asset_removes_formal_binding_and_records_failure(tmp_path):
    asset = "assets/doc001/missing.png"
    binding = {"source_unit_ids": ["p"], "asset_ref": asset, "page_no": 1,
               "relation_type": "parser", "evidence": {}}
    cleaned, report = clean_chunk_documents([_chunk("正文", source_unit_ids=["p"],
        image_bindings=[binding])], data_dir=tmp_path)
    assert cleaned[0].metadata["image_bindings"] == []
    assert cleaned[0].metadata["asset_ref"] == []
    assert report["binding_failures"][0]["asset_ref"] == [asset]


def test_ocr_quantifier_alone_does_not_create_a_cross_page_image_relation(tmp_path):
    image = _chunk("按照上面这几", chunk_id="image-1", element_type="image",
        page_numbers=[2], reading_order=16, reading_orders=[16], image_text="按照上面这几")
    text = _chunk("个流程检查。", chunk_id="text-1", reading_orders=[17])
    cleaned, report = clean_chunk_documents([image, text], data_dir=tmp_path)
    assert cleaned[1].metadata["asset_ref"] == []
    assert not cleaned[1].metadata.get("image_bindings")
    assert report["linked_image_text"] == 0
