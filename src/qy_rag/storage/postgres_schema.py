"""PostgreSQL SQL 模板、常量与连接安全校验辅助函数。"""
from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

ParentKey = tuple[str, str, str | None, str]

_PARENT_QUERY = """
    WITH requested AS (
        SELECT * FROM jsonb_to_recordset(%s::jsonb) AS request(
            doc_id text, release_id text, index_generation text, parent_id text)
    )
    SELECT request.doc_id, request.release_id, request.index_generation,
           request.parent_id, parent.metadata
    FROM requested request
    JOIN qy_rag.document_versions version
      ON version.doc_id=request.doc_id AND version.source_sha256=request.release_id
    JOIN qy_rag.chunk_versions parent
      ON parent.document_version_id=version.id AND parent.doc_id=request.doc_id
     AND parent.chunk_id=request.parent_id AND parent.role='parent'
     AND (parent.metadata->>'index_generation') IS NOT DISTINCT FROM request.index_generation
    WHERE EXISTS (
        SELECT 1 FROM qy_rag.chunk_versions child
        JOIN qy_rag.qdrant_sync sync
          ON sync.document_version_id=child.document_version_id
         AND sync.doc_id=child.doc_id AND sync.chunk_id=child.chunk_id
         AND sync.collection_name=%s
        WHERE child.run_id=parent.run_id
          AND child.document_version_id=parent.document_version_id
          AND child.doc_id=parent.doc_id AND child.parent_id=parent.chunk_id
          AND child.role='child'
          AND (child.metadata->>'index_generation') IS NOT DISTINCT FROM request.index_generation
    )
"""

_ALLOWED_FAILURE_STAGES = {"asset_persist", "asset_binding", "embedding", "vector_upsert"}

_LEGACY_INDEX_PUBLICATIONS = """
    SELECT DISTINCT s.collection_name, v.doc_id, v.source_sha256
    FROM qy_rag.document_versions v
    JOIN qy_rag.qdrant_sync s ON s.document_version_id=v.id AND s.doc_id=v.doc_id
    JOIN qy_rag.chunks c ON c.document_version_id=v.id AND c.doc_id=v.doc_id
        AND c.chunk_id=s.chunk_id AND c.role='child'
    WHERE v.is_active AND c.is_current AND c.metadata->>'index_generation' IS NULL
        AND s.operation='upsert' AND s.status IN ('indexed', 'failed', 'pending', 'unverified')
"""

_PUBLISHABLE_VERSIONS_CTE = """
    selected_collection AS (SELECT %s::text AS name), latest_document_runs AS (
        SELECT DISTINCT ON (v.doc_id)
            r.document_version_id, r.run_id, r.stage, r.status, v.doc_id
        FROM qy_rag.processing_runs r
        JOIN qy_rag.document_versions v ON v.id=r.document_version_id
        ORDER BY v.doc_id, r.started_at DESC, r.run_id DESC
    ), publishable_versions AS (
        SELECT v.id, v.doc_id, r.run_id, r.status
        FROM qy_rag.document_versions v
        JOIN latest_document_runs r ON r.document_version_id=v.id
        WHERE r.stage='chunk' AND r.status='succeeded'
            AND NOT EXISTS (
                SELECT 1 FROM qy_rag.index_publications p
                WHERE p.collection_name=(SELECT name FROM selected_collection)
                    AND p.doc_id=v.doc_id AND p.run_id=r.run_id)
            AND EXISTS (
                SELECT 1 FROM qy_rag.chunks c
                WHERE c.document_version_id=v.id AND c.doc_id=v.doc_id
                    AND c.role='child' AND c.is_current)
            AND NOT EXISTS (
                SELECT 1 FROM qy_rag.chunks c
                WHERE c.document_version_id=v.id AND c.doc_id=v.doc_id
                    AND c.role='child' AND c.is_current AND c.run_id<>r.run_id)
            AND NOT EXISTS (
                SELECT 1 FROM qy_rag.chunks c
                LEFT JOIN qy_rag.qdrant_sync s
                    ON s.collection_name=(SELECT name FROM selected_collection)
                    AND s.doc_id=c.doc_id AND s.chunk_id=c.chunk_id
                WHERE c.document_version_id=v.id AND c.doc_id=v.doc_id
                    AND c.role='child' AND c.is_current
                    AND (s.point_id IS NULL OR s.document_version_id<>v.id))
    )
"""


def stable_point_id(doc_id: str, chunk_id: str) -> str:
    """Match the deterministic Qdrant ID used by the current indexer."""
    return str(uuid5(NAMESPACE_URL, f"qy-rag:{doc_id}:{chunk_id}"))


def _is_local_database_host(host: str) -> bool:
    normalized = host.strip().strip("[]").rstrip(".").casefold()
    if not normalized or normalized.startswith("/"):
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return normalized == "localhost"


def _validate_remote_database_tls(database_url: str, conninfo_to_dict) -> None:
    """Reject remote PostgreSQL DSNs that can fall back to an unencrypted connection."""
    options = conninfo_to_dict(database_url)
    hosts = [host.strip() for name in ("host", "hostaddr")
             for host in str(options.get(name) or "").split(",") if host.strip()]
    has_service_only = bool(options.get("service")) and not hosts
    is_remote = has_service_only or any(not _is_local_database_host(host) for host in hosts)
    sslmode = str(options.get("sslmode") or "prefer").casefold()
    if is_remote and sslmode not in {
            "require", "verify-ca", "verify-full"}:
        raise ValueError("Remote PostgreSQL requires sslmode=require or stronger")


def _project_version() -> str:
    project_file = Path(__file__).resolve().parents[3] / "pyproject.toml"
    match = re.search(r'^version\s*=\s*["\']([^"\']+)',
                      project_file.read_text(encoding="utf-8"), re.MULTILINE)
    return match.group(1) if match else "unknown"
