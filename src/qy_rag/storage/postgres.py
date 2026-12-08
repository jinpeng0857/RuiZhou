"""PostgreSQL catalog, ingestion state, and legacy JSON/SQLite importer."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from contextlib import contextmanager
from uuid import UUID, uuid4


from qy_rag.storage.postgres_schema import (
    ParentKey,
    _ALLOWED_FAILURE_STAGES,
    _LEGACY_INDEX_PUBLICATIONS,
    _PARENT_QUERY,
    _PUBLISHABLE_VERSIONS_CTE,
    _project_version,
    _validate_remote_database_tls,
    stable_point_id,
)
from qy_rag.storage.stage_cache import file_sha256


class PostgresIngestionStateStore:
    """PostgreSQL catalog and durable ingestion/Qdrant synchronization state."""

    uses_postgres = True

    def __init__(self, database_url: str, *, collection: str = "qy_rag_chunks_v1",
                 connection=None, apply_migrations: bool = True):
        if connection is None:
            try:
                import psycopg
                from psycopg.conninfo import conninfo_to_dict
                from psycopg.rows import dict_row
                from qy_rag.storage.database_config import database_target
            except ImportError as exc:
                raise RuntimeError("PostgreSQL support is not available") from exc
            try:
                _validate_remote_database_tls(database_url, conninfo_to_dict)
                connection = psycopg.connect(database_url, row_factory=dict_row)
            except psycopg.Error as exc:
                raise RuntimeError(
                    f"Cannot connect to PostgreSQL at {database_target(database_url)} "
                    f"({type(exc).__name__})"
                ) from exc
        self.connection = connection
        self.collection = collection
        self.path = "PostgreSQL"
        self._document_versions: dict[str, int] = {}
        self._active_runs: dict[str, UUID] = {}
        self._bound_run_ids: dict[str, UUID] = {}
        self._locked_document_ids: set[str] = set()
        if apply_migrations:
            self.migrate()

    @contextmanager
    def _transaction(self):
        try:
            yield
        except Exception:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    def migrate(self) -> None:
        """按顺序应用 PostgreSQL 目录迁移，同一事务中登记版本。"""
        migration_dir = Path(__file__).parent / "migrations"
        try:
            with self._transaction():
                self.connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended('qy_rag:migrations', 0))")
                self.connection.execute("CREATE SCHEMA IF NOT EXISTS qy_rag")
                self.connection.execute("""CREATE TABLE IF NOT EXISTS qy_rag.schema_migrations (
                    version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                applied_versions = {row["version"] for row in self.connection.execute(
                    "SELECT version FROM qy_rag.schema_migrations").fetchall()}
                for migration_path in sorted(migration_dir.glob("[0-9][0-9][0-9]_*.sql")):
                    version = int(migration_path.name.split("_", 1)[0])
                    if version not in applied_versions:
                        self._apply_migration(migration_path, version)
        except Exception as exc:
            raise RuntimeError(
                f"PostgreSQL migration failed ({type(exc).__name__})"
            ) from exc

    def _apply_migration(self, migration_path: Path, version: int) -> None:
        for statement in migration_path.read_text(encoding="utf-8").split(";"):
            if statement.strip():
                self.connection.execute(statement)
        if version == 2:
            self._capture_legacy_publications()
        self.connection.execute("INSERT INTO qy_rag.schema_migrations(version) VALUES (%s)",
                                (version,))

    def _capture_legacy_publications(self, doc_id: str | None = None) -> None:
        query = f"""
            INSERT INTO qy_rag.index_publications (collection_name, doc_id, source_sha256)
            {_LEGACY_INDEX_PUBLICATIONS}
        """
        if doc_id is not None:
            query += " AND v.doc_id=%s"
        self.connection.execute(query + " ON CONFLICT DO NOTHING",
                                () if doc_id is None else (doc_id,))

    def close(self) -> None:
        self.connection.close()

    def acquire_document_locks(self, doc_ids: set[str]) -> set[str]:
        """按稳定顺序获取文档会话锁，避免分块写入和向量对账并发。"""
        acquired = set()
        for doc_id in sorted(doc_ids):
            if doc_id in self._locked_document_ids:
                continue
            self.connection.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                (f"qy_rag:document:{doc_id}",))
            self._locked_document_ids.add(doc_id)
            acquired.add(doc_id)
        self.connection.commit()
        return acquired

    def release_document_lock(self, doc_id: str) -> None:
        """文档分块运行结束后释放该文档的会话锁。"""
        if doc_id not in self._locked_document_ids:
            return
        self.connection.execute(
            "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
            (f"qy_rag:document:{doc_id}",))
        self.connection.commit()
        self._locked_document_ids.remove(doc_id)

    def _should_activate_document(self, doc_id: str, source_hash: str) -> bool:
        existing = self.connection.execute("""
            SELECT is_active FROM qy_rag.document_versions
            WHERE doc_id=%s AND source_sha256=%s
        """, (doc_id, source_hash)).fetchone()
        has_active = self.connection.execute("""
            SELECT EXISTS (SELECT 1 FROM qy_rag.document_versions WHERE doc_id=%s AND is_active) AS value
        """, (doc_id,)).fetchone()["value"]
        return bool(existing["is_active"]) if existing else not has_active

    def register_document(self, doc_id: str, *, source_path: str,
                          source_sha256: str | None = None,
                          business_version: str | None = None,
                          applicable_models: list[str] | None = None,
                          metadata: dict | None = None) -> int:
        source_hash = source_sha256 or hashlib.sha256(source_path.encode("utf-8")).hexdigest()
        with self._transaction():
            should_be_active = self._should_activate_document(doc_id, source_hash)
            row = self.connection.execute("""
                INSERT INTO qy_rag.document_versions
                    (doc_id, source_sha256, source_path, business_version, applicable_models, metadata, is_active)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
                ON CONFLICT (doc_id, source_sha256) DO UPDATE SET
                    source_path=EXCLUDED.source_path,
                    business_version=COALESCE(EXCLUDED.business_version, qy_rag.document_versions.business_version),
                    applicable_models=CASE WHEN %s THEN EXCLUDED.applicable_models
                                           ELSE qy_rag.document_versions.applicable_models END,
                    metadata=CASE WHEN %s THEN EXCLUDED.metadata
                                  ELSE qy_rag.document_versions.metadata END,
                    is_active=EXCLUDED.is_active
                RETURNING id
            """, (doc_id, source_hash, source_path, business_version,
                  json.dumps(applicable_models or []), json.dumps(metadata or {}),
                  should_be_active, applicable_models is not None, metadata is not None)).fetchone()
        version_id = row["id"]
        self._document_versions[doc_id] = version_id
        return version_id

    def activate_document_version(self, doc_id: str) -> None:
        with self._transaction():
            version_id = self._version_id(doc_id)
            row = self.connection.execute("""
                SELECT source_sha256 FROM qy_rag.document_versions WHERE id=%s
            """, (version_id,)).fetchone()
            self._activate_document_version(doc_id, version_id, row["source_sha256"])

    def _activate_document_version(self, doc_id: str, version_id: int, source_hash: str) -> None:
        self._retire_previous_versions(doc_id, source_hash, version_id)
        self.connection.execute("""
            UPDATE qy_rag.document_versions SET is_active=FALSE
            WHERE doc_id=%s AND id<>%s AND is_active
        """, (doc_id, version_id))
        self.connection.execute("""
            UPDATE qy_rag.document_versions SET is_active=TRUE WHERE id=%s
        """, (version_id,))

    def _retire_previous_versions(self, doc_id: str, current_hash: str,
                                  current_version_id: int) -> None:
        old_rows = self.connection.execute("""
            SELECT id FROM qy_rag.document_versions
            WHERE doc_id=%s AND source_sha256<>%s
        """, (doc_id, current_hash)).fetchall()
        for old in old_rows:
            chunks = self.connection.execute("""
                SELECT chunk_id FROM qy_rag.chunks
                WHERE document_version_id=%s AND role='child' AND is_current
                    AND NOT EXISTS (
                        SELECT 1 FROM qy_rag.chunks current_chunk
                        WHERE current_chunk.document_version_id=%s
                            AND current_chunk.doc_id=%s
                            AND current_chunk.chunk_id=qy_rag.chunks.chunk_id
                            AND current_chunk.role='child' AND current_chunk.is_current)
            """, (old["id"], current_version_id, doc_id)).fetchall()
            for chunk in chunks:
                self._queue_delete_sync(old["id"], doc_id, chunk["chunk_id"])
            self.connection.execute("""
                UPDATE qy_rag.chunks SET is_current=FALSE, status='superseded', updated_at=now()
                WHERE document_version_id=%s AND is_current
            """, (old["id"],))

    def _version_id(self, doc_id: str) -> int:
        if doc_id in self._document_versions:
            return self._document_versions[doc_id]
        row = self.connection.execute("""
            SELECT id FROM qy_rag.document_versions WHERE doc_id=%s
            ORDER BY is_active DESC, created_at DESC, id DESC LIMIT 1
        """, (doc_id,)).fetchone()
        if row is None:
            raise KeyError(f"Document version is not registered: {doc_id}")
        self._document_versions[doc_id] = row["id"]
        return row["id"]

    def bind_index_target(self, doc_id: str, version_id: int, run_id: UUID) -> None:
        """绑定索引查询选中的版本与分块运行，避免写回到其他历史版本。"""
        row = self.connection.execute("""
            SELECT 1 FROM qy_rag.document_versions
            WHERE id=%s AND doc_id=%s
        """, (version_id, doc_id)).fetchone()
        if row is None:
            raise ValueError(f"Index target does not belong to document: {doc_id}")
        self._document_versions[doc_id] = version_id
        self._bound_run_ids[doc_id] = run_id

    def start_run(self, doc_id: str, stage: str, *, source_path: str,
                  source_sha256: str | None = None, business_version: str | None = None,
                  applicable_models: list[str] | None = None,
                  document_metadata: dict | None = None,
                  config: dict | None = None, parser_versions: dict | None = None,
                  model_versions: dict | None = None) -> UUID:
        if stage == "chunk":
            self.acquire_document_locks({doc_id})
        self._bound_run_ids.pop(doc_id, None)
        version_id = self.register_document(
            doc_id, source_path=source_path, source_sha256=source_sha256,
            business_version=business_version, applicable_models=applicable_models,
            metadata=document_metadata)
        run_id, task_id = uuid4(), uuid4()
        with self._transaction():
            if stage == "chunk":
                self._capture_legacy_publications(doc_id)
                self.connection.execute("""
                    UPDATE qy_rag.document_versions SET is_active=FALSE
                    WHERE doc_id=%s AND is_active
                """, (doc_id,))
            self.connection.execute("""
                INSERT INTO qy_rag.processing_runs
                    (run_id, document_version_id, stage, code_version, config,
                     parser_versions, model_versions, status)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, 'running')
            """, (run_id, version_id, stage, _project_version(), json.dumps(config or {}),
                  json.dumps(parser_versions or {}), json.dumps(model_versions or {})))
            self.connection.execute("""
                INSERT INTO qy_rag.pipeline_tasks(task_id, run_id, doc_id, stage, status)
                VALUES (%s, %s, %s, %s, 'running')
            """, (task_id, run_id, doc_id, stage))
        self._active_runs[doc_id] = run_id
        return run_id

    def finish_run(self, run_id: UUID, *, status: str,
                   error: Exception | str | None = None, result: dict | None = None) -> None:
        if status not in {"succeeded", "failed", "partial"}:
            raise ValueError(f"Invalid completed run status: {status}")
        error_type = (type(error).__name__ if isinstance(error, Exception)
                      else "Error" if error is not None else None)
        message = f"Processing failed ({error_type})" if error_type else None
        with self._transaction():
            self.connection.execute("""
                UPDATE qy_rag.processing_runs
                SET status=%s, completed_at=now(), error_type=%s, error_message=%s, result=%s::jsonb
                WHERE run_id=%s
            """, (status, error_type, message, json.dumps(result or {}), run_id))
            self.connection.execute("""
                UPDATE qy_rag.pipeline_tasks SET status=%s, retry_count=retry_count + %s,
                    last_error=%s, updated_at=now() WHERE run_id=%s
            """, ("succeeded" if status == "succeeded" else "failed",
                  1 if status == "failed" else 0, message, run_id))
        for doc_id, active_run in list(self._active_runs.items()):
            if active_run == run_id:
                del self._active_runs[doc_id]

    @contextmanager
    def stage_run(self, doc_id: str, stage: str, *, source_path: str,
                  source_sha256: str | None = None, business_version: str | None = None,
                  applicable_models: list[str] | None = None,
                  document_metadata: dict | None = None,
                  config: dict | None = None, parser_versions: dict | None = None,
                  model_versions: dict | None = None):
        run_id = self.start_run(
            doc_id, stage, source_path=source_path, source_sha256=source_sha256,
            business_version=business_version, applicable_models=applicable_models,
            document_metadata=document_metadata, config=config,
            parser_versions=parser_versions, model_versions=model_versions)
        try:
            yield run_id
        except Exception as exc:
            self.finish_run(run_id, status="failed", error=exc)
            raise
        else:
            self.finish_run(run_id, status="succeeded")

    def _artifact_path(self, path: Path, data_dir: str | Path | None) -> str:
        resolved = path.expanduser().resolve()
        if data_dir is not None:
            try:
                return resolved.relative_to(Path(data_dir).expanduser().resolve()).as_posix()
            except ValueError:
                pass
        return resolved.as_posix()

    def _link_artifact_sources(self, version_id: int, artifact_id: int,
                               source_paths: list[str | Path],
                               data_dir: str | Path | None) -> None:
        for source in source_paths:
            source_path = self._artifact_path(Path(source), data_dir)
            source_row = self.connection.execute("""
                SELECT artifact_id FROM qy_rag.artifacts
                WHERE document_version_id=%s AND artifact_path=%s
                ORDER BY created_at DESC LIMIT 1
            """, (version_id, source_path)).fetchone()
            if source_row:
                self.connection.execute("""
                    INSERT INTO qy_rag.artifact_lineage
                        (source_artifact_id, derived_artifact_id)
                    VALUES (%s, %s) ON CONFLICT DO NOTHING
                """, (source_row["artifact_id"], artifact_id))

    def record_artifact(self, run_id: UUID, doc_id: str, stage: str,
                        artifact_type: str, file_path: str | Path, *,
                        data_dir: str | Path | None = None,
                        source_paths: list[str | Path] | None = None,
                        metadata: dict | None = None) -> int:
        path = Path(file_path).expanduser().resolve()
        artifact_path = self._artifact_path(path, data_dir)
        actual_hash = file_sha256(path)
        expected_hash = (metadata or {}).get("sha256")
        if expected_hash and expected_hash != actual_hash:
            raise ValueError(f"Artifact changed since snapshot collection: {path}")
        with self._transaction():
            version_id = self._version_id(doc_id)
            row = self.connection.execute("""
                INSERT INTO qy_rag.artifacts
                    (document_version_id, run_id, stage, artifact_type, artifact_path,
                     sha256, size_bytes, metadata)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (run_id, artifact_path) DO UPDATE SET
                    stage=EXCLUDED.stage, artifact_type=EXCLUDED.artifact_type,
                    sha256=EXCLUDED.sha256, size_bytes=EXCLUDED.size_bytes,
                    metadata=EXCLUDED.metadata
                RETURNING artifact_id
            """, (version_id, run_id, stage, artifact_type, artifact_path, actual_hash,
                  path.stat().st_size, json.dumps(metadata or {}))).fetchone()
            artifact_id = row["artifact_id"]
            self._link_artifact_sources(version_id, artifact_id, source_paths or [], data_dir)
        return artifact_id

    def save_assets(self, doc_id: str, assets: list[dict]) -> None:
        version_id = self._version_id(doc_id)
        with self._transaction():
            for asset in assets:
                asset_ref = asset["asset_ref"]
                self.connection.execute("""
                    INSERT INTO qy_rag.assets
                        (document_version_id, doc_id, asset_ref, storage_path, sha256,
                         page_no, bbox, caption, metadata)
                    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb)
                    ON CONFLICT (document_version_id, asset_ref) DO UPDATE SET
                        storage_path=EXCLUDED.storage_path, sha256=EXCLUDED.sha256,
                        page_no=EXCLUDED.page_no, bbox=EXCLUDED.bbox,
                        caption=EXCLUDED.caption, metadata=EXCLUDED.metadata
                """, (version_id, doc_id, asset_ref, asset.get("storage_path", asset_ref),
                      asset.get("content_sha256"), asset.get("page_number"),
                      json.dumps(asset.get("bbox")) if asset.get("bbox") is not None else None,
                      asset.get("caption"), json.dumps(asset)))

    def _run_id(self, doc_id: str) -> UUID:
        if doc_id in self._active_runs:
            return self._active_runs[doc_id]
        if doc_id in self._bound_run_ids:
            return self._bound_run_ids[doc_id]
        row = self.connection.execute("""
            SELECT run_id FROM qy_rag.processing_runs
            WHERE document_version_id=%s ORDER BY started_at DESC LIMIT 1
        """, (self._version_id(doc_id),)).fetchone()
        if row is None:
            raise KeyError(f"No processing run exists for document: {doc_id}")
        return row["run_id"]

    def _write_chunk_rows(self, *, version_id: int, doc_id: str, chunk_id: str,
                          role: str, run_id: UUID, parent_id: str | None,
                          content: str, content_hash: str, metadata_json: str,
                          status: str) -> None:
        self.connection.execute("""
            INSERT INTO qy_rag.chunk_versions
                (document_version_id, doc_id, chunk_id, role, run_id, parent_id,
                 content, content_sha256, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (run_id, document_version_id, doc_id, chunk_id, role) DO UPDATE SET
                parent_id=EXCLUDED.parent_id, content=EXCLUDED.content,
                content_sha256=EXCLUDED.content_sha256, metadata=EXCLUDED.metadata
        """, (version_id, doc_id, chunk_id, role, run_id, parent_id,
              content, content_hash, metadata_json))
        self.connection.execute("""
            INSERT INTO qy_rag.chunks
                (document_version_id, doc_id, chunk_id, role, run_id, parent_id,
                 content, content_sha256, metadata, status, is_current)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, TRUE)
            ON CONFLICT (document_version_id, doc_id, chunk_id, role) DO UPDATE SET
                run_id=EXCLUDED.run_id, parent_id=EXCLUDED.parent_id,
                content=EXCLUDED.content, content_sha256=EXCLUDED.content_sha256,
                metadata=EXCLUDED.metadata, status=EXCLUDED.status,
                is_current=TRUE, updated_at=now()
        """, (version_id, doc_id, chunk_id, role, run_id, parent_id,
              content, content_hash, metadata_json, status))

    def _replace_chunk_asset_refs(self, version_id: int, doc_id: str,
                                  chunk_id: str, role: str, metadata: dict) -> None:
        self.connection.execute("""
            DELETE FROM qy_rag.chunk_asset_refs
            WHERE document_version_id=%s AND doc_id=%s AND chunk_id=%s AND role=%s
        """, (version_id, doc_id, chunk_id, role))
        for asset_ref in metadata.get("asset_ref", []) or []:
            self.connection.execute("""
                INSERT INTO qy_rag.chunk_asset_refs
                    (document_version_id, doc_id, chunk_id, role, asset_ref)
                VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, (version_id, doc_id, chunk_id, role, str(asset_ref)))

    def _queue_chunk_sync(self, *, version_id: int, doc_id: str, chunk_id: str,
                          point_id: str, queue_index: bool) -> None:
        sync_status = "pending" if queue_index else "unverified"
        self.connection.execute("""
            INSERT INTO qy_rag.qdrant_sync
                (collection_name, point_id, document_version_id, doc_id,
                 chunk_id, operation, status, attempt_count, last_error)
            VALUES (%s, %s, %s, %s, %s, 'upsert', %s, 0, NULL)
            ON CONFLICT (collection_name, point_id) DO UPDATE SET
                document_version_id=EXCLUDED.document_version_id,
                doc_id=EXCLUDED.doc_id, chunk_id=EXCLUDED.chunk_id,
                operation='upsert',
                status=CASE WHEN EXCLUDED.status='pending' THEN 'pending'
                            WHEN qy_rag.qdrant_sync.status IN ('indexed','pending')
                            THEN qy_rag.qdrant_sync.status ELSE EXCLUDED.status END,
                attempt_count=CASE WHEN EXCLUDED.status='pending' THEN 0
                                   ELSE qy_rag.qdrant_sync.attempt_count END,
                last_error=CASE WHEN EXCLUDED.status='pending' THEN NULL
                                ELSE qy_rag.qdrant_sync.last_error END,
                updated_at=now()
        """, (self.collection, point_id, version_id, doc_id, chunk_id,
              sync_status))

    def save_record(self, content: str, metadata: dict, *, role: str,
                    queue_index: bool, status: str) -> None:
        if role not in {"parent", "child"}:
            raise ValueError(f"Unknown chunk role: {role}")
        doc_id = metadata["doc_id"]
        chunk_id = metadata.get("chunk_id") or metadata.get("parent_id")
        if not chunk_id:
            raise ValueError("Chunk is missing chunk_id or parent_id")
        version_id, run_id = self._version_id(doc_id), self._run_id(doc_id)
        parent_id = metadata.get("parent_id")
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        metadata_json = json.dumps(metadata, ensure_ascii=False)
        with self._transaction():
            self._write_chunk_rows(
                version_id=version_id, doc_id=doc_id, chunk_id=chunk_id, role=role,
                run_id=run_id, parent_id=parent_id, content=content,
                content_hash=content_hash, metadata_json=metadata_json, status=status)
            self._replace_chunk_asset_refs(version_id, doc_id, chunk_id, role, metadata)
            if role == "child":
                self._queue_chunk_sync(
                    version_id=version_id, doc_id=doc_id, chunk_id=chunk_id,
                    point_id=stable_point_id(doc_id, chunk_id), queue_index=queue_index)

    def save_parent(self, document) -> None:
        self.save_record(document.page_content, document.metadata, role="parent",
                         queue_index=False, status="not_indexed")

    def save_chunk(self, document) -> None:
        self.save_record(document.page_content, document.metadata, role="child",
                         queue_index=True, status="pending")

    def get_chunk(self, doc_id: str, chunk_id: str) -> dict | None:
        row = self.connection.execute(f"""
            WITH {_PUBLISHABLE_VERSIONS_CTE}
            SELECT c.content, c.metadata, c.status, c.content_sha256 FROM qy_rag.chunks c
            JOIN qy_rag.document_versions v ON v.id=c.document_version_id
            WHERE c.doc_id=%s AND c.chunk_id=%s AND c.role='child' AND c.is_current
                AND (v.is_active OR v.id IN (SELECT id FROM publishable_versions))
            ORDER BY v.is_active DESC, c.document_version_id DESC LIMIT 1
        """, (self.collection, doc_id, chunk_id)).fetchone()
        return dict(row) if row else None

    def _query_chunks(self, base_query: str, params: list[Any], *,
                      doc_id: str | None = None, role: str | None = None,
                      current_only: bool = False) -> list[dict]:
        query = base_query
        if doc_id is not None:
            query += " AND c.doc_id=%s"
            params.append(doc_id)
        if role is not None:
            query += " AND c.role=%s"
            params.append(role)
        if current_only:
            query += " AND c.is_current"
        query += " ORDER BY c.doc_id, c.role, c.chunk_id"
        return [dict(row) for row in self.connection.execute(query, params).fetchall()]

    def list_chunks(self, *, doc_id: str | None = None, role: str | None = None,
                    current_only: bool = True) -> list[dict]:
        query = """SELECT c.doc_id, c.chunk_id, c.role, c.parent_id, c.content,
                   c.metadata, c.status, c.content_sha256, v.source_sha256, v.source_path
                   FROM qy_rag.chunks c
                   JOIN qy_rag.document_versions v ON v.id=c.document_version_id AND v.is_active
                   WHERE TRUE"""
        return self._query_chunks(query, [], doc_id=doc_id, role=role, current_only=current_only)

    def list_publishable_document_ids(self) -> set[str]:
        """返回最新一次成功分块且子块均来自该次运行的非活动文档。"""
        rows = self.connection.execute(f"""
            WITH {_PUBLISHABLE_VERSIONS_CTE}
            SELECT doc_id FROM publishable_versions ORDER BY doc_id
        """, (self.collection,)).fetchall()
        return {row["doc_id"] for row in rows}

    def list_chunks_for_indexing(self, *, doc_id: str | None = None,
                                 role: str | None = None) -> list[dict]:
        """返回活动版本和最新成功分块候选中的当前记录。"""
        query = f"""
            WITH {_PUBLISHABLE_VERSIONS_CTE}, indexable_versions AS (
                SELECT id FROM qy_rag.document_versions WHERE is_active
                UNION
                SELECT id FROM publishable_versions
            )
            SELECT c.document_version_id, c.run_id, c.doc_id, c.chunk_id, c.role, c.parent_id, c.content,
                   c.metadata, c.status, c.content_sha256, v.source_sha256, v.source_path
            FROM qy_rag.chunks c
            JOIN indexable_versions iv ON iv.id=c.document_version_id
            JOIN qy_rag.document_versions v ON v.id=c.document_version_id
            WHERE c.is_current
        """
        return self._query_chunks(query, [self.collection], doc_id=doc_id, role=role)

    def publish_indexed_document_version(self, doc_id: str) -> bool:
        """所有子块同步成功后，在同一事务中切换当前集合的发布代次。"""
        with self._transaction():
            self.connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"qy_rag:document:{doc_id}",))
            candidate = self._get_publishable_candidate(doc_id)
            generation, = candidate["generations"]
            if generation is not None and (not isinstance(generation, str) or not generation.strip()):
                raise RuntimeError(f"Document {doc_id} has an invalid index generation")
            self._activate_document_version(doc_id, candidate["version_id"],
                                            candidate["source_sha256"])
            self.connection.execute("""
                INSERT INTO qy_rag.index_publications
                    (collection_name, doc_id, source_sha256, index_generation, run_id)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (collection_name, doc_id) DO UPDATE SET
                    source_sha256=EXCLUDED.source_sha256,
                    index_generation=EXCLUDED.index_generation,
                    run_id=EXCLUDED.run_id,
                    published_at=now()
            """, (self.collection, doc_id, candidate["source_sha256"], generation,
                  candidate["run_id"]))
        self._document_versions[doc_id] = candidate["version_id"]
        return True

    def _get_publishable_candidate(self, doc_id: str) -> dict:
        rows = self.connection.execute(f"""
            WITH {_PUBLISHABLE_VERSIONS_CTE}
            SELECT v.id AS version_id, v.source_sha256, p.run_id, p.status AS run_status,
                (
                    SELECT jsonb_agg(DISTINCT COALESCE(c.metadata->'index_generation',
                                                       'null'::jsonb))
                    FROM qy_rag.chunks c
                    WHERE c.document_version_id=v.id AND c.doc_id=v.doc_id
                        AND c.role='child' AND c.is_current) AS generations,
                NOT EXISTS (
                    SELECT 1 FROM qy_rag.chunks c
                    LEFT JOIN qy_rag.qdrant_sync s
                        ON s.collection_name=%s
                        AND s.doc_id=c.doc_id AND s.chunk_id=c.chunk_id
                    WHERE c.document_version_id=v.id AND c.doc_id=v.doc_id
                        AND c.role='child' AND c.is_current
                        AND (c.run_id<>p.run_id OR s.document_version_id<>v.id
                            OR s.operation<>'upsert'
                            OR (c.status='no_vector' AND s.status<>'skipped')
                            OR (c.status<>'no_vector' AND (c.status<>'indexed' OR s.status<>'indexed'))
                            OR s.point_id IS NULL)) AS all_children_synced
            FROM qy_rag.document_versions v
            JOIN publishable_versions p ON p.id=v.id
            WHERE v.doc_id=%s
            LIMIT 1
        """, (self.collection, self.collection, doc_id)).fetchall()
        if not rows:
            raise RuntimeError(f"Document {doc_id} has no publishable chunk run")
        candidate = rows[0]
        if (candidate["run_status"] != "succeeded" or not candidate["generations"]
                or not candidate["all_children_synced"]):
            raise RuntimeError(f"Document {doc_id} is not fully synchronized for publication")
        if len(candidate["generations"]) != 1:
            raise RuntimeError(f"Document {doc_id} has inconsistent index generations")
        return candidate

    def list_active_index_scopes(self) -> list[tuple[str, str, str | None]]:
        """读取当前集合已发布的文档 ID、源 PDF 摘要和索引代次。"""
        has_publications = self.connection.execute("""
            SELECT to_regclass('qy_rag.index_publications') IS NOT NULL AS value
        """).fetchone()["value"]
        if has_publications:
            rows = self.connection.execute("""
                SELECT doc_id, source_sha256, index_generation
                FROM qy_rag.index_publications
                WHERE collection_name=%s
                ORDER BY doc_id
            """, (self.collection,)).fetchall()
        else:
            rows = self.connection.execute(f"""
                SELECT legacy.doc_id, legacy.source_sha256, NULL::text AS index_generation
                FROM ({_LEGACY_INDEX_PUBLICATIONS}) AS legacy
                WHERE legacy.collection_name=%s
                ORDER BY doc_id
            """, (self.collection,)).fetchall()
        return [(row["doc_id"], row["source_sha256"], row["index_generation"]) for row in rows]

    def list_retirable_doc_ids(self, active_doc_ids: set[str]) -> list[str]:
        """列出当前集合中不在 active_doc_ids 内的所有待退役文档（含已发布、活跃版本、待发布与待同步候选）。"""
        candidates = (
            {row[0] for row in self.list_active_index_scopes()}
            | set(self.list_active_release_ids())
            | self.list_publishable_document_ids()
            | self.list_sync_doc_ids()
        )
        return sorted(candidates - active_doc_ids)

    def retire_missing_publications(self, active_doc_ids: set[str]) -> list[str]:
        """在文档锁保护下退役当前集合中不在 active_doc_ids 内的过期文档。

        仅删除当前集合的发布指针与待同步记录；共享表 document_versions / chunks
        仅在该文档不再被任何其他集合引用时才停用，避免影响其他集合。
        """
        initial_stale = self.list_retirable_doc_ids(active_doc_ids)
        if not initial_stale:
            return []
        locked_set = set(initial_stale)
        acquired = self.acquire_document_locks(locked_set)
        try:
            stale_ids = [
                doc_id for doc_id in self.list_retirable_doc_ids(active_doc_ids)
                if doc_id in locked_set
            ]
            if not stale_ids:
                return []
            with self._transaction():
                self.connection.execute(
                    "DELETE FROM qy_rag.index_publications WHERE collection_name=%s AND doc_id = ANY(%s)",
                    (self.collection, stale_ids),
                )
                self.connection.execute("""
                    UPDATE qy_rag.qdrant_sync
                    SET operation = 'delete', status = 'deleted', last_error = NULL, updated_at = now()
                    WHERE collection_name = %s AND doc_id = ANY(%s)
                """, (self.collection, stale_ids))
                self.connection.execute("""
                    UPDATE qy_rag.chunks
                    SET is_current = FALSE
                    WHERE document_version_id IN (
                        SELECT v.id FROM qy_rag.document_versions v
                        WHERE v.doc_id = ANY(%s)
                          AND NOT EXISTS (
                              SELECT 1 FROM qy_rag.index_publications p
                              WHERE p.doc_id = v.doc_id
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM qy_rag.qdrant_sync s
                              WHERE s.doc_id = v.doc_id AND s.collection_name <> %s
                                AND s.operation = 'upsert' AND s.status <> 'deleted'
                          )
                    )
                """, (stale_ids, self.collection))
                self.connection.execute("""
                    UPDATE qy_rag.document_versions v
                    SET is_active = FALSE
                    WHERE v.doc_id = ANY(%s)
                      AND NOT EXISTS (
                          SELECT 1 FROM qy_rag.index_publications p
                          WHERE p.doc_id = v.doc_id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM qy_rag.qdrant_sync s
                          WHERE s.doc_id = v.doc_id AND s.collection_name <> %s
                            AND s.operation = 'upsert' AND s.status <> 'deleted'
                      )
                """, (stale_ids, self.collection))
            return stale_ids
        finally:
            for doc_id in sorted(acquired):
                self.release_document_lock(doc_id)

    def list_active_release_ids(self) -> dict[str, str]:
        """Return source-PDF hashes for active documents with current child chunks."""
        rows = self.connection.execute("""
            SELECT v.doc_id, v.source_sha256
            FROM qy_rag.document_versions v
            WHERE v.is_active AND EXISTS (
                SELECT 1 FROM qy_rag.chunks c
                WHERE c.document_version_id=v.id AND c.is_current AND c.role='child'
            )
            ORDER BY v.doc_id
        """).fetchall()
        return {row["doc_id"]: row["source_sha256"] for row in rows}

    def list_document_ids(self) -> set[str]:
        rows = self.connection.execute("""
            SELECT DISTINCT c.doc_id FROM qy_rag.chunks c
            JOIN qy_rag.document_versions v ON v.id=c.document_version_id AND v.is_active
            WHERE c.is_current AND c.role='parent'
        """).fetchall()
        return {row["doc_id"] for row in rows}

    def list_sync_doc_ids(self) -> set[str]:
        rows = self.connection.execute(f"""
            WITH {_PUBLISHABLE_VERSIONS_CTE}
            SELECT DISTINCT s.doc_id
            FROM qy_rag.qdrant_sync s
            JOIN qy_rag.document_versions v ON v.id=s.document_version_id
            WHERE s.collection_name=%s AND s.operation='upsert' AND s.status IN ('pending','failed')
                AND (v.is_active OR v.id IN (SELECT id FROM publishable_versions))
        """, (self.collection, self.collection)).fetchall()
        return {row["doc_id"] for row in rows}

    def queue_all_current_chunks(self, doc_ids: set[str] | None = None) -> int:
        chunks = self.list_chunks(role="child")
        queued = [row for row in chunks if doc_ids is None or row["doc_id"] in doc_ids]
        params = [
            (self.collection, stable_point_id(row["doc_id"], row["chunk_id"]),
             row["doc_id"], row["chunk_id"])
            for row in queued
        ]
        if params:
            with self._transaction(), self.connection.cursor() as cur:
                cur.executemany("""
                    INSERT INTO qy_rag.qdrant_sync
                        (collection_name, point_id, document_version_id, doc_id, chunk_id,
                         operation, status, attempt_count, last_error)
                    SELECT %s, %s, document_version_id, doc_id, chunk_id,
                           'upsert', 'pending', 0, NULL
                    FROM qy_rag.chunks WHERE doc_id=%s AND chunk_id=%s AND role='child' AND is_current
                    ORDER BY document_version_id DESC LIMIT 1
                    ON CONFLICT (collection_name, point_id) DO UPDATE SET
                        operation='upsert', status='pending', attempt_count=0,
                        last_error=NULL, updated_at=now()
                """, params)
        return len(queued)

    def enqueue_unverified_chunks(self, doc_ids: set[str] | None = None) -> int:
        chunks = self.list_chunks(role="child")
        if doc_ids is not None:
            chunks = [chunk for chunk in chunks if chunk["doc_id"] in doc_ids]
        queued_ids = set()
        with self._transaction():
            for chunk in chunks:
                point_id = stable_point_id(chunk["doc_id"], chunk["chunk_id"])
                status = self.connection.execute("""
                    SELECT status FROM qy_rag.qdrant_sync
                    WHERE collection_name=%s AND point_id=%s
                """, (self.collection, point_id)).fetchone()
                if status and status["status"] != "unverified":
                    continue
                self.connection.execute("""
                    INSERT INTO qy_rag.qdrant_sync
                        (collection_name, point_id, document_version_id, doc_id, chunk_id,
                         operation, status, attempt_count, last_error)
                    SELECT %s, %s, document_version_id, doc_id, chunk_id,
                           'upsert', 'pending', 0, NULL
                    FROM qy_rag.chunks WHERE doc_id=%s AND chunk_id=%s
                        AND role='child' AND is_current
                    ORDER BY document_version_id DESC LIMIT 1
                    ON CONFLICT (collection_name, point_id) DO UPDATE SET
                        document_version_id=EXCLUDED.document_version_id,
                        operation='upsert', status='pending', attempt_count=0,
                        last_error=NULL, updated_at=now()
                """, (self.collection, point_id, chunk["doc_id"], chunk["chunk_id"]))
                queued_ids.add(point_id)
        return len(queued_ids)

    def record_failure(self, doc_id: str, chunk_id: str, processing_stage: str,
                       failure_reason: str, error_type: str, *, details: dict | None = None) -> None:
        if processing_stage not in _ALLOWED_FAILURE_STAGES:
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
        version_id = self._version_id(doc_id)
        point_id = stable_point_id(doc_id, chunk_id)
        with self._transaction():
            self.connection.execute("""
                INSERT INTO qy_rag.ingestion_failures
                    (document_version_id, doc_id, chunk_id, processing_stage,
                     failure_reason, error_type, retry_count, status, details)
                VALUES (%s, %s, %s, %s, %s, %s, 1, 'failed', %s::jsonb)
                ON CONFLICT (document_version_id, doc_id, chunk_id, processing_stage) DO UPDATE SET
                    failure_reason=EXCLUDED.failure_reason, error_type=EXCLUDED.error_type,
                    retry_count=qy_rag.ingestion_failures.retry_count + 1,
                    last_attempt_at=now(), status='failed', details=EXCLUDED.details
            """, (version_id, doc_id, chunk_id, processing_stage, safe_reason,
                  error_type, json.dumps(safe_details, ensure_ascii=False)))
            self.connection.execute("""
                UPDATE qy_rag.chunks SET status='failed', updated_at=now()
                WHERE document_version_id=%s AND doc_id=%s AND chunk_id=%s AND is_current
            """, (version_id, doc_id, chunk_id))
            if processing_stage in {"embedding", "vector_upsert"} and chunk_id != "__reconcile__":
                self.connection.execute("""
                    UPDATE qy_rag.qdrant_sync SET status='failed', operation='upsert',
                        attempt_count=attempt_count + 1, last_error=%s, updated_at=now()
                    WHERE collection_name=%s AND point_id=%s
                """, (safe_reason, self.collection, point_id))

    def list_failures(self, *, stages: list[str] | None = None,
                      status: str = "failed") -> list[dict]:
        query = f"""WITH {_PUBLISHABLE_VERSIONS_CTE}
                   SELECT f.doc_id, f.chunk_id, f.processing_stage, f.failure_reason, f.error_type,
                   f.retry_count, f.last_attempt_at, f.status, f.details
                   FROM qy_rag.ingestion_failures f
                   JOIN qy_rag.document_versions v ON v.id=f.document_version_id
                   LEFT JOIN qy_rag.chunks c ON c.document_version_id=f.document_version_id
                       AND c.doc_id=f.doc_id AND c.chunk_id=f.chunk_id AND c.role='child'
                   WHERE f.status=%s
                     AND EXISTS (
                         SELECT 1 FROM qy_rag.qdrant_sync s
                         WHERE s.collection_name=(SELECT name FROM selected_collection)
                             AND s.document_version_id=f.document_version_id AND s.doc_id=f.doc_id)
                     AND (v.is_active OR v.id IN (SELECT id FROM publishable_versions))"""
        params: list = [self.collection, status]
        if status == "failed":
            query += " AND (c.chunk_id IS NULL OR c.is_current)"
        if stages:
            query += " AND f.processing_stage = ANY(%s)"
            params.append(stages)
        query += " ORDER BY f.last_attempt_at, f.doc_id, f.chunk_id"
        rows = self.connection.execute(query, params).fetchall()
        return [{**dict(row), "details": row["details"] or {}} for row in rows]

    def mark_stage_succeeded(self, doc_id: str, chunk_id: str, processing_stage: str) -> None:
        with self._transaction():
            self.connection.execute("""
                UPDATE qy_rag.ingestion_failures SET status='resolved', last_attempt_at=now()
                WHERE document_version_id=%s AND doc_id=%s AND chunk_id=%s AND processing_stage=%s
            """, (self._version_id(doc_id), doc_id, chunk_id, processing_stage))

    def mark_chunk_status(self, doc_id: str, chunk_id: str, status: str) -> None:
        version_id = self._version_id(doc_id)
        sync_status = {"indexed": "indexed", "failed": "failed", "no_vector": "skipped",
                       "pending": "pending"}.get(status)
        with self._transaction():
            self.connection.execute("""
                UPDATE qy_rag.chunks SET status=%s, updated_at=now()
                WHERE document_version_id=%s AND doc_id=%s AND chunk_id=%s
                    AND role='child' AND is_current
                    AND NOT EXISTS (
                        SELECT 1 FROM qy_rag.ingestion_failures f
                        WHERE f.document_version_id=%s AND f.doc_id=%s AND f.chunk_id=%s
                            AND f.status='failed' AND %s <> 'pending')
            """, (status, version_id, doc_id, chunk_id, version_id, doc_id, chunk_id, status))
            if sync_status:
                self.connection.execute("""
                    UPDATE qy_rag.qdrant_sync SET status=%s,
                        operation=CASE WHEN %s='skipped' THEN operation ELSE 'upsert' END,
                        attempt_count=CASE WHEN %s='pending' THEN 0 ELSE attempt_count END,
                        last_error=CASE WHEN %s IN ('pending','indexed','skipped') THEN NULL ELSE last_error END,
                        updated_at=now()
                    WHERE collection_name=%s AND point_id=%s
                """, (sync_status, sync_status, sync_status, sync_status,
                      self.collection, stable_point_id(doc_id, chunk_id)))

    def _stale_chunk_ids(self, version_id: int, doc_id: str, role: str, active_ids: set[str]) -> list[str]:
        rows = self.connection.execute("""
            SELECT chunk_id FROM qy_rag.chunks
            WHERE document_version_id=%s AND doc_id=%s AND role=%s AND is_current
        """, (version_id, doc_id, role)).fetchall()
        return [row["chunk_id"] for row in rows if row["chunk_id"] not in active_ids]

    def _queue_delete_sync(self, version_id: int, doc_id: str, chunk_id: str) -> None:
        self.connection.execute("""
            INSERT INTO qy_rag.qdrant_sync
                (collection_name, point_id, document_version_id, doc_id, chunk_id,
                 operation, status)
            SELECT collection_name, point_id, %s, %s, %s, 'delete', 'pending'
            FROM qy_rag.qdrant_sync WHERE doc_id=%s AND chunk_id=%s
                AND status IN ('indexed','pending','failed')
            ON CONFLICT (collection_name, point_id) DO UPDATE SET
                document_version_id=EXCLUDED.document_version_id,
                operation='delete', status='pending', attempt_count=0,
                last_error=NULL, updated_at=now()
        """, (version_id, doc_id, chunk_id, doc_id, chunk_id))

    def remove_stale_chunks(self, doc_id: str, active_chunk_ids: set[str]) -> None:
        version_id = self._version_id(doc_id)
        with self._transaction():
            stale_ids = self._stale_chunk_ids(version_id, doc_id, "child", active_chunk_ids)
            if stale_ids:
                self.connection.execute("""
                    UPDATE qy_rag.chunks SET is_current=FALSE, status='superseded', updated_at=now()
                    WHERE document_version_id=%s AND doc_id=%s AND role='child' AND chunk_id=ANY(%s)
                """, (version_id, doc_id, stale_ids))
            for chunk_id in stale_ids:
                self._queue_delete_sync(version_id, doc_id, chunk_id)

    def remove_stale_parents(self, doc_id: str, active_parent_ids: set[str]) -> None:
        version_id = self._version_id(doc_id)
        with self._transaction():
            stale_ids = self._stale_chunk_ids(version_id, doc_id, "parent", active_parent_ids)
            if stale_ids:
                self.connection.execute("""
                    UPDATE qy_rag.chunks SET is_current=FALSE, status='superseded', updated_at=now()
                    WHERE document_version_id=%s AND doc_id=%s AND role='parent' AND chunk_id=ANY(%s)
                """, (version_id, doc_id, stale_ids))

    def mark_reconcile_succeeded(self, doc_id: str) -> None:
        with self._transaction():
            self.connection.execute("""
                UPDATE qy_rag.qdrant_sync SET status='deleted', last_error=NULL, updated_at=now()
                WHERE collection_name=%s AND doc_id=%s AND operation='delete'
                    AND status IN ('pending','failed')
            """, (self.collection, doc_id))
            self.connection.execute("""
                UPDATE qy_rag.ingestion_failures
                SET status='resolved', last_attempt_at=now()
                WHERE doc_id=%s AND chunk_id='__reconcile__'
                    AND processing_stage='vector_upsert' AND status='failed'
            """, (doc_id,))

    def verify_integrity(self) -> dict[str, int]:
        row = self.connection.execute("""
            SELECT
              (SELECT count(*) FROM qy_rag.document_versions WHERE is_active) AS documents,
              (SELECT count(*) FROM qy_rag.chunks c JOIN qy_rag.document_versions v
                 ON v.id=c.document_version_id WHERE v.is_active AND c.is_current AND c.role='parent') AS parents,
              (SELECT count(*) FROM qy_rag.chunks c JOIN qy_rag.document_versions v
                 ON v.id=c.document_version_id WHERE v.is_active AND c.is_current AND c.role='child') AS chunks,
              (SELECT count(*) FROM qy_rag.assets a JOIN qy_rag.document_versions v
                 ON v.id=a.document_version_id WHERE v.is_active) AS assets,
              (SELECT count(*) FROM qy_rag.chunks c
                 JOIN qy_rag.document_versions v ON v.id=c.document_version_id AND v.is_active
                 LEFT JOIN qy_rag.chunks p ON p.document_version_id=c.document_version_id
                   AND p.doc_id=c.doc_id AND p.chunk_id=c.parent_id AND p.role='parent' AND p.is_current
                 WHERE c.role='child' AND c.is_current AND p.chunk_id IS NULL) AS missing_parents,
              (SELECT count(*) FROM qy_rag.chunk_asset_refs r
                 LEFT JOIN qy_rag.assets a ON a.document_version_id=r.document_version_id
                   AND a.asset_ref=r.asset_ref
                 JOIN qy_rag.document_versions v ON v.id=r.document_version_id AND v.is_active
                 WHERE a.asset_id IS NULL OR a.metadata->>'file_exists'='false') AS missing_assets,
              (SELECT count(*) FROM qy_rag.qdrant_sync s
                 JOIN qy_rag.document_versions v ON v.id=s.document_version_id
                 WHERE v.is_active AND s.status='unverified') AS unverified_index_points
        """).fetchone()
        return dict(row)


def load_retrieval_parents(
    database_url: str,
    collection: str,
    requests: list[ParentKey],
) -> dict[ParentKey, dict[str, Any]]:
    """按文档、PDF 摘要、代次和父块 ID 一次读取关系，缺失或歧义时报错。"""
    keys = list(dict.fromkeys(requests))
    if not keys:
        return {}
    payload = [dict(zip(("doc_id", "release_id", "index_generation", "parent_id"), key))
               for key in keys]
    state = PostgresIngestionStateStore(database_url, collection=collection, apply_migrations=False)
    try:
        rows = state.connection.execute(_PARENT_QUERY, (json.dumps(payload), collection)).fetchall()
    finally:
        state.close()
    parents: dict[ParentKey, dict[str, Any]] = {}
    for row in rows:
        key = (row["doc_id"], row["release_id"], row["index_generation"], row["parent_id"])
        if key in parents:
            raise ValueError("Retrieval parent snapshot is ambiguous")
        metadata = row["metadata"]
        if not isinstance(metadata, dict):
            raise ValueError("Retrieval parent metadata must be an object")
        parents[key] = metadata
    missing_count = len(set(keys) - parents.keys())
    if missing_count:
        raise ValueError(f"Retrieval parent snapshot is missing {missing_count} requested records")
    return parents
