"""只读巡检脚本：校验所有活跃手册的资产记录对应的图片文件是否存在、非空且可正常解码。"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

from PIL import Image


@dataclass
class AssetIssue:
    """单条资产校验异常记录。"""

    doc_id: str
    source: str
    ref: str
    resolved_path: str
    reason: str
    error: str | None = None


def _resolve_asset_path(ref: str, data_dir: Path) -> Path:
    path = Path(ref)
    if path.is_absolute():
        return path
    if path.parts and path.parts[0] == data_dir.name:
        candidate = data_dir.parent / path
        if candidate.exists():
            return candidate
    return data_dir / path


def _validate_image_file(doc_id: str, source: str, ref: str, data_dir: Path) -> AssetIssue | None:
    resolved = _resolve_asset_path(ref, data_dir)
    if not resolved.is_file():
        return AssetIssue(doc_id, source, ref, str(resolved), "missing")
    if resolved.stat().st_size <= 0:
        return AssetIssue(doc_id, source, ref, str(resolved), "empty_file")
    try:
        with Image.open(resolved) as img:
            img.verify()
    except Exception as exc:  # noqa: BLE001
        return AssetIssue(doc_id, source, ref, str(resolved), "corrupt_image", repr(exc))
    return None


def _load_active_refs_from_sqlite(db_path: Path) -> dict[str, set[tuple[str, str]]]:
    refs_by_doc: dict[str, set[tuple[str, str]]] = {}
    if not db_path.is_file():
        return refs_by_doc
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        rows = conn.execute("SELECT doc_id, metadata_json FROM chunks").fetchall()
    for doc_id, metadata_json in rows:
        bucket = refs_by_doc.setdefault(doc_id, set())
        meta = json.loads(metadata_json)
        for ref in meta.get("asset_ref") or []:
            if isinstance(ref, str) and ref.strip():
                bucket.add(("sqlite.chunks.asset_ref", ref))
        for ref in meta.get("page_image_paths") or []:
            if isinstance(ref, str) and ref.strip():
                bucket.add(("sqlite.chunks.page_image_paths", ref))
    return refs_by_doc


def _load_manifest_refs(data_dir: Path, doc_id: str) -> set[tuple[str, str]]:
    manifest_path = data_dir / "assets" / doc_id / "assets.jsonl"
    refs: set[tuple[str, str]] = set()
    if not manifest_path.is_file():
        return refs
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        for field in ("asset_ref", "enhanced_ref", "raw_asset_ref"):
            ref = item.get(field)
            if isinstance(ref, str) and ref.strip():
                refs.add((f"manifest.{field}", ref))
    return refs


def check_manual_assets(data_dir: Path) -> dict[str, Any]:
    """只读扫描所有活跃手册资产并返回校验报告。"""
    db_path = data_dir / "processed" / "ingestion_state.sqlite3"
    refs_by_doc = _load_active_refs_from_sqlite(db_path)
    issues: list[AssetIssue] = []
    checked_files = 0
    for doc_id in sorted(refs_by_doc):
        all_refs = refs_by_doc[doc_id] | _load_manifest_refs(data_dir, doc_id)
        for source, ref in sorted(all_refs):
            checked_files += 1
            issue = _validate_image_file(doc_id, source, ref, data_dir)
            if issue is not None:
                issues.append(issue)
    return {
        "data_dir": str(data_dir.resolve()),
        "active_documents": len(refs_by_doc),
        "checked_assets": checked_files,
        "issue_count": len(issues),
        "issues": [asdict(item) for item in issues],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读巡检所有活跃手册的图片资产完整性")
    parser.add_argument("--data-dir", type=Path, default=Path("data"), help="数据目录（默认 data）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")
    args = parser.parse_args(argv)

    report = check_manual_assets(args.data_dir)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"活跃手册数: {report['active_documents']} | "
            f"校验资产数: {report['checked_assets']} | "
            f"异常数: {report['issue_count']}"
        )
        for item in report["issues"]:
            err = f" ({item['error']})" if item["error"] else ""
            print(f"  [{item['reason']}] doc={item['doc_id']} src={item['source']} ref={item['ref']}{err}")
    return 1 if report["issue_count"] > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
