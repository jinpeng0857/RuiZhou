"""验证分块资产并精确去重，图文关系由入库期正式绑定决定。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from qy_rag.schemas.deduplication import DuplicateChunkSource, PageEquivalenceGroup
from qy_rag.schemas.retrieval import ImageBinding

_ASSET_MARKDOWN = re.compile(r"!\[asset\]\(([^)]+)\)")
_ALLOWED_TYPES = {"text", "table", "image"}
_MERGED_LIST_FIELDS = {
    "page_numbers", "page_image_paths", "figure_ids", "cell_ids", "block_ids",
    "source_refs", "image_paths", "asset_ref", "bboxes", "reading_orders",
    "source_unit_ids", "source_table_ids", "related_image_chunk_ids", "related_text_chunk_ids",
    "related_image_pages", "related_text_page_numbers", "related_text_block_ids",
    "row_image_refs", "cell_provenance", "source_spans",
    "page_equivalence_groups", "image_bindings", "image_binding_reviews",
}
_GENERATED_TABLE_ID = re.compile(r"(?<![A-Za-z0-9])([0-9a-f]{16})_table_\d+_logical(?![A-Za-z0-9])")


def _json_key(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _unique(values: list) -> list:
    result, seen = [], set()
    for value in values:
        key = _json_key(value)
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _resolve_asset(data_root: Path, asset_ref: str) -> bool:
    path = Path(asset_ref)
    if path.is_absolute() or ".." in path.parts:
        return False
    target = (data_root / path).resolve()
    try:
        target.relative_to(data_root.resolve())
    except ValueError:
        return False
    return target.is_file()


def _chunk_signature(document) -> tuple:
    metadata = document.metadata
    page_groups = metadata.get("page_equivalence_groups", [])
    content = document.page_content
    if metadata["element_type"] == "table" and page_groups:
        content = _GENERATED_TABLE_ID.sub(r"\1_table_duplicate_logical", content)
    return (
        metadata["doc_id"], metadata["element_type"], metadata.get("section_id"),
        tuple(metadata.get("heading_path", [])), tuple(
            group["group_id"] for group in page_groups), content,
        tuple(metadata.get("asset_ref", [])),
    )


def _chunk_id(document) -> str:
    metadata = document.metadata
    pieces = (metadata["parent_id"], metadata["chunk_index"], document.page_content)
    return hashlib.sha256("|".join(map(str, pieces)).encode("utf-8")).hexdigest()[:20]


def _refresh_chunk_id(document) -> None:
    metadata = document.metadata
    if "parent_id" in metadata and "chunk_index" in metadata:
        metadata["chunk_id"] = _chunk_id(document)


def _validate(document, *, require_chunk_id: bool = True, check_json: bool = True) -> None:
    if not isinstance(document.page_content, str):
        raise ValueError("document page_content must be a string")
    metadata = document.metadata
    if not isinstance(metadata, dict):
        raise ValueError("document metadata must be an object")
    chunk_id = metadata.get("chunk_id") or metadata.get("parent_id", "<missing>")
    for field in ("doc_id", "element_type"):
        if not isinstance(metadata.get(field), str) or not metadata[field]:
            raise ValueError(f"{chunk_id} metadata.{field} must be a non-empty string")
    identity_field = "chunk_id" if require_chunk_id else "parent_id"
    if not isinstance(metadata.get(identity_field), str) or not metadata[identity_field]:
        raise ValueError(f"{chunk_id} metadata.{identity_field} must be a non-empty string")
    if metadata["element_type"] not in _ALLOWED_TYPES:
        raise ValueError(f"{chunk_id} has unsupported element_type {metadata['element_type']!r}")
    pages = metadata.get("page_numbers", [])
    if not isinstance(pages, list) or any(not isinstance(page, int) or isinstance(page, bool) or page < 1
                                          for page in pages):
        raise ValueError(f"{chunk_id} page_numbers must contain positive integers")
    refs = metadata.get("asset_ref", [])
    if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref for ref in refs):
        raise ValueError(f"{chunk_id} asset_ref must be a list of non-empty strings")
    for binding in metadata.get("image_bindings", []):
        ImageBinding.model_validate(binding)
    if check_json:
        try:
            json.dumps({"page_content": document.page_content, "metadata": metadata},
                       ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{chunk_id} metadata is not valid JSON") from exc


def validate_chunk_documents(documents: list, *, require_chunk_id: bool = True) -> None:
    """Validate chunk shape and strict JSON serializability before writing JSONL."""
    for document in documents:
        _validate(document, require_chunk_id=require_chunk_id)


def _normalize_asset_refs(document, data_root: Path, report: dict) -> None:
    metadata = document.metadata
    chunk_id = metadata["chunk_id"]
    metadata_refs = _unique(metadata.get("asset_ref", []) + [
        binding["asset_ref"] for binding in metadata.get("image_bindings", [])])
    content_refs = _ASSET_MARKDOWN.findall(document.page_content)
    requested_refs = _unique(metadata_refs + content_refs)
    valid_refs, missing_refs = [], []
    for asset_ref in requested_refs:
        if _resolve_asset(data_root, asset_ref):
            valid_refs.append(asset_ref)
        else:
            missing_refs.append(asset_ref)

    seen = set()

    def keep_first_reference(match):
        asset_ref = match.group(1)
        if asset_ref not in valid_refs or asset_ref in seen:
            if asset_ref in seen:
                report["duplicate_markdown_refs_removed"] += 1
            return ""
        seen.add(asset_ref)
        return match.group(0)

    content = _ASSET_MARKDOWN.sub(keep_first_reference, document.page_content)
    if content != document.page_content:
        document.page_content = content
        _refresh_chunk_id(document)

    metadata["asset_ref"] = valid_refs
    if "image_bindings" in metadata:
        metadata["image_bindings"] = [binding for binding in metadata["image_bindings"]
                                      if binding["asset_ref"] not in missing_refs]
    image_paths = metadata.get("image_paths", [])
    if isinstance(image_paths, list):
        metadata["image_paths"] = [path for path in _unique(image_paths)
                                   if path not in missing_refs]
    for row in metadata.get("row_image_refs", []):
        for field in ("asset_ref", "image_paths"):
            if isinstance(row.get(field), list):
                row[field] = [path for path in _unique(row[field]) if path not in missing_refs]
    if missing_refs:
        report["binding_failures"].append({
            "doc_id": metadata["doc_id"], "chunk_id": metadata["chunk_id"],
            "asset_ref": missing_refs,
            "failure_reason": "Asset reference does not resolve to a local file",
        })








def _merge_metadata(target: dict, duplicate: dict) -> None:
    for field in _MERGED_LIST_FIELDS:
        values = target.get(field, []) + duplicate.get(field, [])
        target[field] = _unique(values)
    failures = {item["element_id"]: item for item in target.get("asset_persist_failures", [])}
    failures.update({item["element_id"]: item for item in duplicate.get("asset_persist_failures", [])})
    target["asset_persist_failures"] = list(failures.values())


def _source_record(metadata: dict) -> dict:
    fields = (
        "chunk_id", "parent_id", "chunk_index", "element_type", "page_numbers", "table_id",
        "source_unit_ids", "source_refs", "source_table_ids", "block_ids", "cell_ids",
        "figure_ids", "bboxes",
        "cell_provenance", "source_spans",
    )
    source = {field: metadata[field] for field in fields if field in metadata}
    return DuplicateChunkSource.model_validate(source).model_dump(mode="json")


def _record_duplicate(existing, duplicate, signature: tuple) -> None:
    metadata = existing.metadata
    if "duplicate_group_id" not in metadata:
        group_hash = hashlib.sha256(_json_key(signature).encode("utf-8")).hexdigest()[:20]
        metadata["duplicate_group_id"] = f"duplicate_chunk_{group_hash}"
        metadata["duplicate_sources"] = [_source_record(metadata)]
    duplicate_source = _source_record(duplicate.metadata)
    if duplicate_source not in metadata["duplicate_sources"]:
        metadata["duplicate_sources"].append(duplicate_source)
    _merge_metadata(metadata, duplicate.metadata)


def _attach_page_equivalence(
    document,
    page_groups: list[PageEquivalenceGroup],
) -> None:
    metadata = document.metadata
    page_numbers = set(metadata.get("page_numbers", []))
    matching_groups = [group.model_dump(mode="json") for group in page_groups
                       if group.doc_id == metadata["doc_id"] and page_numbers
                       and page_numbers.issubset(set(group.page_numbers))]
    if matching_groups:
        metadata["page_equivalence_groups"] = matching_groups


def _deduplicate_chunks(
    documents: list,
    report: dict,
    page_groups: list[PageEquivalenceGroup],
) -> list:
    unique_chunks, by_signature, id_signatures = [], {}, {}
    aliases = {}
    for document in documents:
        _attach_page_equivalence(document, page_groups)
        signature = _chunk_signature(document)
        metadata = document.metadata
        identity = (metadata["doc_id"], metadata["chunk_id"])
        previous_signature = id_signatures.get(identity)
        if previous_signature is not None and previous_signature != signature:
            raise ValueError(f"Chunk ID collision with different content: {identity[1]}")
        id_signatures[identity] = signature
        existing = by_signature.get(signature)
        if existing is None:
            by_signature[signature] = document
            unique_chunks.append(document)
            continue
        _record_duplicate(existing, document, signature)
        aliases[metadata["chunk_id"]] = existing.metadata["chunk_id"]
        report["duplicate_chunks_removed"] += 1

    for issue in report["binding_failures"]:
        issue["chunk_id"] = aliases.get(issue["chunk_id"], issue["chunk_id"])
    return unique_chunks


def clean_chunk_documents(
    documents: list,
    *,
    data_dir: str | Path,
    duplicate_page_groups: list[PageEquivalenceGroup] | None = None,
) -> tuple[list, dict]:
    """清理无效资产并精确去重，保留正式关系，不猜测补挂图片。"""
    report = {"duplicate_chunks_removed": 0, "duplicate_markdown_refs_removed": 0,
              "markdown_refs_repaired": 0, "linked_image_text": 0, "binding_failures": []}
    data_root = Path(data_dir)
    for document in documents:
        # 先验证后续清洗会读取的结构；JSON 序列化只在所有变更完成后执行一次。
        _validate(document, check_json=False)
        _normalize_asset_refs(document, data_root, report)
    documents = _deduplicate_chunks(documents, report, duplicate_page_groups or [])
    report["linked_image_text"] = sum(len(document.metadata.get("image_bindings", []))
                                      for document in documents)
    validate_chunk_documents(documents)
    return documents, report
