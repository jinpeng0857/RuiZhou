"""父块读取的发布身份隔离与批量查询契约。"""
from contextlib import contextmanager
from importlib import import_module
from uuid import uuid4

import pytest
from psycopg.conninfo import conninfo_to_dict

from qy_rag.storage.database_config import TEST_DATABASE, get_database_url


def _module():
    return import_module("qy_rag.storage.postgres")


def test_empty_parent_batch_does_not_open_database(monkeypatch):
    module = _module()
    monkeypatch.setattr(module, "PostgresIngestionStateStore", lambda *a, **k: pytest.fail("empty batch"))
    assert module.load_retrieval_parents("unused", "collection", []) == {}


def test_parent_batch_queries_once_and_reports_missing_identity(monkeypatch):
    module = _module()
    calls = []

    class Connection:
        def execute(self, query, parameters):
            calls.append((query, parameters))
            return self

        def fetchall(self):
            return []

    class State:
        connection = Connection()

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(module, "PostgresIngestionStateStore", lambda *a, **k: State())
    with pytest.raises(ValueError, match="missing.*2"):
        module.load_retrieval_parents("unused", "collection", [
            ("doc", "a" * 64, "g1", "p1"), ("doc", "a" * 64, "g2", "p2"),
        ])
    assert len([item for item in calls if isinstance(item, tuple)]) == 1
    assert calls[-1] == "closed"


@contextmanager
def _parent_versions(monkeypatch):
    """只在测试数据库的回滚事务内创建两个同 PDF 代次。"""
    module = _module()
    from qy_rag.storage.postgres import PostgresIngestionStateStore
    database_url = get_database_url(TEST_DATABASE, allow_disabled=False)
    assert conninfo_to_dict(database_url)["dbname"] == TEST_DATABASE
    state = PostgresIngestionStateStore(database_url, apply_migrations=False)
    connection = state.connection
    doc_id = "parent-reader-" + uuid4().hex
    digest = "a" * 64
    collection = "parent-reader-" + uuid4().hex
    version_id = connection.execute("""
        INSERT INTO qy_rag.document_versions (doc_id, source_sha256, source_path)
        VALUES (%s, %s, 'test.pdf') RETURNING id
    """, (doc_id, digest)).fetchone()["id"]
    for generation in ("g1", "g2"):
        run_id = uuid4()
        connection.execute("""
            INSERT INTO qy_rag.processing_runs
                (run_id, document_version_id, stage, code_version, status)
            VALUES (%s, %s, 'chunk', 'test', 'succeeded')
        """, (run_id, version_id))
        connection.execute("""
            INSERT INTO qy_rag.chunk_versions
                (document_version_id, doc_id, chunk_id, role, run_id,
                 content, content_sha256, metadata)
            VALUES (%s, %s, 'shared-parent', 'parent', %s, 'parent', %s,
                jsonb_build_object('doc_id', %s::text, 'parent_id', 'shared-parent',
                    'index_generation', %s::text,
                    'image_bindings', jsonb_build_array(jsonb_build_object('asset_ref', %s::text))))
        """, (version_id, doc_id, run_id, digest, doc_id, generation, f"assets/{doc_id}/{generation}.png"))
        connection.execute("""
            INSERT INTO qy_rag.chunk_versions
                (document_version_id, doc_id, chunk_id, parent_id, role, run_id,
                 content, content_sha256, metadata)
            VALUES (%s, %s, %s, 'shared-parent', 'child', %s, 'child', %s,
                    jsonb_build_object('index_generation', %s::text))
        """, (version_id, doc_id, generation, run_id, digest, generation))
        connection.execute("""
            INSERT INTO qy_rag.qdrant_sync
                (collection_name, point_id, document_version_id, doc_id,
                 chunk_id, operation, status)
            VALUES (%s, %s, %s, %s, %s, 'upsert', 'indexed')
        """, (collection, str(uuid4()), version_id, doc_id, generation))

    class ReaderState:
        def __init__(self, *_args, **_kwargs):
            self.connection = connection

        def close(self):
            pass

    monkeypatch.setattr(module, "PostgresIngestionStateStore", ReaderState)
    try:
        yield module, database_url, collection, doc_id, digest
    finally:
        connection.rollback()
        state.close()


@pytest.mark.postgres
def test_postgres_parent_batch_keeps_two_generations_of_same_pdf_separate(monkeypatch):
    with _parent_versions(monkeypatch) as (module, url, collection, doc_id, digest):
        keys = [(doc_id, digest, generation, "shared-parent") for generation in ("g1", "g2")]
        parents = module.load_retrieval_parents(url, collection, keys)
        assert [parents[key]["image_bindings"][0]["asset_ref"] for key in keys] == [
            f"assets/{doc_id}/g1.png", f"assets/{doc_id}/g2.png",
        ]
        with pytest.raises(ValueError, match="missing.*1"):
            module.load_retrieval_parents(url, collection, [(doc_id, digest, "g3", "shared-parent")])


@pytest.mark.postgres
def test_postgres_parent_batch_rejects_other_collection_and_release(monkeypatch):
    with _parent_versions(monkeypatch) as (module, url, collection, doc_id, digest):
        with pytest.raises(ValueError, match="missing.*1"):
            module.load_retrieval_parents(url, collection + "-other", [(doc_id, digest, "g1", "shared-parent")])
        with pytest.raises(ValueError, match="missing.*1"):
            module.load_retrieval_parents(url, collection, [(doc_id, "b" * 64, "g1", "shared-parent")])
