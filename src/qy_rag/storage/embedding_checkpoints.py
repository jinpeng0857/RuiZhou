"""Durable, per-chunk embedding checkpoints for resumable Qdrant indexing."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import struct


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _pack_floats(values) -> bytes:
    return struct.pack(f"<{len(values)}f", *(float(value) for value in values))


def _unpack_floats(value: bytes, size: int) -> list[float]:
    if size <= 0 or len(value) != size * 4:
        raise ValueError("Invalid checkpoint vector shape")
    return list(struct.unpack(f"<{size}f", value))


class EmbeddingCheckpointStore:
    """Persist encoded vectors until Qdrant confirms their upsert."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path, timeout=30)
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.executescript("""
            CREATE TABLE IF NOT EXISTS embedding_checkpoints (
                doc_id TEXT NOT NULL,
                chunk_id TEXT NOT NULL,
                embedding_hash TEXT NOT NULL,
                dense_size INTEGER NOT NULL,
                dense_vector BLOB NOT NULL,
                sparse_indices_json TEXT,
                sparse_values BLOB,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (doc_id, chunk_id, embedding_hash)
            );
            CREATE INDEX IF NOT EXISTS embedding_checkpoint_lookup
                ON embedding_checkpoints(doc_id, chunk_id);
        """)
        self._connection.commit()

    def close(self) -> None:
        self._connection.close()

    def get(self, doc_id: str, chunk_id: str, embedding_hash: str) -> dict | None:
        row = self._connection.execute("""
            SELECT dense_size, dense_vector, sparse_indices_json, sparse_values
            FROM embedding_checkpoints
            WHERE doc_id=? AND chunk_id=? AND embedding_hash=?
        """, (doc_id, chunk_id, embedding_hash)).fetchone()
        if row is None:
            return None
        try:
            dense = _unpack_floats(row[1], row[0])
            indices = json.loads(row[2]) if row[2] is not None else None
            sparse = None
            if indices is not None:
                values = _unpack_floats(row[3], len(indices))
                sparse = {"indices": indices, "values": values}
            return {"vector": dense, "sparse": sparse}
        except (TypeError, ValueError, json.JSONDecodeError, struct.error):
            self.delete(doc_id, chunk_id, embedding_hash)
            return None

    def save_many(self, checkpoints: list[dict]) -> None:
        rows = []
        for item in checkpoints:
            sparse = item.get("sparse")
            rows.append((
                item["doc_id"], item["chunk_id"], item["embedding_hash"],
                len(item["vector"]), _pack_floats(item["vector"]),
                json.dumps(sparse["indices"], separators=(",", ":")) if sparse else None,
                _pack_floats(sparse["values"]) if sparse else None,
                _now(),
            ))
        if not rows:
            return
        with self._connection:
            self._connection.executemany("""
                INSERT INTO embedding_checkpoints
                    (doc_id, chunk_id, embedding_hash, dense_size, dense_vector,
                     sparse_indices_json, sparse_values, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id, chunk_id, embedding_hash) DO UPDATE SET
                    dense_size=excluded.dense_size,
                    dense_vector=excluded.dense_vector,
                    sparse_indices_json=excluded.sparse_indices_json,
                    sparse_values=excluded.sparse_values,
                    updated_at=excluded.updated_at
            """, rows)

    def delete(self, doc_id: str, chunk_id: str, embedding_hash: str | None = None) -> None:
        if embedding_hash is None:
            self._connection.execute(
                "DELETE FROM embedding_checkpoints WHERE doc_id=? AND chunk_id=?",
                (doc_id, chunk_id))
        else:
            self._connection.execute(
                "DELETE FROM embedding_checkpoints WHERE doc_id=? AND chunk_id=? AND embedding_hash=?",
                (doc_id, chunk_id, embedding_hash))
        self._connection.commit()

    def delete_many(self, keys: list[tuple[str, str]]) -> None:
        if not keys:
            return
        with self._connection:
            self._connection.executemany(
                "DELETE FROM embedding_checkpoints WHERE doc_id=? AND chunk_id=?", keys)
