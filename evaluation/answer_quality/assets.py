"""Shared path contract for image reference scoring."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from qy_rag.retrieval.active_releases import IndexScopeValue
from qy_rag.storage.asset_manifest import load_document_assets

_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"})


def normalize_image_asset_path(path: str) -> str | None:
    """Normalize relative ``assets/`` or ``data/assets/`` raster image references.

    Answer and retrieval scores accept PNG, JPEG, WebP, TIFF, and BMP paths only;
    absolute paths, traversal, other roots, and non-image files are not scored.
    """
    if not isinstance(path, str):
        return None
    path = path.replace("\\", "/")
    if not path or path.startswith("/"):
        return None
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if ".." in parts:
        return None
    if parts[:2] == ["data", "assets"]:
        parts = parts[1:]
    if len(parts) < 2 or parts[0] != "assets":
        return None
    if Path(parts[-1]).suffix.casefold() not in _IMAGE_SUFFIXES:
        return None
    return "/".join(parts).casefold()


def build_whole_page_asset_aliases(
    doc_ids: Iterable[str],
    data_dir: Path | None,
    *,
    active_release_ids: Mapping[str, IndexScopeValue] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """基于活动发布代次与资产清单安全读取校验，构建 pymupdf_page 整页等价映射及可审计依据。"""
    if data_dir is None or not active_release_ids:
        return {}, []
    aliases: dict[str, str] = {}
    evidence_records: list[dict[str, Any]] = []
    for doc_id in sorted({item for item in doc_ids if item}):
        scope = active_release_ids.get(doc_id)
        if scope is None:
            continue
        release_id, generation = scope if isinstance(scope, tuple) else (scope, None)
        if not isinstance(release_id, str) or not release_id:
            continue
        for record in load_document_assets(
            data_dir, doc_id, index_generation=generation, release_id=release_id,
        ):
            if record.get("render_method") != "pymupdf_page":
                continue
            if record.get("source_pdf_sha256") != release_id:
                continue
            page_no = record.get("page_no")
            asset_ref = record.get("asset_ref")
            if type(page_no) is not int or page_no < 1 or not isinstance(asset_ref, str):
                continue
            normalized = normalize_image_asset_path(asset_ref)
            if normalized is None:
                continue
            canonical_page_ref = f"assets/pages/{doc_id}/page_{page_no:04d}.png".casefold()
            aliases[normalized] = canonical_page_ref
            evidence_records.append({
                "doc_id": doc_id,
                "page_no": page_no,
                "asset_ref": normalized,
                "canonical_page_ref": canonical_page_ref,
                "source_pdf_sha256": release_id,
                "index_generation": generation,
            })
    return aliases, evidence_records


def canonical_image_asset_path(
    path: str,
    asset_aliases: Mapping[str, str] | None = None,
) -> str | None:
    """规范化图片路径并按同页 pymupdf_page 别名映射折叠。"""
    normalized = normalize_image_asset_path(path)
    if normalized is None:
        return None
    if asset_aliases:
        return asset_aliases.get(normalized, normalized)
    return normalized
