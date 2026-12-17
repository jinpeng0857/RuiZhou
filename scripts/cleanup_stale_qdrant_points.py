"""清理 Qdrant 集合中不在当前活动发布指针内的历史代次向量点。"""
from __future__ import annotations
import argparse, json, os, shutil, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.models import PointIdsList
from qy_rag.retrieval.active_releases import index_scope_rows, load_active_index_scopes, load_protected_index_scopes, release_id_for_metadata
from qy_rag.storage.database_config import get_database_url
from qy_rag.storage.index_access import index_access


def _point_scope(payload: dict) -> tuple[str, str, str | None] | None:
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else payload
    if any(k in payload and payload[k] != metadata.get(k) for k in ("doc_id", "release_id", "source_pdf_sha256", "index_generation")):
        return None
    doc_id, generation = metadata.get("doc_id"), metadata.get("index_generation")
    try:
        release_id = release_id_for_metadata(metadata)
    except ValueError:
        return None
    if not isinstance(doc_id, str) or not doc_id or not release_id or (generation is not None and (not isinstance(generation, str) or not generation.strip())):
        return None
    return doc_id, release_id, generation


def scan_collection_points(client, collection: str, active_scopes: set, protected_scopes: set) -> tuple[int, int, list, list]:
    total = protected = 0
    stale_ids, malformed_ids, offset = [], [], None
    while True:
        points, offset = client.scroll(collection_name=collection, limit=256, offset=offset, with_payload=True, with_vectors=False)
        for point in points:
            total += 1
            scope = _point_scope(point.payload or {})
            if scope in active_scopes:
                continue
            if scope is None:
                malformed_ids.append(point.id)
            elif scope in protected_scopes:
                protected += 1
            else:
                stale_ids.append(point.id)
        if offset is None:
            return total, protected, stale_ids, malformed_ids


def find_stale_point_ids(client, collection: str, active_scopes: set, protected_scopes: set) -> tuple[int, int, list]:
    total, protected, stale_ids, malformed_ids = scan_collection_points(client, collection, active_scopes, protected_scopes)
    return total, protected + len(malformed_ids), stale_ids


def _referenced_asset_paths(data_dir: Path, manifest_path: Path) -> set[Path]:
    assets_root, refs = (data_dir / "assets").resolve(), set()
    if not manifest_path.is_file():
        return refs
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            for key in ("asset_ref", "enhanced_ref"):
                if isinstance(raw := row.get(key), str) and raw and (target := (data_dir / raw).resolve()).is_relative_to(assets_root):
                    refs.add(target)
    return refs


def _unlink_paths(paths: list[Path], base: Path, *, is_dir: bool = False) -> int:
    count = 0
    for p in paths:
        rp = p.resolve()
        if not rp.is_relative_to(base) or (is_dir and rp == base):
            continue
        shutil.rmtree(p, ignore_errors=False) if is_dir else p.unlink(missing_ok=True)
        count += 1
    return count


def cleanup_orphan_assets(*, data_dir: Path, active_scopes: set, protected_scopes: set, apply: bool = False) -> dict[str, int | bool]:
    if not active_scopes:
        raise RuntimeError("No active releases found; refusing to clean up orphan assets.")
    allowed_scopes = active_scopes | protected_scopes
    allowed_doc_ids, allowed_ids_by_doc = {s[0] for s in allowed_scopes}, {}
    for s in allowed_scopes:
        ids = allowed_ids_by_doc.setdefault(s[0], set())
        if s[1]:
            ids.add(str(s[1]))
        if len(s) >= 3 and s[2]:
            ids.add(str(s[2]))
    root = Path(data_dir).resolve()
    assets_root, history_root = (root / "assets").resolve(), (root / "processed" / "index_asset_history").resolve()
    orphan_history_files, orphan_history_dirs, referenced_files = [], [], set()
    if history_root.is_dir():
        for doc_dir in sorted(p for p in history_root.iterdir() if p.is_dir()):
            if doc_dir.name not in allowed_doc_ids:
                orphan_history_dirs.append(doc_dir)
                continue
            allowed_ids = allowed_ids_by_doc.get(doc_dir.name, set())
            for item in sorted(p for p in doc_dir.iterdir() if p.is_file()):
                (referenced_files.update(_referenced_asset_paths(root, item)) if item.suffix == ".jsonl" and item.stem in allowed_ids else orphan_history_files.append(item))
    orphan_asset_dirs, orphan_asset_files = [], []
    if assets_root.is_dir():
        for doc_dir in sorted(p for p in assets_root.iterdir() if p.is_dir()):
            if doc_dir.name not in allowed_doc_ids:
                orphan_asset_dirs.append(doc_dir)
                continue
            manifest_path = doc_dir / "assets.jsonl"
            referenced_files.update(_referenced_asset_paths(root, manifest_path))
            manifest_res = manifest_path.resolve()
            orphan_asset_files.extend(res for p in sorted(doc_dir.rglob("*")) if p.is_file() and (res := p.resolve()) != manifest_res and res not in referenced_files)
    return {
        "orphan_asset_dirs": len(orphan_asset_dirs), "orphan_asset_files": len(orphan_asset_files),
        "orphan_history_dirs": len(orphan_history_dirs), "orphan_history_files": len(orphan_history_files),
        "deleted_asset_dirs": _unlink_paths(orphan_asset_dirs, assets_root, is_dir=True) if apply else 0,
        "deleted_asset_files": _unlink_paths(orphan_asset_files, assets_root) if apply else 0,
        "deleted_history_dirs": _unlink_paths(orphan_history_dirs, history_root, is_dir=True) if apply else 0,
        "deleted_history_files": _unlink_paths(orphan_history_files, history_root) if apply else 0,
        "applied": apply,
    }


def _delete_stale_points(client, collection: str, stale_ids: list) -> int:
    deleted = 0
    for start in range(0, len(stale_ids), 256):
        batch = stale_ids[start:start + 256]
        status = getattr(client.delete(collection_name=collection, points_selector=PointIdsList(points=batch), wait=True), "status", None)
        if getattr(status, "value", status) != "completed":
            raise RuntimeError("Qdrant did not confirm history cleanup")
        deleted += len(batch)
    return deleted


def cleanup_stale_points(
    *, data_dir: Path, qdrant_url: str, collection: str, database_url: str | None = None,
    apply: bool = False, prune_malformed: bool = False, prune_orphan_assets: bool = False, client=None,
) -> dict[str, int | bool]:
    with index_access(data_dir, collection, database_url, exclusive=True):
        active = load_active_index_scopes(data_dir, database_url=database_url, collection=collection)
        if not active:
            raise RuntimeError("No active releases found; refusing to clean up collection.")
        protected = load_protected_index_scopes(data_dir, database_url=database_url, collection=collection)
        scopes = {(r[0], r[1], r[2] if len(r) == 3 else None) for r in index_scope_rows(active)}
        owns_client = client is None
        if owns_client:
            client = QdrantClient(url=qdrant_url, api_key=os.getenv("QDRANT_API_KEY") or None)
        try:
            total, protected_count, stale_ids, malformed_ids = scan_collection_points(client, collection, scopes, protected)
            to_delete = list(stale_ids) + (list(malformed_ids) if prune_malformed else [])
            result: dict[str, int | bool] = {
                "total_points": total, "active_points": total - len(stale_ids) - protected_count - len(malformed_ids),
                "protected_points": protected_count if prune_malformed else protected_count + len(malformed_ids),
                "malformed_points": len(malformed_ids), "stale_points": len(stale_ids),
                "deleted_points": _delete_stale_points(client, collection, to_delete) if apply else 0, "applied": apply,
            }
            if prune_orphan_assets:
                ar = cleanup_orphan_assets(data_dir=data_dir, active_scopes=scopes, protected_scopes=protected, apply=apply)
                result.update({k: v for k, v in ar.items() if k != "applied"})
            return result
        finally:
            if owns_client:
                client.close()


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    p = argparse.ArgumentParser(description="清理 Qdrant 集合中的非活动历史代次向量点。")
    p.add_argument("--data-dir", type=Path, default=Path(os.getenv("DATA_DIR", "data")))
    p.add_argument("--qdrant-url", default=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"))
    p.add_argument("--collection", default=os.getenv("QDRANT_COLLECTION", "qy_rag_chunks_v1"))
    p.add_argument("--database-url", default=None)
    p.add_argument("--apply", action="store_true", help="实际执行删除（默认仅 dry-run 预览）")
    p.add_argument("--prune-malformed", action="store_true", help="一并清理缺少有效身份字段或顶层与 metadata 冲突的残缺 Qdrant 点")
    p.add_argument("--prune-orphan-assets", action="store_true", help="一并清理已退役文档的资产目录、过期历史快照与未引用孤儿图片")
    args = p.parse_args(argv)
    r = cleanup_stale_points(data_dir=args.data_dir, qdrant_url=args.qdrant_url, collection=args.collection,
                             database_url=args.database_url or get_database_url(), apply=args.apply,
                             prune_malformed=args.prune_malformed, prune_orphan_assets=args.prune_orphan_assets)
    summary = (f"[{'APPLIED' if r['applied'] else 'DRY-RUN'}] collection={args.collection} total={r['total_points']} "
               f"active={r['active_points']} protected={r['protected_points']} malformed={r['malformed_points']} "
               f"stale={r['stale_points']} deleted={r['deleted_points']}")
    if args.prune_orphan_assets:
        summary += (f" orphan_asset_dirs={r['orphan_asset_dirs']}(del={r['deleted_asset_dirs']})"
                    f" orphan_asset_files={r['orphan_asset_files']}(del={r['deleted_asset_files']})"
                    f" orphan_history_dirs={r['orphan_history_dirs']}(del={r['deleted_history_dirs']})"
                    f" orphan_history_files={r['orphan_history_files']}(del={r['deleted_history_files']})")
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
