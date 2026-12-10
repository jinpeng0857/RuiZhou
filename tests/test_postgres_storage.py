from copy import deepcopy
import hashlib
import json
from importlib.util import find_spec
import sqlite3
import sys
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


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
                    encoding="utf-8")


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

    class Result:
        def fetchall(self):
            return [{"doc_id": "doc001", "source_sha256": "a" * 64}]

    class Connection:
        query = ""

        def execute(self, query, _params=()):
            self.query = query
            return Result()

        def close(self):
            pass

    connection = Connection()
    state = PostgresIngestionStateStore(
        "unused", connection=connection, apply_migrations=False)

    releases = getattr(state, "list_active_release_ids", lambda: None)()

    assert releases == {"doc001": "a" * 64}
    assert "v.is_active" in connection.query
    assert "c.is_current" in connection.query


@pytest.mark.postgres
def test_postgres_state_tracks_chunk_outbox_retry_and_version_retirement():
    database_url = _test_database_url()
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id = f"test-{uuid4().hex}"
    collection = f"test-{uuid4().hex}"
    store = PostgresIngestionStateStore(database_url, collection=collection)
    try:
        store.start_run(doc_id, "chunks", source_path="manual.pdf",
                        source_sha256=hashlib.sha256(b"pdf-v1").hexdigest())
        parent = SimpleNamespace(page_content="Parent context", metadata={
            "doc_id": doc_id, "chunk_id": "parent-1", "parent_id": "parent-1", "page_numbers": [1],
        })
        child = SimpleNamespace(page_content="Child evidence", metadata={
            "doc_id": doc_id, "chunk_id": "child-1", "parent_id": "parent-1", "page_numbers": [1],
        })
        store.save_parent(parent)
        store.save_chunk(child)
        assert store.list_chunks(doc_id=doc_id, role="child")[0]["status"] == "pending"
        sync = store.connection.execute(
            "SELECT operation, status FROM qy_rag.qdrant_sync WHERE collection_name=%s",
            (collection,)).fetchone()
        assert sync == {"operation": "upsert", "status": "pending"}

        store.record_failure(doc_id, "child-1", "vector_upsert", "write rejected", "RuntimeError")
        assert store.list_failures()[0]["retry_count"] == 1
        store.mark_stage_succeeded(doc_id, "child-1", "vector_upsert")
        store.mark_chunk_status(doc_id, "child-1", "indexed")
        sync = store.connection.execute(
            "SELECT status FROM qy_rag.qdrant_sync WHERE collection_name=%s",
            (collection,)).fetchone()
        assert sync["status"] == "indexed"

        store.remove_stale_chunks(doc_id, set())
        sync = store.connection.execute(
            "SELECT operation, status FROM qy_rag.qdrant_sync WHERE collection_name=%s",
            (collection,)).fetchone()
        assert sync == {"operation": "delete", "status": "pending"}
        store.record_failure(doc_id, "__reconcile__", "vector_upsert",
                             "reconcile timed out", "TimeoutError")
        assert any(row["chunk_id"] == "__reconcile__" for row in store.list_failures())
        store.mark_reconcile_succeeded(doc_id)
        assert not any(row["chunk_id"] == "__reconcile__" for row in store.list_failures())
        store.register_document(doc_id, source_path="manual.pdf",
                                source_sha256=hashlib.sha256(b"pdf-v2").hexdigest())
        assert store.list_chunks(doc_id=doc_id)
        store.activate_document_version(doc_id)
        assert store.list_chunks(doc_id=doc_id) == []
    finally:
        store.close()


@pytest.mark.postgres
def test_postgres_document_stays_unavailable_until_chunk_vectors_are_confirmed():
    database_url = _test_database_url()
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id = f"publication-{uuid4().hex}"
    collection = f"publication-{uuid4().hex}"
    store = PostgresIngestionStateStore(database_url, collection=collection)

    def save_child(chunk_id, content):
        child = SimpleNamespace(page_content=content, metadata={
            "doc_id": doc_id, "chunk_id": chunk_id, "parent_id": "parent-1",
        })
        store.save_chunk(child)

    def confirm_vector(chunk_id):
        store.mark_stage_succeeded(doc_id, chunk_id, "vector_upsert")
        store.mark_chunk_status(doc_id, chunk_id, "indexed")

    try:
        first_hash = hashlib.sha256(b"first PDF").hexdigest()
        first_run = store.start_run(doc_id, "chunk", source_path="first.pdf",
                                    source_sha256=first_hash)
        save_child("shared", "Shared evidence")
        save_child("old-only", "Old evidence")
        save_child("metadata-only", "Image metadata")
        store.finish_run(first_run, status="succeeded")

        assert doc_id not in store.list_active_release_ids()
        assert store.list_publishable_document_ids() == {doc_id}
        with pytest.raises(RuntimeError, match="not fully synchronized"):
            store.publish_indexed_document_version(doc_id)

        confirm_vector("shared")
        confirm_vector("old-only")
        store.record_failure(doc_id, "metadata-only", "vector_upsert",
                             "temporary vector failure", "RuntimeError")
        for stage in ("embedding", "vector_upsert"):
            store.mark_stage_succeeded(doc_id, "metadata-only", stage)
        store.mark_chunk_status(doc_id, "metadata-only", "no_vector")
        no_vector_state = store.connection.execute("""
            SELECT c.status, s.status AS sync_status
            FROM qy_rag.chunks c JOIN qy_rag.qdrant_sync s
                ON s.document_version_id=c.document_version_id AND s.doc_id=c.doc_id
                    AND s.chunk_id=c.chunk_id AND s.collection_name=%s
            WHERE c.doc_id=%s AND c.chunk_id='metadata-only' AND c.is_current
        """, (collection, doc_id)).fetchone()
        assert no_vector_state == {"status": "no_vector", "sync_status": "skipped"}
        assert store.publish_indexed_document_version(doc_id)
        assert store.list_active_release_ids()[doc_id] == first_hash

        second_hash = hashlib.sha256(b"second PDF").hexdigest()
        second_run = store.start_run(doc_id, "chunk", source_path="second.pdf",
                                     source_sha256=second_hash)
        assert doc_id not in store.list_active_release_ids()
        save_child("shared", "Shared evidence")
        save_child("new-only", "New evidence")
        store.finish_run(second_run, status="succeeded")
        confirm_vector("shared")

        with pytest.raises(RuntimeError, match="not fully synchronized"):
            store.publish_indexed_document_version(doc_id)
        assert doc_id not in store.list_active_release_ids()

        confirm_vector("new-only")
        assert store.publish_indexed_document_version(doc_id)
        assert store.list_active_release_ids()[doc_id] == second_hash
        shared_sync = store.connection.execute("""
            SELECT operation, status FROM qy_rag.qdrant_sync
            WHERE collection_name=%s AND doc_id=%s AND chunk_id='shared'
        """, (collection, doc_id)).fetchone()
        assert shared_sync == {"operation": "upsert", "status": "indexed"}
        old_only_sync = store.connection.execute("""
            SELECT operation, status FROM qy_rag.qdrant_sync
            WHERE collection_name=%s AND doc_id=%s AND chunk_id='old-only'
        """, (collection, doc_id)).fetchone()
        assert old_only_sync == {"operation": "delete", "status": "pending"}

        same_pdf_run = store.start_run(doc_id, "chunk", source_path="second.pdf",
                                       source_sha256=second_hash)
        assert doc_id not in store.list_active_release_ids()
        save_child("shared", "Shared evidence")
        store.remove_stale_chunks(doc_id, {"shared"})
        store.finish_run(same_pdf_run, status="succeeded")
        assert store.list_publishable_document_ids() == {doc_id}
        confirm_vector("shared")
        assert store.publish_indexed_document_version(doc_id)
        assert store.list_active_release_ids()[doc_id] == second_hash

        failed_run = store.start_run(doc_id, "chunk", source_path="second.pdf",
                                     source_sha256=second_hash)
        store.finish_run(failed_run, status="failed", error="chunk rebuild failed")
        assert doc_id not in store.list_publishable_document_ids()
        assert doc_id not in store.list_active_release_ids()
    finally:
        store.close()


@pytest.mark.postgres
def test_postgres_publication_retains_previous_generation_until_replacement_is_indexed(monkeypatch):
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    database_url = _test_database_url()
    doc_id = f"publication-{uuid4().hex}"
    collection = f"test-{uuid4().hex}"
    source_hash = hashlib.sha256(b"source bytes").hexdigest()
    store = PostgresIngestionStateStore(database_url, collection=collection)
    reader = PostgresIngestionStateStore(database_url, collection=collection,
                                         apply_migrations=False)
    other = PostgresIngestionStateStore(database_url, collection=f"other-{uuid4().hex}",
                                        apply_migrations=False)

    def stage(generation, status="succeeded"):
        run_id = store.start_run(doc_id, "chunk", source_path="manual.pdf",
                                 source_sha256=source_hash)
        store.save_chunk(SimpleNamespace(page_content="Evidence", metadata={
            "doc_id": doc_id, "chunk_id": generation, "parent_id": f"parent-{generation}",
            "index_generation": generation,
        }))
        store.remove_stale_chunks(doc_id, {generation})
        store.finish_run(run_id, status=status)

    try:
        stage("generation-one")
        assert reader.list_active_index_scopes() == []
        store.mark_chunk_status(doc_id, "generation-one", "indexed")
        assert store.publish_indexed_document_version(doc_id)
        assert reader.list_active_index_scopes() == [(doc_id, source_hash, "generation-one")]
        assert other.list_active_index_scopes() == []

        stage("failed-generation", status="failed")
        assert reader.list_active_index_scopes() == [(doc_id, source_hash, "generation-one")]
        stage("generation-two")
        with pytest.raises(RuntimeError, match="not fully synchronized"):
            store.publish_indexed_document_version(doc_id)
        assert reader.list_active_index_scopes() == [(doc_id, source_hash, "generation-one")]
        assert store.list_sync_doc_ids() == {doc_id}
        store.mark_chunk_status(doc_id, "generation-two", "indexed")

        def fail_after_activation(*args):
            activate(*args)
            raise RuntimeError("publication transaction interrupted")

        activate = store._activate_document_version
        with monkeypatch.context() as patch:
            patch.setattr(store, "_activate_document_version", fail_after_activation)
            with pytest.raises(RuntimeError, match="publication transaction interrupted"):
                store.publish_indexed_document_version(doc_id)
        assert doc_id not in store.list_active_release_ids()
        assert reader.list_active_index_scopes() == [(doc_id, source_hash, "generation-one")]

        assert store.publish_indexed_document_version(doc_id)
        assert reader.list_active_index_scopes() == [(doc_id, source_hash, "generation-two")]
        assert store.list_sync_doc_ids() == set()

        store.release_document_lock(doc_id)
        other.queue_all_current_chunks({doc_id})
        assert other.list_publishable_document_ids() == {doc_id}
        other.mark_chunk_status(doc_id, "generation-two", "indexed")
        other.publish_indexed_document_version(doc_id)
        assert other.list_active_index_scopes() == [(doc_id, source_hash, "generation-two")]
    finally:
        other.close()
        reader.close()
        store.close()


@pytest.mark.postgres
def test_postgres_chunk_start_captures_legacy_online_scope():
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id = f"legacy-publication-{uuid4().hex}"
    collection = f"test-{uuid4().hex}"
    source_hash = hashlib.sha256(b"legacy source bytes").hexdigest()
    store = PostgresIngestionStateStore(_test_database_url(), collection=collection)
    try:
        legacy_run = store.start_run(doc_id, "chunks", source_path="manual.pdf",
                                     source_sha256=source_hash)
        store.save_chunk(SimpleNamespace(page_content="Legacy evidence", metadata={
            "doc_id": doc_id, "chunk_id": "legacy-child", "parent_id": "legacy-parent",
        }))
        store.mark_chunk_status(doc_id, "legacy-child", "indexed")
        store.finish_run(legacy_run, status="succeeded")
        assert store.list_active_index_scopes() == [(doc_id, source_hash, None)]
        store.record_failure(doc_id, "legacy-child", "vector_upsert",
                             "previous reconciliation failed", "TimeoutError")
        assert store.list_active_index_scopes() == [(doc_id, source_hash, None)]

        replacement = store.start_run(doc_id, "chunk", source_path="new.pdf",
                                       source_sha256=hashlib.sha256(b"new bytes").hexdigest())
        store.finish_run(replacement, status="failed", error="chunk rebuild failed")
        assert doc_id not in store.list_active_release_ids()
        assert store.list_active_index_scopes() == [(doc_id, source_hash, None)]
    finally:
        store.close()


@pytest.mark.postgres
def test_postgres_document_lock_serializes_index_and_chunk_runs():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import sleep

    database_url = _test_database_url()
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    first_doc_id = f"0-lock-{uuid4().hex}"
    second_doc_id = f"1-lock-{uuid4().hex}"
    first = PostgresIngestionStateStore(database_url)
    second = PostgresIngestionStateStore(database_url)
    started = Event()
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        first.acquire_document_locks({second_doc_id})

        def acquire_from_second_connection():
            started.set()
            second.acquire_document_locks({first_doc_id, second_doc_id})

        future = executor.submit(acquire_from_second_connection)
        assert started.wait(timeout=2)
        sleep(0.15)
        assert not future.done()

        first.release_document_lock(second_doc_id)
        future.result(timeout=5)
    finally:
        second.close()
        executor.shutdown(wait=True)


@pytest.mark.postgres
def test_postgres_index_target_binding_survives_reactivated_older_pdf_hash():
    database_url = _test_database_url()
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id = f"version-binding-{uuid4().hex}"
    collection = f"version-binding-{uuid4().hex}"
    writer = PostgresIngestionStateStore(database_url, collection=collection)
    reader = PostgresIngestionStateStore(database_url, collection=collection)

    def write_chunk(content):
        writer.save_chunk(SimpleNamespace(page_content=content, metadata={
            "doc_id": doc_id, "chunk_id": "shared", "parent_id": "parent-1",
        }))

    try:
        hash_a = hashlib.sha256(b"PDF A").hexdigest()
        run_a1 = writer.start_run(doc_id, "chunk", source_path="a.pdf", source_sha256=hash_a)
        write_chunk("A release")
        writer.finish_run(run_a1, status="succeeded")
        writer.mark_stage_succeeded(doc_id, "shared", "vector_upsert")
        writer.mark_chunk_status(doc_id, "shared", "indexed")
        writer.publish_indexed_document_version(doc_id)

        hash_b = hashlib.sha256(b"PDF B").hexdigest()
        run_b = writer.start_run(doc_id, "chunk", source_path="b.pdf", source_sha256=hash_b)
        write_chunk("B release")
        writer.finish_run(run_b, status="succeeded")

        run_a2 = writer.start_run(doc_id, "chunk", source_path="a.pdf", source_sha256=hash_a)
        write_chunk("A reprocessed")
        writer.finish_run(run_a2, status="succeeded")
        writer.release_document_lock(doc_id)

        [target] = reader.list_chunks_for_indexing(doc_id=doc_id, role="child")
        assert target["source_sha256"] == hash_a
        reader.bind_index_target(doc_id, target["document_version_id"], target["run_id"])
        reader.save_chunk(SimpleNamespace(page_content="A reprocessed", metadata={
            "doc_id": doc_id, "chunk_id": "shared", "parent_id": "parent-1",
        }))

        versions = reader.connection.execute("""
            SELECT v.source_sha256, c.content, c.run_id
            FROM qy_rag.chunks c
            JOIN qy_rag.document_versions v ON v.id=c.document_version_id
            WHERE c.doc_id=%s AND c.chunk_id='shared' AND c.role='child'
            ORDER BY v.source_sha256
        """, (doc_id,)).fetchall()
        assert {row["source_sha256"]: row["content"] for row in versions} == {
            hash_a: "A reprocessed", hash_b: "B release"}
        assert {row["source_sha256"]: row["run_id"] for row in versions}[hash_a] == run_a2
    finally:
        reader.close()
        writer.close()


@pytest.mark.postgres


@pytest.mark.postgres
def test_new_chunk_run_uses_postgres_state_and_queues_qdrant_work(tmp_path, monkeypatch):
    database_url = _test_database_url()
    from qy_rag.ingestion import pipeline
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id = f"pipeline-{uuid4().hex}"
    source_pdf = tmp_path / "manual.pdf"
    source_pdf.write_bytes(b"postgres pipeline source")
    interim = tmp_path / "interim" / f"{doc_id}_layout.json"
    interim.parent.mkdir(parents=True)
    interim.write_text(json.dumps({"doc_id": doc_id, "source_path": str(source_pdf),
                                   "parser": "opendataloader"}), encoding="utf-8")
    cleaned = tmp_path / "cleaned" / interim.name
    cleaned.parent.mkdir(parents=True)
    cleaned.write_bytes(interim.read_bytes())
    (cleaned.parent / f"{doc_id}_clean_report.json").write_text(json.dumps({
        "schema_version": "1.5", "source_parser": "opendataloader",
        "source_layout_sha256": hashlib.sha256(interim.read_bytes()).hexdigest(),
        "cleaned_layout_sha256": hashlib.sha256(cleaned.read_bytes()).hexdigest(),
        "config_sha256": "fixture-config",
    }), encoding="utf-8")
    parent = SimpleNamespace(page_content="Full parent", metadata={
        "doc_id": doc_id, "chunk_id": "p1", "parent_id": "p1"})
    child = SimpleNamespace(page_content="Search chunk", metadata={
        "doc_id": doc_id, "chunk_id": "c1", "parent_id": "p1"})
    from qy_rag.ingestion.assets import AssetBundle
    monkeypatch.setattr(pipeline, "load_documents_with_assets",
                        lambda *args, **kwargs: ([], AssetBundle()))
    monkeypatch.setattr(pipeline, "split_documents", lambda *args, **kwargs:
                            pipeline.DocumentBundle([deepcopy(parent)], [deepcopy(child)]))
    monkeypatch.setattr(pipeline, "clean_chunk_documents", lambda chunks, **kwargs:
                        (chunks, {"binding_failures": [], "duplicate_chunks_removed": 0,
                                  "linked_image_text": 0}))
    monkeypatch.setattr(pipeline, "validate_chunk_documents", lambda *args, **kwargs: None)

    collection = f"pipeline-{uuid4().hex}"
    model_path = tmp_path / "model"
    model_path.mkdir()
    result = pipeline.run_ingestion(data_dir=tmp_path, model_path=model_path,
                                    database_url=database_url,
                                    collection=collection, require_cleaned=True)
    store = PostgresIngestionStateStore(database_url, collection=collection)
    try:
        source_hash = hashlib.sha256(source_pdf.read_bytes()).hexdigest()
        parents = store.list_chunks_for_indexing(doc_id=doc_id, role="parent")
        chunks = store.list_chunks_for_indexing(doc_id=doc_id, role="child")
        run = store.connection.execute("""
            SELECT r.status, t.status AS task_status
            FROM qy_rag.processing_runs r JOIN qy_rag.pipeline_tasks t USING (run_id)
            WHERE r.document_version_id=(SELECT id FROM qy_rag.document_versions
                WHERE doc_id=%s AND source_sha256=%s)
            ORDER BY r.started_at DESC LIMIT 1
        """, (doc_id, source_hash)).fetchone()
        assert result["parents"] == result["chunks"] == 1
        assert parents[0]["content"] == "Full parent"
        assert chunks[0]["status"] == "pending"
        assert doc_id in store.list_sync_doc_ids()
        assert store.list_sync_doc_ids() == {doc_id}
        assert doc_id not in store.list_active_release_ids()
        assert store.list_publishable_document_ids() == {doc_id}
        assert run == {"status": "succeeded", "task_status": "succeeded"}
        store.record_failure(doc_id, chunks[0]["chunk_id"], "asset_persist",
                             "temporary asset write failure",
                             "AssetPersistenceError",
                             details={"assets": [{"element_id": "asset-1"}]})
        assert any(failure["processing_stage"] == "asset_persist"
                   for failure in store.list_failures())

        qdrant_client = pytest.importorskip("qdrant_client")
        from qy_rag.retrieval import qdrant_store
        from scripts import index_chunks

        class Embedding:
            def __init__(self):
                self.inputs = []

            def embed_documents(self, texts):
                self.inputs.extend(texts)
                return [[1.0, 0.0, 0.0] for _ in texts]

        embedding = Embedding()
        client = qdrant_client.QdrantClient(":memory:")
        original_upsert = client.upsert
        write_attempts = 0

        def timeout_after_commit(*args, **kwargs):
            nonlocal write_attempts
            write_attempts += 1
            result = original_upsert(*args, **kwargs)
            if write_attempts == 1:
                raise TimeoutError("simulated timeout after Qdrant commit")
            return result

        monkeypatch.setattr(client, "upsert", timeout_after_commit)

        class LocalQdrantStore(qdrant_store.QdrantChunkStore):
            def __init__(self, **kwargs):
                super().__init__(**kwargs, embedding=embedding, client=client,
                                 embedding_model="test-model", embedding_version="test-v1")

        monkeypatch.setattr(qdrant_store, "QdrantChunkStore", LocalQdrantStore)
        monkeypatch.setitem(sys.modules, "qy_rag.retrieval.retriever",
                            SimpleNamespace(save_parents=lambda *_args, **_kwargs: None))
        index_args = ["--database-url", database_url, "--data-dir", str(tmp_path),
                      "--collection", collection, "--qdrant-url", "http://127.0.0.1:6333",
                      "--embedding-model", str(model_path), "--doc-id", doc_id,
                      "--retry-failed"]
        assert index_chunks.main(index_args) == 1
        assert doc_id not in store.list_active_release_ids()
        assert client.count(collection, exact=True).count == 1
        assert index_chunks.main(index_args) == 0
        assert store.list_active_release_ids()[doc_id] == source_hash
        published_child, = store.list_chunks(doc_id=doc_id, role="child")
        assert store.list_active_index_scopes() == [
            (doc_id, source_hash, published_child["metadata"]["index_generation"])]
        assert published_child["chunk_id"] != chunks[0]["chunk_id"]
        assert embedding.inputs == ["Search chunk"]
        assert write_attempts == 1

        published_scopes = store.list_active_index_scopes()
        cached = pipeline.run_ingestion(data_dir=tmp_path, model_path=model_path,
                                        database_url=database_url,
                                        collection=collection, require_cleaned=True)
        assert cached["chunk_recomputations"] == 1
        assert store.list_active_index_scopes() == published_scopes
        assert store.list_sync_doc_ids() == set()
        assert index_chunks.main(index_args) == 0
        assert embedding.inputs == ["Search chunk"]
        assert write_attempts == 1
        changed = pipeline.DocumentBundle([deepcopy(parent)], [deepcopy(child)])
        changed.children[0].page_content = "Changed chunk"
        pipeline._bind_source_identity(changed, (source_pdf, source_hash))
        assert not pipeline._matches_published_postgres_outputs(
            store, doc_id, source_hash, changed)
    finally:
        store.close()


@pytest.mark.postgres
def test_postgres_stage_runs_link_artifacts_and_retain_failure_status(tmp_path):
    database_url = _test_database_url()
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    doc_id = f"stages-{uuid4().hex}"
    source = tmp_path / "manual.pdf"
    source.write_bytes(b"stage lineage source")
    interim = tmp_path / "interim" / f"{doc_id}_layout.json"
    interim.parent.mkdir(parents=True)
    interim.write_text("layout", encoding="utf-8")
    cleaned = tmp_path / "cleaned" / f"{doc_id}_layout.json"
    cleaned.parent.mkdir(parents=True)
    cleaned.write_text("cleaned layout", encoding="utf-8")
    store = PostgresIngestionStateStore(database_url)
    try:
        parse_run = store.start_run(
            doc_id, "parse", source_path=str(source),
            source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
        store.record_artifact(parse_run, doc_id, "source", "source_pdf", source,
                              data_dir=tmp_path)
        store.record_artifact(parse_run, doc_id, "parse", "parser_layout", interim,
                              data_dir=tmp_path, source_paths=[source])
        store.finish_run(parse_run, status="succeeded")
        with store.stage_run(doc_id, "clean", source_path=str(source),
                             source_sha256=hashlib.sha256(source.read_bytes()).hexdigest()) as clean_run:
            store.record_artifact(clean_run, doc_id, "clean", "cleaned_layout", cleaned,
                                  data_dir=tmp_path, source_paths=[interim])
        with pytest.raises(RuntimeError, match="parser failed"):
            with store.stage_run(doc_id, "parse", source_path=str(source),
                                 source_sha256=hashlib.sha256(source.read_bytes()).hexdigest()):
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
        assert rows == [{"stage": "parse", "status": "succeeded"},
                        {"stage": "clean", "status": "succeeded"},
                        {"stage": "parse", "status": "failed"}]
        assert lineage["count"] == 2
    finally:
        store.close()
