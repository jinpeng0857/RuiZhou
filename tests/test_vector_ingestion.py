"""Vector input and durable index-state contracts."""
from __future__ import annotations

import os
import hashlib
import sys
import threading
from types import SimpleNamespace

import pytest

from qy_rag.retrieval import qdrant_store
from qy_rag.storage.ingestion_state import IngestionStateStore
from scripts import index_chunks
from scripts.index_chunks import _IndexProgress


class _Embedding:
    def __init__(self):
        self.inputs = []
        self.batches = []

    def embed_documents(self, texts):
        self.batches.append(list(texts))
        self.inputs.extend(texts)
        return [[1.0, 0.0, 0.0] for _ in texts]


def test_index_progress_displays_active_chunk_and_percentage(capsys):
    progress = _IndexProgress()
    progress("started", 1, 2, "chunk-1")
    progress("started", 2, 2, "chunk-2")
    progress("completed", 1, 2, "chunk-1")
    progress("completed", 2, 2, "chunk-2")

    output = capsys.readouterr().out
    assert "0/2 (0%) 正在处理 1/2: chunk-1" in output
    assert "0/2 (0%) 正在处理 2/2: chunk-2" in output
    assert "1/2 (50%) 已处理: chunk-1" in output
    assert "2/2 (100%) 已处理: chunk-2" in output


def test_connect_reuses_existing_qdrant_client(monkeypatch):
    captured = {}

    class _QdrantVectorStore:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        @classmethod
        def from_existing_collection(cls, **kwargs):
            raise AssertionError("connect must pass the existing client directly")

    class _BgeM3Embedder:
        def __init__(self, *_args, **kwargs):
            captured["device"] = kwargs["device"]
            self.embeddings = object()

    import qy_rag.embedding.bge_m3 as bge_m3

    monkeypatch.setattr(bge_m3, "BgeM3Embedder", _BgeM3Embedder)
    client = object()
    store = qdrant_store.QdrantChunkStore(
        client=client, collection="test-collection", device="cuda",
        embedding_version="test-v1")

    connected = store.connect()

    assert connected.client is client
    assert connected.collection_name == "test-collection"
    assert connected.retrieval_mode == "dense"
    assert connected.sparse_embedding is None
    assert captured["device"] == "cuda"
    assert connected.embeddings is not None


_PDF_RELEASE = hashlib.sha256(b"fixture PDF source").hexdigest()


def _mem_client():
    return pytest.importorskip("qdrant_client").QdrantClient(":memory:")


def _doc(content: str, chunk_id: str = "chunk-1", *, doc_id: str = "doc001",
         element_type: str | None = "text", release: str | None = _PDF_RELEASE, **extra):
    metadata = {"doc_id": doc_id, "chunk_id": chunk_id}
    if release is not None:
        metadata["source_pdf_sha256"] = release
    if element_type is not None:
        metadata["element_type"] = element_type
    metadata.update(extra)
    return SimpleNamespace(page_content=content, metadata=metadata)


def _store(collection: str = "test-collection", *, client=None, embedding=None,
           embedding_version: str | None = "model-v1", **kwargs):
    params = {"client": object() if client is None else client, "collection": collection}
    if embedding is not None:
        params["embedding"] = embedding
    if embedding_version is not None:
        params["embedding_version"] = embedding_version
    params.update(kwargs)
    return qdrant_store.QdrantChunkStore(**params)


def test_qdrant_payload_exposes_parent_id_in_langchain_metadata():
    document = SimpleNamespace(page_content="命中子块", metadata={
        "source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "child-1", "parent_id": "parent-1",
        "source": "manual.pdf", "page_numbers": [4],
        "asset_persist_failures": ["temporary upload failure"],
    })
    store = _store("payload-test")

    payload = store._payload(document, "命中子块", "embedding-hash")

    assert payload["parent_id"] == "parent-1"
    assert payload["metadata"]["parent_id"] == "parent-1"
    assert payload["metadata"]["source"] == "manual.pdf"
    assert payload["metadata"]["page_numbers"] == [4]
    assert "asset_persist_failures" not in payload["metadata"]


def test_qdrant_payload_binds_pdf_content_hash_as_release_id(tmp_path):
    source_pdf = tmp_path / "manual.pdf"
    source_pdf.write_bytes(b"current PDF bytes")
    expected = hashlib.sha256(source_pdf.read_bytes()).hexdigest()
    document = SimpleNamespace(page_content="当前内容", metadata={
        "doc_id": "doc001", "chunk_id": "child-1", "source": source_pdf.name,
        "source_pdf_sha256": expected,
    })
    store = _store("release-payload-test")

    payload = store._payload(document, "当前内容", "embedding-hash")

    assert payload["release_id"] == expected
    assert payload["metadata"]["release_id"] == expected


def test_postgres_chunks_bind_active_source_hash_as_release_id(tmp_path):
    source = tmp_path / "manual.pdf"
    source.write_bytes(b"registered PDF")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    class State:
        def list_chunks_for_indexing(self, *, role):
            assert role == "child"
            return [{
                "doc_id": "doc001", "chunk_id": "child-1", "content": "正文",
                "metadata": {"doc_id": "doc001", "chunk_id": "child-1"},
                "source_sha256": digest, "source_path": source.name,
            }]

    documents = index_chunks._postgres_documents(State(), "child", data_dir=tmp_path)

    assert documents[0].metadata["release_id"] == digest
    source.write_bytes(b"replacement PDF")
    with pytest.raises(ValueError, match="does not match source"):
        index_chunks._postgres_documents(State(), "child", data_dir=tmp_path)


def test_persistent_embedding_hash_includes_model_and_encoding_configuration(tmp_path):
    base_kw = dict(collection="config-hash", embedding_model="bge-m3",
                   embedding_version="weights-v1", embedding_path=tmp_path / "model-a", device="cpu")
    baseline = _store(**base_kw)._embedding_hash("same embedding text")
    variants = [
        _store(**{**base_kw, "embedding_path": tmp_path / "model-b"}),
        _store(**{**base_kw, "device": "cuda"}),
        _store(**{**base_kw, "embedding_model": "other-model"}),
        _store(**{**base_kw, "embedding_version": "weights-v2"}),
        _store(**{**base_kw, "hybrid": True}),
    ]

    assert all(store._embedding_hash("same embedding text") != baseline
               for store in variants)

    weights = tmp_path / "model-weights"
    weights.mkdir()
    weight_file = weights / "model.safetensors"
    weight_file.write_bytes(b"weights version one")
    before_weight_update = _store("config-hash", embedding_model="bge-m3", embedding_version="weights-v1", embedding_path=weights)
    preserved_stat = weight_file.stat()
    weight_file.write_bytes(b"weights version two")
    os.utime(weight_file, ns=(preserved_stat.st_atime_ns, preserved_stat.st_mtime_ns))
    assert weight_file.stat().st_size == preserved_stat.st_size
    assert weight_file.stat().st_mtime_ns == preserved_stat.st_mtime_ns
    qdrant_store.QdrantChunkStore._model_artifact_version_for_path.cache_clear()
    after_weight_update = _store("config-hash", embedding_model="bge-m3", embedding_version="weights-v1", embedding_path=weights)
    assert before_weight_update._embedding_hash("same embedding text") != (
        after_weight_update._embedding_hash("same embedding text"))


def test_sparse_encoder_versions_invalidate_hybrid_embedding_hash(monkeypatch):
    store = _store("sparse-version-hash", embedding_model="bge-m3", embedding_version="weights-v1", hybrid=True)
    versions = {"fastembed": "1.0", "langchain-qdrant": "1.0"}
    monkeypatch.setattr(store, "_sparse_encoder_versions", lambda: dict(versions))
    first_hash = store._embedding_hash("same embedding text")

    versions["fastembed"] = "1.1"

    assert store._embedding_hash("same embedding text") != first_hash


def test_model_content_change_invalidates_hash_even_when_huggingface_etag_is_stale(tmp_path):
    model_path = tmp_path / "model"
    model_path.mkdir()
    artifact = model_path / "weights.safetensors"
    artifact.write_bytes(b"weights version one")
    metadata = model_path / ".cache" / "huggingface" / "download" / "weights.safetensors.metadata"
    metadata.parent.mkdir(parents=True)
    metadata.write_text("revision-one\n" + "a" * 64 + "\n0\n", encoding="utf-8")

    before = _store(embedding_path=model_path)
    first_hash = before._embedding_hash("same embedding text")
    preserved_stat = artifact.stat()
    artifact.write_bytes(b"weights version two")
    os.utime(artifact, ns=(preserved_stat.st_atime_ns, preserved_stat.st_mtime_ns))
    assert artifact.stat().st_size == preserved_stat.st_size
    assert artifact.stat().st_mtime_ns == preserved_stat.st_mtime_ns
    qdrant_store.QdrantChunkStore._model_artifact_version_for_path.cache_clear()

    after = _store(embedding_path=model_path)

    assert after._embedding_hash("same embedding text") != first_hash


def test_existing_point_is_reencoded_when_model_path_changes(tmp_path):
    client = _mem_client()
    document = SimpleNamespace(page_content="same input", metadata={
        "source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "chunk-1", "element_type": "text"})
    first_embedding = _Embedding()
    first_store = qdrant_store.QdrantChunkStore(
        embedding=first_embedding, client=client, collection="config-reencode",
        embedding_path=tmp_path / "model-a", embedding_model="bge-m3",
        embedding_version="weights-v1")
    assert first_store.upsert([document])["indexed"] == 1

    second_embedding = _Embedding()
    second_store = qdrant_store.QdrantChunkStore(
        embedding=second_embedding, client=client, collection="config-reencode",
        embedding_path=tmp_path / "model-b", embedding_model="bge-m3",
        embedding_version="weights-v1")
    assert second_store.upsert([document])["indexed"] == 1

    assert second_embedding.inputs == ["same input"]


def test_index_rejects_embedding_input_changed_after_chunking():
    embedding = _Embedding()
    store = _store("frozen-embedding-input", client=_mem_client(), embedding=embedding)
    document = _doc("new input", embedding_input_sha256=hashlib.sha256(b"old input").hexdigest())

    result = store.upsert([document])

    assert result["failed"] == 1
    assert result["errors"][0]["reason"] == "ValueError during vector_upsert"
    assert embedding.inputs == []


def test_text_and_table_are_embedded_without_asset_markdown_or_image_placeholders():
    qdrant_client = pytest.importorskip("qdrant_client")
    embedding = _Embedding()
    documents = [
        SimpleNamespace(page_content="结构如下。\n![asset](assets/doc001/figure.png)",
                        metadata={"source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "text-1",
                                  "element_type": "text", "asset_ref": ["assets/doc001/figure.png"]}),
        SimpleNamespace(page_content="<table><tr><td>温度</td><td>80 ℃</td></tr></table>",
                        metadata={"source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "table-1",
                                  "element_type": "table", "asset_ref": []}),
        SimpleNamespace(page_content="![asset](assets/doc001/empty.png)",
                        metadata={"source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "image-1",
                                  "element_type": "image", "asset_ref": ["assets/doc001/empty.png"],
                                  "caption": None, "semantic_text": ""}),
    ]
    client = qdrant_client.QdrantClient(":memory:")
    store = _store("asset-aware-test", client=client, embedding=embedding, embedding_model="bge-m3")
    progress = []
    result = store.upsert(
        documents,
        progress_callback=lambda *event: progress.append(event),
    )

    assert embedding.inputs == ["结构如下。", "Table:\n温度 80 ℃"]
    assert result["indexed"] == 2 and result["skipped"] == 1
    assert progress == [
        ("started", 1, 3, "text-1"), ("started", 2, 3, "table-1"),
        ("started", 3, 3, "image-1"), ("completed", 3, 3, "image-1"),
        ("completed", 1, 3, "text-1"), ("completed", 2, 3, "table-1"),
    ]
    text_id = store._point_id("doc001", "text-1")
    table_id = store._point_id("doc001", "table-1")
    text_point = client.retrieve("asset-aware-test", ids=[text_id], with_payload=True)[0]
    table_point = client.retrieve("asset-aware-test", ids=[table_id], with_payload=True)[0]
    assert text_point.payload["content"] == documents[0].page_content
    assert text_point.payload["asset_ref"] == ["assets/doc001/figure.png"]
    assert text_point.payload["chunk_type"] == "text"
    assert text_point.payload["parser_version"] == "not-recorded"
    assert table_point.payload["content"] == documents[1].page_content
    assert table_point.payload["embedding_text"] == "Table:\n温度 80 ℃"
    assert not client.retrieve("asset-aware-test", ids=[store._point_id("doc001", "image-1")])


def test_chunks_are_dense_encoded_and_upserted_in_batches(monkeypatch):
    embedding, client = _Embedding(), _mem_client()
    original_upsert = client.upsert
    upsert_sizes = []

    def capture_upsert(*args, **kwargs):
        upsert_sizes.append(len(kwargs["points"]))
        return original_upsert(*args, **kwargs)

    monkeypatch.setattr(client, "upsert", capture_upsert)
    store = _store("batched-ingestion", client=client, embedding=embedding, embedding_model="bge-m3")
    chunks = [_doc(f"内容 {index}", f"chunk-{index}") for index in range(7)]

    result = store.upsert(chunks, batch_size=3, stage_parallel=False)

    assert result["indexed"] == 7 and result["failed"] == 0
    assert [len(batch) for batch in embedding.batches] == [3, 3, 1]
    assert upsert_sizes == [3, 3, 1]


def test_hybrid_sparse_vectors_are_also_encoded_in_batches():
    qdrant_client = pytest.importorskip("qdrant_client")

    class SparseEmbedding:
        def __init__(self):
            self.batches = []

        def embed_documents(self, texts):
            self.batches.append(list(texts))
            return [{"indices": [index + 1], "values": [1.0]} for index, _ in enumerate(texts)]

    embedding = _Embedding()
    sparse_embedding = SparseEmbedding()
    client = qdrant_client.QdrantClient(":memory:")
    store = _store("hybrid-batched-ingestion", client=client, embedding=embedding, embedding_model="bge-m3", hybrid=True)
    store._sparse_embedder = lambda: sparse_embedding
    chunks = [_doc(f"hybrid {index}", f"chunk-{index}") for index in range(3)]

    result = store.upsert(chunks, batch_size=2, stage_parallel=False)

    assert result["indexed"] == 3 and result["failed"] == 0
    assert [len(batch) for batch in embedding.batches] == [2, 1]
    assert [len(batch) for batch in sparse_embedding.batches] == [2, 1]


@pytest.mark.parametrize("stage_parallel", [False, True])
def test_duplicate_embedding_texts_reuse_dense_and_sparse_vectors_across_batches(
        stage_parallel, monkeypatch):
    qdrant_client = pytest.importorskip("qdrant_client")

    class RecordingSparseEmbedding:
        def __init__(self):
            self.batches = []

        def embed_documents(self, texts):
            self.batches.append(list(texts))
            return [{"indices": [sum(map(ord, text))], "values": [1.0]} for text in texts]

    class RecordingDenseEmbedding(_Embedding):
        def embed_documents(self, batch):
            self.batches.append(list(batch))
            self.inputs.extend(batch)
            return [[1.0, float(len(text)), float(sum(map(ord, text)))] for text in batch]

    texts = [f"input {index}" for index in range(114)]
    texts.extend([texts[0], texts[0], texts[1]])
    documents = []
    for index, text in enumerate(texts):
        metadata = {"source_pdf_sha256": _PDF_RELEASE,
            "doc_id": "doc001", "chunk_id": f"chunk-{index}",
            "parent_id": f"parent-{index}", "element_type": "text",
            "page_numbers": [index + 1], "source_unit_ids": [f"source-{index}"],
            "source_spans": [{"element_id": f"source-{index}", "start": 0, "end": len(text)}],
        }
        content = text
        if index == 114:
            content = f"{text}\n![asset](assets/doc001/figure.png)"
            metadata["asset_ref"] = ["assets/doc001/figure.png"]
        elif index == 116:
            content = "![asset](assets/doc001/figure-2.png)"
            metadata.update(element_type="image", semantic_text=text,
                            figure_ids=["figure-2"], asset_ref=["assets/doc001/figure-2.png"])
        documents.append(SimpleNamespace(page_content=content, metadata=metadata))

    embedding = RecordingDenseEmbedding()
    sparse_embedding = RecordingSparseEmbedding()
    client = qdrant_client.QdrantClient(":memory:")
    store = _store(f"deduplicated-{stage_parallel}", client=client, embedding=embedding, embedding_model="bge-m3", hybrid=True)
    store._sparse_embedder = lambda: sparse_embedding
    conversion_calls = []
    original_text_conversion = qdrant_store.embedding_text_for
    monkeypatch.setattr(
        qdrant_store,
        "embedding_text_for",
        lambda document: conversion_calls.append(document) or original_text_conversion(document),
    )
    fingerprint_calls = 0
    original_fingerprint = store._embedding_configuration_hash

    def count_fingerprint_calls():
        nonlocal fingerprint_calls
        fingerprint_calls += 1
        return original_fingerprint()

    store._embedding_configuration_hash = count_fingerprint_calls

    result = store.upsert(documents, batch_size=20, stage_parallel=stage_parallel)

    assert result["indexed"] == 117 and result["failed"] == 0
    assert sum(map(len, embedding.batches)) == 114
    assert sum(map(len, sparse_embedding.batches)) == 114
    assert len(conversion_calls) == len(documents)
    assert fingerprint_calls == 1
    assert client.count(store.collection, exact=True).count == 117

    point_ids = [store._point_id("doc001", f"chunk-{index}") for index in range(117)]
    points = client.retrieve(store.collection, ids=point_ids, with_payload=True, with_vectors=True)
    assert len(points) == 117
    points_by_chunk = {point.payload["chunk_id"]: point for point in points}
    for index, text in enumerate(texts):
        payload = points_by_chunk[f"chunk-{index}"].payload
        assert payload["parent_id"] == f"parent-{index}"
        assert payload["page_numbers"] == [index + 1]
        assert payload["source_unit_ids"] == [f"source-{index}"]
        assert payload["source_spans"] == [
            {"element_id": f"source-{index}", "start": 0, "end": len(text)}]
        assert payload["embedding_text"] == text
        assert payload["content"] == documents[index].page_content
        assert payload["metadata"].get("asset_ref") == documents[index].metadata.get("asset_ref")
        assert payload["metadata"].get("figure_ids") == documents[index].metadata.get("figure_ids")
        expected_vector = [1.0, float(len(text)), float(sum(map(ord, text)))]
        magnitude = sum(value * value for value in expected_vector) ** 0.5
        assert points_by_chunk[f"chunk-{index}"].vector[""] == pytest.approx(
            [value / magnitude for value in expected_vector], abs=1e-6)
        sparse_vector = points_by_chunk[f"chunk-{index}"].vector["langchain-sparse"]
        assert sparse_vector.indices == [sum(map(ord, text))]
        assert sparse_vector.values == [1.0]

    for left, right in ((0, 114), (0, 115), (1, 116)):
        left_vector = points_by_chunk[f"chunk-{left}"].vector
        right_vector = points_by_chunk[f"chunk-{right}"].vector
        assert left_vector[""] == right_vector[""]
        assert left_vector["langchain-sparse"] == right_vector["langchain-sparse"]


def test_stage_parallelism_overlaps_next_embedding_with_current_upsert(monkeypatch):
    qdrant_client = pytest.importorskip("qdrant_client")
    next_batch_encoded = threading.Event()

    class SignalingEmbedding(_Embedding):
        def embed_documents(self, texts):
            if texts == ["second"]:
                next_batch_encoded.set()
            return super().embed_documents(texts)

    embedding = SignalingEmbedding()
    client = qdrant_client.QdrantClient(":memory:")
    original_upsert = client.upsert
    upsert_sizes = []

    def wait_for_next_embedding(*args, **kwargs):
        upsert_sizes.append(len(kwargs["points"]))
        if len(upsert_sizes) == 1:
            assert next_batch_encoded.wait(timeout=5), "next batch did not encode during current upsert"
        return original_upsert(*args, **kwargs)

    monkeypatch.setattr(client, "upsert", wait_for_next_embedding)
    store = _store("stage-parallel-ingestion", client=client, embedding=embedding, embedding_model="bge-m3")
    chunks = [_doc(text, chunk_id) for text, chunk_id in (("first", "chunk-1"), ("second", "chunk-2"))]

    result = store.upsert(chunks, batch_size=1, stage_parallel=True)

    assert result["indexed"] == 2 and result["failed"] == 0
    assert next_batch_encoded.is_set()
    assert upsert_sizes == [1, 1]


def test_failed_qdrant_batch_reuses_persisted_embedding_checkpoint(tmp_path, monkeypatch):
    from qy_rag.storage.embedding_checkpoints import EmbeddingCheckpointStore
    embedding = _Embedding()
    client = _mem_client()
    checkpoint_store = EmbeddingCheckpointStore(tmp_path / "embedding-checkpoints.sqlite3")
    state = IngestionStateStore(tmp_path / "ingestion-state.sqlite3")
    store = qdrant_store.QdrantChunkStore(
        embedding=embedding, client=client, collection="resumable-ingestion",
        state_store=state, checkpoint_store=checkpoint_store,
        embedding_model="bge-m3", embedding_version="model-v1")
    chunk = _doc("resume this vector")
    original_upsert = client.upsert

    def interrupted_upsert(*_args, **_kwargs):
        raise RuntimeError("simulated process interruption at Qdrant write")

    monkeypatch.setattr(client, "upsert", interrupted_upsert)
    failed = store.upsert([chunk])

    assert failed["failed"] == 1
    assert embedding.batches == [["resume this vector"]]

    embedding_hash = store._embedding_hash("resume this vector")
    checkpoint = checkpoint_store.get("doc001", "chunk-1", embedding_hash)
    assert checkpoint is not None and checkpoint["vector"] == [1.0, 0.0, 0.0]

    monkeypatch.setattr(client, "upsert", original_upsert)
    resumed = store.upsert([chunk])

    assert resumed["indexed"] == 1 and resumed["failed"] == 0
    assert embedding.batches == [["resume this vector"]]
    assert checkpoint_store.get("doc001", "chunk-1", embedding_hash) is None
    assert not state.list_failures()
    checkpoint_store.close()
    state.close()


def test_batch_upsert_failure_isolated_to_bad_point(monkeypatch):
    embedding = _Embedding()
    state = IngestionStateStore(":memory:")
    client = _mem_client()
    original_upsert = client.upsert

    def reject_bad_point(*args, **kwargs):
        if any(point.payload["chunk_id"] == "bad" for point in kwargs["points"]):
            raise RuntimeError("one malformed vector point")
        return original_upsert(*args, **kwargs)

    monkeypatch.setattr(client, "upsert", reject_bad_point)
    store = _store("isolated-batch-failure", client=client, embedding=embedding, state_store=state, embedding_model="bge-m3")
    chunks = [_doc(content, chunk_id) for chunk_id, content in (
        ("bad", "bad content"), ("good", "good content"), ("also-good", "also good content"))]

    result = store.upsert(chunks, batch_size=2, stage_parallel=False)

    assert result["indexed"] == 2 and result["failed"] == 1
    assert [(item["chunk_id"], item["processing_stage"])
            for item in state.list_failures()] == [("bad", "vector_upsert")]
    assert not client.retrieve("isolated-batch-failure", ids=[store._point_id("doc001", "bad")])
    assert client.retrieve("isolated-batch-failure", ids=[store._point_id("doc001", "good")])
    assert client.retrieve("isolated-batch-failure", ids=[store._point_id("doc001", "also-good")])


def test_pure_image_chunks_remain_persisted_as_metadata_but_are_not_embedded():
    state = IngestionStateStore(":memory:")
    image = SimpleNamespace(page_content="![asset](assets/doc001/picture.png)",
                            metadata={"source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "image-1",
                                      "element_type": "image", "asset_ref": ["assets/doc001/picture.png"],
                                      "caption": None, "semantic_text": ""})
    state.save_chunk(image)
    client = _mem_client()
    store = qdrant_store.QdrantChunkStore(
        embedding_path="models/does-not-exist", client=client, collection="image-metadata-only",
        state_store=state, embedding_model="bge-m3", embedding_version="model-v1")
    result = store.upsert([image])
    assert state.get_chunk("doc001", "image-1")["metadata"]["asset_ref"] == ["assets/doc001/picture.png"]
    assert state.get_chunk("doc001", "image-1")["status"] == "no_vector"
    assert result["skipped"] == 1
    assert not client.collection_exists("image-metadata-only")


def test_no_vector_retry_resolves_failure_before_status_update():
    actions = []

    class State:
        def save_chunk(self, _document):
            actions.append("save")

        def mark_stage_succeeded(self, _doc_id, _chunk_id, stage):
            actions.append(f"resolved:{stage}")

        def mark_chunk_status(self, _doc_id, _chunk_id, status):
            actions.append(f"status:{status}")

    image = SimpleNamespace(page_content="![asset](assets/doc001/picture.png)", metadata={
        "doc_id": "doc001", "chunk_id": "image-1", "element_type": "image",
        "asset_ref": ["assets/doc001/picture.png"], "semantic_text": "",
    })
    store = qdrant_store.QdrantChunkStore(
        client=object(), collection="no-vector-retry", state_store=State())

    result = store.upsert([image], reconcile=False)

    assert result["skipped"] == 1
    assert actions == ["save", "resolved:embedding", "resolved:vector_upsert", "status:no_vector"]


def test_image_chunks_with_search_metadata_are_embedded_as_retrievable_points():
    embedding = _Embedding()
    client = _mem_client()
    store = _store("searchable-image", client=client, embedding=embedding, embedding_model="bge-m3")
    search_text = "PDF filename: 2516E-Y-assembly-exploded.pdf\nSection: Y-axis assembly"
    image = SimpleNamespace(
        page_content=f'{search_text}\n![asset](assets/doc001/vector-page.png)',
        metadata={
            "source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "image-1", "element_type": "image",
            "semantic_text": search_text, "asset_ref": ["assets/doc001/vector-page.png"],
            "figure_ids": ["vector-page-f1"],
        })

    result = store.upsert([image])

    point, = client.retrieve(
        "searchable-image", ids=[store._point_id("doc001", "image-1")],
        with_payload=True, with_vectors=False)
    assert result["indexed"] == 1 and result["failed"] == 0
    assert embedding.inputs == [search_text]
    assert point.payload["embedding_text"] == search_text
    assert point.payload["asset_ref"] == ["assets/doc001/vector-page.png"]


def test_asset_retry_reuses_requested_image_enhancement_settings(monkeypatch, tmp_path):
    from qy_rag.ingestion import pipeline
    from qy_rag.schemas.image_enhancement import ImageEnhancementSettings

    settings = ImageEnhancementSettings(contrast=1.3)
    calls = []
    monkeypatch.setattr(pipeline, "run_ingestion", lambda **kwargs: calls.append(kwargs))
    document = SimpleNamespace(page_content="figure", metadata={
        "source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "image-1", "figure_ids": ["f1"],
        "cell_ids": [], "asset_persist_failures": [],
    })
    monkeypatch.setattr(index_chunks, "_read_children", lambda *_args, **_kwargs: [document])

    class RetryState:
        def __init__(self):
            self.reads = 0

        def list_failures(self):
            self.reads += 1
            if self.reads > 1:
                return []
            return [{"doc_id": "doc001", "chunk_id": "image-1",
                     "processing_stage": "asset_persist",
                     "details": {"assets": [{"element_id": "f1"}]}}]

        def get_chunk(self, *_args):
            return {"metadata": {"figure_ids": ["f1"], "cell_ids": []}}

    selected = index_chunks._retry_chunks(
        tmp_path, SimpleNamespace(embedding_model="model", image_enhancement_settings=settings),
        RetryState())

    assert selected == [document]
    assert calls[0]["enhancement_settings"] == settings


def test_postgres_asset_retry_only_rebuilds_selected_documents(monkeypatch, tmp_path):
    from qy_rag.ingestion import pipeline

    calls = []
    monkeypatch.setattr(pipeline, "run_ingestion", lambda **kwargs: calls.append(kwargs))

    class RetryState:
        uses_postgres = True

        def list_failures(self):
            return [
                {"doc_id": "selected", "chunk_id": "image-1", "processing_stage": "asset_persist",
                 "details": {"assets": [{"element_id": "figure-a"}]}},
                {"doc_id": "other", "chunk_id": "image-2", "processing_stage": "asset_binding",
                 "details": {"assets": [{"element_id": "figure-b"}]}},
            ]

        def get_chunk(self, doc_id, _chunk_id):
            return {"metadata": {"figure_ids": [f"figure-{doc_id}"], "cell_ids": []}}

    args = SimpleNamespace(embedding_model="model", database_url="postgresql://test",
                           collection="test", image_enhancement_settings=None)
    index_chunks._retry_chunks(tmp_path, args, RetryState(), {"selected"})

    assert [call["doc_ids"] for call in calls] == [{"selected"}]


def test_local_asset_retry_only_rebuilds_selected_documents(monkeypatch, tmp_path):
    from qy_rag.ingestion import pipeline

    calls = []
    monkeypatch.setattr(pipeline, "run_ingestion", lambda **kwargs: calls.append(kwargs))
    documents = [
        SimpleNamespace(page_content="figure a", metadata={
            "doc_id": "selected", "chunk_id": "image-a", "figure_ids": ["figure-a"],
            "cell_ids": [], "asset_persist_failures": [],
        }),
        SimpleNamespace(page_content="figure b", metadata={
            "doc_id": "other", "chunk_id": "image-b", "figure_ids": ["figure-b"],
            "cell_ids": [], "asset_persist_failures": [],
        }),
    ]
    monkeypatch.setattr(index_chunks, "_read_children", lambda *_args, **_kwargs: documents)

    class RetryState:
        def list_failures(self):
            return [
                {"doc_id": "selected", "chunk_id": "image-a", "processing_stage": "asset_persist",
                 "details": {"assets": [{"element_id": "figure-a"}]}},
                {"doc_id": "other", "chunk_id": "image-b", "processing_stage": "asset_binding",
                 "details": {"assets": [{"element_id": "figure-b"}]}},
            ]

        def get_chunk(self, doc_id, _chunk_id):
            return {"metadata": {"figure_ids": [f"figure-{doc_id}"], "cell_ids": []}}

    args = SimpleNamespace(embedding_model="model", image_enhancement_settings=None)
    selected = index_chunks._retry_chunks(tmp_path, args, RetryState(), {"selected"})

    assert [call["doc_ids"] for call in calls] == [{"selected"}]
    assert selected == [documents[0]]


def test_postgres_indexer_locks_one_fixed_workset_instead_of_adding_locks():
    first_active = {"doc-a"}
    refreshed_active = {"doc-a", "doc-late"}

    class LockState:
        active_reads = 0
        locked = None

        def list_document_ids(self):
            self.active_reads += 1
            return first_active if self.active_reads == 1 else refreshed_active

        def list_sync_doc_ids(self):
            return {"doc-b"}

        def list_publishable_document_ids(self):
            return {"doc-c"}

        def list_failures(self, *, stages):
            assert stages == ["vector_upsert"]
            return [{"doc_id": "doc-d"}]

        def acquire_document_locks(self, doc_ids):
            self.locked = set(doc_ids)
            return self.locked

    state = LockState()
    locked, active = index_chunks._acquire_postgres_index_locks(
        state, retry_failed=True, selected_doc_ids=None)

    assert locked == {"doc-a", "doc-b", "doc-c", "doc-d"}
    assert state.locked == locked
    assert active == {"doc-a"}
    assert "doc-late" not in locked


def test_failure_queue_retries_per_chunk_and_resolves_success(tmp_path):
    state = IngestionStateStore(tmp_path / "ingestion.sqlite3")
    state.record_failure("doc001", "chunk-1", "embedding", "model unavailable", "RuntimeError")
    state.record_failure("doc001", "chunk-2", "vector_upsert", "write rejected", "RuntimeError")
    failures = state.list_failures()
    assert {(row["chunk_id"], row["processing_stage"], row["retry_count"])
            for row in failures} == {
                ("chunk-1", "embedding", 1), ("chunk-2", "vector_upsert", 1)}
    state.mark_stage_succeeded("doc001", "chunk-1", "embedding")
    assert [(row["chunk_id"], row["processing_stage"])
            for row in state.list_failures()] == [("chunk-2", "vector_upsert")]


def test_html_table_keeps_original_content_and_embeds_readable_prefixed_text():
    html = "<table><tr><th>参数</th><th>数值</th></tr><tr><td>压力</td><td>20 MPa</td></tr></table>"
    document = SimpleNamespace(page_content=html, metadata={
        "source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "table-html", "element_type": "table",
        "raw_table_html": html, "page_numbers": [3], "bboxes": [{"page_no": 3, "bbox": [1, 2, 3, 4]}],
    })

    assert document.page_content == html
    assert qdrant_store.embedding_text_for(document) == "Table:\n第2行：参数：压力；数值：20 MPa"


def test_generation_writes_retain_previous_points_with_the_same_chunk_id():
    client = _mem_client()
    store = qdrant_store.QdrantChunkStore(
        embedding=_Embedding(), client=client, collection="generations")
    old, current = [
        SimpleNamespace(page_content=generation, metadata={
            "source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001",
            "chunk_id": "chunk-1", "index_generation": generation,
        })
        for generation in ("generation-1", "generation-2")
    ]

    assert store.upsert([old])["indexed"] == 1
    result = store.upsert([current])

    points, _ = client.scroll("generations", with_payload=True)
    assert (result["indexed"], result["deleted"], result["failed"]) == (1, 0, 0)
    assert {point.payload["content"] for point in points} == {"generation-1", "generation-2"}


def test_mixed_generations_are_rejected_before_any_write():
    from qdrant_client import QdrantClient

    client = QdrantClient(":memory:")
    embedding = _Embedding()
    store = qdrant_store.QdrantChunkStore(
        embedding=embedding, client=client, collection="mixed-generations")
    chunks = [
        SimpleNamespace(page_content=generation, metadata={
            "source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001",
            "chunk_id": generation, "index_generation": generation,
        })
        for generation in ("generation-1", "generation-2")
    ]

    with pytest.raises(ValueError, match="Multiple index generations"):
        store.upsert(chunks)

    assert embedding.inputs == []
    assert not client.collection_exists("mixed-generations")


def test_index_generation_rejects_embedding_model_change_in_place():
    from qdrant_client import QdrantClient

    client = QdrantClient(":memory:")
    first = qdrant_store.QdrantChunkStore(
        embedding=_Embedding(), client=client, collection="immutable", embedding_version="model-v1")
    second = qdrant_store.QdrantChunkStore(
        embedding=_Embedding(), client=client, collection="immutable", embedding_version="model-v2")
    chunk = SimpleNamespace(page_content="Stable indexed text", metadata={
        "source_pdf_sha256": _PDF_RELEASE, "doc_id": "doc001", "chunk_id": "chunk-1",
        "index_generation": "current-generation",
    })
    assert first.upsert([chunk])["indexed"] == 1

    result = second.upsert([chunk])

    assert result["failed"] == 1
    assert result["errors"][0]["reason"] == "ValueError during vector_upsert"
    assert client.scroll("immutable")[0][0].payload["embedding_version"] == "model-v1"


def test_postgres_publication_failure_is_reported_without_marking_deletion():
    class State:
        def list_publishable_document_ids(self):
            return {"doc001"}

        def publish_indexed_document_version(self, doc_id):
            assert doc_id == "doc001"
            raise RuntimeError("generation verification failed")

        def mark_reconcile_succeeded(self, doc_id):
            pytest.fail(f"pending deletions for {doc_id} were never sent to Qdrant")

    result = {"failed": 0, "errors": []}

    index_chunks._publish_postgres_index(State(), {"doc001"}, result)

    assert result == {"failed": 1, "errors": [{
        "doc_id": "doc001", "chunk_id": "__publish__",
        "stage": "publication", "reason": "RuntimeError",
    }]}


def test_local_index_keeps_old_scope_until_every_staged_chunk_is_indexed(tmp_path, monkeypatch):
    import json

    from langchain_core.documents import Document
    from qdrant_client import QdrantClient

    from qy_rag.ingestion.chunk_pipeline import write_documents_jsonl
    from qy_rag.retrieval.retriever import parent_docstore
    processed = tmp_path / "processed"
    processed.mkdir()
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"fixture PDF source")
    collection = "local-generations"
    state_path = processed / "ingestion_state.sqlite3"
    state = IngestionStateStore(state_path)
    state.ensure_index_publications(collection, [("doc001", _PDF_RELEASE, "old")])
    state.close()

    metadata = {"doc_id": "doc001", "source_path": str(source),
                "source_pdf_sha256": _PDF_RELEASE, "index_generation": "new"}
    parent = Document(page_content="Parent", metadata={**metadata, "parent_id": "parent"})
    children = [Document(page_content=chunk_id, metadata={**metadata, "chunk_id": chunk_id})
                for chunk_id in ("first", "second")]
    parent_path = write_documents_jsonl([parent], processed / "doc001_parents.jsonl")
    child_path = write_documents_jsonl(children, processed / "doc001_chunks.jsonl")
    receipt_path = processed / "doc001_chunk_cache.json"
    receipt = {
        "outputs": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in (parent_path, child_path)},
        "result": {"document_asset_failures": [{"reason": "manifest write interrupted"}]},
    }
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    client = QdrantClient(":memory:")

    class LocalStore(qdrant_store.QdrantChunkStore):
        def __init__(self, **kwargs):
            kwargs["hybrid"] = False
            super().__init__(**kwargs, client=client, embedding=_Embedding())

    monkeypatch.setattr(qdrant_store, "QdrantChunkStore", LocalStore)
    original_upsert = client.upsert

    def interrupted_upsert(*args, **kwargs):
        if any(point.payload["chunk_id"] == "second" for point in kwargs["points"]):
            raise RuntimeError("simulated second chunk write failure")
        return original_upsert(*args, **kwargs)

    monkeypatch.setattr(client, "upsert", interrupted_upsert)
    cli_args = ["--data-dir", str(tmp_path), "--collection", collection,
                "--embedding-model", str(tmp_path / "model"), "--batch-size", "1",
                "--no-stage-parallel"]
    assert index_chunks.main(cli_args) == 1
    state = IngestionStateStore(state_path)
    assert state.list_index_scopes(collection) == [("doc001", _PDF_RELEASE, "old")]
    state.close()
    assert client.count(collection, exact=True).count == 1
    assert parent_docstore(tmp_path / "parent_store").mget(["generation-new/parent"]) == [parent]

    monkeypatch.setattr(client, "upsert", original_upsert)
    assert index_chunks.main([*cli_args, "--retry-failed"]) == 1
    state = IngestionStateStore(state_path)
    assert state.list_index_scopes(collection) == [("doc001", _PDF_RELEASE, "old")]
    state.close()
    assert client.count(collection, exact=True).count == 2

    receipt["result"]["document_asset_failures"] = []
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    assert index_chunks.main(cli_args) == 0
    state = IngestionStateStore(state_path)
    assert state.list_index_scopes(collection) == [("doc001", _PDF_RELEASE, "new")]
    state.close()
    assert client.count(collection, exact=True).count == 2


def test_idempotent_upsert_skips_embedding_updates_content_and_removes_stale_points():
    embedding = _Embedding()
    client = _mem_client()
    store = _store("idempotent-chunks", client=client, embedding=embedding, embedding_model="bge-m3")

    first = _doc("原始内容")
    store.upsert([first])
    original_payload = client.retrieve(
        "idempotent-chunks", ids=[store._point_id("doc001", "chunk-1")], with_payload=True)[0].payload
    unchanged = store.upsert([first])
    assert embedding.inputs == ["原始内容"]
    point_id = store._point_id("doc001", "chunk-1")
    current_payload = client.retrieve("idempotent-chunks", ids=[point_id], with_payload=True)[0].payload
    assert unchanged["unchanged"] == 1
    assert current_payload["ingested_at"] == original_payload["ingested_at"]
    assert current_payload["content"] == "原始内容"

    asset_update = SimpleNamespace(page_content="原始内容", metadata={
        **first.metadata, "asset_ref": ["assets/doc001/figure.png"]})
    updated = store.upsert([asset_update])
    assert updated["updated"] == 1
    assert embedding.inputs == ["原始内容"]
    assert client.retrieve("idempotent-chunks", ids=[point_id], with_payload=True)[0].payload["asset_ref"] == [
        "assets/doc001/figure.png"]

    changed = SimpleNamespace(page_content="更新内容", metadata=dict(first.metadata))
    store.upsert([changed])
    assert embedding.inputs == ["原始内容", "更新内容"]
    assert client.retrieve("idempotent-chunks", ids=[point_id], with_payload=True)[0].payload["content"] == "更新内容"

    replacement = _doc("新分块", "chunk-2")
    result = store.upsert([replacement])
    assert result["deleted"] == 1
    assert not client.retrieve("idempotent-chunks", ids=[point_id])

    store.upsert([replacement])
    removed_all = store.upsert([], document_ids={"doc001"})
    assert removed_all["deleted"] == 1
    assert not client.retrieve("idempotent-chunks", ids=[store._point_id("doc001", "chunk-2")])


def test_embedding_failure_does_not_block_other_chunks_and_is_queued():
    qdrant_client = pytest.importorskip("qdrant_client")
    class SelectiveEmbedding(_Embedding):
        def embed_documents(self, texts):
            if "bad input" in texts:
                raise RuntimeError("temporary model failure")
            return super().embed_documents(texts)

    state = IngestionStateStore(":memory:")
    client = qdrant_client.QdrantClient(":memory:")
    store = _store("per-chunk-failure", client=client, embedding=SelectiveEmbedding(), state_store=state, embedding_model="bge-m3")
    documents = [_doc(text, chunk_id) for text, chunk_id in (("bad input", "bad"), ("good input", "good"))]

    progress = []
    result = store.upsert(
        documents,
        progress_callback=lambda *event: progress.append(event),
    )
    assert result["indexed"] == 1 and result["failed"] == 1
    assert [event[0] for event in progress] == ["started", "started", "completed", "completed"]
    assert [(row["chunk_id"], row["processing_stage"])
            for row in state.list_failures()] == [("bad", "embedding")]
    assert client.retrieve("per-chunk-failure", ids=[store._point_id("doc001", "good")])


def test_missing_local_embedding_model_is_recorded_per_semantic_chunk(tmp_path, monkeypatch):
    monkeypatch.delenv("QY_RAG_MODEL_SERVER_URL", raising=False)
    state = IngestionStateStore(":memory:")
    client = _mem_client()
    store = qdrant_store.QdrantChunkStore(
        embedding_path=tmp_path / "missing-model", client=client,
        collection="missing-model", state_store=state)
    chunk = _doc("需要向量化", "semantic-1")

    result = store.upsert([chunk])
    assert result["failed"] == 1
    assert [(row["processing_stage"], row["error_type"])
            for row in state.list_failures()] == [("embedding", "FileNotFoundError")]

@pytest.mark.parametrize("digest", [None, " " + "a" * 62 + " ", "x" * 64])
def test_qdrant_payload_rejects_missing_pdf_release(digest):
    document = SimpleNamespace(page_content="indexable", metadata={
        "doc_id": "doc", "chunk_id": "chunk", "source_pdf_sha256": digest,
    })
    store = qdrant_store.QdrantChunkStore(client=object())
    with pytest.raises(ValueError, match="release"):
        store._payload(document, document.page_content, "embedding-hash")

def test_hybrid_reuse_repairs_missing_sparse_vector(monkeypatch):
    from qdrant_client import models

    embedding, client = _Embedding(), _mem_client()
    store = _store("repair-sparse", client=client, embedding=embedding, hybrid=True)
    sparse = SimpleNamespace(embed_documents=lambda texts: [
        SimpleNamespace(indices=[1], values=[1.0]) for _ in texts])
    monkeypatch.setattr(store, "_sparse_embedder", lambda: sparse)
    chunk = _doc("indexed text", "child", doc_id="doc")
    assert store.upsert([chunk])["indexed"] == 1
    point_id = store._point_id("doc", "child")
    client.delete_vectors(store.collection, [qdrant_store._SPARSE_VECTOR_NAME], [point_id])
    repaired = store.upsert([chunk])
    assert repaired["indexed"] == 1
    assert embedding.inputs == ["indexed text", "indexed text"]
    point = client.retrieve(store.collection, [point_id], with_vectors=True)[0]
    assert isinstance(point.vector[qdrant_store._SPARSE_VECTOR_NAME], models.SparseVector)
    assert store.upsert([chunk])["unchanged"] == 1
    assert embedding.inputs == ["indexed text", "indexed text"]
