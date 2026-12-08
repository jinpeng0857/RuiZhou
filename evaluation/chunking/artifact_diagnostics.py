"""Gold-free structural checks for persisted chunk records."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass


ANCHOR_FIELDS = (
    "source_spans", "source_unit_ids", "block_ids", "cell_ids",
    "figure_ids", "source_refs", "bboxes", "asset_ref",
)


@dataclass(frozen=True)
class ChunkArtifactSummary:
    chunk_count: int
    nonempty_content_count: int
    unique_chunk_id_count: int
    anchor_field_count: int
    document_page_count: int
    duplicate_chunk_ids: tuple[str, ...]
    missing_anchor_count: int


def inspect_chunk_artifacts(
    records: Sequence[Mapping[str, object]],
) -> ChunkArtifactSummary:
    """统计非空文本、唯一 ID、来源锚点字段和文档页码字段。"""
    chunk_ids = [chunk_id for record in records if (chunk_id := _chunk_id(record))]
    duplicate_ids = _duplicate_ids(chunk_ids)
    return ChunkArtifactSummary(
        chunk_count=len(records),
        nonempty_content_count=sum(_has_content(record) for record in records),
        unique_chunk_id_count=len(set(chunk_ids)),
        anchor_field_count=sum(_has_anchor(record) for record in records),
        document_page_count=sum(_has_document_page(record) for record in records),
        duplicate_chunk_ids=duplicate_ids,
        missing_anchor_count=sum(not _has_anchor(record) for record in records),
    )


def _chunk_id(record: Mapping[str, object]) -> str | None:
    metadata = record.get("metadata")
    chunk_id = record.get("chunk_id")
    if not isinstance(chunk_id, str) and isinstance(metadata, Mapping):
        chunk_id = metadata.get("chunk_id")
    return chunk_id if isinstance(chunk_id, str) and chunk_id else None


def _duplicate_ids(chunk_ids: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for chunk_id in chunk_ids:
        if chunk_id in seen:
            duplicates.add(chunk_id)
        seen.add(chunk_id)
    return tuple(sorted(duplicates))


def _has_content(record: Mapping[str, object]) -> bool:
    content = record.get("page_content")
    return isinstance(content, str) and bool(content.strip())


def _has_anchor(record: Mapping[str, object]) -> bool:
    metadata = record.get("metadata")
    return any(
        _has_value(record.get(field))
        or (isinstance(metadata, Mapping) and _has_value(metadata.get(field)))
        for field in ANCHOR_FIELDS
    )


def _has_value(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return bool(value)
    return False


def _has_document_page(record: Mapping[str, object]) -> bool:
    metadata = record.get("metadata")
    doc_id = metadata.get("doc_id") if isinstance(metadata, Mapping) else None
    if not isinstance(doc_id, str) or not doc_id.strip():
        return False
    page_numbers = metadata.get("page_numbers")
    return (
        isinstance(page_numbers, list)
        and bool(page_numbers)
        and all(type(page_no) is int and page_no > 0 for page_no in page_numbers)
    )
