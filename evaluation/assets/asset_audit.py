"""核验原图、源 PDF、展示副本和标题证据。"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pymupdf
from PIL import Image, UnidentifiedImageError

from evaluation.assets.asset_metrics import _normalize_title, _ratio, _title_rate
from evaluation.assets.evaluation_state import _AuditCache, _Matches
from evaluation.schemas.image_asset_evaluation import (
    ImageAssetFinding,
    ImageAssetGold,
    ImageAssetRecord,
    ImageInstanceGold,
    RatioMetric,
)


_PDF_RENDER_SCALE = 0.25


def _enrich_source_metadata(
    records: list[ImageAssetRecord], pdf_root: Path | None, gold_pdf_hash: str | None,
) -> list[ImageAssetRecord]:
    if pdf_root is None:
        return records
    cache = _AuditCache()
    enriched = []
    for record in records:
        source_path = _resolve_source_file(record, pdf_root, gold_pdf_hash, cache)
        if source_path is None:
            enriched.append(record)
            continue
        actual_hash = _cached_sha256(source_path, cache)
        updates = {"source_pdf_path": str(source_path)}
        if record.source_pdf_sha256 is None and actual_hash:
            updates["source_pdf_sha256"] = actual_hash
        enriched.append(record.model_copy(update=updates))
    return enriched


def _resolve_source_file(
    record: ImageAssetRecord,
    pdf_root: Path,
    gold_pdf_hash: str | None,
    cache: _AuditCache,
) -> Path | None:
    candidates = _source_candidates(record, pdf_root)
    candidates.extend(_doc_id_source_candidates(record, pdf_root, cache))
    candidates = list(dict.fromkeys(candidates))
    expected_hash = record.source_pdf_sha256 or gold_pdf_hash
    if expected_hash:
        return next((path for path in candidates
                     if _cached_sha256(path, cache) == expected_hash.lower()), None)
    hashes = {_cached_sha256(path, cache) for path in candidates}
    return candidates[0] if len(hashes) == 1 and candidates else None


def _doc_id_source_candidates(
    record: ImageAssetRecord, pdf_root: Path, cache: _AuditCache,
) -> list[Path]:
    doc_id = record.doc_id.lower()
    if len(doc_id) < 16 or len(doc_id) > 64 or any(
        character not in "0123456789abcdef" for character in doc_id
    ):
        return []
    if doc_id not in cache.pdf_paths_by_doc_id:
        paths = [pdf_root] if pdf_root.is_file() else [
            path for path in pdf_root.rglob("*")
            if path.is_file() and path.suffix.lower() == ".pdf"
        ]
        matches = tuple(
            path for path in paths
            if (_cached_sha256(path, cache) or "").lower().startswith(doc_id)
        )
        cache.pdf_paths_by_doc_id[doc_id] = matches
    return list(cache.pdf_paths_by_doc_id[doc_id])


def _source_candidates(record: ImageAssetRecord, pdf_root: Path) -> list[Path]:
    candidates = [Path(record.source_pdf_path)] if record.source_pdf_path else []
    reference = record.source_pdf_name or record.source_pdf_path
    if reference:
        file_name = Path(reference).name
        candidates.append(pdf_root / file_name)
        if pdf_root.is_dir():
            candidates.extend(pdf_root.rglob(file_name))
    return list(dict.fromkeys(path for path in candidates if path.is_file()))


def _version_findings(
    gold: ImageAssetGold,
    version: str | None,
    version_basis: str,
    records: list[ImageAssetRecord],
) -> list[ImageAssetFinding]:
    if version_basis != "unaligned":
        has_mismatch = bool(records and not any(
            record.source_pdf_sha256
            and record.source_pdf_sha256.lower() == version for record in records
        ))
        if has_mismatch:
            return [ImageAssetFinding(
                code="DOCUMENT_VERSION_MISMATCH",
                message="清单没有与 GT 文档版本哈希一致的资产，不能把版本差异计作漏图",
            )]
        return []
    message = (
        "清单没有与 GT 指定的源 PDF 哈希一致的资产，不能把版本差异计作漏图"
        if gold.source_pdf_sha256 else
        "GT 未给源 PDF 哈希，且资产清单无法确定唯一文档版本"
    )
    return [ImageAssetFinding(
        code="DOCUMENT_VERSION_UNALIGNED",
        message=message,
    )]


def _unknown_version_findings(records: list[ImageAssetRecord]) -> list[ImageAssetFinding]:
    return [ImageAssetFinding(
        asset_id=record.asset_id, code="ASSET_VERSION_UNALIGNED",
        message="资产记录缺少源 PDF 哈希，无法确认它属于 GT 文档版本",
    ) for record in records]


def _audit_assets(
    gold: ImageAssetGold,
    assets: list[ImageAssetRecord],
    matches: _Matches,
    pdf_root: Path | None,
    cache: _AuditCache,
) -> tuple[RatioMetric, RatioMetric, list[ImageAssetFinding]]:
    integrity_count, validity_count, findings = _audit_matched_assets(
        gold, assets, matches, pdf_root, cache,
    )
    unaligned = bool(matches.unaligned_gold)
    status = "unaligned" if unaligned else (
        "available" if gold.exhaustive else "reviewed_subset"
    )
    denominator = len(gold.images)
    return (
        _ratio(integrity_count, denominator, status),
        _ratio(validity_count, denominator, status),
        findings,
    )


def _audit_matched_assets(
    gold: ImageAssetGold,
    assets: list[ImageAssetRecord],
    matches: _Matches,
    pdf_root: Path | None,
    cache: _AuditCache,
) -> tuple[int, int, list[ImageAssetFinding]]:
    integrity_count = validity_count = 0
    findings: list[ImageAssetFinding] = []
    for gold_index, asset_index in matches.by_gold.items():
        image, asset = gold.images[gold_index], assets[asset_index]
        integrity_ok, valid = _check_asset(
            image, asset, pdf_root, gold.source_pdf_sha256, cache,
        )
        integrity_count += int(integrity_ok)
        validity_count += int(valid)
        findings.extend(_asset_quality_findings(image, asset, integrity_ok, valid))
    return integrity_count, validity_count, findings


def _asset_quality_findings(
    image: ImageInstanceGold,
    asset: ImageAssetRecord,
    integrity_ok: bool,
    valid: bool,
) -> list[ImageAssetFinding]:
    findings: list[ImageAssetFinding] = []
    if not valid:
        findings.append(ImageAssetFinding(
            image_id=image.image_id, asset_id=asset.asset_id,
            code="ASSET_INVALID", message="原图/渲染图不可用或缺少可追溯来源信息",
        ))
    if not integrity_ok:
        findings.append(ImageAssetFinding(
            image_id=image.image_id, asset_id=asset.asset_id,
            code="ORIGINAL_INTEGRITY_FAILED",
            message="原图哈希、PDF 来源、页码或可渲染区域校验失败",
        ))
    return findings


def _check_asset(
    image: ImageInstanceGold,
    asset: ImageAssetRecord,
    pdf_root: Path | None,
    expected_pdf_sha256: str | None,
    cache: _AuditCache,
) -> tuple[bool, bool]:
    source_kind = image.source_kind or asset.source_kind
    if source_kind == "embedded_raster":
        return _check_raster_asset(image, asset, pdf_root, expected_pdf_sha256, cache)
    return _check_vector_asset(image, asset, pdf_root, expected_pdf_sha256, cache)


def _check_raster_asset(
    image: ImageInstanceGold,
    asset: ImageAssetRecord,
    pdf_root: Path | None,
    expected_pdf_sha256: str | None,
    cache: _AuditCache,
) -> tuple[bool, bool]:
    raw_path = _existing_path(asset.raw_path)
    asset_path = _existing_path(asset.asset_path)
    raw_digest = _cached_sha256(raw_path, cache) if raw_path else None
    asset_digest = _cached_sha256(asset_path, cache) if asset_path else None
    source_path = _source_pdf(asset, pdf_root, cache)
    source_digest = _cached_sha256(source_path, cache) if source_path else None
    source_verified = _source_pdf_matches(
        asset, source_digest, expected_pdf_sha256, pdf_root,
    )
    traceable = bool((asset.source_pdf_path or asset.source_pdf_name)
                     and asset.source_pdf_sha256
                     and asset.page_no and asset.bbox)
    region_renders = (bool(source_path and _cached_pdf_region_renders(source_path, image, cache))
                      if pdf_root is not None else True)
    raw_intact = bool(raw_digest and _hash_is_current(raw_digest, asset.raw_sha256))
    if image.raw_sha256:
        raw_intact = raw_intact and raw_digest == image.raw_sha256.lower()
    intact = source_verified and region_renders and raw_intact
    raw_valid = bool(raw_path and _cached_image_decodes(raw_path, cache))
    raw_valid = raw_valid and _hash_is_current(raw_digest, asset.raw_sha256)
    asset_valid = bool(asset_path and _cached_image_decodes(asset_path, cache))
    asset_valid = asset_valid and _hash_is_current(asset_digest, asset.asset_sha256)
    return intact, bool(traceable and source_verified and raw_valid and asset_valid)


def _check_vector_asset(
    image: ImageInstanceGold,
    asset: ImageAssetRecord,
    pdf_root: Path | None,
    expected_pdf_sha256: str | None,
    cache: _AuditCache,
) -> tuple[bool, bool]:
    pdf_path = _source_pdf(asset, pdf_root, cache)
    if pdf_path is None:
        return False, False
    digest = _cached_sha256(pdf_path, cache)
    rerenderable = _cached_pdf_region_renders(pdf_path, image, cache)
    source_verified = _source_pdf_matches(
        asset, digest, expected_pdf_sha256, pdf_root,
    )
    intact = source_verified and rerenderable
    if image.raw_sha256:
        intact = intact and digest == image.raw_sha256.lower()
    preview_valid = _vector_preview_is_valid(asset, cache)
    traceable = bool((asset.source_pdf_path or asset.source_pdf_name)
                     and asset.source_pdf_sha256
                     and asset.page_no and asset.bbox)
    valid = traceable and source_verified and rerenderable and preview_valid
    return intact, valid


def _source_pdf_matches(
    asset: ImageAssetRecord,
    source_digest: str | None,
    expected_pdf_sha256: str | None,
    pdf_root: Path | None,
) -> bool:
    if asset.source_pdf_sha256 is None:
        return False
    if expected_pdf_sha256 and asset.source_pdf_sha256.lower() != expected_pdf_sha256.lower():
        return False
    if pdf_root is None:
        return True
    return bool(source_digest and source_digest.lower() == asset.source_pdf_sha256.lower())


def _vector_preview_is_valid(asset: ImageAssetRecord, cache: _AuditCache) -> bool:
    if asset.asset_path is None or Path(asset.asset_path).suffix.lower() == ".pdf":
        return True
    preview_path = _existing_path(asset.asset_path)
    if preview_path is None:
        return False
    decoded = _cached_image_decodes(preview_path, cache)
    digest = _cached_sha256(preview_path, cache)
    return decoded and _hash_is_current(digest, asset.asset_sha256)


def _hash_is_current(digest: str | None, expected: str | None) -> bool:
    return digest is not None and (expected is None or digest == expected.lower())


def _title_findings(
    images: list[ImageInstanceGold], assets: list[ImageAssetRecord], matches: _Matches,
) -> list[ImageAssetFinding]:
    findings = []
    for gold_index, asset_index in matches.by_gold.items():
        image, asset = images[gold_index], assets[asset_index]
        expected = image.figure_title or image.section_title
        actual = asset.figure_title if image.figure_title else asset.section_title
        if expected and _normalize_title(expected) != _normalize_title(actual or ""):
            findings.append(ImageAssetFinding(
                image_id=image.image_id, asset_id=asset.asset_id,
                code="TITLE_MISMATCH", message="资产标题与人工确认的图题/小标题不一致",
            ))
    return findings


def _display_findings(
    images: list[ImageInstanceGold], assets: list[ImageAssetRecord],
    matches: _Matches, cache: _AuditCache,
) -> list[ImageAssetFinding]:
    findings = []
    for gold_index, asset_index in matches.by_gold.items():
        image, asset = images[gold_index], assets[asset_index]
        if asset.raw_path and asset.display_path and _same_path(asset.raw_path, asset.display_path):
            findings.append(ImageAssetFinding(
                image_id=image.image_id, asset_id=asset.asset_id,
                code="DISPLAY_OVERWRITES_RAW", message="展示副本路径与原件路径相同",
            ))
        if asset.display_path and not Path(asset.display_path).is_file():
            findings.append(ImageAssetFinding(
                image_id=image.image_id, asset_id=asset.asset_id,
                code="DISPLAY_ASSET_MISSING", message="清单引用的展示副本不存在",
            ))
            continue
        if (asset.display_path and Path(asset.display_path).suffix.lower() != ".pdf"
                and not _cached_image_decodes(Path(asset.display_path), cache)):
            findings.append(ImageAssetFinding(
                image_id=image.image_id, asset_id=asset.asset_id,
                code="DISPLAY_ASSET_UNREADABLE", message="展示副本存在但无法解码为图片",
            ))
    return findings


def _existing_path(value: str | None) -> Path | None:
    if value is None:
        return None
    path = Path(value)
    return path if path.is_file() else None


def _source_pdf(
    asset: ImageAssetRecord, pdf_root: Path | None, cache: _AuditCache,
) -> Path | None:
    expected = asset.source_pdf_sha256
    candidates: list[Path] = []
    if asset.source_pdf_path:
        candidates.append(Path(asset.source_pdf_path))
    reference = asset.source_pdf_name or asset.source_pdf_path
    if pdf_root and reference:
        file_name = Path(reference).name
        candidates.append(pdf_root / file_name)
        if pdf_root.is_dir():
            candidates.extend(pdf_root.rglob(file_name))
    unique_paths = list(dict.fromkeys(candidate for candidate in candidates if candidate.is_file()))
    if expected:
        matching = next((path for path in unique_paths
                         if _cached_sha256(path, cache) == expected.lower()), None)
        if matching:
            return matching
    return unique_paths[0] if unique_paths else None


def _file_sha256(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def _cached_sha256(path: Path, cache: _AuditCache) -> str | None:
    key = str(path.resolve(strict=False)).casefold()
    if key not in cache.sha256_by_path:
        cache.sha256_by_path[key] = _file_sha256(path)
    return cache.sha256_by_path[key]


def _cached_image_decodes(path: Path, cache: _AuditCache) -> bool:
    key = str(path.resolve(strict=False)).casefold()
    if key not in cache.decode_by_path:
        cache.decode_by_path[key] = _image_decodes(path)
    return cache.decode_by_path[key]


def _cached_pdf_region_renders(
    path: Path, image: ImageInstanceGold, cache: _AuditCache,
) -> bool:
    if image.bbox is None:
        return False
    key = (str(path.resolve(strict=False)).casefold(), image.page_no, image.bbox)
    if key not in cache.render_by_region:
        cache.render_by_region[key] = _pdf_region_renders(path, image.page_no, image.bbox)
    return cache.render_by_region[key]


def _image_decodes(path: Path) -> bool:
    try:
        with Image.open(path) as image:
            image.verify()
        return True
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return False


def _pdf_region_renders(
    path: Path, page_no: int, bbox: tuple[float, float, float, float] | None,
) -> bool:
    if bbox is None:
        return False
    try:
        with pymupdf.open(path) as document:
            if page_no > document.page_count:
                return False
            page = document[page_no - 1]
            page_rect = page.rect
            region = pymupdf.Rect(*bbox)
            if not page_rect.contains(region) or region.is_empty:
                return False
            pixmap = page.get_pixmap(
                matrix=pymupdf.Matrix(_PDF_RENDER_SCALE, _PDF_RENDER_SCALE),
                clip=region, alpha=False,
            )
            return pixmap.width > 0 and pixmap.height > 0
    except (OSError, RuntimeError, ValueError, pymupdf.FileDataError):
        return False


def _same_path(left: str, right: str) -> bool:
    return Path(left).resolve(strict=False) == Path(right).resolve(strict=False)
