"""来源关系在检索和引用边界的行为回归。"""
import json
from types import SimpleNamespace
import pytest
from pydantic import ValidationError

from qy_rag.agent.graph import associated_images_for_citation, citations_for_windows
from qy_rag.retrieval.retriever import EvidenceRetriever
from qy_rag.retrieval.retriever import _linked_images
from qy_rag.schemas.api import EvidenceCitation, EvidenceImage, EvidenceWindow
from qy_rag.schemas.retrieval import ImageBinding


def _source(chunk_id="hit", page=1):
    return {"doc_id": "manual", "release_id": "r1", "parent_id": "parent",
            "chunk_id": chunk_id, "chunk_index": 0, "page_numbers": [page],
            "source_unit_ids": [chunk_id], "element_type": "text"}


def _assets(root, count=3, page=2):
    folder = root / "assets" / "manual"
    folder.mkdir(parents=True)
    records = []
    for index in range(count):
        ref = f"assets/manual/image-{index}.png"
        (root / ref).write_bytes(b"fixture asset; image decoding not used by retrieval")
        records.append({"doc_id": "manual", "figure_id": f"fig-{index}",
                        "element_id": f"fig-{index}", "page_no": page,
                        "source_pdf_sha256": "r1", "asset_ref": ref})
    (folder / "assets.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records), encoding="utf-8")
    return records


def _bindings(records, unit="hit"):
    return [{"source_unit_ids": [unit], "asset_ref": row["asset_ref"],
             "figure_id": row["figure_id"], "page_no": row["page_no"],
             "relation_type": "figure_reference", "evidence": {"figure_no": "图3-2"}}
            for row in records]


@pytest.mark.parametrize("changes", [{"page_no": True}, {"source_unit_ids": [""]}])
def test_binding_contract_rejects_invalid_physical_page_or_source_identity(changes):
    binding = {"source_unit_ids": ["paragraph"], "asset_ref": "assets/manual/image.png",
               "page_no": 1, "relation_type": "parser", **changes}
    with pytest.raises(ValidationError):
        ImageBinding.model_validate(binding)


def test_explicit_cross_page_bindings_return_all_images_without_budget(tmp_path):
    records = _assets(tmp_path)
    source = _source()
    source["image_bindings"] = _bindings(records)
    images = _linked_images(source, tmp_path)
    assert [image["asset_ref"] for image in images] == [row["asset_ref"] for row in records]
    assert all(image["page_no"] == 2 for image in images)


def test_parent_relation_for_other_source_unit_is_not_attached(tmp_path):
    records = _assets(tmp_path, count=1, page=1)
    source = _source()
    source["image_bindings"] = _bindings(records, unit="other-step")
    source["figure_ids"] = [records[0]["figure_id"]]
    assert _linked_images(source, tmp_path) == []


def test_parent_reference_outside_child_character_range_is_not_attached(tmp_path):
    records = _assets(tmp_path, count=1)
    source = _source()
    source["source_spans"] = [{"element_id": "hit", "start": 0, "end": 10}]
    source["image_bindings"] = _bindings(records)
    source["image_bindings"][0]["evidence"]["source_spans"] = [
        {"element_id": "hit", "start": 50, "end": 55}]
    assert _linked_images(source, tmp_path) == []


def test_bound_images_require_an_asset_directory():
    source = _source()
    source["image_bindings"] = _bindings([
        {"asset_ref": "assets/manual/image.png", "figure_id": "fig-0", "page_no": 2}])
    with pytest.raises(ValueError, match="data_dir"):
        _linked_images(source, None)


def test_old_figure_fields_cannot_replace_missing_binding_records(tmp_path):
    records = _assets(tmp_path, count=1, page=1)
    source = _source()
    source["figure_ids"] = [records[0]["figure_id"]]
    source["asset_ref"] = [records[0]["asset_ref"]]
    with pytest.raises(ValueError, match="rebuild"):
        _linked_images(source, tmp_path)


def test_cross_page_image_requires_a_validated_relation_at_citation_boundary():
    source = _source()
    source["image_bindings"] = _bindings([
        {"asset_ref": "assets/manual/image.png", "figure_id": "fig-0", "page_no": 2}])
    citation = EvidenceCitation(n=1, doc_id="manual", matched_chunk_id="hit",
                                page_numbers=[1], source_chunks=[source])
    image = EvidenceImage(evidence_rank=1, doc_id="manual", asset_ref="assets/manual/image.png",
                          display_ref="assets/manual/image.png", original_url="/assets/manual/image.png",
                          display_url="/assets/manual/image.png", page_no=2, figure_id="fig-0",
                          source_pdf_sha256="r1", source_chunk_ids=["hit"])
    window = EvidenceWindow(rank=1, content="见图3-2", matched_chunk_id="hit", images=[image])
    assert associated_images_for_citation(citation, window) == [image]
    source["image_bindings"] = []
    citation.source_chunks = [source]
    assert associated_images_for_citation(citation, window) == []


def test_same_page_quoteable_sibling_images_are_included_but_background_is_not(tmp_path):
    records = _assets(tmp_path, count=2, page=1)
    hit_source = _source()
    sibling = {**_source("sibling"), "chunk_index": 1,
               "figure_ids": ["fig-0"], "asset_ref": [records[0]["asset_ref"]],
               "image_bindings": _bindings(records[:1], unit="sibling")}
    background = {**_source("background", page=2), "chunk_index": 2,
                  "figure_ids": ["fig-1"], "asset_ref": [records[1]["asset_ref"]]}
    retriever = EvidenceRetriever(SimpleNamespace(), docstore=None, k=1, data_dir=tmp_path,
                                  active_release_ids={"manual": "r1"})
    children = [SimpleNamespace(page_content="命中正文", metadata=hit_source),
                SimpleNamespace(page_content="同页步骤", metadata=sibling),
                SimpleNamespace(page_content="下一页背景", metadata=background)]
    retriever._window_children = lambda hit: children
    window = retriever._evidence_window(children[0])
    assert [image["asset_ref"] for image in window.metadata["images"]] == [records[0]["asset_ref"]]
    citation = citations_for_windows([window])[0]
    assert [source["chunk_id"] for source in citation["source_chunks"]] == ["hit", "sibling"]


def test_parent_bindings_are_filtered_before_becoming_citation_sources(tmp_path):
    records = _assets(tmp_path, count=1)
    source = _source()
    source["source_spans"] = [{"element_id": "hit", "start": 0, "end": 10}]
    parent = {"image_bindings": _bindings(records)}
    parent["image_bindings"][0]["evidence"]["source_spans"] = [
        {"element_id": "hit", "start": 50, "end": 55}]
    retriever = EvidenceRetriever(SimpleNamespace(), docstore=None, k=1, data_dir=tmp_path,
                                  active_release_ids={"manual": "r1"})
    hit = SimpleNamespace(page_content="前半段正文", metadata=source)
    retriever._window_children = lambda _: [hit]
    window = retriever._evidence_window(hit, parent)
    assert window.metadata["images"] == []
    assert citations_for_windows([window])[0]["source_chunks"][0]["image_bindings"] == []
