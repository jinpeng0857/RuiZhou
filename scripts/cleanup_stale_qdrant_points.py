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

from qy_rag.retrieval.active_releases import load_active_index_scopes
from qy_rag.storage.database_config import get_database_url


def _is_active_point(payload: dict, active_scopes: dict) -> bool:
    """判断单个 Qdrant 点是否属于当前活动发布代次。"""
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else payload
    doc_id = metadata.get("doc_id")
    if doc_id not in active_scopes:
        return False
    scope = active_scopes[doc_id]
    release_id = metadata.get("release_id")
    index_generation = metadata.get("index_generation")
    if isinstance(scope, tuple) and len(scope) == 2:
        expected_release, expected_gen = scope
        return release_id == expected_release and index_generation == expected_gen
    return release_id == scope


def find_stale_point_ids(client, collection: str, active_scopes: dict) -> tuple[int, list]:
    """扫描集合，返回 (总点数, 可清理的历史代次点 ID 列表)。"""
    total = 0
    stale_ids = []
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=collection,
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            total += 1
            if not _is_active_point(point.payload or {}, active_scopes):
                stale_ids.append(point.id)
        if offset is None:
            break
    return total, stale_ids


def cleanup_stale_points(
    *,
    data_dir: Path,
    qdrant_url: str,
    collection: str,
    database_url: str | None = None,
    apply: bool = False,
    client=None,
) -> dict[str, int | bool]:
    """默认 dry-run 统计历史代次点数；传 apply=True 时分批删除。"""
    active_scopes = load_active_index_scopes(
        data_dir, database_url=database_url, collection=collection,
    )
    if not active_scopes:
        raise RuntimeError("No active releases found; refusing to clean up collection.")

    owns_client = client is None
    if owns_client:
        client = QdrantClient(url=qdrant_url, api_key=os.getenv("QDRANT_API_KEY") or None)
    try:
        total, stale_ids = find_stale_point_ids(client, collection, active_scopes)
        deleted = 0
        if apply and stale_ids:
            for start in range(0, len(stale_ids), 256):
                batch = stale_ids[start:start + 256]
                client.delete(
                    collection_name=collection,
                    points_selector=PointIdsList(points=batch),
                    wait=True,
                )
                deleted += len(batch)
        return {
            "total_points": total,
            "active_points": total - len(stale_ids),
            "stale_points": len(stale_ids),
            "deleted_points": deleted,
            "applied": apply,
        }
    finally:
        if owns_client:
            client.close()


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
        f"active={result['active_points']} stale={result['stale_points']} "
        f"deleted={result['deleted_points']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
