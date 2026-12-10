"""单元测试：Postgres 文档退役范围、跨集合隔离、文档锁协议与预览一致性。"""
from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock

from qy_rag.storage.postgres import PostgresIngestionStateStore


def _make_stub_store(collection: str = "col_a") -> PostgresIngestionStateStore:
    store = PostgresIngestionStateStore.__new__(PostgresIngestionStateStore)
    store.collection = collection
    store.connection = MagicMock()
    store._locked_document_ids = set()

    @contextmanager
    def _tx():
        yield

    store._transaction = _tx  # type: ignore[method-assign]
    return store


def test_list_retirable_doc_ids_includes_unpublished_and_pending_sync():
    store = _make_stub_store()
    store.list_active_index_scopes = lambda: [("doc_pub", "s1", "g1"), ("doc_keep", "s0", "g0")]  # type: ignore[method-assign]
    store.list_active_release_ids = lambda: {"doc_ver": "s2"}  # type: ignore[method-assign]
    store.list_publishable_document_ids = lambda: {"doc_unpub"}  # type: ignore[method-assign]
    store.list_sync_doc_ids = lambda: {"doc_sync"}  # type: ignore[method-assign]

    stale = store.list_retirable_doc_ids({"doc_keep"})
    assert stale == ["doc_pub", "doc_sync", "doc_unpub", "doc_ver"]


def test_retire_missing_publications_acquires_locks_and_guards_other_collections():
    store = _make_stub_store("col_a")
    store.list_active_index_scopes = lambda: [("doc_stale", "s1", "g1")]  # type: ignore[method-assign]
    store.list_active_release_ids = lambda: {}  # type: ignore[method-assign]
    store.list_publishable_document_ids = lambda: {"doc_unpub"}  # type: ignore[method-assign]
    store.list_sync_doc_ids = lambda: set()  # type: ignore[method-assign]

    lock_events: list[tuple[str, object]] = []

    def fake_acquire(doc_ids: set[str]) -> set[str]:
        lock_events.append(("acquire", sorted(doc_ids)))
        return set(doc_ids)

    def fake_release(doc_id: str) -> None:
        lock_events.append(("release", doc_id))

    store.acquire_document_locks = fake_acquire  # type: ignore[method-assign]
    store.release_document_lock = fake_release  # type: ignore[method-assign]

    retired = store.retire_missing_publications(set())
    assert retired == ["doc_stale", "doc_unpub"]
    assert lock_events == [
        ("acquire", ["doc_stale", "doc_unpub"]),
        ("release", "doc_stale"),
        ("release", "doc_unpub"),
    ]

    executed_sql = [call.args[0] for call in store.connection.execute.call_args_list]
    assert any("DELETE FROM qy_rag.index_publications" in sql for sql in executed_sql)
    assert not any("DELETE FROM qy_rag.qdrant_sync" in sql for sql in executed_sql)
    assert any(
        "UPDATE qy_rag.qdrant_sync" in sql and "operation = 'delete'" in sql and "status = 'deleted'" in sql
        for sql in executed_sql
    )
    chunk_updates = [sql for sql in executed_sql if "UPDATE qy_rag.chunks" in sql]
    version_updates = [sql for sql in executed_sql if "UPDATE qy_rag.document_versions" in sql]
    assert len(chunk_updates) == 1 and "s.status <> 'deleted'" in chunk_updates[0]
    assert len(version_updates) == 1 and "s.status <> 'deleted'" in version_updates[0]
