"""解析活动 PDF 发布摘要，供 Qdrant 检索过滤使用。"""
from __future__ import annotations

from pathlib import Path
from typing import Mapping



# Pair scopes are accepted by the existing programmatic retriever API.
# Published scopes carry an explicit generation, including None for deployed legacy points.
IndexScopeValue = str | tuple[str, str | None]
IndexScope = tuple[str, str] | tuple[str, str, str | None]


def index_scope_rows(releases: Mapping[str, IndexScopeValue]) -> list[IndexScope]:
    """Build deterministic Qdrant scope rows, retaining explicit legacy generations."""
    return [(doc_id, *value) if isinstance(value, tuple) else (doc_id, value)
            for doc_id, value in sorted(releases.items())]


def load_active_index_scopes(
    data_dir: str | Path, *, database_url: str | None = None,
    collection: str = "qy_rag_chunks_v1",
) -> dict[str, IndexScopeValue]:
    """Read the currently published index snapshot, independent of staged artifacts."""
    root = Path(data_dir)
    if database_url:
        from qy_rag.storage.postgres import PostgresIngestionStateStore

        state = PostgresIngestionStateStore(database_url, collection=collection, apply_migrations=False)
        try:
            rows = state.list_active_index_scopes()
        finally:
            state.close()
    else:
        from qy_rag.storage.ingestion_state import read_local_index_scopes

        path = root / "processed" / "ingestion_state.sqlite3"
        rows = read_local_index_scopes(path, collection)
        if rows is None:
            try:
                legacy_rows = [(doc_id, release_id, None)
                               for doc_id, release_id in _local_active_release_ids(root).items()]
            except ValueError:
                rows = read_local_index_scopes(path, collection)
                if rows is None:
                    raise
            else:
                rows = read_local_index_scopes(path, collection)
                if rows is None:
                    rows = legacy_rows
    if not rows:
        raise ValueError("No published index scopes are available for retrieval filtering")
    return {doc_id: (release_id, generation) for doc_id, release_id, generation in rows}


def release_id_for_metadata(
    metadata: Mapping[str, object],
) -> str | None:
    """校验分块或 PostgreSQL 已绑定的 SHA-256 发布 ID。"""
    declared = set()
    for field in ("source_pdf_sha256", "release_id"):
        value = metadata.get(field)
        if value is not None:
            if not _is_sha256(value):
                raise ValueError(f"Invalid PDF release digest in {field}")
            declared.add(value.lower())
    if len(declared) > 1:
        raise ValueError("Conflicting PDF release digests")
    return declared.pop() if declared else None


def _local_active_release_ids(data_dir: Path) -> dict[str, str]:
    from qy_rag.ingestion.chunk_pipeline import read_published_chunk_pair

    releases: dict[str, str] = {}
    for path in sorted((data_dir / "processed").glob("*_chunks.jsonl")):
        for chunk in read_published_chunk_pair(path).children:
            doc_id = chunk.metadata.get("doc_id")
            release_id = release_id_for_metadata(chunk.metadata)
            if not isinstance(doc_id, str) or not doc_id or not release_id:
                raise ValueError(f"Current chunk has no verifiable PDF release: {path}")
            _record_release(releases, doc_id, release_id, path)
    return releases


def _is_sha256(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(character in "0123456789abcdefABCDEF" for character in value)


def _record_release(
    releases: dict[str, str], doc_id: str, release_id: str, source: Path,
) -> None:
    previous = releases.setdefault(doc_id, release_id)
    if previous != release_id:
        raise ValueError(f"Document {doc_id!r} has conflicting active PDF releases in {source}")


def active_release_filter(scopes: list[IndexScope], *,
                           require_sparse_vector: bool = False,
                           exclude_element_types: tuple[str, ...] = ()):
    """按文档身份与发布摘要构造活动范围过滤器。"""
    from qdrant_client import models

    if not scopes or any(not scope[0] or not scope[1] for scope in scopes):
        raise ValueError("Active PDF release IDs are required for Qdrant retrieval")
    alternatives = []
    for doc_id, release_id, *generation in scopes:
        conditions = [
            models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id)),
            models.FieldCondition(key="release_id", match=models.MatchValue(value=release_id)),
        ]
        if generation:
            conditions.append(index_generation_condition(generation[0]))
        if require_sparse_vector:
            conditions.append(models.HasVectorCondition(has_vector="langchain-sparse"))
        alternatives.append(models.Filter(must=conditions))
    scope_filter = models.Filter(should=alternatives)
    if not exclude_element_types:
        return scope_filter
    return models.Filter(
        must=[scope_filter],
        must_not=[
            models.FieldCondition(
                key="element_type",
                match=models.MatchAny(any=list(exclude_element_types)),
            )
        ],
    )



def index_generation_condition(generation: str | None):
    """Match exactly one immutable index generation, including legacy points."""
    from qdrant_client import models

    if generation is None:
        return models.IsEmptyCondition(is_empty=models.PayloadField(key="index_generation"))
    return models.FieldCondition(key="index_generation", match=models.MatchValue(value=generation))


def load_protected_index_scopes(data_dir: str | Path, *, database_url: str | None = None,
                                collection: str = "qy_rag_chunks_v1") -> set[IndexScope]:
    """读取仍可索引或重试的当前代次；清理者须在排他集合锁内调用。"""
    if database_url:
        from qy_rag.storage.postgres import PostgresIngestionStateStore

        state = PostgresIngestionStateStore(database_url, collection=collection, apply_migrations=False)
        try:
            return set(state.list_protected_index_scopes())
        finally:
            state.close()
    from qy_rag.ingestion.chunk_pipeline import read_published_chunk_pair

    scopes = set()
    for path in sorted((Path(data_dir) / "processed").glob("*_chunks.jsonl")):
        pair = read_published_chunk_pair(path)
        for document in (*pair.parents, *pair.children):
            metadata = document.metadata
            doc_id = metadata.get("doc_id")
            release_id = release_id_for_metadata(metadata)
            generation = metadata.get("index_generation")
            if not isinstance(doc_id, str) or not doc_id or not release_id:
                raise ValueError("Staged chunks have no verifiable index scope")
            if generation is not None and (not isinstance(generation, str) or not generation.strip()):
                raise ValueError("Staged chunks have an invalid index generation")
            scopes.add((doc_id, release_id, generation))
    return scopes
