"""读取已有图片 JSONL 或图证据清单并归一化为图片实例。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import cast

from evaluation.schemas.image_asset_evaluation import ImageAssetRecord


@dataclass(frozen=True)
class _AssetReferences:
    asset_path: str | None
    raw_path: str | None
    display_path: str | None
    source_pdf_path: str | None


def read_asset_manifest(path: Path) -> list[ImageAssetRecord]:
    """读取传统 assets.jsonl、记录数组或 FigureManifest JSON。"""
    if path.suffix.lower() == ".jsonl":
        rows = _read_json_lines(path)
    else:
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = _manifest_rows(payload)
    return [
        _adapt_record(row, path, index)
        for index, row in enumerate(rows, start=1)
    ]


def _read_json_lines(path: Path) -> list[Mapping[str, object]]:
    rows: list[Mapping[str, object]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        payload = json.loads(line)
        if not isinstance(payload, Mapping):
            raise ValueError(f"asset manifest line {line_number} must be a JSON object")
        rows.append(cast(Mapping[str, object], payload))
    return rows


def _manifest_rows(payload: object) -> list[Mapping[str, object]]:
    if isinstance(payload, list):
        return [_require_mapping(row, "asset list entry") for row in payload]
    if not isinstance(payload, Mapping):
        raise ValueError("asset manifest JSON root must be an object or array")
    if isinstance(payload.get("figures"), list):
        root = cast(Mapping[str, object], payload)
        relations = _records(root.get("relations"))
        figures = _records(root.get("figures"))
        return [_figure_row(root, figure, relations) for figure in figures]
    for key in ("assets", "records"):
        if isinstance(payload.get(key), list):
            return [_require_mapping(row, key) for row in cast(list[object], payload[key])]
    return [cast(Mapping[str, object], payload)]


def _records(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, list):
        return []
    return [_require_mapping(record, "manifest record") for record in value]


def _figure_row(
    manifest: Mapping[str, object],
    figure: Mapping[str, object],
    relations: list[Mapping[str, object]],
) -> Mapping[str, object]:
    asset_id = str(figure.get("asset_id", ""))
    related = [
        str(edge["target_anchor_id"])
        for edge in relations
        if edge.get("asset_id") == asset_id and edge.get("review_status") == "verified"
        and isinstance(edge.get("target_anchor_id"), str)
    ]
    raw_asset_ref = figure.get("raw_asset_ref")
    if raw_asset_ref is None and _source_kind(figure) == "embedded_raster":
        raw_asset_ref = figure.get("asset_ref")
    return {
        **manifest,
        **figure,
        "doc_id": figure.get("doc_id", manifest.get("doc_id")),
        "source_pdf_path": figure.get("source_pdf_path", manifest.get("source_pdf_path")),
        "source_pdf_sha256": figure.get("source_sha256", manifest.get("source_pdf_sha256")),
        "raw_sha256": figure.get("asset_sha256") if figure.get("source_kind") == "raster"
        else figure.get("source_sha256", manifest.get("source_pdf_sha256")),
        "asset_ref": figure.get("display_asset_ref") or figure.get("asset_ref"),
        "raw_asset_ref": raw_asset_ref,
        "related_chunk_ids": figure.get("related_chunk_ids", []),
        "relation_anchor_ids": related,
    }


def _require_mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    return cast(Mapping[str, object], value)


def _adapt_record(
    row: Mapping[str, object], manifest_path: Path, index: int,
) -> ImageAssetRecord:
    source_kind = _source_kind(row)
    asset_id = _optional_text(row.get("asset_id")) or _optional_text(row.get("element_id"))
    asset_id = asset_id or _optional_text(row.get("figure_id")) or f"manifest-record-{index}"
    references = _asset_references(row, source_kind, manifest_path)
    return ImageAssetRecord(
        asset_id=asset_id,
        doc_id=_required_text(row, "doc_id"),
        page_no=_optional_int(row.get("page_no")),
        bbox=row.get("bbox"),
        source_kind=source_kind,
        asset_path=references.asset_path,
        raw_path=references.raw_path,
        display_path=references.display_path,
        asset_sha256=_asset_file_hash(row, source_kind),
        raw_sha256=_raw_hash(row, source_kind),
        source_pdf_name=_source_pdf_name(row),
        source_pdf_path=references.source_pdf_path,
        source_pdf_sha256=_optional_text(row.get("source_pdf_sha256"))
        or _optional_text(row.get("source_sha256")),
        figure_title=_optional_text(row.get("figure_title")),
        section_title=_optional_text(row.get("section_title")),
        related_element_ids=tuple(_text_list(row.get("related_element_ids"))),
        related_chunk_ids=tuple(_text_list(row.get("related_chunk_ids"))),
        relation_anchor_ids=tuple(_text_list(row.get("relation_anchor_ids"))),
        asset_kind=_optional_text(row.get("asset_kind")),
        cell_id=_optional_text(row.get("cell_id")),
        in_table=_asset_in_table(row),
        image_category=_image_category(row.get("image_category")),
        render_method=_optional_text(row.get("render_method")),
    )


def _asset_in_table(row: Mapping[str, object]) -> bool | None:
    value = row.get("in_table")
    if isinstance(value, bool):
        return value
    return True if row.get("asset_kind") == "table_cell_image" or row.get("cell_id") else None


def _image_category(value: object) -> str | None:
    if value in {"ordinary_image", "exploded_view", "unknown"}:
        return str(value)
    return None


def _asset_references(
    row: Mapping[str, object], source_kind: str, manifest_path: Path,
) -> _AssetReferences:
    source_pdf_ref = _optional_text(row.get("source_pdf_path"))
    asset_ref = _optional_text(row.get("asset_ref"))
    explicit_raw_ref = _optional_text(row.get("raw_asset_ref"))
    display_ref = _optional_text(row.get("display_asset_ref")) or _optional_text(row.get("enhanced_ref"))
    if source_kind == "pdf_vector":
        raw_ref = explicit_raw_ref or source_pdf_ref
        if display_ref is None and row.get("render_method") == "pymupdf_page":
            display_ref = asset_ref
    else:
        raw_ref = explicit_raw_ref or asset_ref
    return _AssetReferences(
        asset_path=_resolve_ref(asset_ref, manifest_path),
        raw_path=_resolve_ref(raw_ref, manifest_path),
        display_path=_resolve_ref(display_ref, manifest_path),
        source_pdf_path=_resolve_ref(source_pdf_ref, manifest_path),
    )


def _source_kind(row: Mapping[str, object]) -> str:
    if row.get("source_kind") in {"raster", "embedded_raster"}:
        return "embedded_raster"
    if row.get("source_kind") in {"pdf", "pdf_vector"}:
        return "pdf_vector"
    if row.get("render_method") == "pymupdf_page" or row.get("asset_kind") == "vector_page":
        return "pdf_vector"
    return "embedded_raster"


def _asset_file_hash(row: Mapping[str, object], source_kind: str) -> str | None:
    content_hash = _optional_text(row.get("content_sha256"))
    if content_hash:
        return content_hash
    if source_kind == "embedded_raster":
        return _optional_text(row.get("asset_sha256"))
    return None


def _raw_hash(row: Mapping[str, object], source_kind: str) -> str | None:
    raw_hash = _optional_text(row.get("raw_sha256"))
    if raw_hash:
        return raw_hash
    if source_kind == "embedded_raster":
        return _optional_text(row.get("asset_sha256")) or _optional_text(row.get("content_sha256"))
    return _optional_text(row.get("source_pdf_sha256")) or _optional_text(row.get("source_sha256"))


def _resolve_ref(value: str | None, manifest_path: Path) -> str | None:
    if value is None:
        return None
    ref = Path(value)
    if ref.is_absolute():
        return str(ref.resolve(strict=False))
    if ".." in ref.parts:
        raise ValueError(f"asset references cannot escape their manifest directory: {value}")
    base = manifest_path.parent
    candidates = [(base.parents[index] / ref) for index in range(min(4, len(base.parents)))]
    candidates.insert(0, base / ref)
    resolved = [candidate.resolve(strict=False) for candidate in candidates]
    return str(next((candidate for candidate in resolved if candidate.exists()), resolved[0]))


def _required_text(row: Mapping[str, object], key: str) -> str:
    value = _optional_text(row.get(key))
    if value is None:
        raise ValueError(f"asset manifest record is missing {key}")
    return value


def _source_pdf_name(row: Mapping[str, object]) -> str | None:
    source_name = _optional_text(row.get("source_pdf_name"))
    if source_name:
        return source_name
    source_path = _optional_text(row.get("source_pdf_path"))
    return Path(source_path).name if source_path else None


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]
