"""自动同步活跃文档集合：退役已从 source_documents/ 删除的旧 doc_id（磁盘缓存 + PostgreSQL + Qdrant）。"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).resolve().parents[1])]

from qy_rag.ingestion.pdf_discovery import discover_documents
from qy_rag.parsing.excel_parser import converted_xlsx_path
from qy_rag.parsing.pdf_converter import CONVERTIBLE_TO_PDF_SUFFIXES, converted_pdf_path
from qy_rag.storage.database_config import get_database_url
from qy_rag.storage.index_access import index_access
from qy_rag.storage.stage_cache import file_sha256


def compute_active_doc_ids(data_dir: str | Path) -> set[str]:
    """根据 source_documents/ 当前源文档及已转换产物计算活跃 doc_id 集合。"""
    root, active = Path(data_dir).expanduser().resolve(), set()
    for path in discover_documents(root):
        suffix = path.suffix.lower()
        target = converted_pdf_path(path, root) if suffix in CONVERTIBLE_TO_PDF_SUFFIXES else (
            converted_xlsx_path(path, root) if suffix == ".xls" else path
        )
        if target.is_file():
            active.add(file_sha256(target)[:16])
    return active


def sync_active_documents(
    data_dir: str | Path, *, apply: bool = False, database_url: str | None = None, collection: str = "qy_rag_chunks_v1"
) -> dict[str, object]:
    """扫描并可选清理已从 source_documents/ 移出的过期 doc_id。"""
    root = Path(data_dir).expanduser().resolve()
    with index_access(root, collection, database_url):
        return _sync_documents(root, apply, database_url, collection)


def _sync_documents(root: Path, apply: bool, database_url: str | None, collection: str) -> dict[str, object]:
    active_ids = compute_active_doc_ids(root)
    if not active_ids:
        raise ValueError("Refusing to prune: no active parsed documents found")

    stale_disk = {
        layout.name.split("_", 1)[0]
        for folder in ("interim", "cleaned") if (root / folder).is_dir()
        for layout in (root / folder).glob("*_layout.json")
        if layout.name.split("_", 1)[0] not in active_ids
    }
    removed_files = 0
    if apply and stale_disk:
        for folder in ("interim", "cleaned"):
            d = root / folder
            if d.is_dir():
                for doc_id in stale_disk:
                    for p in d.glob(f"{doc_id}_*"):
                        p.unlink(missing_ok=True)
                        removed_files += 1

    retired_pg: list[str] = []
    if database_url:
        from qy_rag.storage.postgres import PostgresIngestionStateStore
        store = PostgresIngestionStateStore(database_url, collection=collection)
        try:
            retired_pg = store.retire_missing_publications(active_ids) if apply else store.list_retirable_doc_ids(active_ids)
        finally:
            store.close()

    return {
        "mode": "applied" if apply else "dry_run",
        "active_count": len(active_ids),
        "stale_disk_ids": sorted(stale_disk),
        "removed_disk_files": removed_files,
        "stale_pg_ids": retired_pg,
    }


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data-dir", default="data")
    cli.add_argument("--collection", default="qy_rag_chunks_v1")
    cli.add_argument("--database-url", default=get_database_url())
    cli.add_argument("--apply", action="store_true", help="执行实际清理（默认仅 dry-run 预览）")
    args = cli.parse_args(argv)

    s = sync_active_documents(args.data_dir, apply=args.apply, database_url=args.database_url, collection=args.collection)
    print(f"{'[APPLIED]' if args.apply else '[DRY-RUN]'} active={s['active_count']} "
          f"stale_disk={len(s['stale_disk_ids'])} removed_files={s['removed_disk_files']} stale_pg={len(s['stale_pg_ids'])}")
    if args.apply and args.database_url:
        from scripts.cleanup_stale_qdrant_points import main as cleanup_qdrant_main
        cleanup_qdrant_main(["--data-dir", args.data_dir, "--collection", args.collection, "--database-url", args.database_url, "--apply"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
