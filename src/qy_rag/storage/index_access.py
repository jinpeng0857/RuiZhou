"""跨进程协调索引读写与历史代次清理；集合锁始终先于文档锁。"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def index_access(data_dir: str | Path, collection: str, database_url: str | None = None,
                 *, exclusive: bool = False) -> Iterator[None]:
    """读请求和索引持共享锁，清理持排他锁，作用域退出时释放（仅支持 PostgreSQL）。"""
    del data_dir
    if not collection.strip():
        raise ValueError("Collection identity is required")
    if not database_url:
        raise ValueError("PostgreSQL database_url is required for index_access")
    with _postgres_access(database_url, collection, exclusive):
        yield


@contextmanager
def _postgres_access(database_url: str, collection: str, exclusive: bool) -> Iterator[None]:
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    state = PostgresIngestionStateStore(database_url, collection=collection, apply_migrations=False)
    suffix = "" if exclusive else "_shared"
    key = f"qy_rag:index_access:{collection}"
    try:
        state.connection.execute(f"SELECT pg_advisory_lock{suffix}(hashtextextended(%s, 0))", (key,))
        state.connection.commit()
        try:
            yield
        finally:
            state.connection.rollback()
            state.connection.execute(f"SELECT pg_advisory_unlock{suffix}(hashtextextended(%s, 0))", (key,))
            state.connection.commit()
    finally:
        state.close()
