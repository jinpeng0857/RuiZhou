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
    """Read the currently published index snapshot from PostgreSQL."""
    del data_dir
    if not database_url:
        raise ValueError("PostgreSQL database_url is required to load active index scopes")
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    state = PostgresIngestionStateStore(database_url, collection=collection, apply_migrations=False)
    try:
        rows = state.list_active_index_scopes()
    finally:
        state.close()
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


def _is_sha256(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(character in "0123456789abcdefABCDEF" for character in value)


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
    del data_dir
    if not database_url:
        raise ValueError("PostgreSQL database_url is required to load protected index scopes")
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    state = PostgresIngestionStateStore(database_url, collection=collection, apply_migrations=False)
    try:
        return set(state.list_protected_index_scopes())
    finally:
        state.close()
