from __future__ import annotations

from dataclasses import dataclass
import json
import sys
import threading
from types import ModuleType, SimpleNamespace

import pytest

from qy_rag.agent.graph import citations_for_windows
from qy_rag.embedding.bge_m3 import RequestCachedEmbeddings
from qy_rag.retrieval.retriever import EvidenceRetriever, _weighted_rrf_fuse, make_retriever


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


def _document(parent_id, chunk_id, index, page, text):
    return FakeDocument(text, {
        "doc_id": "manual-1", "source": "manual.pdf", "parent_id": parent_id,
        "chunk_id": chunk_id, "chunk_index": index, "page_numbers": [page],
        "source_refs": [f"ref-{chunk_id}"], "release_id": "r1",
    })


def _bind_image(document, asset_ref, figure_id, page_no):
    meta = document.metadata
    units = meta.setdefault("source_unit_ids", [meta["chunk_id"]])
    meta.setdefault("image_bindings", []).append({
        "source_unit_ids": units, "asset_ref": asset_ref, "figure_id": figure_id,
        "page_no": page_no, "relation_type": "parser", "evidence": {},
    })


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
                    all(c.match.value == item[0].metadata.get(c.key) for c in alt.must)
                    for alt in scope_should
                )]
            must_not = getattr(filter, "must_not", None)
            if must_not:
                matches = [item for item in matches if not any(
                    item[0].metadata.get(c.key) in getattr(c.match, "any", [])
                    for c in must_not
                )]
        return matches[:k]


_ACTIVE_RELEASES = {"manual-1": "r1", "manual-2": "r2"}


def _retriever(vectorstore, **kwargs):
    return EvidenceRetriever(vectorstore, active_release_ids=_ACTIVE_RELEASES, **kwargs)


@pytest.fixture
def qdrant_filter_models(monkeypatch):
    class _Model:
        def __init__(self, **values):
            self.__dict__.update(values)

    models = SimpleNamespace(
        Filter=_Model, FieldCondition=_Model, MatchValue=_Model, MatchAny=_Model,
        Range=_Model, IsEmptyCondition=_Model, PayloadField=_Model,
    )
    monkeypatch.setitem(sys.modules, "qdrant_client", ModuleType("qdrant_client"))
    sys.modules["qdrant_client"].models = models


def test_candidate_expansion_parent_dedup_mmr_and_child_citations():
    matches = [
        (_document("p1", "p1-0", 0, 2, "投影参数"), 0.99),
        (_document("p1", "p1-1", 1, 3, "相同章节的相邻内容"), 0.98),
        (_document("p2", "p2-0", 0, 8, "相似投影内容"), 0.80),
        (_document("p3", "p3-0", 0, 11, "不同主题"), 0.70),
    ]
    vectors = {"投影参数": [1.0, 0.0], "相同章节的相邻内容": [1.0, 0.0],
               "相似投影内容": [0.98, 0.2], "不同主题": [0.0, 1.0]}
    vs = FakeVectorStore(matches, vectors)
    windows = _retriever(vs, k=2, lambda_mult=0.3).invoke("投影怎么调整")

    assert vs.requested_k == 8
    assert [w.metadata["parent_id"] for w in windows] == ["p1", "p3"]
    assert windows[0].metadata["matched_chunk_id"] == "p1-0"
    assert citations_for_windows(windows)[0]["page_numbers"] == [2]


def test_window_expands_siblings_and_preserves_citation_lineage(qdrant_filter_models):
    def _pt(cid, idx, page, text):
        return SimpleNamespace(payload={
            "page_content": text,
            "metadata": {"doc_id": "manual-1", "source": "manual.pdf", "release_id": "r1",
                         "parent_id": "p1", "chunk_id": cid, "chunk_index": idx,
                         "page_numbers": [page], "source_refs": [f"ref-{cid}"]},
        })

    class _Client:
        def scroll(self, **kwargs):
            return [_pt("p1-0", 0, 4, "前文"), _pt("p1-1", 1, 5, "命中段"), _pt("p1-2", 2, 6, "后文")], None

    hit = _document("p1", "p1-1", 1, 5, "命中段")
    hit.metadata.update(source_unit_ids=["u1"], source_spans=[{"element_id": "u1", "start": 0, "end": 3}],
                        table_id="t1", cell_ids=["c1"])
    vs = FakeVectorStore([(hit, 0.9)], {"命中段": [1.0, 0.0]}, _Client())
    win, = _retriever(vs, k=1).invoke("命中段")

    assert win.page_content == "前文\n\n命中段\n\n后文"
    assert win.metadata["matched_content"] == "命中段"
    assert win.metadata["page_numbers"] == [4, 5, 6]
    cit, = citations_for_windows([win])
    assert cit["page_numbers"] == [5]
    assert cit["source_chunks"][0]["chunk_id"] == "p1-1"


def test_active_release_request_scope_and_index_generation_isolation(qdrant_filter_models):
    stale = _document("old-p", "old-c", 0, 3, "旧版")
    stale.metadata.update(doc_id="doc-a", release_id="r-old")
    curr = _document("cur-p", "cur-c", 0, 3, "新版")
    curr.metadata.update(doc_id="doc-a", release_id="r-new")
    vs = FakeVectorStore([(stale, 0.99), (curr, 0.90)], {"旧版": [1.0, 0.0], "新版": [0.9, 0.1]})
    ret = EvidenceRetriever(vs, k=1, active_release_ids={"doc-a": "r-old"})

    res, = ret.invoke("发布问题", active_release_ids={"doc-a": "r-new"})
    assert res.metadata["matched_chunk_id"] == "cur-c"
    assert vs.observed_filters[0].must_not[0].match.any == ["image"]


def test_index_scope_isolates_old_and_new_generations_of_same_pdf():
    from qdrant_client import QdrantClient, models
    from qy_rag.retrieval.active_releases import active_release_filter

    client = QdrantClient(":memory:")
    client.create_collection("test", vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE))
    client.upsert("test", [
        models.PointStruct(id=1, vector=[1.0, 0.0], payload={"doc_id": "doc", "release_id": "pdf"}),
        models.PointStruct(id=2, vector=[1.0, 0.0], payload={"doc_id": "doc", "release_id": "pdf", "index_generation": "new"}),
    ])
    for gen, expected in [(None, 1), ("new", 2)]:
        pts, _ = client.scroll("test", scroll_filter=active_release_filter([("doc", "pdf", gen)]))
        assert [p.id for p in pts] == [expected]


def test_duplicate_chunk_group_counts_as_one_retrieval_candidate():
    d1 = _document("p4", "p4-table", 0, 4, "Err17接触器故障")
    d1.metadata.update(duplicate_group_id="g1", source_unit_ids=["u4"], duplicate_sources=[
        {"chunk_id": "p4-table", "parent_id": "p4", "chunk_index": 0, "element_type": "table", "page_numbers": [4], "source_unit_ids": ["u4"]}
    ])
    d2 = _document("p5", "p5-table", 0, 5, "Err17接触器故障")
    d2.metadata.update(duplicate_group_id="g1", source_unit_ids=["u5"], duplicate_sources=[
        {"chunk_id": "p5-table", "parent_id": "p5", "chunk_index": 0, "element_type": "table", "page_numbers": [5], "source_unit_ids": ["u5"]}
    ])
    other = _document("p6", "p6-table", 0, 6, "其它故障信息")
    vs = FakeVectorStore([(d2, 0.99), (d1, 0.98), (other, 0.80)], {"Err17接触器故障": [0.0, 1.0], "其它故障信息": [1.0, 0.0]})
    windows = _retriever(vs, k=2, candidate_k=2, lambda_mult=1.0).invoke("Err17接触器故障")

    assert [w.metadata["matched_chunk_id"] for w in windows] == ["p5-table", "p6-table"]
    assert citations_for_windows(windows)[0]["page_numbers"] == [4, 5]


def test_retrieval_image_linking_provenance_and_manifest_security(tmp_path, link_directory):
    from qy_rag.storage.asset_manifest import load_document_assets

    assets = tmp_path / "assets" / "manual-1"
    (assets / "enhanced").mkdir(parents=True)
    (assets / "f1.png").write_bytes(b"orig")
    (assets / "enhanced" / "f1.png").write_bytes(b"enh")
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"secret")
    link_directory(assets / "escape", outside)

    rows = [
        {"doc_id": "manual-1", "figure_id": "f1", "figure_title": "图 3 刀头", "page_no": 8,
         "source_pdf_sha256": "r1", "asset_ref": "assets/manual-1/f1.png", "enhanced_ref": "assets/manual-1/enhanced/f1.png"},
        {"doc_id": "manual-1", "figure_id": "f-bad", "page_no": 8, "asset_ref": "assets/manual-1/escape/secret.png"},
        {"doc_id": "manual-1", "figure_id": "f-trav", "page_no": 8, "asset_ref": "assets/manual-1/../../secret.png"},
    ]
    (assets / "assets.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    assert len(load_document_assets(tmp_path, "manual-1")) == 1

    hit = _document("p1", "c1", 0, 8, "刀头拆装说明")
    hit.metadata.update(figure_ids=["f1"], asset_ref=["assets/manual-1/f1.png"], heading_path=["维修"])
    _bind_image(hit, "assets/manual-1/f1.png", "f1", 8)
    vs = FakeVectorStore([(hit, 0.9)], {"刀头拆装说明": [1.0, 0.0]})
    win, = _retriever(vs, k=1, data_dir=tmp_path).invoke("刀头")
    assert win.metadata["images"][0]["display_ref"] == "assets/manual-1/enhanced/f1.png"

    # 缺少 image_bindings 拒绝旧字段推断
    hit.metadata.pop("image_bindings")
    with pytest.raises(ValueError, match="rebuild"):
        _retriever(vs, k=1, data_dir=tmp_path).invoke("刀头")

    # 缺少原图文件报错
    _bind_image(hit, "assets/manual-1/f1.png", "f1", 8)
    (assets / "f1.png").unlink()
    with pytest.raises(ValueError, match="missing"):
        _retriever(vs, k=1, data_dir=tmp_path).invoke("刀头")


def test_main_path_excludes_standalone_images_and_unlinked_heuristics(tmp_path):
    img_hit = _document("ip", "ic", 0, 4, "Y-axis exploded")
    img_hit.metadata["element_type"] = "image"
    txt_hit = _document("tp", "tc", 0, 4, "Y-axis assembly")
    txt_hit.metadata["element_type"] = "text"
    vs = FakeVectorStore([(img_hit, 0.99), (txt_hit, 0.85)], {img_hit.page_content: [1.0, 0.0], txt_hit.page_content: [0.9, 0.1]})
    wins = _retriever(vs, k=1, data_dir=tmp_path).invoke("Y-axis")
    assert [w.metadata["matched_chunk_id"] for w in wins] == ["tc"]
    assert wins[0].metadata["images"] == []


def test_mmr_reuses_stored_vectors_and_request_cache_is_thread_safe():
    h1, h2 = _document("p1", "p1-0", 0, 2, "投影参数"), _document("p2", "p2-0", 0, 11, "不同主题")
    h1.metadata["_id"], h2.metadata["_id"] = "pt-1", "pt-2"

    class _PartialClient:
        def retrieve(self, **_kw):
            return [SimpleNamespace(id="pt-1", vector=[1.0, 0.0])]

        def scroll(self, **_kw):
            return [], None

    vs = FakeVectorStore([(h1, 0.99), (h2, 0.70)], {"不同主题": [0.0, 1.0]}, client=_PartialClient())
    batches = []
    orig = vs.embeddings.backend.embed_documents
    vs.embeddings.backend.embed_documents = lambda texts: (batches.append(list(texts)), orig(texts))[1]
    wins = _retriever(vs, k=2, lambda_mult=0.3).invoke("投影怎么调整")
    assert [w.metadata["parent_id"] for w in wins] == ["p1", "p2"]
    assert batches == [["不同主题"]]

    started, release = threading.Event(), threading.Event()

    class _BlockingBackend:
        def embed_query(self, _t):
            return [1.0, 0.0]

        def embed_documents(self, texts):
            if texts == ["slow"]:
                started.set()
                assert release.wait(timeout=2.0)
            return [[1.0, 0.0] for _ in texts]

    wrapped = RequestCachedEmbeddings(_BlockingBackend())
    wrapped.embed_documents(["cached"])
    worker = threading.Thread(target=lambda: wrapped.embed_documents(["slow"]))
    worker.start()
    assert started.wait(timeout=2.0)
    assert wrapped.embed_documents(["cached"]) == [[1.0, 0.0]]
    release.set()
    worker.join(timeout=2.0)


def test_weighted_rrf_and_reranker_scoring_and_tail_drop(tmp_path):
    dense = _document("pd", "c-dense", 0, 1, "dense")
    sparse = _document("ps", "c-sparse", 0, 2, "sparse")
    both = _document("pb", "c-both", 0, 3, "both")
    fused = _weighted_rrf_fuse([(dense, 0.95), (both, 0.90)], [(sparse, 5.0), (both, 4.0)],
                               dense_weight=0.7, sparse_weight=0.3, rrf_k=60)
    assert [d.metadata["chunk_id"] for d, _ in fused] == ["c-both", "c-dense", "c-sparse"]

    class _TailReranker:
        def score(self, query: str, texts: list[str]) -> list[float]:
            return [0.95, 0.88, 0.25, 0.05]

    docs = [_document(f"p-{i}", f"c-{i}", 0, i + 1, f"candidate-{i}") for i in range(4)]
    vs = FakeVectorStore([(d, 0.9 - i * 0.01) for i, d in enumerate(docs)], {d.page_content: [1.0, 0.0] for d in docs})
    wins = make_retriever(vs, k=6, data_dir=tmp_path, active_release_ids={"manual-1": "r1"}, reranker=_TailReranker()).invoke("q")
    assert [w.metadata["matched_chunk_id"] for w in wins] == ["c-0", "c-1"]
