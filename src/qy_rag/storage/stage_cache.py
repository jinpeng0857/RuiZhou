"""Content addressed receipts for deterministic local pipeline stages."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4


PARSE_STAGE_CACHE_VERSION = 2


def stage_fingerprint(inputs: list[Path], config: dict[str, Any]) -> str:
    """Hash the exact input bytes and normalized stage configuration."""
    files = []
    for path in sorted(inputs, key=lambda item: item.as_posix()):
        if not path.is_file():
            return ""
        files.append((path.as_posix(), file_sha256(path)))
    payload = json.dumps(
        {"inputs": files, "config": config}, ensure_ascii=False,
        sort_keys=True, separators=(",", ":"), default=_json_default,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def cached_outputs(receipt_path: Path, fingerprint: str,
                   output_paths: list[Path]) -> bool:
    """Return true when the receipt and every output byte still match."""
    if not fingerprint or not receipt_path.is_file():
        return False
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if receipt.get("fingerprint") != fingerprint:
        return False
    expected = receipt.get("outputs")
    if not isinstance(expected, dict):
        return False
    return all(path.is_file() and expected.get(path.as_posix()) == file_sha256(path)
               for path in output_paths)


def save_stage_receipt(receipt_path: Path, fingerprint: str,
                       output_paths: list[Path], result: dict[str, Any] | None = None) -> None:
    """Atomically record output hashes after a stage completed successfully."""
    if not fingerprint or any(not path.is_file() for path in output_paths):
        return
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "fingerprint": fingerprint,
        "outputs": {path.as_posix(): file_sha256(path) for path in output_paths},
        "result": result or {},
    }
    candidate = receipt_path.with_name(f".{receipt_path.name}.{uuid4().hex}.tmp")
    candidate.write_text(json.dumps(receipt, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(candidate, receipt_path)


def file_sha256(path: str | Path) -> str:
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _json_default(value: Any):
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, set):
        return sorted(value)
    if hasattr(value, "__dict__"):
        return value.__dict__
    raise TypeError(f"Unsupported stage configuration value: {type(value).__name__}")
