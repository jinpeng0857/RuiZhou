from __future__ import annotations

import hashlib
import os
import threading
from types import SimpleNamespace

import httpx
import pytest
from httpx import Headers
from pydantic import BaseModel, StrictInt
from qdrant_client.http.exceptions import UnexpectedResponse

from qy_rag.retrieval import qdrant_store
from scripts import index_chunks


class _InMemoryStateStore:
    uses_postgres = True

    def __init__(self):
        self.chunks: dict[tuple[str, str], dict] = {}
        self.failures: dict[tuple[str, str, str], dict] = {}

    def close(self) -> None:
        return None

    def save_chunk(self, document) -> None:
        meta = dict(document.metadata)
        key = (meta["doc_id"], meta["chunk_id"])
        existing = self.chunks.get(key)
        self.chunks[key] = {
            "doc_id": meta["doc_id"], "chunk_id": meta["chunk_id"],
            "content": document.page_content, "metadata": meta,
            "status": existing["status"] if existing else "pending",
        }

    def get_chunk(self, doc_id: str, chunk_id: str) -> dict | None:
        return self.chunks.get((doc_id, chunk_id))

    def record_failure(self, doc_id: str, chunk_id: str, processing_stage: str,
                       failure_reason: str, error_type: str, *, details: dict | None = None) -> None:
        key = (doc_id, chunk_id, processing_stage)
        prev = self.failures.get(key)
        self.failures[key] = {
            "doc_id": doc_id, "chunk_id": chunk_id, "processing_stage": processing_stage,
            "failure_reason": f"{error_type} during {processing_stage}", "error_type": error_type,
            "retry_count": (prev["retry_count"] + 1) if prev else 1, "status": "failed", "details": details or {},
        }
        if (doc_id, chunk_id) in self.chunks:
            self.chunks[(doc_id, chunk_id)]["status"] = "failed"

    def list_failures(self, *, stages: list[str] | None = None, status: str = "failed") -> list[dict]:
        rows = [r for r in self.failures.values() if r["status"] == status]
        return [r for r in rows if not stages or r["processing_stage"] in stages]

    def mark_stage_succeeded(self, doc_id: str, chunk_id: str, processing_stage: str) -> None:
        if (doc_id, chunk_id, processing_stage) in self.failures:
            self.failures[(doc_id, chunk_id, processing_stage)]["status"] = "resolved"

    def mark_chunk_status(self, doc_id: str, chunk_id: str, status: str) -> None:
        if (doc_id, chunk_id) in self.chunks:
            self.chunks[(doc_id, chunk_id)]["status"] = status


class _InMemoryCheckpointStore:
    def __init__(self):
        self._rows: dict[tuple[str, str, str], dict] = {}

    def close(self) -> None:
        return None

    def get(self, doc_id: str, chunk_id: str, embedding_hash: str) -> dict | None:
        return self._rows.get((doc_id, chunk_id, embedding_hash))

    def save_many(self, checkpoints: list[dict]) -> None:
        for item in checkpoints:
            self._rows[(item["doc_id"], item["chunk_id"], item["embedding_hash"])] = {
                "vector": list(item["vector"]), "sparse": item.get("sparse"),
            }

    def delete(self, doc_id: str, chunk_id: str, embedding_hash: str | None = None) -> None:
        for key in list(self._rows):
            if key[0] == doc_id and key[1] == chunk_id and (embedding_hash is None or key[2] == embedding_hash):
                self._rows.pop(key, None)

    def delete_many(self, keys: list[tuple[str, str]]) -> None:
        for doc_id, chunk_id in keys:
            self.delete(doc_id, chunk_id)


class _Embedding:
    def __init__(self):
        self.inputs, self.batches = [], []

    def embed_documents(self, texts):
        self.batches.append(list(texts))
        self.inputs.extend(texts)
        return [[1.0, 0.0, 0.0] for _ in texts]


_PDF_RELEASE = hashlib.sha256(b"fixture PDF source").hexdigest()


def _mem_client():
    return pytest.importorskip("qdrant_client").QdrantClient(":memory:")


def _doc(content: str, chunk_id: str = "chunk-1", *, doc_id: str = "doc001",
         element_type: str | None = "text", release: str | None = _PDF_RELEASE, **extra):
    meta = {"doc_id": doc_id, "chunk_id": chunk_id}
    if release is not None:
        meta["source_pdf_sha256"] = release
    if element_type is not None:
        meta["element_type"] = element_type
    meta.update(extra)
    return SimpleNamespace(page_content=content, metadata=meta)


def _store(collection: str = "test-collection", *, client=None, embedding=None,
           embedding_version: str | None = "model-v1", **kwargs):
    params = {"client": object() if client is None else client, "collection": collection}
    if embedding is not None:
        params["embedding"] = embedding
    if embedding_version is not None:
        params["embedding_version"] = embedding_version
    params.update(kwargs)
    return qdrant_store.QdrantChunkStore(**params)


def test_qdrant_payload_metadata_release_binding_and_rejection():
    doc = _doc("命中子块", "child-1", parent_id="parent-1", source="manual.pdf",
               page_numbers=[4], asset_persist_failures=["temp"])
    payload = _store("payload-test")._payload(doc, "命中子块", "emb-hash")
    assert payload["parent_id"] == payload["metadata"]["parent_id"] == "parent-1"
    assert payload["release_id"] == payload["metadata"]["release_id"] == _PDF_RELEASE
    assert "asset_persist_failures" not in payload["metadata"]

    for bad_digest in (None, " " + "a" * 62 + " ", "x" * 64):
        bad = SimpleNamespace(page_content="x", metadata={"doc_id": "d", "chunk_id": "c", "source_pdf_sha256": bad_digest})
        with pytest.raises(ValueError, match="release"):
            _store()._payload(bad, "x", "emb-hash")


def test_postgres_chunks_bind_active_source_hash_as_release_id(tmp_path):
    source = tmp_path / "manual.pdf"
    source.write_bytes(b"registered PDF")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    class _State:
        def list_chunks_for_indexing(self, *, role):
            return [{"doc_id": "doc001", "chunk_id": "child-1", "content": "正文",
                     "metadata": {"doc_id": "doc001", "chunk_id": "child-1"},
                     "source_sha256": digest, "source_path": source.name,
                     "document_version_id": 1, "run_id": "run-1"}]

        def bind_index_target(self, *_args):
            return None

    docs = index_chunks._postgres_documents(_State(), "child", data_dir=tmp_path)
    assert docs[0].metadata["release_id"] == digest
    source.write_bytes(b"replacement PDF")
    with pytest.raises(ValueError, match="does not match source"):
        index_chunks._postgres_documents(_State(), "child", data_dir=tmp_path)


def test_embedding_hash_configuration_reencode_and_frozen_input_guard(tmp_path, monkeypatch):
    base_kw = dict(collection="cfg", embedding_model="bge-m3", embedding_version="v1",
                   embedding_path=tmp_path / "model-a", device="cpu")
    baseline = _store(**base_kw)._embedding_hash("same")
    for overrides in ({"embedding_path": tmp_path / "model-b"}, {"device": "cuda"},
                      {"embedding_model": "other"}, {"embedding_version": "v2"}, {"hybrid": True}):
        assert _store(**{**base_kw, **overrides})._embedding_hash("same") != baseline

    client = _mem_client()
    doc = _doc("same input")
    assert _store("reenc", client=client, embedding=_Embedding(), embedding_path=tmp_path / "m-a").upsert([doc])["indexed"] == 1
    emb2 = _Embedding()
    assert _store("reenc", client=client, embedding=emb2, embedding_path=tmp_path / "m-b").upsert([doc])["indexed"] == 1
    assert emb2.inputs == ["same input"]

    emb3 = _Embedding()
    frozen = _doc("new input", embedding_input_sha256=hashlib.sha256(b"old input").hexdigest())
    res = _store("frozen", client=_mem_client(), embedding=emb3).upsert([frozen])
    assert res["failed"] == 1 and emb3.inputs == []


def test_text_table_and_searchable_image_embedding_vs_pure_image_metadata_only():
    emb, client, state = _Embedding(), _mem_client(), _InMemoryStateStore()
    docs = [
        _doc("结构如下。\n![asset](assets/doc001/f.png)", "text-1", asset_ref=["assets/doc001/f.png"]),
        _doc("<table><tr><th>参数</th><th>数值</th></tr><tr><td>压力</td><td>20 MPa</td></tr></table>",
             "table-1", element_type="table", raw_table_html="<table><tr><th>参数</th><th>数值</th></tr><tr><td>压力</td><td>20 MPa</td></tr></table>"),
        _doc("![asset](assets/doc001/empty.png)", "image-empty", element_type="image",
             asset_ref=["assets/doc001/empty.png"], caption=None, semantic_text=""),
        _doc("PDF: 2516E.pdf\n![asset](assets/doc001/vec.png)", "image-search", element_type="image",
             semantic_text="PDF: 2516E.pdf", asset_ref=["assets/doc001/vec.png"]),
    ]
    store = _store("asset-aware", client=client, embedding=emb, state_store=state, embedding_model="bge-m3")
    res = store.upsert(docs)
    assert res["indexed"] == 3 and res["skipped"] == 1
    assert emb.inputs == ["结构如下。", "Table:\n第2行：参数：压力；数值：20 MPa", "PDF: 2516E.pdf"]
    assert state.get_chunk("doc001", "image-empty")["status"] == "no_vector"
    assert not client.retrieve("asset-aware", ids=[store._point_id("doc001", "image-empty")])


def test_batched_dense_hybrid_and_stage_parallel_upsert(monkeypatch):
    emb, client = _Embedding(), _mem_client()
    sparse_batches = []
    sparse = SimpleNamespace(embed_documents=lambda texts: (sparse_batches.append(list(texts)),
                             [{"indices": [i + 1], "values": [1.0]} for i, _ in enumerate(texts)])[1])
    store = _store("hybrid-batch", client=client, embedding=emb, embedding_model="bge-m3", hybrid=True)
    store._sparse_embedder = lambda: sparse
    res = store.upsert([_doc(f"h {i}", f"c-{i}") for i in range(3)], batch_size=2, stage_parallel=False)
    assert res["indexed"] == 3 and [len(b) for b in emb.batches] == [2, 1] and [len(b) for b in sparse_batches] == [2, 1]

    next_encoded = threading.Event()
    p_client = _mem_client()
    orig_upsert = p_client.upsert
    sizes = []

    class _SigEmb(_Embedding):
        def embed_documents(self, texts):
            if texts == ["second"]:
                next_encoded.set()
            return super().embed_documents(texts)

    def _wait_upsert(*args, **kwargs):
        sizes.append(len(kwargs["points"]))
        if len(sizes) == 1:
            assert next_encoded.wait(timeout=5)
        return orig_upsert(*args, **kwargs)

    monkeypatch.setattr(p_client, "upsert", _wait_upsert)
    p_store = _store("stage-par", client=p_client, embedding=_SigEmb(), embedding_model="bge-m3")
    assert p_store.upsert([_doc("first", "c1"), _doc("second", "c2")], batch_size=1, stage_parallel=True)["indexed"] == 2
    assert sizes == [1, 1]


def test_failed_qdrant_batch_reuses_persisted_embedding_checkpoint(monkeypatch):
    emb, client = _Embedding(), _mem_client()
    ckpt, state = _InMemoryCheckpointStore(), _InMemoryStateStore()
    store = _store("resumable", client=client, embedding=emb, state_store=state, checkpoint_store=ckpt, embedding_model="bge-m3")
    chunk = _doc("resume this vector")
    orig_upsert = client.upsert

    monkeypatch.setattr(client, "upsert", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("interrupted")))
    assert store.upsert([chunk])["failed"] == 1
    assert emb.batches == [["resume this vector"]]
    emb_hash = store._embedding_hash("resume this vector")
    assert ckpt.get("doc001", "chunk-1", emb_hash) is not None

    monkeypatch.setattr(client, "upsert", orig_upsert)
    resumed = store.upsert([chunk])
    assert resumed["indexed"] == 1 and emb.batches == [["resume this vector"]]
    assert ckpt.get("doc001", "chunk-1", emb_hash) is None and not state.list_failures()


def test_batch_upsert_failure_isolation_service_error_and_unconfirmed_status(monkeypatch, caplog):
    class _PointFields(BaseModel):
        points: list[StrictInt]

    client, state = _mem_client(), _InMemoryStateStore()
    orig = client.upsert
    monkeypatch.setattr(client, "upsert", lambda *a, **kw: (
        _PointFields(points=[p.payload.get("point_field", 1) for p in kw["points"]]), orig(*a, **kw)
    )[1])
    store = _store("iso", client=client, embedding=_Embedding(), state_store=state)
    chunks = [_doc("bad", "bad", point_field="invalid"), _doc("good", "good")]
    res = store.upsert(chunks, batch_size=2, stage_parallel=False)
    assert res["indexed"] == 1 and res["failed"] == 1
    assert [(i["chunk_id"], i["processing_stage"]) for i in state.list_failures()] == [("bad", "vector_upsert")]

    svc_client, svc_state, calls = _mem_client(), _InMemoryStateStore(), []
    monkeypatch.setattr(svc_client, "upsert", lambda *a, **kw: (
        calls.append(len(kw["points"])),
        (_ for _ in ()).throw(UnexpectedResponse(503, "Service Unavailable", b"private-token", Headers())),
    ))
    svc_res = _store("svc", client=svc_client, embedding=_Embedding(), state_store=svc_state).upsert(
        [_doc(f"c {i}", str(i)) for i in range(4)], stage_parallel=False,
    )
    assert calls == [4] and svc_res["failed"] == 4 and "private-token" not in str(svc_res) + caplog.text

    ack_client = _mem_client()
    monkeypatch.setattr(ack_client, "upsert", lambda *a, **kw: SimpleNamespace(status="acknowledged"))
    ack_res = _store("ack", client=ack_client, embedding=_Embedding()).upsert([_doc("a", "a")], stage_parallel=False)
    assert ack_res["failed"] == 1 and "acknowledged" in ack_res["errors"][0]["reason"]


def test_index_generation_conflicts_publication_and_cli_guards(tmp_path):
    client = _mem_client()
    store = _store("gen", client=client, embedding=_Embedding())
    with pytest.raises(ValueError, match="Multiple index generations"):
        store.upsert([_doc("g1", "g1", index_generation="g1"), _doc("g2", "g2", index_generation="g2")])

    chunk = _doc("stable", "c1", index_generation="cur")
    assert _store("imm", client=client, embedding=_Embedding(), embedding_version="v1").upsert([chunk])["indexed"] == 1
    assert _store("imm", client=client, embedding=_Embedding(), embedding_version="v2").upsert([chunk])["failed"] == 1

    class _PubState:
        def list_publishable_document_ids(self): return {"doc001"}
        def publish_indexed_document_version(self, doc_id): raise RuntimeError("gen fail")
        def mark_reconcile_succeeded(self, doc_id): pytest.fail("must not mark reconcile")

    res = {"failed": 0, "errors": []}
    index_chunks._publish_postgres_index(_PubState(), {"doc001"}, res)
    assert res["failed"] == 1 and res["errors"][0]["stage"] == "publication"

    with pytest.raises(SystemExit) as exc:
        index_chunks.main(["--data-dir", str(tmp_path), "--collection", "m", "--embedding-model", str(tmp_path / "m"), "--database-url", ""])
    assert exc.value.code == 2


def test_idempotent_upsert_updates_removes_stale_and_repairs_sparse(monkeypatch):
    from qdrant_client import models

    emb, client = _Embedding(), _mem_client()
    store = _store("idem", client=client, embedding=emb, embedding_model="bge-m3")
    first = _doc("原始内容")
    store.upsert([first])
    assert store.upsert([first])["unchanged"] == 1 and emb.inputs == ["原始内容"]
    assert store.upsert([_doc("原始内容", asset_ref=["assets/doc001/f.png"])])["updated"] == 1
    assert store.upsert([_doc("更新内容")])["indexed"] == 1
    assert store.upsert([_doc("新分块", "chunk-2")])["deleted"] == 1
    assert store.upsert([], document_ids={"doc001"})["deleted"] == 1

    h_emb, h_client = _Embedding(), _mem_client()
    h_store = _store("repair-sparse", client=h_client, embedding=h_emb, hybrid=True)
    monkeypatch.setattr(h_store, "_sparse_embedder", lambda: SimpleNamespace(
        embed_documents=lambda texts: [SimpleNamespace(indices=[1], values=[1.0]) for _ in texts]
    ))
    chunk = _doc("indexed text", "child", doc_id="doc")
    assert h_store.upsert([chunk])["indexed"] == 1
    pid = h_store._point_id("doc", "child")
    h_client.delete_vectors("repair-sparse", [qdrant_store._SPARSE_VECTOR_NAME], [pid])
    assert h_store.upsert([chunk])["indexed"] == 1
    assert isinstance(h_client.retrieve("repair-sparse", [pid], with_vectors=True)[0].vector[qdrant_store._SPARSE_VECTOR_NAME], models.SparseVector)
    assert h_store.upsert([chunk])["unchanged"] == 1


def test_embedding_failure_isolation_selective_retry_and_missing_model(tmp_path, monkeypatch):
    class _SelEmb(_Embedding):
        def embed_documents(self, texts):
            return [None if t == "bad" else [1.0, 0.0, 0.0] for t in texts]

    state, client = _InMemoryStateStore(), _mem_client()
    store = _store("per-chunk", client=client, embedding=_SelEmb(), state_store=state)
    res = store.upsert([_doc("bad", "bad"), _doc("good", "good")])
    assert res["indexed"] == 1 and res["failed"] == 1
    assert [(r["chunk_id"], r["processing_stage"]) for r in state.list_failures()] == [("bad", "embedding")]

    req = httpx.Request("POST", "http://localhost/embed")
    calls = []

    def _encode(texts):
        calls.append(texts)
        if len(calls) == 1:
            httpx.Response(422, request=req, json={"detail": [{"loc": ["body", "texts", 1], "type": "string_type"}]}).raise_for_status()
        return [[1], [3]]

    out = _store("retry")._encode_values(["first", "bad", "last"], _encode, list)
    assert calls == [["first", "bad", "last"], ["first", "last"]]
    assert out[0] == ([1], None) and out[1][0] is None and out[2] == ([3], None)

    monkeypatch.delenv("QY_RAG_MODEL_SERVER_URL", raising=False)
    m_state = _InMemoryStateStore()
    m_res = qdrant_store.QdrantChunkStore(embedding_path=tmp_path / "missing", client=_mem_client(),
                                          collection="missing", state_store=m_state).upsert([_doc("x", "s1")])
    assert m_res["failed"] == 1 and m_state.list_failures()[0]["error_type"] == "FileNotFoundError"
