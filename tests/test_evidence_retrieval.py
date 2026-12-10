from __future__ import annotations

from dataclasses import dataclass
import json
from types import ModuleType, SimpleNamespace
import sys

import pytest
from langchain_core.embeddings import Embeddings

from qy_rag.agent.graph import citations_for_windows
from qy_rag.embedding.bge_m3 import RequestCachedEmbeddings
from qy_rag.retrieval.retriever import EvidenceRetriever


@dataclass
class FakeDocument:
    page_content: str
    metadata: dict


class FakeEmbeddings:
    def __init__(self, vectors):
        self.vectors = vectors
        self.query_calls = []

    def embed_query(self, question):
        self.query_calls.append(question)
        return [1.0, 0.0]

    def embed_documents(self, texts):
        return [self.vectors[text] for text in texts]


def test_request_cached_embeddings_implements_langchain_type_contract():
    wrapped = RequestCachedEmbeddings(FakeEmbeddings({}))

    assert isinstance(wrapped, Embeddings)


class FakeDocStore:
    def mget(self, keys):
        return [SimpleNamespace(page_content="完整父块", metadata={"parent_id": key})
                for key in keys]


def _document(parent_id, chunk_id, index, page, text):
    return FakeDocument(text, {
        "doc_id": "manual-1", "source": "manual.pdf", "parent_id": parent_id,
        "chunk_id": chunk_id, "chunk_index": index, "page_numbers": [page],
        "source_refs": [f"ref-{chunk_id}"], "release_id": "r1",
    })


def _bind_image(document, asset_ref, figure_id, page_no):
    metadata = document.metadata
    units = metadata.setdefault("source_unit_ids", [metadata["chunk_id"]])
    metadata.setdefault("image_bindings", []).append({"source_unit_ids": units,
        "asset_ref": asset_ref, "figure_id": figure_id, "page_no": page_no,
        "relation_type": "parser", "evidence": {}})


class FakeVectorStore:
    def __init__(self, matches, vectors, client=None):
        self.matches = matches
        self.embeddings = RequestCachedEmbeddings(FakeEmbeddings(vectors))
        self.client = client
        self.collection_name = "test-collection"
        self.observed_filters = []

    def similarity_search_with_score(self, question, *, k, filter=None):
        self.embeddings.embed_query(question)
        self.requested_k = k
        self.observed_filters.append(filter)
        matches = self.matches
        if filter is not None:
            must_clauses = getattr(filter, "must", None)
            scope_should = getattr(filter, "should", None) or (
                getattr(must_clauses[0], "should", None) if must_clauses else None
            )
            if scope_should:
                matches = [item for item in matches if any(
                    all(condition.match.value == item[0].metadata.get(condition.key)
                        for condition in alternative.must)
                    for alternative in scope_should
                )]
            must_not = getattr(filter, "must_not", None)
            if must_not:
                matches = [item for item in matches if not any(
                    item[0].metadata.get(condition.key) in getattr(condition.match, "any", [])
                    for condition in must_not
                )]
        return matches[:k]


_ACTIVE_RELEASES = {"manual-1": "r1", "manual-2": "r2"}


def _retriever(vectorstore, **kwargs):
    return EvidenceRetriever(vectorstore, docstore=FakeDocStore(),
                             active_release_ids=_ACTIVE_RELEASES, **kwargs)


def test_candidate_expansion_parent_dedup_mmr_and_child_citations():
    matches = [
        (_document("p1", "p1-0", 0, 2, "投影参数"), 0.99),
        (_document("p1", "p1-1", 1, 3, "相同章节的相邻内容"), 0.98),
        (_document("p2", "p2-0", 0, 8, "相似投影内容"), 0.80),
        (_document("p3", "p3-0", 0, 11, "不同主题"), 0.70),
    ]
    vectors = {"投影参数": [1.0, 0.0], "相同章节的相邻内容": [1.0, 0.0],
               "相似投影内容": [0.98, 0.2], "不同主题": [0.0, 1.0]}
    vectorstore = FakeVectorStore(matches, vectors)
    retriever = _retriever(vectorstore, k=2, lambda_mult=0.3)

    windows = retriever.invoke("投影怎么调整")

    assert vectorstore.requested_k == 8
    assert [window.metadata["parent_id"] for window in windows] == ["p1", "p3"]
    assert vectorstore.embeddings.backend.query_calls == ["投影怎么调整"]
    assert windows[0].metadata["matched_chunk_id"] == "p1-0"
    assert windows[0].metadata["source_chunks"] == [{
        "chunk_id": "p1-0", "chunk_index": 0, "parent_id": "p1", "doc_id": "manual-1", "release_id": "r1",
        "source": "manual.pdf", "page_numbers": [2], "source_refs": ["ref-p1-0"],
    }]
    assert citations_for_windows(windows)[0]["page_numbers"] == [2]
    assert retriever.get_parent("p1").page_content == "完整父块"


def test_window_keeps_matched_child_text_separate_from_other_page_context():
    hit = _document("p1", "hit-page-5", 0, 5, "第五页命中正文")
    neighbor = SimpleNamespace(payload={
        "page_content": "第六页相邻背景",
        "metadata": {
            "doc_id": "manual-1", "release_id": "r1", "parent_id": "p1",
            "chunk_id": "neighbor-page-6", "chunk_index": 1, "page_numbers": [6],
        },
    })

    class ScrollClient:
        def scroll(self, **_kwargs):
            return [neighbor], None

    store = FakeVectorStore(
        [(hit, 0.9)], {hit.page_content: [1.0, 0.0]}, client=ScrollClient(),
    )
    window, = _retriever(store, k=1, window_radius=1).invoke("第五页问题")

    assert window.page_content == "第五页命中正文\n\n第六页相邻背景"
    assert window.metadata["matched_content"] == "第五页命中正文"
    assert window.metadata["window_chunk_texts"] == [
        {"chunk_id": "hit-page-5", "content": "第五页命中正文"},
        {"chunk_id": "neighbor-page-6", "content": "第六页相邻背景"},
    ]
    citation, = citations_for_windows([window])
    assert citation["page_numbers"] == [5]


def test_citation_preserves_source_spans_and_table_cell_lineage():
    hit = _document("table-parent", "table-chunk", 0, 7, "P0-17 更改值 10")
    hit.metadata.update(
        source_unit_ids=["cell-p0-17"],
        source_spans=[{"element_id": "cell-p0-17", "start": 0, "end": 5}],
        source_table_ids=["table-source"],
        table_id="table-logical",
        cell_ids=["cell-p0-17", "cell-change-10"],
        cell_provenance=[{
            "row_index": 5,
            "column_index": 2,
            "source_cell_ids": ["cell-change-10"],
        }],
    )
    store = FakeVectorStore([(hit, 0.9)], {hit.page_content: [1.0, 0.0]})

    window, = _retriever(store, k=1).invoke("P0-17")
    citation, = citations_for_windows([window])
    source, = citation["source_chunks"]

    assert source["source_spans"] == hit.metadata["source_spans"]
    assert source["source_unit_ids"] == ["cell-p0-17"]
    assert source["table_id"] == "table-logical"
    assert source["source_table_ids"] == ["table-source"]
    assert source["cell_ids"] == ["cell-p0-17", "cell-change-10"]
    assert source["cell_provenance"] == hit.metadata["cell_provenance"]


def test_initial_similarity_search_filters_to_active_pdf_release(qdrant_filter_models):
    stale = _document("old-parent", "old-chunk", 0, 3, "旧版投影步骤")
    stale.metadata.update(doc_id="manual-2", release_id="r1")
    active = _document("current-parent", "current-chunk", 0, 3, "当前版投影步骤")
    vectorstore = FakeVectorStore(
        [(stale, 0.99), (active, 0.90)],
        {stale.page_content: [1.0, 0.0], active.page_content: [0.9, 0.1]},
    )
    retriever = EvidenceRetriever(
        vectorstore, docstore=FakeDocStore(), k=1,
        active_release_ids={"manual-1": "r1"},
    )

    result, = retriever.invoke("投影步骤")

    assert result.metadata["matched_chunk_id"] == "current-chunk"
    query_filter = vectorstore.observed_filters[0]
    active_scope = query_filter.must[0].should[0].must
    assert [(condition.key, condition.match.value) for condition in active_scope] == [
        ("doc_id", "manual-1"), ("release_id", "r1")]
    assert query_filter.must_not[0].key == "element_type"
    assert query_filter.must_not[0].match.any == ["image"]


def test_retriever_uses_request_scope_instead_of_cached_initial_scope(qdrant_filter_models):
    previous = _document("parent", "previous-chunk", 0, 3, "旧发布")
    previous.metadata.update(doc_id="doc-a", release_id="release-old")
    current = _document("parent", "current-chunk", 0, 3, "当前发布")
    current.metadata.update(doc_id="doc-a", release_id="release-current")
    vectorstore = FakeVectorStore(
        [(previous, 0.99), (current, 0.90)],
        {previous.page_content: [1.0, 0.0], current.page_content: [0.9, 0.1]},
    )
    retriever = EvidenceRetriever(
        vectorstore, docstore=FakeDocStore(), k=1,
        active_release_ids={"doc-a": "release-old"},
    )

    result, = retriever.invoke(
        "发布问题", active_release_ids={"doc-a": "release-current"})

    assert result.metadata["matched_chunk_id"] == "current-chunk"
    active_scope = vectorstore.observed_filters[0].must[0].should[0].must
    assert active_scope[0].match.value == "doc-a"
    assert active_scope[1].match.value == "release-current"


def test_duplicate_chunk_group_counts_as_one_retrieval_candidate():
    duplicate_first = _document("p4", "p4-table", 0, 4, "Err17接触器故障")
    duplicate_first.metadata["duplicate_group_id"] = "same-table-evidence"
    duplicate_first.metadata["source_unit_ids"] = ["unit-p4"]
    duplicate_first.metadata["duplicate_sources"] = [{
        "chunk_id": "p4-table", "parent_id": "p4", "chunk_index": 0,
        "element_type": "table", "page_numbers": [4], "source_unit_ids": ["unit-p4"],
    }]
    duplicate_second = _document("p5", "p5-table", 0, 5, "Err17接触器故障")
    duplicate_second.metadata["duplicate_group_id"] = "same-table-evidence"
    duplicate_second.metadata["source_unit_ids"] = ["unit-p5"]
    duplicate_second.metadata["duplicate_sources"] = [{
        "chunk_id": "p5-table", "parent_id": "p5", "chunk_index": 0,
        "element_type": "table", "page_numbers": [5], "source_unit_ids": ["unit-p5"],
    }]
    duplicate_second.metadata["page_equivalence_groups"] = [{
        "group_id": "pages-4-5", "doc_id": "manual-1", "canonical_page_no": 4,
        "page_numbers": [4, 5], "pixel_sha256": "a" * 64,
    }]
    distinct = _document("p6", "p6-table", 0, 6, "其它故障信息")
    matches = [(duplicate_second, 0.99), (duplicate_first, 0.98), (distinct, 0.80)]
    vectors = {"Err17接触器故障": [0.0, 1.0], "其它故障信息": [1.0, 0.0]}
    vectorstore = FakeVectorStore(matches, vectors)
    retriever = _retriever(vectorstore, k=2, candidate_k=2, lambda_mult=1.0)

    windows = retriever.invoke("Err17接触器故障")

    assert len(windows) == 2
    assert sum(window.metadata.get("duplicate_group_id") == "same-table-evidence"
               for window in windows) == 1
    assert [window.metadata["matched_chunk_id"] for window in windows] == ["p5-table", "p6-table"]
    assert vectorstore.requested_k == 4
    citation = citations_for_windows(windows)[0]
    assert citation["source_chunks"][0]["duplicate_group_id"] == "same-table-evidence"
    assert citation["page_numbers"] == [4, 5]
    assert set(citation["source_chunks"][0]["source_unit_ids"]) == {"unit-p4", "unit-p5"}
    assert [source["page_numbers"] for source in
            citation["source_chunks"][0]["duplicate_sources"]] == [[4], [5]]
    assert [source["source_unit_ids"] for source in
            citation["source_chunks"][0]["duplicate_sources"]] == [["unit-p4"], ["unit-p5"]]


@pytest.fixture
def qdrant_filter_models(monkeypatch):
    class Model:
        def __init__(self, **values):
            self.__dict__.update(values)

    models = SimpleNamespace(Filter=Model, FieldCondition=Model, MatchValue=Model,
                             MatchAny=Model,
                             Range=Model, IsEmptyCondition=Model, PayloadField=Model)
    monkeypatch.setitem(sys.modules, "qdrant_client", ModuleType("qdrant_client"))
    sys.modules["qdrant_client"].models = models


def test_evidence_window_expands_to_sibling_chunks_with_per_child_pages(qdrant_filter_models):
    class FakePoint:
        def __init__(self, chunk_id, index, page, text):
            self.payload = {
                "page_content": text,
                "metadata": {"doc_id": "manual-1", "source": "manual.pdf",
                             "release_id": "r1",
                             "parent_id": "p1", "chunk_id": chunk_id,
                             "chunk_index": index, "page_numbers": [page],
                             "bboxes": [{"page_no": page, "bbox": [index, 0, index + 1, 1]}],
                             "source_refs": [f"ref-{chunk_id}"]},
            }

    class FakeClient:
        def scroll(self, **kwargs):
            assert kwargs["limit"] == 3
            return ([FakePoint("p1-0", 0, 4, "前文"),
                     FakePoint("p1-1", 1, 5, "命中段"),
                     FakePoint("p1-2", 2, 6, "后文")], None)

    hit = _document("p1", "p1-1", 1, 5, "命中段")
    hit.metadata["bboxes"] = [{"page_no": 5, "bbox": [1, 0, 2, 1]}]
    vectorstore = FakeVectorStore([(hit, 0.9)], {"命中段": [1.0, 0.0]}, FakeClient())
    retriever = _retriever(vectorstore, k=1)

    window = retriever.invoke("命中段")[0]

    assert window.page_content == "前文\n\n命中段\n\n后文"
    assert window.metadata["page_numbers"] == [4, 5, 6]
    assert [item["page_numbers"] for item in window.metadata["source_chunks"]] == [[4], [5], [6]]
    citation = citations_for_windows([window])[0]
    assert citation["page_numbers"] == [5]
    assert citation["source_chunks"] == [window.metadata["source_chunks"][1]]


def test_same_page_sibling_boxes_are_context_not_citations():
    from qy_rag.retrieval.retriever import EvidenceWindow

    target_boxes = [{"page_no": 1, "bbox": [10, 10, 15, 15]}, {"page_no": 1, "bbox": [20, 20, 25, 25]}]
    nearby_boxes = [{"page_no": 1, "bbox": [50, 50, 55, 55]}]
    target = {"chunk_id": "hit", "doc_id": "manual-1", "page_numbers": [1],
              "source_refs": ["hit-block"], "bboxes": target_boxes}
    sibling = {"chunk_id": "nearby", "doc_id": "manual-1", "page_numbers": [1],
               "source_refs": ["context-block"], "bboxes": nearby_boxes}
    window = EvidenceWindow("上下文\n\n命中文字", {"doc_id": "manual-1", "matched_chunk_id": "hit",
                                                  "source_chunks": [sibling, target], "page_numbers": [1]})

    citation, = citations_for_windows([window])

    assert citation["source_chunks"] == [target]
    assert [box for chunk in citation["source_chunks"] for box in chunk["bboxes"]] == target_boxes


def test_parent_groups_and_window_children_are_isolated_by_document_and_release(qdrant_filter_models):
    hit = _document("shared", "hit", 1, 1, "命中")
    hit.metadata["release_id"] = "r1"
    other_document = _document("shared", "other-doc", 1, 1, "另一资料")
    other_document.metadata.update(doc_id="manual-2", release_id="r1")
    other_release = _document("shared", "other-release", 1, 1, "另一发布")
    other_release.metadata["release_id"] = "r2"
    sibling = _document("shared", "sibling", 0, 1, "同版上下文")
    sibling.metadata["release_id"] = "r1"
    observed_filters = []

    class Client:
        def scroll(self, **kwargs):
            observed_filters.append(kwargs["scroll_filter"])
            candidates = [sibling, hit, other_document, other_release]
            return [SimpleNamespace(payload={"page_content": item.page_content, **item.metadata})
                    for item in candidates], None

    hits = [(hit, 0.9), (other_document, 0.8), (other_release, 0.7)]
    vectors = {doc.page_content: [1.0, 0.0] for doc, _ in hits}
    windows = _retriever(FakeVectorStore(hits, vectors, Client()), k=3).invoke("命中")

    assert [window.metadata["matched_chunk_id"] for window in windows] == ["hit"]
    assert [window.page_content for window in windows] == ["同版上下文\n\n命中"]
    assert {(item.key, item.match.value) for item in observed_filters[0].must
            if getattr(item, "match", None) is not None} == {
        ("parent_id", "shared"), ("doc_id", "manual-1"), ("release_id", "r1")}


def test_release_window_excludes_neighbor_from_another_release(qdrant_filter_models):
    hit = _document("shared", "hit", 1, 1, "旧版命中")
    scoped = _document("shared", "scoped", 0, 1, "发布版相邻段")
    scoped.metadata["release_id"] = "r2"
    observed_filters = []

    class Client:
        def scroll(self, **kwargs):
            observed_filters.append(kwargs["scroll_filter"])
            return [SimpleNamespace(payload={"page_content": scoped.page_content, **scoped.metadata})], None

    store = FakeVectorStore([(hit, 0.9)], {hit.page_content: [1.0, 0.0]}, Client())
    result, = _retriever(store, k=1).invoke("旧版")

    assert result.page_content == "旧版命中"
    assert any(getattr(condition, "match", None) is not None
               and condition.match.value == "r1"
               for condition in observed_filters[0].must)


def test_retrieval_loads_only_linked_image_and_title_from_existing_manifest(tmp_path):
    assets = tmp_path / "assets" / "manual-1"
    (assets / "enhanced").mkdir(parents=True)
    (assets / "f1.png").write_bytes(b"original image")
    (assets / "f2.png").write_bytes(b"other image")
    (assets / "enhanced" / "f1.png").write_bytes(b"enhanced image")
    rows = [
        {"doc_id": "manual-1", "figure_id": "f1", "figure_title": "图 3 刀头爆炸图",
         "page_no": 8, "asset_ref": "assets/manual-1/f1.png",
         "enhanced_ref": "assets/manual-1/enhanced/f1.png"},
        {"doc_id": "manual-1", "figure_id": "f2", "figure_title": "同页的另一张图",
         "page_no": 8, "asset_ref": "assets/manual-1/f2.png"},
    ]
    (assets / "assets.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    hit = _document("p1", "c1", 0, 8, "刀头拆装说明")
    hit.metadata.update(figure_ids=["f1"], asset_ref=["assets/manual-1/f1.png"],
                        heading_path=["维修", "刀头"])
    _bind_image(hit, "assets/manual-1/f1.png", "f1", 8)
    store = FakeVectorStore([(hit, 0.9)], {"刀头拆装说明": [1.0, 0.0]})

    window = _retriever(store, k=1, data_dir=tmp_path).invoke("刀头")[0]

    assert len(window.metadata["images"]) == 1
    assert window.metadata["images"][0] == {
        "doc_id": "manual-1", "asset_id": "f1", "figure_id": "f1", "figure_title": "图 3 刀头爆炸图",
        "heading_path": ["维修", "刀头"], "page_no": 8,
        "asset_ref": "assets/manual-1/f1.png",
        "enhanced_ref": "assets/manual-1/enhanced/f1.png",
        "display_ref": "assets/manual-1/enhanced/f1.png",
        "source_chunk_ids": ["c1"],
    }
    (assets / "f1.png").unlink()
    with pytest.raises(ValueError, match="missing"):
        _retriever(store, k=1, data_dir=tmp_path).invoke("刀头")


def test_secondary_figure_id_resolves_its_composite_original_once(tmp_path):
    assets = tmp_path / "assets" / "manual-1"
    assets.mkdir(parents=True)
    (assets / "composite.png").write_bytes(b"composite original")
    (assets / "unrelated.png").write_bytes(b"unrelated image")
    records = [
        {"doc_id": "manual-1", "element_id": "fig-2", "figure_id": "fig-2",
         "related_figure_ids": ["fig-3"], "related_element_ids": ["fig-3"],
         "figure_title": "复合装配图", "asset_kind": "figure", "page_no": 1,
         "source_pdf_name": "manual.pdf", "asset_ref": "assets/manual-1/composite.png"},
        {"doc_id": "manual-1", "element_id": "fig-4", "figure_id": "fig-4",
         "figure_title": "无关图片", "asset_kind": "figure", "page_no": 1,
         "source_pdf_name": "manual.pdf", "asset_ref": "assets/manual-1/unrelated.png"},
    ]
    (assets / "assets.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in records), encoding="utf-8")
    hit = _document("parent", "child", 0, 1, "复合图说明")
    hit.metadata["figure_ids"] = ["fig-3"]
    _bind_image(hit, "assets/manual-1/composite.png", "fig-3", 1)
    store = FakeVectorStore([(hit, 0.9)], {hit.page_content: [1.0, 0.0]})

    window, = _retriever(store, k=1, data_dir=tmp_path).invoke("复合图")

    images = window.metadata["images"]
    assert len(images) == 1
    assert images[0]["asset_ref"] == "assets/manual-1/composite.png"
    assert images[0]["figure_id"] == "fig-2"
    assert images[0]["related_figure_ids"] == ["fig-3"]


def test_image_manifest_refuses_out_of_root_and_missing_enhanced_file(tmp_path, link_directory):
    from qy_rag.storage.asset_manifest import load_document_assets

    image_dir = tmp_path / "assets" / "m1"
    image_dir.mkdir(parents=True)
    (image_dir / "good.png").write_bytes(b"image")
    outside_dir = tmp_path / "private"
    outside_dir.mkdir()
    secret_path = outside_dir / "private.png"
    secret_path.write_bytes(b"secret")
    link_directory(image_dir / "escape", outside_dir)
    assert (image_dir / "escape" / secret_path.name).resolve() == secret_path
    rows = [
        {"doc_id": "m1", "asset_ref": "assets/m1/good.png",
         "enhanced_ref": "assets/m1/missing.png"},
        {"doc_id": "m1", "asset_ref": "assets/m1/escape/private.png"},
        {"doc_id": "m1", "asset_ref": "assets/m1/../../private.png"},
    ]
    (image_dir / "assets.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

    assert load_document_assets(tmp_path, "m1") == [{"doc_id": "m1", "asset_ref": "assets/m1/good.png"}]


def test_same_original_path_multiple_captions_uses_explicit_figure_identity(tmp_path):
    root = tmp_path / "assets" / "manual-1"
    root.mkdir(parents=True)
    (root / "shared.png").write_bytes(b"same pixels")
    asset_ref = "assets/manual-1/shared.png"
    records = [
        {"doc_id": "manual-1", "element_id": "f1", "figure_id": "f1",
         "figure_title": "图 1 刀头", "page_no": 1, "asset_ref": asset_ref},
        {"doc_id": "manual-1", "element_id": "f2", "figure_id": "f2",
         "figure_title": "图 2 电路", "page_no": 1, "asset_ref": asset_ref},
    ]
    (root / "assets.jsonl").write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
    hit = _document("parent", "child", 0, 1, "刀头结构")
    hit.metadata.update(figure_ids=["f1"], asset_ref=[asset_ref])
    _bind_image(hit, asset_ref, "f1", 1)
    store = FakeVectorStore([(hit, 0.9)], {"刀头结构": [1.0, 0.0]})
    windows = _retriever(store, k=1, data_dir=tmp_path).invoke("刀头")
    assert [image["figure_title"] for image in windows[0].metadata["images"]] == ["图 1 刀头"]

    # 正式关系缺失时拒绝旧字段推断，要求重建。
    hit.metadata.pop("image_bindings")
    with pytest.raises(ValueError, match="rebuild"):
        _retriever(store, k=1, data_dir=tmp_path).invoke("刀头")


def test_retrieval_images_require_explicit_matching_page_and_release(tmp_path):
    cases = [
        ([], 1, "r1", []),
        (["f1"], 2, "r1", []),
        (["f1"], 1, "r2", []),
        (["f1"], 1, "r1", ["f1"]),
    ]
    for idx, (figure_ids, page_no, asset_release, expected) in enumerate(cases):
        case_dir = tmp_path / f"case_{idx}"
        asset_ref = "assets/manual-1/figure.png"
        asset_path = case_dir / asset_ref
        asset_path.parent.mkdir(parents=True)
        asset_path.write_bytes(b"image")
        (asset_path.parent / "assets.jsonl").write_text(json.dumps({
            "doc_id": "manual-1", "figure_id": "f1", "asset_kind": "figure",
            "asset_ref": asset_ref, "page_no": page_no, "source_pdf_name": "manual.pdf",
            "source_pdf_sha256": asset_release,
        }), encoding="utf-8")
        hit = _document("parent", "child", 0, 1, "matched text")
        hit.metadata["figure_ids"] = figure_ids
        hit.metadata["image_bindings"] = []
        if figure_ids:
            _bind_image(hit, asset_ref, "f1", 1)
        store = FakeVectorStore([(hit, 0.9)], {hit.page_content: [1.0, 0.0]})
        if figure_ids and (page_no != 1 or asset_release != "r1"):
            with pytest.raises(ValueError, match="PDF release|conflicting provenance"):
                _retriever(store, k=1, data_dir=case_dir).invoke("query")
            continue
        window, = _retriever(store, k=1, data_dir=case_dir).invoke("query")
        assert [image["figure_id"] for image in window.metadata["images"]] == expected


def test_table_hit_links_only_its_same_page_original_render(tmp_path):
    asset_dir = tmp_path / "assets" / "manual-1"
    asset_dir.mkdir(parents=True)
    page_one_ref = "assets/manual-1/page-1.png"
    page_two_ref = "assets/manual-1/page-2.png"
    (tmp_path / page_one_ref).write_bytes(b"page one original")
    (tmp_path / page_two_ref).write_bytes(b"page two original")
    rows = [
        {"doc_id": "manual-1", "element_id": "vector-page-1",
         "figure_id": "vector-page-1", "figure_title": "横梁组爆炸图",
         "source_pdf_name": "2516E-X轴装配爆炸图.PDF", "source_pdf_sha256": "r1",
         "asset_kind": "figure", "render_method": "pymupdf_page", "page_no": 1,
         "asset_ref": page_one_ref},
        {"doc_id": "manual-1", "element_id": "vector-page-2",
         "figure_id": "vector-page-2", "figure_title": "邻页图纸",
         "source_pdf_name": "2516E-X轴装配爆炸图.PDF", "source_pdf_sha256": "r1",
         "asset_kind": "figure", "render_method": "pymupdf_page", "page_no": 2,
         "asset_ref": page_two_ref},
    ]
    (asset_dir / "assets.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    hit = _document("table-parent", "table-hit", 0, 1, "编号：3616A-X-014")
    hit.metadata["element_type"] = "table"
    hit.metadata["figure_ids"] = ["vector-page-1"]
    _bind_image(hit, "assets/manual-1/page-1.png", "vector-page-1", 1)
    vectorstore = FakeVectorStore([(hit, 0.9)], {hit.page_content: [1.0, 0.0]})

    window, = _retriever(vectorstore, k=1, data_dir=tmp_path).invoke("3616A-X-014")

    images = window.metadata["images"]
    assert len(images) == 1
    assert images[0]["asset_ref"] == page_one_ref
    assert images[0]["figure_title"] == "横梁组爆炸图"
    assert images[0]["page_no"] == 1
    assert images[0]["render_method"] == "pymupdf_page"
    assert images[0]["source_chunk_ids"] == ["table-hit"]


def test_table_hit_does_not_link_original_render_without_release_digest(tmp_path):
    asset_dir = tmp_path / "assets" / "manual-1"
    asset_dir.mkdir(parents=True)
    asset_ref = "assets/manual-1/page-1.png"
    (tmp_path / asset_ref).write_bytes(b"page image without verified release")
    (asset_dir / "assets.jsonl").write_text(json.dumps({
        "doc_id": "manual-1", "element_id": "vector-page-1",
        "figure_id": "vector-page-1", "figure_title": "横梁组爆炸图",
        "source_pdf_name": "2516E-X轴装配爆炸图.PDF",
        "asset_kind": "figure", "render_method": "pymupdf_page", "page_no": 1,
        "asset_ref": asset_ref,
    }, ensure_ascii=False), encoding="utf-8")
    hit = _document("table-parent", "table-hit", 0, 1, "编号：3616A-X-014")
    hit.metadata["element_type"] = "table"
    hit.metadata["figure_ids"] = ["vector-page-1"]
    _bind_image(hit, "assets/manual-1/page-1.png", "vector-page-1", 1)
    vectorstore = FakeVectorStore([(hit, 0.9)], {hit.page_content: [1.0, 0.0]})

    with pytest.raises(ValueError, match="PDF release"):
        _retriever(vectorstore, k=1, data_dir=tmp_path).invoke("3616A-X-014")


def test_main_path_excludes_standalone_image_chunks_from_top_k(tmp_path):
    """主路径仅召回文本/表格子块，不让独立图片块抢占 Top-K。"""
    image_hit = _document("image-parent", "image-child", 0, 4, "Y-axis exploded drawing")
    image_hit.metadata.update(element_type="image", figure_ids=["vector-page-f1"])
    text_hit = _document("text-parent", "text-child", 0, 4, "Y-axis assembly steps")
    text_hit.metadata.update(element_type="text")
    vectorstore = FakeVectorStore(
        [(image_hit, 0.99), (text_hit, 0.85)],
        {image_hit.page_content: [1.0, 0.0], text_hit.page_content: [0.9, 0.1]},
    )
    retriever = _retriever(vectorstore, k=1, data_dir=tmp_path)

    windows = retriever.invoke("2516E Y-axis exploded drawing")

    assert [window.metadata["matched_chunk_id"] for window in windows] == ["text-child"]


def test_evidence_window_retains_only_matched_chunk_explicit_images(tmp_path):
    """证据窗口仅保留命中块自身显式关联的图片，不从兄弟块泛化补图。"""
    from qy_rag.agent.graph import associated_images_for_citation, citations_for_windows
    from qy_rag.schemas.api import EvidenceCitation, EvidenceImage, EvidenceWindow

    asset_dir = tmp_path / "assets" / "manual-1"
    asset_dir.mkdir(parents=True)
    p2_ref = "assets/manual-1/fig-p2.png"
    p3_ref = "assets/manual-1/fig-p3.png"
    (tmp_path / p2_ref).write_bytes(b"page 2 image")
    (tmp_path / p3_ref).write_bytes(b"page 3 image")
    rows = [
        {"doc_id": "manual-1", "figure_id": "f-p2", "figure_title": "第2页局部图",
         "source_pdf_name": "manual.pdf", "source_pdf_sha256": "r1",
         "asset_kind": "figure", "page_no": 2, "asset_ref": p2_ref},
        {"doc_id": "manual-1", "figure_id": "f-p3", "figure_title": "第3页局部图",
         "source_pdf_name": "manual.pdf", "source_pdf_sha256": "r1",
         "asset_kind": "figure", "page_no": 3, "asset_ref": p3_ref},
    ]
    (asset_dir / "assets.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")

    hit = _document("parent-1", "text-p2", 1, 2, "第2页正文说明")
    hit.metadata.update(figure_ids=["f-p2"], asset_ref=[p2_ref])
    _bind_image(hit, p2_ref, "f-p2", 2)
    sibling_same_page = _document("parent-1", "img-p2-p3", 0, 2, "第2页兄弟图")
    sibling_same_page.metadata.update(
        page_numbers=[2, 3], figure_ids=["f-p3"], asset_ref=[p3_ref],
    )

    class ScrollClient:
        def scroll(self, **_kwargs):
            return [
                SimpleNamespace(payload={
                    "page_content": item.page_content,
                    "metadata": item.metadata,
                    **item.metadata,
                })
                for item in (sibling_same_page, hit)
            ], None

    vectorstore = FakeVectorStore(
        [(hit, 0.9)],
        {hit.page_content: [1.0, 0.0]},
        client=ScrollClient(),
    )
    window, = _retriever(vectorstore, k=1, data_dir=tmp_path).invoke("第2页正文")

    assert [img["asset_ref"] for img in window.metadata["images"]] == [p2_ref]
    assert window.metadata["images"][0]["source_chunk_ids"] == ["text-p2"]

    citation = EvidenceCitation.model_validate(citations_for_windows([window])[0])
    projection = EvidenceWindow(
        rank=1,
        content=window.page_content,
        matched_chunk_id=citation.matched_chunk_id,
        images=[
            EvidenceImage.model_validate({
                **img,
                "evidence_rank": 1,
                "original_url": img["asset_ref"],
                "display_url": img["display_ref"],
            })
            for img in window.metadata["images"]
        ],
    )
    linked = associated_images_for_citation(citation, projection)
    assert [img.asset_ref for img in linked] == [p2_ref]

def test_online_retriever_can_run_without_parent_mirror(monkeypatch):
    from qy_rag.retrieval import retriever as module

    def unexpected_disk_store(_path):
        pytest.fail("online retrieval opened the legacy parent mirror")

    monkeypatch.setattr(module, "parent_docstore", unexpected_disk_store)
    retriever = module.make_retriever(
        object(), parent_store_path=None, active_release_ids={"doc": "release"})
    assert retriever.docstore is None

def test_index_scope_isolates_old_and_new_generations_of_same_pdf():
    from qy_rag.retrieval.active_releases import active_release_filter
    from qdrant_client import QdrantClient, models

    client = QdrantClient(":memory:")
    client.create_collection("test", vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE))
    client.upsert("test", [
        models.PointStruct(id=1, vector=[1.0, 0.0], payload={"doc_id": "doc", "release_id": "pdf"}),
        models.PointStruct(id=2, vector=[1.0, 0.0], payload={
            "doc_id": "doc", "release_id": "pdf", "index_generation": "new"}),
    ])
    for generation, expected in [(None, 1), ("new", 2)]:
        points, _ = client.scroll(
            "test", scroll_filter=active_release_filter([("doc", "pdf", generation)]))
        assert [point.id for point in points] == [expected]


def test_mmr_reuses_qdrant_stored_vectors_without_reembedding():
    hit1 = _document("p1", "p1-0", 0, 2, "投影参数")
    hit1.metadata["_id"] = "pt-1"
    hit2 = _document("p2", "p2-0", 0, 8, "相似投影内容")
    hit2.metadata["_id"] = "pt-2"
    hit3 = _document("p3", "p3-0", 0, 11, "不同主题")
    hit3.metadata["_id"] = "pt-3"
    stored_vectors = {
        "pt-1": {"": [1.0, 0.0], "langchain-sparse": {"indices": [1], "values": [0.5]}},
        "pt-2": {"": [0.98, 0.2]},
        "pt-3": {"": [0.0, 1.0]},
    }

    class RetrieveClient:
        def retrieve(self, *, collection_name, ids, with_vectors, with_payload):
            assert collection_name == "test-collection"
            assert with_vectors is True
            assert with_payload is False
            return [SimpleNamespace(id=pid, vector=stored_vectors[pid]) for pid in ids]

        def scroll(self, **_kwargs):
            return [], None

    class CountingVectorStore(FakeVectorStore):
        def __init__(self):
            super().__init__(
                [(hit1, 0.99), (hit2, 0.80), (hit3, 0.70)],
                {},
                client=RetrieveClient(),
            )
            self.embed_doc_calls = []
            orig_embed_docs = self.embeddings.backend.embed_documents

            def counting_embed(texts):
                self.embed_doc_calls.append(list(texts))
                return orig_embed_docs(texts)

            self.embeddings.backend.embed_documents = counting_embed

    store = CountingVectorStore()
    windows = _retriever(store, k=2, lambda_mult=0.3).invoke("投影怎么调整")

    assert [window.metadata["parent_id"] for window in windows] == ["p1", "p3"]
    assert store.embed_doc_calls == []


def test_mmr_falls_back_to_embedding_only_for_missing_stored_vectors():
    hit1 = _document("p1", "p1-0", 0, 2, "投影参数")
    hit1.metadata["_id"] = "pt-1"
    hit2 = _document("p2", "p2-0", 0, 11, "不同主题")
    hit2.metadata["_id"] = "pt-2"

    class PartialClient:
        def retrieve(self, **_kwargs):
            return [SimpleNamespace(id="pt-1", vector=[1.0, 0.0])]

        def scroll(self, **_kwargs):
            return [], None

    store = FakeVectorStore(
        [(hit1, 0.99), (hit2, 0.70)],
        {"不同主题": [0.0, 1.0]},
        client=PartialClient(),
    )
    embedded_batches = []
    orig = store.embeddings.backend.embed_documents

    def track(texts):
        embedded_batches.append(list(texts))
        return orig(texts)

    store.embeddings.backend.embed_documents = track
    windows = _retriever(store, k=2, lambda_mult=0.3).invoke("投影怎么调整")

    assert [window.metadata["parent_id"] for window in windows] == ["p1", "p2"]
    assert embedded_batches == [["不同主题"]]


def test_request_cached_embeddings_does_not_hold_lock_during_backend_call():
    import threading

    started = threading.Event()
    release = threading.Event()

    class BlockingBackend:
        def embed_query(self, _text):
            return [1.0, 0.0]

        def embed_documents(self, texts):
            if texts == ["slow"]:
                started.set()
                assert release.wait(timeout=2.0)
            return [[1.0, 0.0] for _ in texts]

    wrapped = RequestCachedEmbeddings(BlockingBackend())
    wrapped.embed_documents(["cached"])

    errors = []

    def run_slow():
        try:
            wrapped.embed_documents(["slow"])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    worker = threading.Thread(target=run_slow)
    worker.start()
    assert started.wait(timeout=2.0)
    # Must be able to read cached entry immediately while slow backend call is in flight.
    assert wrapped.embed_documents(["cached"]) == [[1.0, 0.0]]
    release.set()
    worker.join(timeout=2.0)
    assert not errors


class _RecordingEmbeddings:
    def __init__(self):
        self.document_batches = []
        self.queries = []

    def embed_documents(self, texts):
        self.document_batches.append(texts)
        return [[1.0, 0.0] if text.startswith("same") else [0.0, 1.0] for text in texts]

    def embed_query(self, question):
        self.queries.append(question)
        return [1.0, 0.0]


class _RecordingVectorStore:
    def __init__(self, matches):
        self.matches = matches
        self.backend = _RecordingEmbeddings()
        self.embeddings = RequestCachedEmbeddings(self.backend)
        self.requested_limits = []

    def similarity_search_with_score(self, question, *, k, filter):
        self.requested_limits.append(k)
        self.embeddings.embed_query(question)
        return self.matches[:k]


def _perf_candidate(chunk_id, parent_id, text, score):
    return SimpleNamespace(page_content=text, metadata={
        "chunk_id": chunk_id,
        "parent_id": parent_id,
        "doc_id": "manual",
        "release_id": "active",
    }), score


def _perf_retriever(vectorstore, *, k=2, candidate_k=3):
    return EvidenceRetriever(vectorstore, docstore=None, k=k, candidate_k=candidate_k,
                             lambda_mult=0.4, active_release_ids={"manual": "active"})


def test_mmr_reuses_exact_text_across_requests_without_changing_ranking():
    vectorstore = _RecordingVectorStore([
        _perf_candidate("a", "a", "same\n中文", 1.0),
        _perf_candidate("b", "b", "same\n中文", 0.9),
        _perf_candidate("c", "c", "same 中文", 0.8),
        _perf_candidate("d", "d", "different", 0.7),
    ])
    retriever = _perf_retriever(vectorstore, candidate_k=4)

    for _ in range(2):
        windows = retriever.invoke("motor")
        assert [(window.metadata["matched_chunk_id"], window.metadata["retrieval_score"])
                for window in windows] == [("a", 1.0), ("d", 0.7)]

    assert vectorstore.backend.document_batches == [["same\n中文", "same 中文", "different"]]


def test_mmr_vector_cache_is_bounded_and_returns_independent_vectors():
    backend = _RecordingEmbeddings()
    embeddings = RequestCachedEmbeddings(backend)
    initial = embeddings.embed_documents(["same original"])
    initial[0][0] = 42.0
    assert embeddings.embed_documents(["same original"]) == [[1.0, 0.0]]
    embeddings.embed_documents([f"unique {i}" for i in range(512)])

    assert embeddings.embed_documents(["same original"]) == [[1.0, 0.0]]
    assert backend.document_batches == [
        ["same original"], [f"unique {i}" for i in range(512)], ["same original"],
    ]


def test_candidate_expansion_returns_available_parents_within_query_budget():
    vectorstore = _RecordingVectorStore([
        _perf_candidate(f"child-{i}", "same-parent", f"text {i}", 1.0 / (i + 1))
        for i in range(100)
    ])
    windows = _perf_retriever(vectorstore, candidate_k=2).invoke("motor")

    assert [(window.metadata["matched_chunk_id"], window.metadata["retrieval_score"])
            for window in windows] == [("child-0", 1.0)]
    assert vectorstore.requested_limits == [2, 4, 8, 16]
    assert vectorstore.backend.queries == ["motor"]


def test_table_or_text_without_explicit_links_does_not_fallback_to_heuristics(tmp_path):
    """移除 >=500pt 与单图启发式回退后，无显式关联的表格/正文不误绑同页资产。"""
    asset_dir = tmp_path / "assets" / "manual-1"
    asset_dir.mkdir(parents=True)
    full_drawing_ref = "assets/manual-1/p0001_full_exploded.jpg"
    (tmp_path / full_drawing_ref).write_bytes(b"img")
    (asset_dir / "assets.jsonl").write_text(json.dumps({
        "doc_id": "manual-1", "element_id": "fig-full", "figure_id": "fig-full",
        "source_pdf_sha256": "r1", "asset_kind": "figure", "page_no": 1,
        "bbox": [95.36, 131.352, 2271.952, 1594.748], "asset_ref": full_drawing_ref,
    }, ensure_ascii=False), encoding="utf-8")

    hit = _document("p1", "table-1", 0, 1, "第1页无显式关联表格")
    hit.metadata["element_type"] = "table"
    win, = _retriever(
        FakeVectorStore([(hit, 0.9)], {hit.page_content: [1.0, 0.0]}),
        k=1, data_dir=tmp_path,
    ).invoke("表格")
    assert win.metadata["images"] == []


def test_linked_images_returns_all_explicit_images(tmp_path):
    """返回全部明确关联图片，不使用旧数量截断。"""

    asset_dir = tmp_path / "assets" / "manual-1"
    asset_dir.mkdir(parents=True)
    rows = []
    fig_ids = []
    refs = []
    for i in range(5):
        ref = f"assets/manual-1/fig-{i}.png"
        (tmp_path / ref).write_bytes(b"img")
        fig_id = f"fig-{i}"
        fig_ids.append(fig_id)
        refs.append(ref)
        rows.append({
            "doc_id": "manual-1", "element_id": fig_id, "figure_id": fig_id,
            "source_pdf_sha256": "r1", "asset_kind": "figure", "page_no": 1, "asset_ref": ref,
        })
    (asset_dir / "assets.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")

    hit = _document("p1", "hit-1", 0, 1, "多图正文")
    hit.metadata.update(figure_ids=fig_ids, asset_ref=refs)
    for figure_id, reference in zip(fig_ids, refs):
        _bind_image(hit, reference, figure_id, 1)
    win, = _retriever(
        FakeVectorStore([(hit, 0.9)], {hit.page_content: [1.0, 0.0]}),
        k=1, data_dir=tmp_path,
    ).invoke("多图")
    assert len(win.metadata["images"]) == 5


def test_weighted_rrf_fuses_dense_and_sparse_top10_with_07_03_weights():
    from qy_rag.retrieval.retriever import _weighted_rrf_fuse

    dense_only = _document("p-dense", "c-dense", 0, 1, "dense top1")
    sparse_only = _document("p-sparse", "c-sparse", 0, 2, "sparse top1")
    both = _document("p-both", "c-both", 0, 3, "both rank2")

    fused = _weighted_rrf_fuse(
        [(dense_only, 0.95), (both, 0.90)],
        [(sparse_only, 5.0), (both, 4.0)],
        dense_weight=0.7,
        sparse_weight=0.3,
        rrf_k=60,
    )

    ids = [doc.metadata["chunk_id"] for doc, _ in fused]
    assert ids == ["c-both", "c-dense", "c-sparse"]
    assert fused[0][1] == pytest.approx(0.7 / 62 + 0.3 / 62)
    assert fused[1][1] == pytest.approx(0.7 / 61)
    assert fused[2][1] == pytest.approx(0.3 / 61)


def test_reranker_scores_and_truncates_to_top6(tmp_path):
    from qy_rag.retrieval.retriever import make_retriever

    class StubReranker:
        def score(self, query: str, texts: list[str]) -> list[float]:
            return [round(0.95 - (9 - int(text.split("-")[-1])) * 0.05, 2) for text in texts]

    docs = [_document(f"p-{i}", f"c-{i}", 0, i + 1, f"candidate-{i}") for i in range(10)]
    vectorstore = FakeVectorStore(
        [(doc, 0.9 - idx * 0.01) for idx, doc in enumerate(docs)],
        {doc.page_content: [1.0, 0.0] for doc in docs},
    )
    retriever = make_retriever(
        vectorstore, k=6, data_dir=tmp_path, active_release_ids={"manual-1": "r1"},
        reranker=StubReranker(),
    )

    windows = retriever.invoke("query")

    assert [w.metadata["matched_chunk_id"] for w in windows] == [
        "c-9", "c-8", "c-7", "c-6", "c-5", "c-4"
    ]
    assert [w.metadata["retrieval_score"] for w in windows] == [0.95, 0.9, 0.85, 0.8, 0.75, 0.7]


def test_reranker_filters_low_score_tail_candidates(tmp_path):
    from qy_rag.retrieval.retriever import make_retriever

    class TailDropReranker:
        def score(self, query: str, texts: list[str]) -> list[float]:
            return [0.95, 0.88, 0.25, 0.05]

    docs = [_document(f"p-{i}", f"c-{i}", 0, i + 1, f"candidate-{i}") for i in range(4)]
    vectorstore = FakeVectorStore(
        [(doc, 0.9 - idx * 0.01) for idx, doc in enumerate(docs)],
        {doc.page_content: [1.0, 0.0] for doc in docs},
    )
    retriever = make_retriever(
        vectorstore, k=6, data_dir=tmp_path, active_release_ids={"manual-1": "r1"},
        reranker=TailDropReranker(),
    )

    windows = retriever.invoke("query")

    assert [w.metadata["matched_chunk_id"] for w in windows] == ["c-0", "c-1"]
