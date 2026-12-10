"""原生 Qdrant 适配器与生产检索器之间的混合召回契约。"""
from types import SimpleNamespace

import pytest
from qdrant_client import QdrantClient, models

from qy_rag.embedding import bge_m3
from qy_rag.retrieval.qdrant_store import QdrantChunkStore
from qy_rag.retrieval.retriever import EvidenceRetriever


class _Embeddings:
    def __init__(self):
        self.document_calls = []

    def embed_query(self, text):
        return [1.0, 0.0]

    def embed_documents(self, texts):
        self.document_calls.extend(texts)
        return [[1.0, 0.0] for _ in texts]


@pytest.fixture
def native_store(monkeypatch, tmp_path):
    client = QdrantClient(":memory:")
    client.create_collection(
        "native", vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE),
        sparse_vectors_config={"langchain-sparse": models.SparseVectorParams(modifier=models.Modifier.IDF)},
    )
    monkeypatch.setattr(bge_m3, "BgeM3Embedder", lambda *_a, **_kw: SimpleNamespace(embeddings=_Embeddings()))
    monkeypatch.setattr(QdrantChunkStore, "_sparse_encoder", lambda self: SimpleNamespace(
        embed_query=lambda text: SimpleNamespace(indices=[2], values=[1.0])))
    writer = QdrantChunkStore(client=client, collection="native", hybrid=True,
                              embedding_path=tmp_path, embedding_version="fixture")
    store = writer.connect()
    yield store
    client.close()


def _point(point_id, chunk_id, dense, sparse):
    return models.PointStruct(id=point_id, vector={"": dense, "langchain-sparse": sparse}, payload={
        "page_content": chunk_id, "doc_id": "manual", "release_id": "a" * 64,
        "index_generation": "g1", "element_type": "text", "metadata": {"doc_id": "manual", "release_id": "a" * 64,
        "index_generation": "g1", "chunk_id": chunk_id, "page_numbers": [1], "element_type": "text"}})


def test_native_hybrid_applies_independent_limits_weights_and_reuses_point_vectors(native_store):
    native_store.client.upsert("native", points=[
        _point(1, "dense-first", [1.0, 0.0], models.SparseVector(indices=[1], values=[1.0])),
        _point(2, "sparse-first", [0.0, 1.0], models.SparseVector(indices=[2], values=[1.0])),
    ])
    retriever = EvidenceRetriever(native_store, docstore=None, k=2, lambda_mult=1.0,
        active_release_ids={"manual": ("a" * 64, "g1")}, dense_top_k=1, sparse_top_k=1,
        dense_weight=0.9, sparse_weight=0.1)

    windows = retriever.invoke("query")

    assert [window.metadata["matched_chunk_id"] for window in windows] == ["dense-first", "sparse-first"]
    assert [window.metadata["retrieval_score"] for window in windows] == pytest.approx([0.9 / 61, 0.1 / 61])
    assert [window.metadata["_id"] for window in windows] == [1, 2]
    assert native_store.embeddings.backend.document_calls == []


def test_native_hybrid_rejects_active_points_without_sparse_vectors(native_store):
    native_store.client.upsert("native", points=[models.PointStruct(id=3, vector={"": [1.0, 0.0]},
        payload={"page_content": "missing sparse", "metadata": {}, "doc_id": "manual",
                 "release_id": "a" * 64, "index_generation": "g1"})])
    retriever = EvidenceRetriever(native_store, docstore=None, k=1,
        active_release_ids={"manual": ("a" * 64, "g1")})

    with pytest.raises(RuntimeError, match="incomplete BM25"):
        retriever.invoke("query")
