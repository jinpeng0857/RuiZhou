"""Prepare traceable text vectors and upsert them into Qdrant per chunk."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
from http import HTTPStatus
import ipaddress
from importlib.metadata import PackageNotFoundError, version as package_version
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import ValidationError

from qy_rag.embedding.bge_m3 import BgeM3Embedder
from qy_rag.embedding.text_input import embedding_text_for
from qy_rag.retrieval.active_releases import release_id_for_metadata


_SPARSE_VECTOR_NAME = "langchain-sparse"
logger = logging.getLogger(__name__)


def _invalid_input_indices(exc: Exception, field: str, size: int) -> set[int]:
    """只识别验证错误中明确指向批次成员的下标。"""
    errors: object
    if isinstance(exc, ValidationError):
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
    elif isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 422:
        try:
            response = exc.response.json()
        except ValueError:
            return set()
        errors = response.get("detail") if isinstance(response, dict) else None
    else:
        return set()
    if not isinstance(errors, list):
        return set()
    indices: set[int] = set()
    for error in errors:
        location = error.get("loc") if isinstance(error, dict) else None
        if not isinstance(location, (tuple, list)):
            return set()
        if location and location[0] == "body":
            location = location[1:]
        if len(location) < 2 or location[0] != field or type(location[1]) is not int:
            return set()
        index = location[1]
        if not 0 <= index < size:
            return set()
        indices.add(index)
    return indices


def _failure_reason(exc: Exception, stage: str) -> str:
    """提取可公开记录的协议状态或本地 I/O 原因，避开响应正文和连接信息。"""
    reason = f"{type(exc).__name__} during {stage}"
    cause = getattr(exc, "source", exc)
    if not isinstance(cause, Exception):
        cause = exc
    status = cause.response.status_code if isinstance(cause, httpx.HTTPStatusError) else getattr(cause, "status_code", None)
    if type(status) is int and 100 <= status <= 599:
        try:
            return f"{reason}: HTTP {status} {HTTPStatus(status).phrase}"
        except ValueError:
            return f"{reason}: HTTP {status}"
    if isinstance(cause, (TimeoutError, httpx.TimeoutException)):
        return f"{reason}: connection or request timed out"
    if isinstance(cause, OSError) and cause.errno:
        return f"{reason}: {os.strerror(cause.errno)}"
    if isinstance(cause, (ConnectionError, httpx.TransportError)):
        return f"{reason}: connection failed"
    if isinstance(cause, PermissionError):
        return f"{reason}: permission denied"
    if isinstance(cause, ValidationError):
        return f"{reason}: input validation failed"
    # 只提取可公开的故障短语，避免把未知异常原文中的凭据或分块内容写入日志。
    message = str(cause).casefold()
    if message.startswith("qdrant did not confirm "):
        for status_label in ("acknowledged", "wait_timeout"):
            if message.endswith(f"status={status_label!r}"):
                return f"{reason}: Qdrant did not confirm completion ({status_label})"
        return f"{reason}: Qdrant did not confirm completion"
    for category in ("service unavailable", "authentication failed", "invalid model configuration",
                     "embedding backend returned an unexpected batch size"):
        if category in message:
            return f"{reason}: {category}"
    return reason


def validate_qdrant_endpoint(url: str, *, api_key: str | None) -> None:
    """Require TLS and authentication remotely; permit unauthenticated loopback use."""
    parsed_url = urlsplit(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
        raise ValueError("QDRANT_URL must be an HTTP(S) URL")
    hostname = parsed_url.hostname.rstrip(".").casefold()
    try:
        is_loopback = ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        is_loopback = hostname == "localhost"
    if parsed_url.scheme == "http" and not is_loopback:
        raise ValueError("Remote QDRANT_URL must use HTTPS")
    if not is_loopback and not (api_key and api_key.strip()):
        raise ValueError("Remote Qdrant requires QDRANT_API_KEY")


@dataclass
class _PreparedChunk:
    index: int
    document: Any
    doc_id: str
    chunk_id: str
    point_id: str
    text: str
    embedding_hash: str
    payload: dict[str, Any]
    checkpoint: dict | None = None


@dataclass
class _EncodingReuseCache:
    repeated_input_hashes: set[str]
    vectors_by_key: dict[tuple[Any, ...], Any]
    texts_by_index: list[str | None]
    input_errors_by_index: list[Exception | None]
    configuration_hash: str | None
    configuration_error: Exception | None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _json_value(value):
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    return value


class QdrantChunkStore:
    """Qdrant writer with deterministic point IDs and durable per-chunk outcomes."""

    def __init__(self, *, embedding_path: str | Path = "models/bge-m3",
                 collection: str = "qy_rag_chunks_v1", url: str = "http://localhost:6333",
                 device: str = "cpu", hybrid: bool = False, embedding=None,
                 client=None, state_store=None, embedding_model: str | None = None,
                 embedding_version: str | None = None, checkpoint_store=None,
                 api_key: str | None = None):
        self.embedding = embedding
        self.embedding_path = Path(embedding_path)
        self.device = device
        self.collection = collection
        self.url = url
        self.api_key = api_key
        self.hybrid = hybrid
        self.state_store = state_store
        self.checkpoint_store = checkpoint_store
        self.embedding_model = embedding_model or Path(embedding_path).name
        self._embedding_version_explicit = embedding_version is not None
        self.embedding_version = (embedding_version or getattr(embedding, "model_version", None)
                                  or BgeM3Embedder.config_version(embedding_path))
        self.model_artifact_version = self._model_artifact_version()
        validate_qdrant_endpoint(url, api_key=api_key)
        if client is None:
            from qdrant_client import QdrantClient
            client = QdrantClient(url=url, api_key=api_key)
        self.client = client

    def _embed_documents(self, texts: list[str]):
        if self.embedding is None:
            model = BgeM3Embedder(self.embedding_path, device=self.device)
            self.embedding = model.embeddings
            if not self._embedding_version_explicit:
                self.embedding_version = model.model_version
        return self.embedding.embed_documents(texts)

    def _point_id(self, doc_id: str, chunk_id: str, generation: str | None = None) -> str:
        if generation is not None and not getattr(self.state_store, "uses_postgres", False):
            identity = json.dumps([doc_id, chunk_id, generation], ensure_ascii=False)
            return str(uuid5(NAMESPACE_URL, f"qy-rag-generation:{identity}"))
        return str(uuid5(NAMESPACE_URL, f"qy-rag:{doc_id}:{chunk_id}"))

    def _payload(self, document, embedding_text: str, embedding_hash: str) -> dict[str, Any]:
        metadata = _json_value(dict(document.metadata))
        release_id = release_id_for_metadata(metadata)
        if release_id is None:
            raise ValueError("Missing verifiable PDF release for vector point")
        metadata["release_id"] = release_id
        langchain_metadata = dict(metadata)
        langchain_metadata.pop("asset_persist_failures", None)
        content = document.page_content
        pages = metadata.get("page_numbers") or ([metadata["page_no"]] if metadata.get("page_no") else [])
        boxes = metadata.get("bboxes") or []
        bbox = metadata.get("bbox")
        if bbox is None and boxes:
            bbox = boxes[0].get("bbox") if isinstance(boxes[0], dict) else boxes[0]
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        chunk_type = metadata.get("element_type") or metadata.get("chunk_type", "text")
        payload = dict(langchain_metadata)
        payload.update(
            doc_id=metadata.get("doc_id", "unknown"),
            chunk_id=metadata.get("chunk_id", ""),
            chunk_type=chunk_type,
            content=content,
            page_content=content,
            asset_ref=metadata.get("asset_ref", []),
            page_no=pages[0] if pages else None,
            page_numbers=pages,
            bbox=bbox,
            bboxes=boxes,
            parser_name=metadata.get("parser_name") or metadata.get("parser", "unknown"),
            parser_version=metadata.get("parser_version", "not-recorded"),
            embedding_model=self.embedding_model,
            embedding_version=self.embedding_version,
            ingested_at=_utc_now(),
            content_hash=content_hash,
            embedding_hash=embedding_hash,
            embedding_text=embedding_text,
            metadata=langchain_metadata,
        )
        return payload

    def _collection_exists(self) -> bool:
        return bool(self.client.collection_exists(self.collection))

    def _existing_many(self, point_ids: list[str]) -> dict[str, Any]:
        if not point_ids:
            return {}
        if not self._collection_exists():
            return {}
        records = self.client.retrieve(self.collection, ids=point_ids,
                                       with_payload=True, with_vectors=True)
        return {str(record.id): record for record in records}

    def _has_index_vectors(self, vectors) -> bool:
        if not self.hybrid:
            return isinstance(vectors, list) and bool(vectors)
        from qdrant_client.models import SparseVector

        if not isinstance(vectors, dict) or not vectors.get(""):
            return False
        return isinstance(vectors.get(_SPARSE_VECTOR_NAME), SparseVector)

    def _ensure_collection(self, vector_size: int) -> None:
        from qdrant_client import models

        sparse_config = {
            _SPARSE_VECTOR_NAME: models.SparseVectorParams(
                index=models.SparseIndexParams(on_disk=False), modifier=models.Modifier.IDF)
        } if self.hybrid else None
        if self._collection_exists():
            if self.hybrid:
                self._validate_sparse_idf_schema(
                    self.client,
                    missing_msg=(
                        f"Qdrant collection {self.collection!r} lacks required sparse vector "
                        f"{_SPARSE_VECTOR_NAME!r}; use a collection created for hybrid indexing"
                    ),
                    invalid_modifier_msg="Existing BM25 sparse vector config does not use the IDF modifier",
                )
            return
        self.client.create_collection(
            collection_name=self.collection,
            vectors_config=models.VectorParams(size=vector_size, distance=models.Distance.COSINE),
            sparse_vectors_config=sparse_config,
            on_disk_payload=True,
        )

    def _sparse_embedder(self):
        if not hasattr(self, "sparse_embedding"):
            self.sparse_embedding = self._sparse_encoder()
        return self.sparse_embedding

    @staticmethod
    def _normalize_sparse_vector(result) -> dict[str, list]:
        if isinstance(result, dict):
            indices, values = result["indices"], result["values"]
        else:
            indices, values = result.indices, result.values
        indices = [int(value) for value in indices]
        values = [float(value) for value in values]
        if len(indices) != len(values):
            raise ValueError("Sparse embedding indices and values must have equal lengths")
        return {"indices": indices, "values": values}

    @staticmethod
    def _assert_completed(result, operation: str) -> None:
        status = getattr(result, "status", None)
        status = getattr(status, "value", status)
        if status != "completed":
            raise RuntimeError(f"Qdrant did not confirm {operation}: status={status!r}")

    def _write_points(self, points: list[Any]) -> None:
        if not points:
            return
        result = self.client.upsert(
            collection_name=self.collection,
            points=points,
            wait=True,
        )
        self._assert_completed(result, "batch write")

    def _replace_payload(self, point_id: str, payload: dict) -> None:
        result = self.client.overwrite_payload(
            collection_name=self.collection, points=[point_id], payload=payload, wait=True)
        self._assert_completed(result, "payload update")

    def _reconcile(self, doc_id: str, keep_ids: set[str]) -> int:
        if not self._collection_exists():
            return 0
        from qdrant_client import models
        query_filter = models.Filter(must=[models.FieldCondition(
            key="doc_id", match=models.MatchValue(value=doc_id))])
        stale_ids = []
        offset = None
        while True:
            points, offset = self.client.scroll(
                collection_name=self.collection, scroll_filter=query_filter,
                limit=256, offset=offset, with_payload=True, with_vectors=False)
            stale_ids.extend(
                point.id for point in points
                if (point.payload or {}).get("index_generation") is None
                and (point.payload or {}).get("chunk_id") not in keep_ids)
            if offset is None:
                break
        if not stale_ids:
            return 0
        result = self.client.delete(
            collection_name=self.collection,
            points_selector=models.PointIdsList(points=stale_ids), wait=True)
        self._assert_completed(result, "stale-point deletion")
        return len(stale_ids)

    @staticmethod
    def _normalize_dense_vector(result) -> list[float]:
        vector = [float(value) for value in result]
        if not vector:
            raise ValueError("Embedding backend returned an empty vector")
        return vector

    def _encode_values(self, texts: list[str], encoder: Callable,
                       normalizer: Callable) -> list[tuple[Any | None, Exception | None]]:
        pending = list(enumerate(texts))
        outcomes: dict[int, tuple[Any | None, Exception | None]] = {}
        while pending:
            try:
                values = encoder([text for _, text in pending])
                if len(values) != len(pending):
                    raise ValueError("Embedding backend returned an unexpected batch size")
            except Exception as exc:
                rejected = _invalid_input_indices(exc, "texts", len(pending))
                if not rejected:
                    logger.warning("Embedding batch failed size=%d: %s", len(pending),
                                   _failure_reason(exc, "embedding"))
                    rejected = set(range(len(pending)))
                for index in rejected:
                    outcomes[pending[index][0]] = (None, exc)
                pending = [item for index, item in enumerate(pending) if index not in rejected]
                continue
            for (index, _), value in zip(pending, values, strict=True):
                try:
                    outcomes[index] = (normalizer(value), None)
                except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
                    outcomes[index] = (None, exc)
            break
        return [outcomes[index] for index in range(len(texts))]

    def _encoding_reuse_cache(self, chunks: list) -> _EncodingReuseCache:
        counts: Counter[str] = Counter()
        texts_by_index = []
        input_errors_by_index = []
        for document in chunks:
            try:
                text = embedding_text_for(document)
            except Exception as exc:
                texts_by_index.append(None)
                input_errors_by_index.append(exc)
                continue
            texts_by_index.append(text)
            input_errors_by_index.append(None)
            if text is not None:
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                counts[digest] += 1
        try:
            configuration_hash = self._embedding_configuration_hash() if counts else None
            configuration_error = None
        except Exception as exc:
            configuration_hash = None
            configuration_error = exc
        return _EncodingReuseCache(
            repeated_input_hashes={digest for digest, count in counts.items() if count > 1},
            vectors_by_key={},
            texts_by_index=texts_by_index,
            input_errors_by_index=input_errors_by_index,
            configuration_hash=configuration_hash,
            configuration_error=configuration_error,
        )

    @staticmethod
    def _encoding_cache_key(namespace: tuple[str, ...], configuration_hash: str,
                            text: str) -> tuple[Any, ...]:
        return (namespace, configuration_hash, text)

    def _embedding_configuration_hash(self) -> str:
        config = {
            "model": self.embedding_model,
            "model_version": self.embedding_version,
            "model_path": self.embedding_path.expanduser().resolve().as_posix(),
            "model_artifact_version": self.model_artifact_version,
            "device": self.device,
            "hybrid": self.hybrid,
            "dense": {"normalize_embeddings": True},
            "sparse": ({"model": "Qdrant/bm25", "modifier": "idf",
                        "encoder_versions": self._sparse_encoder_versions()}
                       if self.hybrid else None),
        }
        encoded = json.dumps(config, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _embedding_hash(self, text: str, configuration_hash: str | None = None) -> str:
        configuration_hash = configuration_hash or self._embedding_configuration_hash()
        return hashlib.sha256(
            f"{configuration_hash}\0{text}".encode("utf-8")).hexdigest()

    def _model_artifact_version(self) -> list[tuple[str, str]]:
        model_path = self.embedding_path.expanduser().resolve()
        return list(self._model_artifact_version_for_path(model_path.as_posix()))

    @staticmethod
    @lru_cache(maxsize=8)
    def _model_artifact_version_for_path(model_path: str) -> tuple[tuple[str, str], ...]:
        root = Path(model_path)
        if not root.is_dir():
            return ()
        files = (path for path in root.rglob("*")
                 if path.is_file() and not {".cache", ".git"}.intersection(path.parts))
        versions = []
        for path in files:
            relative_path = path.relative_to(root).as_posix()
            versions.append((relative_path, QdrantChunkStore._model_file_digest(path)))
        return tuple(sorted(versions))

    @staticmethod
    def _model_file_digest(path: Path) -> str:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    @staticmethod
    def _sparse_encoder_versions() -> dict[str, str | None]:
        versions = {}
        for distribution in ("fastembed", "langchain-qdrant"):
            try:
                versions[distribution] = package_version(distribution)
            except PackageNotFoundError:
                versions[distribution] = None
        return versions

    def _encode_cached_values(self, items: list[_PreparedChunk], cache: _EncodingReuseCache,
                              namespace: tuple[str, ...], encoder: Callable,
                              normalizer: Callable) -> list[tuple[Any | None, Exception | None]]:
        values_by_text: dict[str, tuple[Any | None, Exception | None]] = {}
        digest_by_text: dict[str, str] = {}
        texts_to_encode = []
        seen_texts = set()

        for item in items:
            text = item.text
            digest = digest_by_text.get(text)
            if digest is None:
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                digest_by_text[text] = digest
            if digest in cache.repeated_input_hashes:
                key = self._encoding_cache_key(namespace, cache.configuration_hash, text)
                if key in cache.vectors_by_key:
                    values_by_text[text] = (cache.vectors_by_key[key], None)
                    continue
            if text not in seen_texts:
                texts_to_encode.append(text)
                seen_texts.add(text)

        encoded = self._encode_values(texts_to_encode, encoder, normalizer)
        for text, result in zip(texts_to_encode, encoded):
            values_by_text[text] = result
            value, error = result
            if error is None and digest_by_text[text] in cache.repeated_input_hashes:
                cache.vectors_by_key[self._encoding_cache_key(
                    namespace, cache.configuration_hash, text)] = value

        return [values_by_text[item.text] for item in items]

    def _encode_batch(self, items: list[_PreparedChunk],
                      cache: _EncodingReuseCache) -> dict[str, dict]:
        outcomes: dict[str, dict] = {}
        uncached: list[_PreparedChunk] = []
        for item in items:
            if item.checkpoint:
                outcomes[item.point_id] = {
                    "vector": item.checkpoint["vector"],
                    "sparse": item.checkpoint.get("sparse"),
                    "error": None,
                    "dirty": False,
                }
            else:
                uncached.append(item)

        dense = self._encode_cached_values(
            uncached, cache, ("dense",), self._embed_documents, self._normalize_dense_vector)
        for item, (vector, error) in zip(uncached, dense):
            outcomes[item.point_id] = {
                "vector": vector, "sparse": None, "error": error, "dirty": vector is not None,
            }

        if self.hybrid:
            sparse_items = [item for item in items
                            if outcomes[item.point_id]["error"] is None
                            and outcomes[item.point_id]["sparse"] is None]
            sparse = self._encode_cached_values(
                sparse_items, cache, ("sparse", "Qdrant/bm25", "idf"),
                lambda texts: self._sparse_embedder().embed_documents(texts),
                self._normalize_sparse_vector)
            for item, (vector, error) in zip(sparse_items, sparse):
                outcomes[item.point_id]["sparse"] = vector
                outcomes[item.point_id]["dirty"] = True
                if error is not None:
                    outcomes[item.point_id]["error"] = error
        return outcomes

    def _record_failure(self, doc_id: str, chunk_id: str, stage: str, exc: Exception,
                        summary: dict[str, Any], failed_docs: set[str]) -> None:
        safe_reason = _failure_reason(exc, stage)
        if self.state_store:
            self.state_store.record_failure(
                doc_id, chunk_id, stage, safe_reason, type(exc).__name__,
                details={"embedding_model": self.embedding_model})
        failed_docs.add(doc_id)
        summary["failed"] += 1
        summary["errors"].append({"doc_id": doc_id, "chunk_id": chunk_id,
                                  "stage": stage, "reason": safe_reason})

    def _mark_chunk_stages_succeeded(self, doc_id: str, chunk_id: str, status: str) -> None:
        if self.state_store:
            for stage in ("embedding", "vector_upsert"):
                self.state_store.mark_stage_succeeded(doc_id, chunk_id, stage)
            self.state_store.mark_chunk_status(doc_id, chunk_id, status)

    def _complete_progress(self, item: _PreparedChunk, total: int,
                            callback: Callable | None) -> None:
        if callback:
            callback("completed", item.index, total, item.chunk_id)

    def _fail_item(self, item: _PreparedChunk, stage: str, exc: Exception,
                   summary: dict[str, Any], failed_docs: set[str],
                   total: int, progress_callback: Callable | None) -> None:
        self._record_failure(item.doc_id, item.chunk_id, stage, exc, summary, failed_docs)
        self._complete_progress(item, total, progress_callback)

    def _fail_items(self, items: list[_PreparedChunk], stage: str, exc: Exception,
                    summary: dict[str, Any], failed_docs: set[str],
                    total: int, progress_callback: Callable | None) -> None:
        for item in items:
            self._fail_item(item, stage, exc, summary, failed_docs, total, progress_callback)

    def _prepare_one(self, index: int, document, total: int, summary: dict[str, Any],
                     failed_docs: set[str], progress_callback: Callable | None,
                     encoding_cache: _EncodingReuseCache
                     ) -> _PreparedChunk | None:
        metadata = document.metadata
        doc_id, chunk_id = metadata["doc_id"], metadata["chunk_id"]
        if progress_callback:
            progress_callback("started", index, total, chunk_id)
        if self.state_store:
            self.state_store.save_chunk(document)
        try:
            input_error = encoding_cache.input_errors_by_index[index - 1]
            if input_error is not None:
                raise input_error
            text = encoding_cache.texts_by_index[index - 1]
            if text is None:
                summary["skipped"] += 1
                self._mark_chunk_stages_succeeded(doc_id, chunk_id, "no_vector")
                if self.checkpoint_store:
                    self.checkpoint_store.delete(doc_id, chunk_id)
                if progress_callback:
                    progress_callback("completed", index, total, chunk_id)
                return None
            if encoding_cache.configuration_error is not None:
                raise encoding_cache.configuration_error
            input_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
            expected_input_sha256 = metadata.get("embedding_input_sha256")
            if expected_input_sha256 and expected_input_sha256 != input_sha256:
                raise ValueError("embedding input differs from the text frozen during chunking")
            embedding_hash = self._embedding_hash(text, encoding_cache.configuration_hash)
            return _PreparedChunk(
                index=index, document=document, doc_id=doc_id, chunk_id=chunk_id,
                point_id=self._point_id(doc_id, chunk_id, metadata.get("index_generation")),
                text=text,
                embedding_hash=embedding_hash,
                payload=self._payload(document, text, embedding_hash))
        except Exception as exc:
            self._record_failure(doc_id, chunk_id, "vector_upsert", exc, summary, failed_docs)
            if progress_callback:
                progress_callback("completed", index, total, chunk_id)
            return None

    def _prepare_batch(self, indexed_documents: list[tuple[int, Any]], total: int,
                       summary: dict[str, Any], keep_by_doc: dict[str, set[str]],
                       failed_docs: set[str], progress_callback: Callable | None,
                       encoding_cache: _EncodingReuseCache
                       ) -> list[_PreparedChunk]:
        candidates = []
        for index, document in indexed_documents:
            doc_id = document.metadata["doc_id"]
            keep_by_doc.setdefault(doc_id, set())
            item = self._prepare_one(index, document, total, summary,
                                     failed_docs, progress_callback, encoding_cache)
            if item is not None:
                candidates.append(item)

        try:
            existing = self._existing_many([item.point_id for item in candidates])
        except Exception as exc:
            self._fail_items(candidates, "vector_upsert", exc, summary,
                             failed_docs, total, progress_callback)
            return []

        return self._classify_candidates(candidates, existing, total, summary,
                                         keep_by_doc, failed_docs, progress_callback)

    @staticmethod
    def _payload_without_timestamp(payload: dict | None) -> dict:
        return {k: v for k, v in (payload or {}).items() if k != "ingested_at"}

    def _classify_candidates(self, candidates: list[_PreparedChunk], existing: dict[str, Any],
                             total: int, summary: dict[str, Any],
                             keep_by_doc: dict[str, set[str]], failed_docs: set[str],
                             progress_callback: Callable | None) -> list[_PreparedChunk]:
        pending, reused = [], []
        for item in candidates:
            current = existing.get(item.point_id)
            if (current and item.payload.get("index_generation") is not None
                    and self._payload_without_timestamp(current.payload)
                    != self._payload_without_timestamp(item.payload)):
                self._fail_item(
                    item, "vector_upsert",
                    ValueError("Changed point payload requires a new index generation"),
                    summary, failed_docs, total, progress_callback)
                continue
            if (current and self._has_index_vectors(current.vector)
                    and (current.payload or {}).get("embedding_hash") == item.embedding_hash):
                self._reuse_existing(item, current, total, summary, keep_by_doc,
                                     failed_docs, progress_callback)
                reused.append((item.doc_id, item.chunk_id))
                continue
            try:
                if self.checkpoint_store:
                    item.checkpoint = self.checkpoint_store.get(
                        item.doc_id, item.chunk_id, item.embedding_hash)
                pending.append(item)
            except Exception as exc:
                self._fail_item(item, "embedding", exc, summary,
                                failed_docs, total, progress_callback)
        if self.checkpoint_store and reused:
            self.checkpoint_store.delete_many(reused)
        return pending

    def _reuse_existing(self, item: _PreparedChunk, current, total: int,
                        summary: dict[str, Any], keep_by_doc: dict[str, set[str]],
                        failed_docs: set[str], progress_callback: Callable | None) -> None:
        try:
            if (self._payload_without_timestamp(current.payload)
                    != self._payload_without_timestamp(item.payload)):
                self._replace_payload(item.point_id, item.payload)
                summary["updated"] += 1
            else:
                summary["unchanged"] += 1
            keep_by_doc[item.doc_id].add(item.chunk_id)
            self._mark_chunk_stages_succeeded(item.doc_id, item.chunk_id, "indexed")
        except Exception as exc:
            self._record_failure(item.doc_id, item.chunk_id, "vector_upsert",
                                 exc, summary, failed_docs)
        self._complete_progress(item, total, progress_callback)

    def _write_points_resilient(self, points: list[Any]) -> dict[str, Exception]:
        failures: dict[str, Exception] = {}
        while points:
            try:
                self._write_points(points)
                break
            except Exception as exc:
                rejected = _invalid_input_indices(exc, "points", len(points))
                if not rejected:
                    logger.warning("Qdrant write batch failed size=%d: %s", len(points),
                                   _failure_reason(exc, "vector_upsert"))
                    failures.update((str(point.id), exc) for point in points)
                    break
                failures.update((str(points[index].id), exc) for index in rejected)
                points = [point for index, point in enumerate(points) if index not in rejected]
        return failures

    @staticmethod
    def _indexed_batches(chunks: list, batch_size: int):
        for start in range(0, len(chunks), batch_size):
            yield [(index + 1, chunks[index])
                   for index in range(start, min(start + batch_size, len(chunks)))]

    def _run_serial_batches(self, chunks: list, batch_size: int, total: int,
                            summary: dict[str, Any], keep_by_doc: dict[str, set[str]],
                            failed_docs: set[str], progress_callback: Callable | None,
                            encoding_cache: _EncodingReuseCache) -> None:
        for batch in self._indexed_batches(chunks, batch_size):
            items = self._prepare_batch(batch, total, summary, keep_by_doc,
                                        failed_docs, progress_callback, encoding_cache)
            encoded = self._encode_batch(items, encoding_cache)
            self._commit_batch(items, encoded, total, summary, keep_by_doc,
                               failed_docs, progress_callback)

    def _run_parallel_batches(self, chunks: list, batch_size: int, total: int,
                              summary: dict[str, Any], keep_by_doc: dict[str, set[str]],
                              failed_docs: set[str], progress_callback: Callable | None,
                              executor: ThreadPoolExecutor,
                              encoding_cache: _EncodingReuseCache) -> None:
        batches = iter(self._indexed_batches(chunks, batch_size))
        current_raw = next(batches, None)
        current = self._prepare_batch(current_raw, total, summary, keep_by_doc,
                                      failed_docs, progress_callback, encoding_cache)
        future = executor.submit(self._encode_batch, current, encoding_cache)
        while current_raw is not None:
            next_raw = next(batches, None)
            next_items = None
            next_future = None
            if next_raw is not None:
                next_items = self._prepare_batch(next_raw, total, summary, keep_by_doc,
                                                 failed_docs, progress_callback, encoding_cache)
                next_future = executor.submit(self._encode_batch, next_items, encoding_cache)
            try:
                encoded = future.result()
            except Exception as exc:
                encoded = {item.point_id: {"error": exc, "dirty": False} for item in current}
            self._commit_batch(current, encoded, total, summary, keep_by_doc,
                               failed_docs, progress_callback)
            if next_raw is None:
                break
            current_raw, current, future = next_raw, next_items, next_future

    def _reconcile_documents(self, document_ids: set[str],
                             keep_by_doc: dict[str, set[str]], failed_docs: set[str],
                             summary: dict[str, Any]) -> None:
        for doc_id in document_ids - failed_docs:
            try:
                summary["deleted"] += self._reconcile(doc_id, keep_by_doc.get(doc_id, set()))
            except Exception as exc:
                safe_reason = _failure_reason(exc, "vector_upsert")
                summary["failed"] += 1
                summary["errors"].append({"doc_id": doc_id, "chunk_id": "__reconcile__",
                                          "stage": "vector_upsert", "reason": safe_reason})
                if self.state_store:
                    self.state_store.record_failure(doc_id, "__reconcile__", "vector_upsert",
                                                    safe_reason, type(exc).__name__)

    def _process_batches(self, chunks: list, batch_size: int, total: int,
                         summary: dict[str, Any], keep_by_doc: dict[str, set[str]],
                         failed_docs: set[str], reconcile_doc_ids: set[str],
                         progress_callback: Callable | None,
                         encoding_cache: _EncodingReuseCache,
                         executor: ThreadPoolExecutor | None) -> None:
        if executor:
            self._run_parallel_batches(chunks, batch_size, total, summary, keep_by_doc,
                                       failed_docs, progress_callback, executor, encoding_cache)
        else:
            self._run_serial_batches(chunks, batch_size, total, summary, keep_by_doc,
                                     failed_docs, progress_callback, encoding_cache)
        self._reconcile_documents(reconcile_doc_ids, keep_by_doc, failed_docs, summary)

    def _save_encoded_checkpoints(self, items: list[_PreparedChunk], encoded: dict[str, dict],
                                  summary: dict[str, Any], failed_docs: set[str],
                                  total: int, progress_callback: Callable | None) -> set[str]:
        rows = []
        for item in items:
            result = encoded.get(item.point_id) or {}
            if result.get("vector") is not None and result.get("dirty"):
                rows.append({"doc_id": item.doc_id, "chunk_id": item.chunk_id,
                             "embedding_hash": item.embedding_hash,
                             "vector": result["vector"], "sparse": result.get("sparse")})
        if not self.checkpoint_store or not rows:
            return set()
        try:
            self.checkpoint_store.save_many(rows)
            return set()
        except Exception as exc:
            failed_ids = {(row["doc_id"], row["chunk_id"]) for row in rows}
            result_ids = set()
            for item in items:
                if (item.doc_id, item.chunk_id) in failed_ids:
                    self._fail_item(item, "embedding", exc, summary,
                                    failed_docs, total, progress_callback)
                    result_ids.add(item.point_id)
            return result_ids

    def _ready_encoded_items(self, items: list[_PreparedChunk], encoded: dict[str, dict],
                             checkpoint_failed: set[str], summary: dict[str, Any],
                             failed_docs: set[str], total: int,
                             progress_callback: Callable | None) -> list[tuple[_PreparedChunk, dict]]:
        ready = []
        for item in items:
            result = encoded.get(item.point_id) or {"error": RuntimeError("Embedding result missing")}
            if item.point_id in checkpoint_failed:
                continue
            if result.get("error") is not None:
                self._fail_item(item, "embedding", result["error"], summary,
                                failed_docs, total, progress_callback)
            else:
                ready.append((item, result))
        return ready

    def _point_struct(self, item: _PreparedChunk, result: dict):
        from qdrant_client import models
        vector: Any = result["vector"]
        if self.hybrid:
            sparse = result.get("sparse")
            if sparse is None:
                raise ValueError("Hybrid indexing requires a sparse vector per chunk")
            vector = {"": vector, _SPARSE_VECTOR_NAME: models.SparseVector(
                indices=sparse["indices"], values=sparse["values"])}
        return models.PointStruct(id=item.point_id, vector=vector, payload=item.payload)

    def _build_points(self, ready: list[tuple[_PreparedChunk, dict]], total: int,
                      summary: dict[str, Any], failed_docs: set[str],
                      progress_callback: Callable | None
                      ) -> tuple[list[tuple[_PreparedChunk, dict]], list[Any]]:
        valid_items, points = [], []
        for item, result in ready:
            try:
                points.append(self._point_struct(item, result))
                valid_items.append((item, result))
            except Exception as exc:
                self._fail_item(item, "vector_upsert", exc, summary,
                                failed_docs, total, progress_callback)
        if not valid_items:
            return [], []
        try:
            self._ensure_collection(len(valid_items[0][1]["vector"]))
        except Exception as exc:
            self._fail_items([item for item, _ in valid_items], "vector_upsert", exc,
                             summary, failed_docs, total, progress_callback)
            return [], []
        return valid_items, points

    def _write_and_track_batch(self, ready: list[tuple[_PreparedChunk, dict]],
                               points: list[Any], total: int, summary: dict[str, Any],
                               keep_by_doc: dict[str, set[str]], failed_docs: set[str],
                               progress_callback: Callable | None) -> None:
        failures = self._write_points_resilient(points)
        successful = []
        for (item, _), point in zip(ready, points):
            error = failures.get(str(point.id))
            if error is not None:
                self._record_failure(item.doc_id, item.chunk_id, "vector_upsert",
                                     error, summary, failed_docs)
            else:
                self._mark_chunk_stages_succeeded(item.doc_id, item.chunk_id, "indexed")
                keep_by_doc[item.doc_id].add(item.chunk_id)
                summary["indexed"] += 1
                successful.append((item.doc_id, item.chunk_id))
            self._complete_progress(item, total, progress_callback)
        if self.checkpoint_store and successful:
            self.checkpoint_store.delete_many(successful)

    def _commit_batch(self, items: list[_PreparedChunk], encoded: dict[str, dict],
                      total: int, summary: dict[str, Any],
                      keep_by_doc: dict[str, set[str]], failed_docs: set[str],
                      progress_callback: Callable | None) -> None:
        checkpoint_failed = self._save_encoded_checkpoints(
            items, encoded, summary, failed_docs, total, progress_callback)
        ready = self._ready_encoded_items(items, encoded, checkpoint_failed,
                                          summary, failed_docs, total, progress_callback)
        if not ready:
            return
        ready, points = self._build_points(ready, total, summary, failed_docs, progress_callback)
        if ready:
            self._write_and_track_batch(ready, points, total, summary, keep_by_doc,
                                        failed_docs, progress_callback)

    def upsert(self, chunks: list, *, batch_size: int = 32, stage_parallel: bool = True,
               reconcile: bool = True,
               document_ids: set[str] | None = None,
               progress_callback: Callable[[str, int, int, str], None] | None = None
               ) -> dict[str, Any]:
        """Batch-embed and upsert chunks, overlapping encoding with Qdrant writes."""
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        generations_by_doc: dict[str, str | None] = {}
        for chunk in chunks:
            doc_id = chunk.metadata["doc_id"]
            generation = chunk.metadata.get("index_generation")
            if generation is not None and (not isinstance(generation, str) or not generation.strip()):
                raise ValueError(f"Invalid index generation for {doc_id}")
            if generations_by_doc.setdefault(doc_id, generation) != generation:
                raise ValueError(f"Multiple index generations for {doc_id}")
        summary: dict[str, Any] = {"indexed": 0, "unchanged": 0, "updated": 0, "skipped": 0,
                                   "failed": 0, "deleted": 0, "errors": []}
        keep_by_doc: dict[str, set[str]] = {}
        failed_docs: set[str] = set()
        total = len(chunks)
        encoding_cache = self._encoding_reuse_cache(chunks)
        if reconcile and not getattr(self.state_store, "uses_postgres", False):
            # Published points may still be used by readers holding the earlier snapshot.
            document_ids = (document_ids or set()) | set(generations_by_doc)
            reconcile_doc_ids = {doc_id for doc_id in document_ids
                                 if generations_by_doc.get(doc_id) is None}
        else:
            reconcile_doc_ids = set()
        arguments = (chunks, batch_size, total, summary, keep_by_doc, failed_docs,
                     reconcile_doc_ids, progress_callback, encoding_cache)
        if stage_parallel and total > batch_size:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="qy-rag-embed") as executor:
                self._process_batches(*arguments, executor)
        else:
            self._process_batches(*arguments, None)
        return summary

    def connect(self):
        """Create the native qdrant-client retrieval adapter."""
        from qy_rag.embedding.bge_m3 import BgeM3Embedder, RequestCachedEmbeddings
        client = self.client
        if not client:
            from qdrant_client import QdrantClient
            validate_qdrant_endpoint(self.url, api_key=self.api_key)
            client = QdrantClient(url=self.url, api_key=self.api_key)
        if self.hybrid:
            self._validate_hybrid_schema(client)
        embedding = self.embedding
        if embedding is None:
            embedding = BgeM3Embedder(self.embedding_path, device=self.device).embeddings
        sparse = self._sparse_encoder() if self.hybrid else None
        return _NativeQdrantVectorStore(
            client=client,
            collection_name=self.collection,
            embeddings=RequestCachedEmbeddings(embedding),
            retrieval_mode="hybrid" if self.hybrid else "dense",
            sparse_embedding=sparse,
        )

    def _validate_sparse_idf_schema(
        self, client, *, missing_msg: str, invalid_modifier_msg: str
    ) -> None:
        from qdrant_client import models

        collection = client.get_collection(self.collection)
        sparse_vectors = collection.config.params.sparse_vectors or {}
        sparse_config = sparse_vectors.get(_SPARSE_VECTOR_NAME)
        if sparse_config is None:
            raise RuntimeError(missing_msg)
        if getattr(sparse_config, "modifier", None) != models.Modifier.IDF:
            raise RuntimeError(invalid_modifier_msg)

    def _validate_hybrid_schema(self, client) -> None:
        """确保集合具有混合检索所需的 BM25 向量配置。"""
        if not client.collection_exists(self.collection):
            raise RuntimeError(f"Qdrant collection {self.collection} is not indexed")
        self._validate_sparse_idf_schema(
            client,
            missing_msg=(
                "Qdrant collection has no BM25 sparse vector schema. "
                "Run scripts/index_chunks.py --full-reindex before starting hybrid retrieval."
            ),
            invalid_modifier_msg=(
                "Qdrant collection has an incompatible BM25 sparse vector config. "
                "Run scripts/index_chunks.py --full-reindex before starting hybrid retrieval."
            ),
        )

    def _sparse_encoder(self):
        from langchain_qdrant import FastEmbedSparse
        return FastEmbedSparse(model_name="Qdrant/bm25")


class _NativeQdrantVectorStore:
    """基于官方 qdrant-client 的轻量检索适配器，替代 langchain_qdrant.QdrantVectorStore。"""

    def __init__(
        self,
        *,
        client,
        collection_name: str,
        embeddings,
        retrieval_mode: str = "dense",
        sparse_embedding=None,
    ):
        self.client = client
        self.collection_name = collection_name
        self.embeddings = embeddings
        self.embedding = embeddings
        self.retrieval_mode = retrieval_mode
        self.sparse_embedding = sparse_embedding

    def similarity_search_with_score(
        self,
        query: str,
        k: int = 4,
        filter=None,
    ) -> list[tuple[Any, float]]:
        from langchain_core.documents import Document

        if self.retrieval_mode != "dense":
            raise RuntimeError("Hybrid queries must use EvidenceRetriever weighted fusion")
        response = self.client.query_points(
            collection_name=self.collection_name,
            query=self.embeddings.embed_query(query),
            query_filter=filter,
            limit=k,
            with_payload=True,
        )

        results: list[tuple[Any, float]] = []
        for point in response.points:
            payload = point.payload or {}
            metadata = payload.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {
                    key: val
                    for key, val in payload.items()
                    if key not in {"page_content", "content"}
                }
            page_content = payload.get("page_content")
            if page_content is None:
                page_content = payload.get("content", "")
            results.append((
                Document(page_content=str(page_content), metadata={**metadata, "_id": point.id}),
                float(point.score),
            ))
        return results
