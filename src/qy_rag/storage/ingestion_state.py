"""SQLite metadata and retry queue for asset and vector ingestion."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3


def read_local_index_scopes(path: Path, collection: str) -> list[tuple[str, str, str | None]] | None:
    """Read a local collection publication without creating or migrating SQLite."""
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='index_collections'").fetchone()
        if table is None:
            return None
        return _list_index_scopes(connection, collection)


def _list_index_scopes(connection, collection: str) -> list[tuple[str, str, str | None]] | None:
    if not connection.execute(
            "SELECT 1 FROM index_collections WHERE collection=?", (collection,)).fetchone():
        return None
    return [tuple(row) for row in connection.execute("""
        SELECT doc_id, release_id, index_generation FROM index_publications
        WHERE collection=? ORDER BY doc_id
    """, (collection,))]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class IngestionStateStore:
    """Persist chunk metadata and per-stage failures independently of Qdrant."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript("""
            CREATE TABLE IF NOT EXISTS chunks (
                doc_id TEXT NOT NULL,
                chunk_id TEXT NOT NULL,
                content TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (doc_id, chunk_id)
            );
            CREATE TABLE IF NOT EXISTS failures (
                doc_id TEXT NOT NULL,
                chunk_id TEXT NOT NULL,
                processing_stage TEXT NOT NULL,
                failure_reason TEXT NOT NULL,
                error_type TEXT NOT NULL,
                retry_count INTEGER NOT NULL DEFAULT 1,
                last_attempt_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'failed',
                details_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (doc_id, chunk_id, processing_stage)
            );
            CREATE TABLE IF NOT EXISTS index_collections (
                collection TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS index_publications (
                collection TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                release_id TEXT NOT NULL,
                index_generation TEXT,
                PRIMARY KEY (collection, doc_id)
            );
            CREATE INDEX IF NOT EXISTS failures_status_stage
                ON failures(status, processing_stage, last_attempt_at);
        """)
        self._connection.commit()

    def ensure_index_publications(self, collection: str,
                                  scopes: list[tuple[str, str, str | None]]) -> None:
        """Initialize one collection exactly once from its deployed legacy snapshot."""
        with self._connection:
            inserted = self._connection.execute(
                "INSERT OR IGNORE INTO index_collections(collection) VALUES (?)", (collection,))
            if inserted.rowcount:
                self._connection.executemany("""
                    INSERT INTO index_publications(collection, doc_id, release_id, index_generation)
                    VALUES (?, ?, ?, ?)
                """, [(collection, *scope) for scope in scopes])

    def list_index_scopes(self, collection: str) -> list[tuple[str, str, str | None]] | None:
        """Return None only for collections predating publication tracking."""
        return _list_index_scopes(self._connection, collection)

    def publish_index_scope(self, collection: str, doc_id: str, release_id: str,
                            generation: str | None, *,
                            expected_scope: tuple[str, str | None] | None = None) -> None:
        """Compare and publish atomically after a complete index write."""
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            current = self._connection.execute("""
                SELECT release_id, index_generation FROM index_publications
                WHERE collection=? AND doc_id=?
            """, (collection, doc_id)).fetchone()
            current_scope = tuple(current) if current is not None else None
            if current_scope not in (expected_scope, (release_id, generation)):
                raise RuntimeError(f"Index publication changed concurrently for {doc_id}")
            self._connection.execute(
                "INSERT OR IGNORE INTO index_collections(collection) VALUES (?)", (collection,))
            self._connection.execute("""
                INSERT INTO index_publications(collection, doc_id, release_id, index_generation)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(collection, doc_id) DO UPDATE SET
                    release_id=excluded.release_id, index_generation=excluded.index_generation
            """, (collection, doc_id, release_id, generation))
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise

    def close(self) -> None:
        self._connection.close()

    def save_chunk(self, document) -> None:
        metadata = document.metadata
        doc_id, chunk_id = metadata["doc_id"], metadata["chunk_id"]
        content = document.page_content
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        metadata_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
        self._connection.execute("""
            INSERT INTO chunks(doc_id, chunk_id, content, metadata_json, content_hash, status, updated_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)
            ON CONFLICT(doc_id, chunk_id) DO UPDATE SET
                content=excluded.content,
                metadata_json=excluded.metadata_json,
                status=CASE WHEN chunks.content_hash != excluded.content_hash
                            THEN 'pending' ELSE chunks.status END,
                content_hash=excluded.content_hash,
                updated_at=excluded.updated_at
        """, (doc_id, chunk_id, content, metadata_json, content_hash, _now()))
        self._connection.commit()

    def get_chunk(self, doc_id: str, chunk_id: str) -> dict | None:
        row = self._connection.execute(
            "SELECT * FROM chunks WHERE doc_id=? AND chunk_id=?", (doc_id, chunk_id)
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        return result

    def list_chunks(self, *, doc_id: str | None = None) -> list[dict]:
        if doc_id is None:
            rows = self._connection.execute("SELECT * FROM chunks ORDER BY doc_id, chunk_id").fetchall()
        else:
            rows = self._connection.execute(
                "SELECT * FROM chunks WHERE doc_id=? ORDER BY chunk_id", (doc_id,)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["metadata"] = json.loads(item.pop("metadata_json"))
            result.append(item)
        return result

    def record_failure(self, doc_id: str, chunk_id: str, processing_stage: str,
                       failure_reason: str, error_type: str, *, details: dict | None = None) -> None:
        if processing_stage not in {"asset_persist", "asset_binding", "embedding", "vector_upsert"}:
            raise ValueError(f"Unknown ingestion stage: {processing_stage}")
        safe_reason = f"{error_type} during {processing_stage}"
        safe_details = {}
        if isinstance(details, dict):
            model = details.get("embedding_model")
            if isinstance(model, str):
                safe_details["embedding_model"] = model.replace("\\", "/").rsplit("/", 1)[-1]
            initialization = details.get("initialization")
            if isinstance(initialization, bool):
                safe_details["initialization"] = initialization
            asset_count = details.get("asset_count")
            if isinstance(asset_count, int) and not isinstance(asset_count, bool):
                safe_details["asset_count"] = asset_count
        self._connection.execute("""
            INSERT INTO failures(doc_id, chunk_id, processing_stage, failure_reason, error_type,
                                 retry_count, last_attempt_at, status, details_json)
            VALUES (?, ?, ?, ?, ?, 1, ?, 'failed', ?)
            ON CONFLICT(doc_id, chunk_id, processing_stage) DO UPDATE SET
                failure_reason=excluded.failure_reason,
                error_type=excluded.error_type,
                retry_count=failures.retry_count + 1,
                last_attempt_at=excluded.last_attempt_at,
                status='failed',
                details_json=excluded.details_json
        """, (doc_id, chunk_id, processing_stage, safe_reason, error_type,
              _now(), json.dumps(safe_details, ensure_ascii=False, sort_keys=True)))
        self._connection.execute(
            "UPDATE chunks SET status='failed', updated_at=? WHERE doc_id=? AND chunk_id=?",
            (_now(), doc_id, chunk_id))
        self._connection.commit()

    def list_failures(self, *, stages: list[str] | None = None,
                      status: str = "failed") -> list[dict]:
        query = "SELECT * FROM failures WHERE status=?"
        params: list = [status]
        if stages:
            query += " AND processing_stage IN (" + ",".join("?" for _ in stages) + ")"
            params.extend(stages)
        query += " ORDER BY last_attempt_at, doc_id, chunk_id"
        result = []
        for row in self._connection.execute(query, params):
            item = dict(row)
            item["details"] = json.loads(item.pop("details_json"))
            result.append(item)
        return result

    def mark_stage_succeeded(self, doc_id: str, chunk_id: str, processing_stage: str) -> None:
        self._connection.execute(
            "UPDATE failures SET status='resolved', last_attempt_at=? "
            "WHERE doc_id=? AND chunk_id=? AND processing_stage=?",
            (_now(), doc_id, chunk_id, processing_stage))
        self._connection.commit()

    def mark_chunk_status(self, doc_id: str, chunk_id: str, status: str) -> None:
        active_failure = self._connection.execute(
            "SELECT 1 FROM failures WHERE doc_id=? AND chunk_id=? AND status='failed' LIMIT 1",
            (doc_id, chunk_id)).fetchone()
        if active_failure and status != "pending":
            status = "failed"
        self._connection.execute(
            "UPDATE chunks SET status=?, updated_at=? WHERE doc_id=? AND chunk_id=?",
            (status, _now(), doc_id, chunk_id))
        self._connection.commit()

    def remove_stale_chunks(self, doc_id: str, active_chunk_ids: set[str]) -> None:
        existing = self._connection.execute(
            "SELECT chunk_id FROM chunks WHERE doc_id=?", (doc_id,)
        ).fetchall()
        stale = [row["chunk_id"] for row in existing if row["chunk_id"] not in active_chunk_ids]
        self._connection.executemany(
            "DELETE FROM chunks WHERE doc_id=? AND chunk_id=?",
            [(doc_id, chunk_id) for chunk_id in stale])
        self._connection.executemany(
            "UPDATE failures SET status='resolved', last_attempt_at=? "
            "WHERE doc_id=? AND chunk_id=? AND status='failed'",
            [(_now(), doc_id, chunk_id) for chunk_id in stale])
        self._connection.commit()
