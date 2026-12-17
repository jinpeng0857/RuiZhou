import hashlib
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg import connect
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from qy_rag.storage.database_config import TEST_DATABASE, get_database_url


def _test_database_url() -> str:
    database_url = get_database_url(TEST_DATABASE, allow_disabled=False)
    assert database_url is not None
    if conninfo_to_dict(database_url).get("dbname") != TEST_DATABASE:
        pytest.fail("PostgreSQL integration tests may only use qy_rag_test")
    try:
        with connect(database_url, connect_timeout=5):
            pass
    except Exception as exc:
        pytest.fail(
            "Cannot connect to PostgreSQL test database qy_rag_test. "
            "Initialize it with `python scripts/init_test_database.py`. "
            f"Connection error: {type(exc).__name__}"
        )
    return make_conninfo(database_url, connect_timeout=15)


def test_postgres_integration_guard_requires_dedicated_database(monkeypatch):
    current_module = sys.modules[__name__]
    monkeypatch.setattr(
        current_module, "get_database_url",
        lambda *_args, **_kwargs: "dbname=qy_rag host=127.0.0.1 port=5432 user=qy_rag",
    )
    monkeypatch.setattr(
        current_module, "connect",
        lambda *_args, **_kwargs: pytest.fail("guard must reject business db before connecting"),
    )
    with pytest.raises(pytest.fail.Exception, match="qy_rag_test"):
        _test_database_url()


def test_postgres_lists_active_release_hashes_for_current_child_chunks():
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    class _Result:
        def fetchall(self):
            return [{"doc_id": "doc001", "source_sha256": "a" * 64}]

    class _Conn:
        query = ""

        def execute(self, query, _params=()):
            self.query = query
            return _Result()

        def close(self):
            pass

    conn = _Conn()
    state = PostgresIngestionStateStore("unused", connection=conn, apply_migrations=False)
    assert state.list_active_release_ids() == {"doc001": "a" * 64}
    assert "v.is_active" in conn.query and "c.is_current" in conn.query


@pytest.mark.postgres
def test_postgres_state_tracks_chunk_outbox_retry_and_version_retirement():
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id, collection = f"test-{uuid4().hex}", f"test-{uuid4().hex}"
    store = PostgresIngestionStateStore(_test_database_url(), collection=collection)
    try:
        store.start_run(doc_id, "chunks", source_path="manual.pdf",
                        source_sha256=hashlib.sha256(b"pdf-v1").hexdigest())
        store.save_parent(SimpleNamespace(page_content="Parent context", metadata={
            "doc_id": doc_id, "chunk_id": "parent-1", "parent_id": "parent-1", "page_numbers": [1],
        }))
        store.save_chunk(SimpleNamespace(page_content="Child evidence", metadata={
            "doc_id": doc_id, "chunk_id": "child-1", "parent_id": "parent-1", "page_numbers": [1],
        }))
        assert store.list_chunks(doc_id=doc_id, role="child")[0]["status"] == "pending"
        sync = store.connection.execute(
            "SELECT operation, status FROM qy_rag.qdrant_sync WHERE collection_name=%s",
            (collection,),
        ).fetchone()
        assert sync == {"operation": "upsert", "status": "pending"}

        store.record_failure(doc_id, "child-1", "vector_upsert", "write rejected", "RuntimeError")
        assert store.list_failures()[0]["retry_count"] == 1
        store.mark_stage_succeeded(doc_id, "child-1", "vector_upsert")
        store.mark_chunk_status(doc_id, "child-1", "indexed")
        assert store.connection.execute(
            "SELECT status FROM qy_rag.qdrant_sync WHERE collection_name=%s", (collection,)
        ).fetchone()["status"] == "indexed"

        store.remove_stale_chunks(doc_id, set())
        assert store.connection.execute(
            "SELECT operation, status FROM qy_rag.qdrant_sync WHERE collection_name=%s", (collection,)
        ).fetchone() == {"operation": "delete", "status": "pending"}

        store.record_failure(doc_id, "__reconcile__", "vector_upsert", "timed out", "TimeoutError")
        assert any(r["chunk_id"] == "__reconcile__" for r in store.list_failures())
        store.mark_reconcile_succeeded(doc_id)
        assert not any(r["chunk_id"] == "__reconcile__" for r in store.list_failures())

        store.register_document(doc_id, source_path="manual.pdf",
                                source_sha256=hashlib.sha256(b"pdf-v2").hexdigest())
        assert store.list_chunks(doc_id=doc_id)
        store.activate_document_version(doc_id)
        assert store.list_chunks(doc_id=doc_id) == []
    finally:
        store.close()


@pytest.mark.postgres
def test_postgres_document_stays_unavailable_until_chunk_vectors_are_confirmed():
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id, collection = f"pub-{uuid4().hex}", f"pub-{uuid4().hex}"
    store = PostgresIngestionStateStore(_test_database_url(), collection=collection)

    def save_child(cid, text):
        store.save_chunk(SimpleNamespace(page_content=text, metadata={
            "doc_id": doc_id, "chunk_id": cid, "parent_id": "parent-1",
        }))

    def confirm(cid):
        store.mark_stage_succeeded(doc_id, cid, "vector_upsert")
        store.mark_chunk_status(doc_id, cid, "indexed")

    try:
        h1 = hashlib.sha256(b"first PDF").hexdigest()
        r1 = store.start_run(doc_id, "chunk", source_path="first.pdf", source_sha256=h1)
        save_child("shared", "Shared evidence")
        save_child("metadata-only", "Image metadata")
        store.finish_run(r1, status="succeeded")

        assert doc_id not in store.list_active_release_ids()
        assert store.list_publishable_document_ids() == {doc_id}
        with pytest.raises(RuntimeError, match="not fully synchronized"):
            store.publish_indexed_document_version(doc_id)

        confirm("shared")
        for stage in ("embedding", "vector_upsert"):
            store.mark_stage_succeeded(doc_id, "metadata-only", stage)
        store.mark_chunk_status(doc_id, "metadata-only", "no_vector")
        assert store.publish_indexed_document_version(doc_id)
        assert store.list_active_release_ids()[doc_id] == h1

        failed = store.start_run(doc_id, "chunk", source_path="first.pdf", source_sha256=h1)
        store.finish_run(failed, status="failed", error="chunk rebuild failed")
        assert doc_id not in store.list_publishable_document_ids()
        assert doc_id not in store.list_active_release_ids()
    finally:
        store.close()


@pytest.mark.postgres
def test_postgres_document_lock_serializes_index_and_chunk_runs():
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    url = _test_database_url()
    first_doc_id, second_doc_id = f"0-lock-{uuid4().hex}", f"1-lock-{uuid4().hex}"
    first, second = PostgresIngestionStateStore(url), PostgresIngestionStateStore(url)
    started = Event()
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        first.acquire_document_locks({second_doc_id})

        def acquire_second():
            started.set()
            second.acquire_document_locks({first_doc_id, second_doc_id})

        future = executor.submit(acquire_second)
        assert started.wait(timeout=2)
        sleep(0.15)
        assert not future.done()
        first.release_document_lock(second_doc_id)
        future.result(timeout=5)
    finally:
        first.close()
        second.close()
        executor.shutdown(wait=True)


@pytest.mark.postgres
def test_postgres_stage_runs_link_artifacts_and_retain_failure_status(tmp_path):
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id = f"stages-{uuid4().hex}"
    source = tmp_path / "manual.pdf"
    source.write_bytes(b"stage lineage source")
    src_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    interim = tmp_path / "interim" / f"{doc_id}_layout.json"
    interim.parent.mkdir(parents=True)
    interim.write_text("layout", encoding="utf-8")
    cleaned = tmp_path / "cleaned" / f"{doc_id}_layout.json"
    cleaned.parent.mkdir(parents=True)
    cleaned.write_text("cleaned layout", encoding="utf-8")
    store = PostgresIngestionStateStore(_test_database_url())
    try:
        parse_run = store.start_run(doc_id, "parse", source_path=str(source), source_sha256=src_hash)
        store.record_artifact(parse_run, doc_id, "source", "source_pdf", source, data_dir=tmp_path)
        store.record_artifact(parse_run, doc_id, "parse", "parser_layout", interim,
                              data_dir=tmp_path, source_paths=[source])
        store.finish_run(parse_run, status="succeeded")
        with store.stage_run(doc_id, "clean", source_path=str(source), source_sha256=src_hash) as clean_run:
            store.record_artifact(clean_run, doc_id, "clean", "cleaned_layout", cleaned,
                                  data_dir=tmp_path, source_paths=[interim])
        with pytest.raises(RuntimeError, match="parser failed"):
            with store.stage_run(doc_id, "parse", source_path=str(source), source_sha256=src_hash):
                raise RuntimeError("parser failed")

        rows = store.connection.execute("""
            SELECT stage, status FROM qy_rag.processing_runs
            WHERE document_version_id=(SELECT id FROM qy_rag.document_versions
                WHERE doc_id=%s AND is_active)
            ORDER BY started_at
        """, (doc_id,)).fetchall()
        lineage = store.connection.execute("""
            SELECT count(*) AS count FROM qy_rag.artifact_lineage al
            JOIN qy_rag.artifacts a ON a.artifact_id=al.derived_artifact_id
            WHERE a.document_version_id=(SELECT id FROM qy_rag.document_versions
                WHERE doc_id=%s AND is_active)
        """, (doc_id,)).fetchone()
        assert rows == [
            {"stage": "parse", "status": "succeeded"},
            {"stage": "clean", "status": "succeeded"},
            {"stage": "parse", "status": "failed"},
        ]
        assert lineage["count"] == 2
    finally:
        store.close()


def test_embedding_checkpoint_float_pack_unpack_contract():
    from qy_rag.storage.postgres import _pack_floats, _unpack_floats

    packed = _pack_floats([1.0, -0.5, 0.25])
    assert _unpack_floats(packed, 3) == [1.0, -0.5, 0.25]
    assert _unpack_floats(memoryview(packed), 3) == [1.0, -0.5, 0.25]
    with pytest.raises(ValueError, match="Invalid checkpoint vector shape"):
        _unpack_floats(packed, 4)


@pytest.mark.postgres
def test_postgres_embedding_checkpoint_store_roundtrip_and_collection_isolation():
    from qy_rag.storage.postgres import PostgresEmbeddingCheckpointStore, PostgresIngestionStateStore

    url = _test_database_url()
    doc_id, emb_hash = f"doc-ckpt-{uuid4().hex[:8]}", "c" * 64
    store_a = PostgresIngestionStateStore(url, collection=f"ckpt-a-{uuid4().hex[:8]}")
    store_b = PostgresIngestionStateStore(url, collection=f"ckpt-b-{uuid4().hex[:8]}", apply_migrations=False)
    ckpt_a, ckpt_b = PostgresEmbeddingCheckpointStore(store_a), PostgresEmbeddingCheckpointStore(store_b)
    try:
        ckpt_a.save_many([{
            "doc_id": doc_id, "chunk_id": "chunk-1", "embedding_hash": emb_hash,
            "vector": [1.0, 0.5, -0.25], "sparse": {"indices": [3, 9], "values": [0.75, 0.25]},
        }])
        loaded = ckpt_a.get(doc_id, "chunk-1", emb_hash)
        assert loaded is not None and loaded["vector"] == [1.0, 0.5, -0.25]
        assert loaded["sparse"] == {"indices": [3, 9], "values": [0.75, 0.25]}
        assert ckpt_b.get(doc_id, "chunk-1", emb_hash) is None

        ckpt_a.delete_many([(doc_id, "chunk-1")])
        assert ckpt_a.get(doc_id, "chunk-1", emb_hash) is None
    finally:
        ckpt_a.delete(doc_id, "chunk-1")
        store_b.close()
        store_a.close()
