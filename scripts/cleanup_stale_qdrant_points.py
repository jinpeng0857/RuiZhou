"""清理 Qdrant 集合中不在当前活动发布指针内的历史代次向量点。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.models import PointIdsList

from qy_rag.retrieval.active_releases import (
    index_scope_rows, load_active_index_scopes, load_protected_index_scopes, release_id_for_metadata,
)
from qy_rag.storage.index_access import index_access
from qy_rag.storage.database_config import get_database_url


def _point_scope(payload: dict) -> tuple[str, str, str | None] | None:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else payload
    identity_fields = ("doc_id", "release_id", "source_pdf_sha256", "index_generation")
    if any(key in payload and payload[key] != metadata.get(key) for key in identity_fields):
        return None
    doc_id, generation = metadata.get("doc_id"), metadata.get("index_generation")
    try:
        release_id = release_id_for_metadata(metadata)
    except ValueError:
        return None
    if not isinstance(doc_id, str) or not doc_id or not release_id:
        return None
    if generation is not None and (not isinstance(generation, str) or not generation.strip()):
        return None
    return doc_id, release_id, generation


def find_stale_point_ids(client, collection: str, active_scopes: set,
                         protected_scopes: set) -> tuple[int, int, list]:
    """只删除可识别且不属于活动或待处理代次的点。"""
    total, protected = 0, 0
    stale_ids, offset = [], None
    while True:
        points, offset = client.scroll(collection_name=collection, limit=256, offset=offset,
                                       with_payload=True, with_vectors=False)
        for point in points:
            total += 1
            scope = _point_scope(point.payload or {})
            if scope in active_scopes:
                continue
            if scope is None or scope in protected_scopes:
                protected += 1
            else:
                stale_ids.append(point.id)
        if offset is None:
            return total, protected, stale_ids


def cleanup_stale_points(*, data_dir: Path, qdrant_url: str, collection: str,
                         database_url: str | None = None, apply: bool = False,
                         client=None) -> dict[str, int | bool]:
    """在排他集合锁内重新取样并清理，默认仅预览。"""
    with index_access(data_dir, collection, database_url, exclusive=True):
        active = load_active_index_scopes(data_dir, database_url=database_url, collection=collection)
        if not active:
            raise RuntimeError("No active releases found; refusing to clean up collection.")
        protected = load_protected_index_scopes(data_dir, database_url=database_url, collection=collection)
        scopes = {(row[0], row[1], row[2] if len(row) == 3 else None) for row in index_scope_rows(active)}
        owns_client = client is None
        if owns_client:
            client = QdrantClient(url=qdrant_url, api_key=os.getenv("QDRANT_API_KEY") or None)
        try:
            total, protected_count, stale_ids = find_stale_point_ids(client, collection, scopes, protected)
            deleted = _delete_stale_points(client, collection, stale_ids) if apply else 0
            return {"total_points": total, "active_points": total - len(stale_ids) - protected_count,
                    "protected_points": protected_count, "stale_points": len(stale_ids),
                    "deleted_points": deleted, "applied": apply}
        finally:
            if owns_client:
                client.close()


def _delete_stale_points(client, collection: str, stale_ids: list) -> int:
    deleted = 0
    for start in range(0, len(stale_ids), 256):
        batch = stale_ids[start:start + 256]
        result = client.delete(collection_name=collection, points_selector=PointIdsList(points=batch), wait=True)
        status = getattr(result, "status", None)
        if getattr(status, "value", status) != "completed":
            raise RuntimeError("Qdrant did not confirm history cleanup")
        deleted += len(batch)
    return deleted


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    parser = argparse.ArgumentParser(description="清理 Qdrant 集合中的非活动历史代次向量点。")
    parser.add_argument("--data-dir", type=Path, default=Path(os.getenv("DATA_DIR", "data")))
    parser.add_argument("--qdrant-url", default=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"))
    parser.add_argument("--collection", default=os.getenv("QDRANT_COLLECTION", "qy_rag_chunks_v1"))
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--apply", action="store_true", help="实际执行删除（默认仅 dry-run 预览）")
    args = parser.parse_args(argv)

    database_url = args.database_url or get_database_url()
    result = cleanup_stale_points(
        data_dir=args.data_dir,
        qdrant_url=args.qdrant_url,
        collection=args.collection,
        database_url=database_url,
        apply=args.apply,
    )
    mode = "APPLIED" if result["applied"] else "DRY-RUN"
    print(
        f"[{mode}] collection={args.collection} total={result['total_points']} "
        f"active={result['active_points']} protected={result['protected_points']} stale={result['stale_points']} "
        f"deleted={result['deleted_points']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
