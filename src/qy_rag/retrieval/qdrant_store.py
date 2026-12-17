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
    if isinstance(exc, ValidationError):
        errors: object = exc.errors(include_input=False, include_context=False, include_url=False)
    elif isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 422:
        try:
            resp = exc.response.json()
        except ValueError:
            return set()
        errors = resp.get("detail") if isinstance(resp, dict) else None
    else:
        return set()
    if not isinstance(errors, list):
        return set()
    indices: set[int] = set()
    for err in errors:
        loc = err.get("loc") if isinstance(err, dict) else None
        if not isinstance(loc, (tuple, list)):
            return set()
        if loc and loc[0] == "body":
            loc = loc[1:]
        if len(loc) < 2 or loc[0] != field or type(loc[1]) is not int or not 0 <= loc[1] < size:
            return set()
        indices.add(loc[1])
    return indices


def _failure_reason(exc: Exception, stage: str) -> str:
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
    msg = str(cause).casefold()
    if msg.startswith("qdrant did not confirm "):
        for label in ("acknowledged", "wait_timeout"):
            if msg.endswith(f"status={label!r}"):
                return f"{reason}: Qdrant did not confirm completion ({label})"
        return f"{reason}: Qdrant did not confirm completion"
    for cat in ("service unavailable", "authentication failed", "invalid model configuration",
                "embedding backend returned an unexpected batch size"):
        if cat in msg:
            return f"{reason}: {cat}"
    return reason


def validate_qdrant_endpoint(url: str, *, api_key: str | None) -> None:
    """Require TLS and authentication remotely; permit unauthenticated loopback use."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("QDRANT_URL must be an HTTP(S) URL")
    host = parsed.hostname.rstrip(".").casefold()
    try:
        is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_loopback = host == "localhost"
    if parsed.scheme == "http" and not is_loopback:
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
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_value(v) for v in value]
    return value


class QdrantChunkStore:
    """Qdrant writer with deterministic point IDs and durable per-chunk outcomes."""

    def __init__(self, *, embedding_path: str | Path = "models/bge-m3",
                 collection: str = "qy_rag_chunks_v1", url: str = "http://localhost:6333",
                 device: str = "cpu", hybrid: bool = False, embedding=None,
                 client=None, state_store=None, embedding_model: str | None = None,
                 embedding_version: str | None = None, checkpoint_store=None,
                 api_key: str | None = None):
        self.embedding, self.embedding_path = embedding, Path(embedding_path)
        self.device, self.collection, self.url, self.api_key = device, collection, url, api_key
        self.hybrid, self.state_store, self.checkpoint_store = hybrid, state_store, checkpoint_store
        self.embedding_model = embedding_model or self.embedding_path.name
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

    def _point_id(self, doc_id: str, chunk_id: str) -> str:
        return str(uuid5(NAMESPACE_URL, f"qy-rag:{doc_id}:{chunk_id}"))

    def _payload(self, document, embedding_text: str, embedding_hash: str) -> dict[str, Any]:
        meta = _json_value(dict(document.metadata))
        release_id = release_id_for_metadata(meta)
        if release_id is None:
            raise ValueError("Missing verifiable PDF release for vector point")
        meta["release_id"] = release_id
        raw_models = meta.get("applicable_models")
        if isinstance(raw_models, list):
            meta["applicable_models"] = list(dict.fromkeys(str(m).strip() for m in raw_models if str(m).strip()))
        elif isinstance(raw_models, str) and raw_models.strip():
            meta["applicable_models"] = [raw_models.strip()]
        else:
            meta["applicable_models"] = []
        lc_meta = {k: v for k, v in meta.items() if k != "asset_persist_failures"}
        content = document.page_content
        pages = meta.get("page_numbers") or ([meta["page_no"]] if meta.get("page_no") else [])
        boxes = meta.get("bboxes") or []
        bbox = meta.get("bbox")
        if bbox is None and boxes:
            bbox = boxes[0].get("bbox") if isinstance(boxes[0], dict) else boxes[0]
        return {
            **lc_meta, "doc_id": meta.get("doc_id", "unknown"), "chunk_id": meta.get("chunk_id", ""),
            "chunk_type": meta.get("element_type") or meta.get("chunk_type", "text"),
            "content": content, "page_content": content, "asset_ref": meta.get("asset_ref", []),
            "page_no": pages[0] if pages else None, "page_numbers": pages, "bbox": bbox, "bboxes": boxes,
            "parser_name": meta.get("parser_name") or meta.get("parser", "unknown"),
            "parser_version": meta.get("parser_version", "not-recorded"),
            "embedding_model": self.embedding_model, "embedding_version": self.embedding_version,
            "ingested_at": _utc_now(), "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "embedding_hash": embedding_hash, "embedding_text": embedding_text, "metadata": lc_meta,
        }

    def _collection_exists(self) -> bool:
        return bool(self.client.collection_exists(self.collection))

    def _existing_many(self, point_ids: list[str]) -> dict[str, Any]:
        if not point_ids or not self._collection_exists():
            return {}
        return {str(r.id): r for r in self.client.retrieve(
            self.collection, ids=point_ids, with_payload=True, with_vectors=True)}

    def _has_index_vectors(self, vectors) -> bool:
        if not self.hybrid:
            return isinstance(vectors, list) and bool(vectors)
        from qdrant_client.models import SparseVector
        return isinstance(vectors, dict) and bool(vectors.get("")) and isinstance(vectors.get(_SPARSE_VECTOR_NAME), SparseVector)

    def _ensure_collection(self, vector_size: int) -> None:
        from qdrant_client import models
        if self._collection_exists():
            if self.hybrid:
                self._validate_sparse_idf_schema(
                    self.client,
                    missing_msg=(f"Qdrant collection {self.collection!r} lacks required sparse vector "
                                 f"{_SPARSE_VECTOR_NAME!r}; use a collection created for hybrid indexing"),
                    invalid_modifier_msg="Existing BM25 sparse vector config does not use the IDF modifier",
                )
            return
        sparse_cfg = ({_SPARSE_VECTOR_NAME: models.SparseVectorParams(
            index=models.SparseIndexParams(on_disk=False), modifier=models.Modifier.IDF)} if self.hybrid else None)
        self.client.create_collection(
            collection_name=self.collection,
            vectors_config=models.VectorParams(size=vector_size, distance=models.Distance.COSINE),
            sparse_vectors_config=sparse_cfg, on_disk_payload=True,
        )

    def _sparse_embedder(self):
        if not hasattr(self, "sparse_embedding"):
            self.sparse_embedding = self._sparse_encoder()
        return self.sparse_embedding

    @staticmethod
    def _normalize_sparse_vector(result) -> dict[str, list]:
        idx, vals = (result["indices"], result["values"]) if isinstance(result, dict) else (result.indices, result.values)
        idx, vals = [int(v) for v in idx], [float(v) for v in vals]
        if len(idx) != len(vals):
            raise ValueError("Sparse embedding indices and values must have equal lengths")
        return {"indices": idx, "values": vals}

    @staticmethod
    def _normalize_dense_vector(result) -> list[float]:
        vec = [float(v) for v in result]
        if not vec:
            raise ValueError("Embedding backend returned an empty vector")
        return vec

    @staticmethod
    def _assert_completed(result, operation: str) -> None:
        status = getattr(result, "status", None)
        if getattr(status, "value", status) != "completed":
            raise RuntimeError(f"Qdrant did not confirm {operation}: status={getattr(status, 'value', status)!r}")

    def _write_points(self, points: list[Any]) -> None:
        if points:
            self._assert_completed(self.client.upsert(collection_name=self.collection, points=points, wait=True), "batch write")

    def _replace_payload(self, point_id: str, payload: dict) -> None:
        self._assert_completed(self.client.overwrite_payload(
            collection_name=self.collection, points=[point_id], payload=payload, wait=True), "payload update")

    def _reconcile(self, doc_id: str, keep_ids: set[str]) -> int:
        if not self._collection_exists():
            return 0
        from qdrant_client import models
        qfilter = models.Filter(must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id))])
        stale_ids, offset = [], None
        while True:
            pts, offset = self.client.scroll(collection_name=self.collection, scroll_filter=qfilter,
                                             limit=256, offset=offset, with_payload=True, with_vectors=False)
            stale_ids.extend(p.id for p in pts if (p.payload or {}).get("index_generation") is None
                             and (p.payload or {}).get("chunk_id") not in keep_ids)
            if offset is None:
                break
        if not stale_ids:
            return 0
        self._assert_completed(self.client.delete(
            collection_name=self.collection, points_selector=models.PointIdsList(points=stale_ids), wait=True),
            "stale-point deletion")
        return len(stale_ids)

    def _encode_values(self, texts: list[str], encoder: Callable, normalizer: Callable) -> list[tuple[Any | None, Exception | None]]:
        pending = list(enumerate(texts))
        outcomes: dict[int, tuple[Any | None, Exception | None]] = {}
        while pending:
            try:
                values = encoder([t for _, t in pending])
                if len(values) != len(pending):
                    raise ValueError("Embedding backend returned an unexpected batch size")
            except Exception as exc:
                rejected = _invalid_input_indices(exc, "texts", len(pending))
                if not rejected:
                    logger.warning("Embedding batch failed size=%d: %s", len(pending), _failure_reason(exc, "embedding"))
                    rejected = set(range(len(pending)))
                for idx in rejected:
                    outcomes[pending[idx][0]] = (None, exc)
                pending = [item for idx, item in enumerate(pending) if idx not in rejected]
                continue
            for (idx, _), value in zip(pending, values, strict=True):
                try:
                    outcomes[idx] = (normalizer(value), None)
                except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
                    outcomes[idx] = (None, exc)
            break
        return [outcomes[idx] for idx in range(len(texts))]

    def _encoding_reuse_cache(self, chunks: list) -> _EncodingReuseCache:
        counts: Counter[str] = Counter()
        texts_by_idx, errs_by_idx = [], []
        for doc in chunks:
            try:
                text = embedding_text_for(doc)
            except Exception as exc:
                texts_by_idx.append(None)
                errs_by_idx.append(exc)
                continue
            texts_by_idx.append(text)
            errs_by_idx.append(None)
            if text is not None:
                counts[hashlib.sha256(text.encode("utf-8")).hexdigest()] += 1
        try:
            cfg_hash, cfg_err = (self._embedding_configuration_hash() if counts else None), None
        except Exception as exc:
            cfg_hash, cfg_err = None, exc
        return _EncodingReuseCache(
            repeated_input_hashes={d for d, c in counts.items() if c > 1}, vectors_by_key={},
            texts_by_index=texts_by_idx, input_errors_by_index=errs_by_idx,
            configuration_hash=cfg_hash, configuration_error=cfg_err,
        )

    def _embedding_configuration_hash(self) -> str:
        cfg = {
            "model": self.embedding_model, "model_version": self.embedding_version,
            "model_path": self.embedding_path.expanduser().resolve().as_posix(),
            "model_artifact_version": self.model_artifact_version, "device": self.device,
            "hybrid": self.hybrid, "dense": {"normalize_embeddings": True},
            "sparse": ({"model": "Qdrant/bm25", "modifier": "idf", "encoder_versions": self._sparse_encoder_versions()}
                       if self.hybrid else None),
        }
        return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    def _embedding_hash(self, text: str, configuration_hash: str | None = None) -> str:
        return hashlib.sha256(f"{configuration_hash or self._embedding_configuration_hash()}\0{text}".encode("utf-8")).hexdigest()

    def _model_artifact_version(self) -> list[tuple[str, str]]:
        return list(self._model_artifact_version_for_path(self.embedding_path.expanduser().resolve().as_posix()))

    @staticmethod
    @lru_cache(maxsize=8)
    def _model_artifact_version_for_path(model_path: str) -> tuple[tuple[str, str], ...]:
        root = Path(model_path)
        if not root.is_dir():
            return ()
        versions = []
        for path in root.rglob("*"):
            if path.is_file() and not {".cache", ".git"}.intersection(path.parts):
                with path.open("rb") as h:
                    versions.append((path.relative_to(root).as_posix(), hashlib.file_digest(h, "sha256").hexdigest()))
        return tuple(sorted(versions))

    @staticmethod
    def _sparse_encoder_versions() -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for dist in ("fastembed", "langchain-qdrant"):
            try:
                out[dist] = package_version(dist)
            except PackageNotFoundError:
                out[dist] = None
        return out

    def _encode_cached_values(self, items: list[_PreparedChunk], cache: _EncodingReuseCache,
                              namespace: tuple[str, ...], encoder: Callable, normalizer: Callable) -> list[tuple[Any | None, Exception | None]]:
        values_by_text: dict[str, tuple[Any | None, Exception | None]] = {}
        digest_by_text: dict[str, str] = {}
        to_encode, seen = [], set()
        for item in items:
            text = item.text
            digest = digest_by_text.setdefault(text, hashlib.sha256(text.encode("utf-8")).hexdigest())
            if digest in cache.repeated_input_hashes and (key := (namespace, cache.configuration_hash, text)) in cache.vectors_by_key:
                values_by_text[text] = (cache.vectors_by_key[key], None)
                continue
            if text not in seen:
                to_encode.append(text)
                seen.add(text)
        for text, res in zip(to_encode, self._encode_values(to_encode, encoder, normalizer)):
            values_by_text[text] = res
            if res[1] is None and digest_by_text[text] in cache.repeated_input_hashes:
                cache.vectors_by_key[(namespace, cache.configuration_hash, text)] = res[0]
        return [values_by_text[item.text] for item in items]

    def _encode_batch(self, items: list[_PreparedChunk], cache: _EncodingReuseCache) -> dict[str, dict]:
        outcomes: dict[str, dict] = {}
        uncached: list[_PreparedChunk] = []
        for item in items:
            if item.checkpoint:
                outcomes[item.point_id] = {"vector": item.checkpoint["vector"], "sparse": item.checkpoint.get("sparse"),
                                           "error": None, "dirty": False}
            else:
                uncached.append(item)
        for item, (vec, err) in zip(uncached, self._encode_cached_values(
                uncached, cache, ("dense",), self._embed_documents, self._normalize_dense_vector)):
            outcomes[item.point_id] = {"vector": vec, "sparse": None, "error": err, "dirty": vec is not None}
        if self.hybrid:
            sp_items = [it for it in items if outcomes[it.point_id]["error"] is None and outcomes[it.point_id]["sparse"] is None]
            for item, (vec, err) in zip(sp_items, self._encode_cached_values(
                    sp_items, cache, ("sparse", "Qdrant/bm25", "idf"),
                    lambda ts: self._sparse_embedder().embed_documents(ts), self._normalize_sparse_vector)):
                outcomes[item.point_id].update(sparse=vec, dirty=True)
                if err is not None:
                    outcomes[item.point_id]["error"] = err
        return outcomes

    def _record_failure(self, doc_id: str, chunk_id: str, stage: str, exc: Exception,
                        summary: dict[str, Any], failed_docs: set[str]) -> None:
        reason = _failure_reason(exc, stage)
        if self.state_store:
            self.state_store.record_failure(doc_id, chunk_id, stage, reason, type(exc).__name__,
                                            details={"embedding_model": self.embedding_model})
        failed_docs.add(doc_id)
        summary["failed"] += 1
        summary["errors"].append({"doc_id": doc_id, "chunk_id": chunk_id, "stage": stage, "reason": reason})

    def _mark_chunk_stages_succeeded(self, doc_id: str, chunk_id: str, status: str) -> None:
        if self.state_store:
            for stage in ("embedding", "vector_upsert"):
                self.state_store.mark_stage_succeeded(doc_id, chunk_id, stage)
            self.state_store.mark_chunk_status(doc_id, chunk_id, status)

    def _fail_items(self, items: list[_PreparedChunk], stage: str, exc: Exception, summary: dict[str, Any],
                    failed_docs: set[str], total: int, cb: Callable | None) -> None:
        for it in items:
            self._record_failure(it.doc_id, it.chunk_id, stage, exc, summary, failed_docs)
            if cb:
                cb("completed", it.index, total, it.chunk_id)

    def _prepare_one(self, index: int, document, total: int, summary: dict[str, Any], failed_docs: set[str],
                     cb: Callable | None, cache: _EncodingReuseCache) -> _PreparedChunk | None:
        meta = document.metadata
        doc_id, chunk_id = meta["doc_id"], meta["chunk_id"]
        if cb:
            cb("started", index, total, chunk_id)
        if self.state_store:
            self.state_store.save_chunk(document)
        try:
            if (err := cache.input_errors_by_index[index - 1]) is not None:
                raise err
            text = cache.texts_by_index[index - 1]
            if text is None:
                summary["skipped"] += 1
                self._mark_chunk_stages_succeeded(doc_id, chunk_id, "no_vector")
                if self.checkpoint_store:
                    self.checkpoint_store.delete(doc_id, chunk_id)
                if cb:
                    cb("completed", index, total, chunk_id)
                return None
            if cache.configuration_error is not None:
                raise cache.configuration_error
            expected_sha = meta.get("embedding_input_sha256")
            if expected_sha and expected_sha != hashlib.sha256(text.encode("utf-8")).hexdigest():
                raise ValueError("embedding input differs from the text frozen during chunking")
            emb_hash = self._embedding_hash(text, cache.configuration_hash)
            return _PreparedChunk(index, document, doc_id, chunk_id, self._point_id(doc_id, chunk_id),
                                  text, emb_hash, self._payload(document, text, emb_hash))
        except Exception as exc:
            self._record_failure(doc_id, chunk_id, "vector_upsert", exc, summary, failed_docs)
            if cb:
                cb("completed", index, total, chunk_id)
            return None

    @staticmethod
    def _payload_without_timestamp(payload: dict | None) -> dict:
        return {k: v for k, v in (payload or {}).items() if k != "ingested_at"}

    def _prepare_batch(self, indexed_docs: list[tuple[int, Any]], total: int, summary: dict[str, Any],
                       keep_by_doc: dict[str, set[str]], failed_docs: set[str], cb: Callable | None,
                       cache: _EncodingReuseCache) -> list[_PreparedChunk]:
        candidates = []
        for idx, doc in indexed_docs:
            keep_by_doc.setdefault(doc.metadata["doc_id"], set())
            if (item := self._prepare_one(idx, doc, total, summary, failed_docs, cb, cache)) is not None:
                candidates.append(item)
        try:
            existing = self._existing_many([it.point_id for it in candidates])
        except Exception as exc:
            self._fail_items(candidates, "vector_upsert", exc, summary, failed_docs, total, cb)
            return []
        pending, reused = [], []
        for item in candidates:
            cur = existing.get(item.point_id)
            if (cur and item.payload.get("index_generation") is not None
                    and self._payload_without_timestamp(cur.payload) != self._payload_without_timestamp(item.payload)):
                self._fail_items([item], "vector_upsert", ValueError("Changed point payload requires a new index generation"),
                                 summary, failed_docs, total, cb)
                continue
            if cur and self._has_index_vectors(cur.vector) and (cur.payload or {}).get("embedding_hash") == item.embedding_hash:
                try:
                    if self._payload_without_timestamp(cur.payload) != self._payload_without_timestamp(item.payload):
                        self._replace_payload(item.point_id, item.payload)
                        summary["updated"] += 1
                    else:
                        summary["unchanged"] += 1
                    keep_by_doc[item.doc_id].add(item.chunk_id)
                    self._mark_chunk_stages_succeeded(item.doc_id, item.chunk_id, "indexed")
                except Exception as exc:
                    self._record_failure(item.doc_id, item.chunk_id, "vector_upsert", exc, summary, failed_docs)
                if cb:
                    cb("completed", item.index, total, item.chunk_id)
                reused.append((item.doc_id, item.chunk_id))
                continue
            try:
                if self.checkpoint_store:
                    item.checkpoint = self.checkpoint_store.get(item.doc_id, item.chunk_id, item.embedding_hash)
                pending.append(item)
            except Exception as exc:
                self._fail_items([item], "embedding", exc, summary, failed_docs, total, cb)
        if self.checkpoint_store and reused:
            self.checkpoint_store.delete_many(reused)
        return pending

    def _write_points_resilient(self, points: list[Any]) -> dict[str, Exception]:
        failures: dict[str, Exception] = {}
        while points:
            try:
                self._write_points(points)
                break
            except Exception as exc:
                rejected = _invalid_input_indices(exc, "points", len(points))
                if not rejected:
                    logger.warning("Qdrant write batch failed size=%d: %s", len(points), _failure_reason(exc, "vector_upsert"))
                    failures.update((str(p.id), exc) for p in points)
                    break
                failures.update((str(points[i].id), exc) for i in rejected)
                points = [p for i, p in enumerate(points) if i not in rejected]
        return failures

    def _point_struct(self, item: _PreparedChunk, result: dict):
        from qdrant_client import models
        vector: Any = result["vector"]
        if self.hybrid:
            sparse = result.get("sparse")
            if sparse is None:
                raise ValueError("Hybrid indexing requires a sparse vector per chunk")
            vector = {"": vector, _SPARSE_VECTOR_NAME: models.SparseVector(indices=sparse["indices"], values=sparse["values"])}
        return models.PointStruct(id=item.point_id, vector=vector, payload=item.payload)

    def _commit_batch(self, items: list[_PreparedChunk], encoded: dict[str, dict], total: int,
                      summary: dict[str, Any], keep_by_doc: dict[str, set[str]], failed_docs: set[str],
                      cb: Callable | None) -> None:
        rows = [{"doc_id": it.doc_id, "chunk_id": it.chunk_id, "embedding_hash": it.embedding_hash,
                 "vector": res["vector"], "sparse": res.get("sparse")}
                for it in items if (res := encoded.get(it.point_id) or {}).get("vector") is not None and res.get("dirty")]
        ckpt_failed: set[str] = set()
        if self.checkpoint_store and rows:
            try:
                self.checkpoint_store.save_many(rows)
            except Exception as exc:
                fids = {(r["doc_id"], r["chunk_id"]) for r in rows}
                fitems = [it for it in items if (it.doc_id, it.chunk_id) in fids]
                self._fail_items(fitems, "embedding", exc, summary, failed_docs, total, cb)
                ckpt_failed = {it.point_id for it in fitems}
        ready = []
        for it in items:
            if it.point_id in ckpt_failed:
                continue
            res = encoded.get(it.point_id) or {"error": RuntimeError("Embedding result missing")}
            if res.get("error") is not None:
                self._fail_items([it], "embedding", res["error"], summary, failed_docs, total, cb)
            else:
                ready.append((it, res))
        if not ready:
            return
        valid_items, points = [], []
        for it, res in ready:
            try:
                points.append(self._point_struct(it, res))
                valid_items.append((it, res))
            except Exception as exc:
                self._fail_items([it], "vector_upsert", exc, summary, failed_docs, total, cb)
        if not valid_items:
            return
        try:
            self._ensure_collection(len(valid_items[0][1]["vector"]))
        except Exception as exc:
            self._fail_items([it for it, _ in valid_items], "vector_upsert", exc, summary, failed_docs, total, cb)
            return
        failures = self._write_points_resilient(points)
        ok = []
        for (it, _), pt in zip(valid_items, points):
            if (err := failures.get(str(pt.id))) is not None:
                self._record_failure(it.doc_id, it.chunk_id, "vector_upsert", err, summary, failed_docs)
            else:
                self._mark_chunk_stages_succeeded(it.doc_id, it.chunk_id, "indexed")
                keep_by_doc[it.doc_id].add(it.chunk_id)
                summary["indexed"] += 1
                ok.append((it.doc_id, it.chunk_id))
            if cb:
                cb("completed", it.index, total, it.chunk_id)
        if self.checkpoint_store and ok:
            self.checkpoint_store.delete_many(ok)

    def _process_batches(self, chunks: list, batch_size: int, total: int, summary: dict[str, Any],
                         keep_by_doc: dict[str, set[str]], failed_docs: set[str], reconcile_doc_ids: set[str],
                         cb: Callable | None, cache: _EncodingReuseCache, executor: ThreadPoolExecutor | None) -> None:
        batches = ([(i + 1, chunks[i]) for i in range(s, min(s + batch_size, len(chunks)))]
                   for s in range(0, len(chunks), batch_size))
        if executor is None:
            for batch in batches:
                items = self._prepare_batch(batch, total, summary, keep_by_doc, failed_docs, cb, cache)
                self._commit_batch(items, self._encode_batch(items, cache), total, summary, keep_by_doc, failed_docs, cb)
        elif (cur_raw := next(batches, None)) is not None:
            cur = self._prepare_batch(cur_raw, total, summary, keep_by_doc, failed_docs, cb, cache)
            fut = executor.submit(self._encode_batch, cur, cache)
            while True:
                nxt_raw = next(batches, None)
                nxt = nxt_fut = None
                if nxt_raw is not None:
                    nxt = self._prepare_batch(nxt_raw, total, summary, keep_by_doc, failed_docs, cb, cache)
                    nxt_fut = executor.submit(self._encode_batch, nxt, cache)
                try:
                    encoded = fut.result()
                except Exception as exc:
                    encoded = {it.point_id: {"error": exc, "dirty": False} for it in cur}
                self._commit_batch(cur, encoded, total, summary, keep_by_doc, failed_docs, cb)
                if nxt_raw is None:
                    break
                cur, fut = nxt, nxt_fut
        for doc_id in reconcile_doc_ids - failed_docs:
            try:
                summary["deleted"] += self._reconcile(doc_id, keep_by_doc.get(doc_id, set()))
            except Exception as exc:
                reason = _failure_reason(exc, "vector_upsert")
                summary["failed"] += 1
                summary["errors"].append({"doc_id": doc_id, "chunk_id": "__reconcile__", "stage": "vector_upsert", "reason": reason})
                if self.state_store:
                    self.state_store.record_failure(doc_id, "__reconcile__", "vector_upsert", reason, type(exc).__name__)

    def upsert(self, chunks: list, *, batch_size: int = 32, stage_parallel: bool = True,
               reconcile: bool = True, document_ids: set[str] | None = None,
               progress_callback: Callable[[str, int, int, str], None] | None = None) -> dict[str, Any]:
        """Batch-embed and upsert chunks, overlapping encoding with Qdrant writes."""
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        gens: dict[str, str | None] = {}
        for chunk in chunks:
            doc_id, gen = chunk.metadata["doc_id"], chunk.metadata.get("index_generation")
            if gen is not None and (not isinstance(gen, str) or not gen.strip()):
                raise ValueError(f"Invalid index generation for {doc_id}")
            if gens.setdefault(doc_id, gen) != gen:
                raise ValueError(f"Multiple index generations for {doc_id}")
        summary: dict[str, Any] = {"indexed": 0, "unchanged": 0, "updated": 0, "skipped": 0, "failed": 0, "deleted": 0, "errors": []}
        keep_by_doc: dict[str, set[str]] = {}
        failed_docs: set[str] = set()
        total, cache = len(chunks), self._encoding_reuse_cache(chunks)
        reconcile_docs = ({d for d in ((document_ids or set()) | set(gens)) if gens.get(d) is None}
                          if reconcile and not getattr(self.state_store, "uses_postgres", False) else set())
        args = (chunks, batch_size, total, summary, keep_by_doc, failed_docs, reconcile_docs, progress_callback, cache)
        if stage_parallel and total > batch_size:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="qy-rag-embed") as executor:
                self._process_batches(*args, executor)
        else:
            self._process_batches(*args, None)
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
            if not client.collection_exists(self.collection):
                raise RuntimeError(f"Qdrant collection {self.collection} is not indexed")
            self._validate_sparse_idf_schema(
                client,
                missing_msg=("Qdrant collection has no BM25 sparse vector schema. "
                             "Run scripts/index_chunks.py --full-reindex before starting hybrid retrieval."),
                invalid_modifier_msg=("Qdrant collection has an incompatible BM25 sparse vector config. "
                                      "Run scripts/index_chunks.py --full-reindex before starting hybrid retrieval."),
            )
        embedding = self.embedding or BgeM3Embedder(self.embedding_path, device=self.device).embeddings
        return _NativeQdrantVectorStore(
            client=client, collection_name=self.collection, embeddings=RequestCachedEmbeddings(embedding),
            retrieval_mode="hybrid" if self.hybrid else "dense",
            sparse_embedding=self._sparse_encoder() if self.hybrid else None,
        )

    def _validate_sparse_idf_schema(self, client, *, missing_msg: str, invalid_modifier_msg: str) -> None:
        from qdrant_client import models
        sparse_cfg = (client.get_collection(self.collection).config.params.sparse_vectors or {}).get(_SPARSE_VECTOR_NAME)
        if sparse_cfg is None:
            raise RuntimeError(missing_msg)
        if getattr(sparse_cfg, "modifier", None) != models.Modifier.IDF:
            raise RuntimeError(invalid_modifier_msg)

    def _sparse_encoder(self):
        from langchain_qdrant import FastEmbedSparse
        return FastEmbedSparse(model_name="Qdrant/bm25")


class _NativeQdrantVectorStore:
    """基于官方 qdrant-client 的轻量检索适配器，替代 langchain_qdrant.QdrantVectorStore。"""

    def __init__(self, *, client, collection_name: str, embeddings, retrieval_mode: str = "dense", sparse_embedding=None):
        self.client, self.collection_name = client, collection_name
        self.embeddings = self.embedding = embeddings
        self.retrieval_mode, self.sparse_embedding = retrieval_mode, sparse_embedding

    def similarity_search_with_score(self, query: str, k: int = 4, filter=None) -> list[tuple[Any, float]]:
        from langchain_core.documents import Document
        if self.retrieval_mode != "dense":
            raise RuntimeError("Hybrid queries must use EvidenceRetriever weighted fusion")
        resp = self.client.query_points(collection_name=self.collection_name, query=self.embeddings.embed_query(query),
                                        query_filter=filter, limit=k, with_payload=True)
        out: list[tuple[Any, float]] = []
        for pt in resp.points:
            payload = pt.payload or {}
            meta = payload.get("metadata")
            if not isinstance(meta, dict):
                meta = {k_: v for k_, v in payload.items() if k_ not in {"page_content", "content"}}
            content = payload.get("page_content")
            if content is None:
                content = payload.get("content", "")
            out.append((Document(page_content=str(content), metadata={**meta, "_id": pt.id}), float(pt.score)))
        return out
