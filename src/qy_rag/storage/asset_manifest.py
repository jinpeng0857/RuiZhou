"""Read and validate persisted image asset manifests."""
from __future__ import annotations

import json
import threading
from uuid import uuid4
from pathlib import Path, PureWindowsPath
from typing import Any

_ASSET_CACHE_LOCK = threading.Lock()
_ASSET_MANIFEST_CACHE: dict[tuple[Path, str], tuple[int, int, tuple[dict[str, Any], ...]]] = {}


def clear_asset_manifest_cache() -> None:
    """清空本地资产清单内存缓存（供测试或显式刷新使用）。"""
    with _ASSET_CACHE_LOCK:
        _ASSET_MANIFEST_CACHE.clear()


def source_pdf_name(source_path: object) -> str | None:
    """提取 PDF 文件名，保留原始大小写并兼容两种路径分隔符。"""
    if not isinstance(source_path, str):
        return None
    path = PureWindowsPath(source_path)
    return path.name if path.suffix.lower() == ".pdf" else None


def _valid_asset_ref(root: Path, doc_id: str, reference: object) -> bool:
    if not isinstance(reference, str) or not reference:
        return False
    path = Path(reference)
    if path.is_absolute() or ".." in path.parts or path.parts[:2] != ("assets", doc_id):
        return False
    asset_dir = (root / "assets" / doc_id).resolve()
    target = (root / path).resolve()
    return target.is_relative_to(asset_dir) and target.is_file()


def snapshot_document_assets(data_dir: Path, doc_id: str, identity: str,
                             *, source_sha256: str | None = None,
                             content: bytes | None = None) -> None:
    """Preserve generation-bound asset records for readers holding an older snapshot."""
    manifest = data_dir / "assets" / doc_id / "assets.jsonl"
    target = _snapshot_path(data_dir, doc_id, identity)
    if target.is_file():
        return
    if content is None:
        content = manifest.read_bytes() if manifest.is_file() else b""
    if source_sha256 is not None:
        rows = [json.loads(line) for line in content.splitlines() if line.strip()]
        if not any(row.get("source_pdf_sha256") == source_sha256 for row in rows):
            return
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(content)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def _snapshot_path(data_dir: Path, doc_id: str, identity: str) -> Path:
    root = (data_dir / "processed" / "index_asset_history").resolve()
    path = (root / doc_id / f"{identity}.jsonl").resolve()
    if not path.is_relative_to(root):
        raise ValueError("Index asset snapshot path escapes its storage directory")
    return path


def _manifest_matches_release(manifest: Path, release_id: str) -> bool:
    if not manifest.is_file():
        return False
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if json.loads(line).get("source_pdf_sha256") == release_id:
            return True
    return False


def load_document_assets(data_dir: str | Path, doc_id: str, *,
                         index_generation: str | None = None,
                         release_id: str | None = None) -> list[dict[str, Any]]:
    """读取已有图片清单，只返回原件实际存在、路径未越界的记录。"""
    root = Path(data_dir)
    manifest = (root / "assets" / doc_id / "assets.jsonl").resolve()
    if not manifest.is_relative_to((root / "assets").resolve()):
        return []
    if index_generation:
        manifest = _snapshot_path(root, doc_id, index_generation)
    elif release_id and not _manifest_matches_release(manifest, release_id):
        legacy = _snapshot_path(root, doc_id, release_id)
        if legacy.is_file():
            manifest = legacy
    if not manifest.is_file():
        return []
    stat = manifest.stat()
    cache_key = (manifest, doc_id)
    with _ASSET_CACHE_LOCK:
        cached = _ASSET_MANIFEST_CACHE.get(cache_key)
        raw_records = (
            cached[2]
            if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size
            else None
        )
    if raw_records is None:
        parsed: list[dict[str, Any]] = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("doc_id") == doc_id:
                parsed.append(record)
        raw_records = tuple(parsed)
        with _ASSET_CACHE_LOCK:
            _ASSET_MANIFEST_CACHE[cache_key] = (stat.st_mtime_ns, stat.st_size, raw_records)
    records = []
    for raw in raw_records:
        if not _valid_asset_ref(root, doc_id, raw.get("asset_ref")):
            continue
        record = dict(raw)
        if not _valid_asset_ref(root, doc_id, record.get("enhanced_ref")):
            record.pop("enhanced_ref", None)
        records.append(record)
    return records
