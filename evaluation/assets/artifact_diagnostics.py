"""Gold-free integrity checks for persisted image assets."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
from pathlib import Path

from PIL import Image

from evaluation.schemas.image_asset_evaluation import AssetArtifactCheck, ImageAssetRecord


@dataclass(frozen=True)
class AssetArtifactSummary:
    record_count: int
    raw_integrity_count: int
    asset_decodable_count: int
    display_declared_count: int
    display_decodable_count: int
    issues: tuple[str, ...]
    record_checks: tuple[AssetArtifactCheck, ...]


def inspect_asset_artifacts(
    records: Sequence[ImageAssetRecord],
) -> AssetArtifactSummary:
    """检查清单原件哈希和图片文件是否存在且可解码。"""
    checks = [_inspect_asset_record(record) for record in records]
    issues = tuple(
        f"{check.asset_id}: {code}"
        for check in checks for code in check.issue_codes
    )
    return AssetArtifactSummary(
        record_count=len(records),
        raw_integrity_count=sum(check.raw_integrity for check in checks),
        asset_decodable_count=sum(check.asset_decodable for check in checks),
        display_declared_count=sum(check.display_decodable is not None for check in checks),
        display_decodable_count=sum(check.display_decodable is True for check in checks),
        issues=issues,
        record_checks=tuple(checks),
    )


def _inspect_asset_record(
    record: ImageAssetRecord,
) -> AssetArtifactCheck:
    raw_digest = _file_sha256(record.raw_path)
    raw_integrity = bool(raw_digest and record.raw_sha256
                         and raw_digest == record.raw_sha256)
    asset_decodable = _is_decodable_image(record.asset_path)
    asset_file_sha256 = _file_sha256(record.asset_path)
    asset_integrity = (
        asset_file_sha256 == record.asset_sha256
        if record.asset_sha256 is not None else None
    )
    display_decodable = (
        _is_decodable_image(record.display_path) if record.display_path is not None else None
    )
    issue_codes: list[str] = []
    if not raw_integrity:
        issue_codes.append("RAW_SHA256_MISMATCH")
    if not asset_decodable:
        issue_codes.append("ASSET_FILE_INVALID")
    if asset_integrity is False:
        issue_codes.append("ASSET_SHA256_MISMATCH")
    if display_decodable is False:
        issue_codes.append("DISPLAY_FILE_INVALID")
    return AssetArtifactCheck(
        asset_id=record.asset_id, page_no=record.page_no,
        raw_path=record.raw_path, asset_path=record.asset_path,
        display_path=record.display_path, asset_file_sha256=asset_file_sha256,
        raw_integrity=raw_integrity,
        asset_integrity=asset_integrity, asset_decodable=asset_decodable,
        display_decodable=display_decodable, issue_codes=issue_codes,
    )


def _file_sha256(path_value: str | None) -> str | None:
    if path_value is None:
        return None
    try:
        return hashlib.sha256(Path(path_value).read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def _is_decodable_image(path_value: str | None) -> bool:
    if path_value is None:
        return False
    try:
        with Image.open(path_value) as image:
            image.verify()
    except (Image.DecompressionBombError, OSError, ValueError):
        return False
    return True
