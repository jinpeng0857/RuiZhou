"""仅在专用测试库验证集合锁与待发布代次保护，不提交测试数据。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
import pytest

from qy_rag.storage.database_config import TEST_DATABASE, get_database_url
from qy_rag.storage.index_access import index_access
from qy_rag.storage.postgres import PostgresIngestionStateStore

pytestmark = pytest.mark.postgres


@pytest.fixture
def database_url():
    value = get_database_url(TEST_DATABASE, allow_disabled=False)
    assert conninfo_to_dict(value)["dbname"] == "qy_rag_test"
    return make_conninfo(value, connect_timeout=3)


def test_postgres_cleanup_excludes_readers_but_shared_indexer_can_overlap(database_url, tmp_path):
    collection = f"cleanup-test-{uuid4()}"
    acquired = Event()

    def acquire(exclusive):
        with index_access(tmp_path, collection, database_url, exclusive=exclusive):
            acquired.set()

    with ThreadPoolExecutor() as executor:
        with index_access(tmp_path, collection, database_url):
            executor.submit(acquire, False).result(timeout=5)
            assert acquired.is_set()
            acquired.clear()
            future = executor.submit(acquire, True)
            assert not acquired.wait(0.2)
        future.result(timeout=5)
        assert acquired.is_set()


def test_postgres_protects_failed_staging_and_isolates_collection(database_url):
    collection, doc_id = f"cleanup-{uuid4()}", f"doc-{uuid4()}"
    run_id = uuid4()
    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        try:
            version_id = connection.execute("""
                INSERT INTO qy_rag.document_versions(doc_id, source_sha256, source_path)
                VALUES (%s, %s, 'test-only') RETURNING id
            """, (doc_id, "a" * 64)).fetchone()["id"]
            connection.execute("""
                INSERT INTO qy_rag.processing_runs(run_id, document_version_id, stage, code_version, status)
                VALUES (%s, %s, 'chunk', 'test', 'succeeded')
            """, (run_id, version_id))
            connection.execute("""
                INSERT INTO qy_rag.chunks(document_version_id, doc_id, chunk_id, role, run_id,
                    content, content_sha256, metadata)
                VALUES (%s, %s, 'child', 'child', %s, 'staged', %s, '{"index_generation":"staged"}')
            """, (version_id, doc_id, run_id, "b" * 64))
            connection.execute("""
                INSERT INTO qy_rag.qdrant_sync(collection_name, point_id, document_version_id,
                    doc_id, chunk_id, operation, status)
                VALUES (%s, 'point', %s, %s, 'child', 'upsert', 'failed')
            """, (collection, version_id, doc_id))
            store = PostgresIngestionStateStore(database_url, collection=collection,
                                                connection=connection, apply_migrations=False)
            assert store.list_protected_index_scopes() == [(doc_id, "a" * 64, "staged")]
            store.collection = collection + "-other"
            assert store.list_protected_index_scopes() == []
            store.collection = collection
            connection.execute("UPDATE qy_rag.chunks SET is_current=FALSE WHERE doc_id=%s", (doc_id,))
            assert store.list_protected_index_scopes() == []
        finally:
            connection.rollback()
