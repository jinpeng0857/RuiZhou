"""Retrieve diverse child evidence windows while retaining complete parent records."""
from dataclasses import dataclass
from contextlib import nullcontext
import json
from pathlib import Path
import re
from collections.abc import Mapping
from typing import Any

from qy_rag.retrieval.active_releases import (
    IndexScope, IndexScopeValue, active_release_filter, index_generation_condition,
    index_scope_rows, load_active_index_scopes,
)
from qy_rag.retrieval.model_matching import (
    apply_model_score_weights,
    ensure_multi_model_coverage,
    filter_conflicting_model_candidates,
)
from qy_rag.schemas.retrieval import (
    DEFAULT_LAMBDA_MULT, DEFAULT_TOP_K, RetrievalParameters,
)
from qy_rag.schemas.retrieval import select_image_bindings
from qy_rag.storage.asset_manifest import load_document_assets


_ParentKey = tuple[str | None, str | None, str | None, str, str | int]
_MAX_CANDIDATE_SEARCHES = 4
DEFAULT_DENSE_TOP_K = 20
DEFAULT_SPARSE_TOP_K = 20
DEFAULT_DENSE_WEIGHT = 0.7
DEFAULT_SPARSE_WEIGHT = 0.3
DEFAULT_RRF_K = 60
DEFAULT_RERANK_MIN_SCORE = 0.45
DEFAULT_RERANK_REL_RATIO = 0.5
DEFAULT_RERANK_REJECT_SCORE = 0.05
_DUPLICATE_CANDIDATE_FIELDS = (
    "page_numbers", "source_unit_ids", "page_equivalence_groups", "duplicate_sources",
)
_VISUAL_INTENT_RE = re.compile(
    r"(原图|爆炸图|装配图|电路图|原理图|接线图|示意图|工艺图|尺寸图|结构图|平台图|图号|图签|图上|图纸|看图|调取.*图|提供.*图|图片|配图)"
)


def _is_visual_candidate(candidate: "_Candidate") -> bool:
    metadata = candidate.document.metadata
    if metadata.get("image_bindings") or metadata.get("asset_ref") or metadata.get("figure_ids"):
        return True
    name = " ".join(
        str(metadata.get(k) or "")
        for k in ("source_pdf_name", "title", "source_path", "source")
    )
    return any(tok in name for tok in ("爆炸图", "装配图", "电路图", "原理图", "接线图", "平台图"))


def _ensure_visual_doc_coverage(
    question: str,
    reranked: list["_Candidate"],
    selected: list["_Candidate"],
    *,
    limit: int,
    min_score: float,
    min_visual: int = 2,
) -> list["_Candidate"]:
    """当问题含图纸/原图意图但当前窗口全被纯文本工单占满时，从重排候选中保底保留最多 min_visual 条图纸候选。"""
    if not _VISUAL_INTENT_RE.search(question or "") or not reranked or not selected or limit <= 0:
        return selected
    if any(_is_visual_candidate(c) for c in selected):
        return selected
    selected_ids = {id(c) for c in selected}
    visuals = [
        c for c in reranked
        if id(c) not in selected_ids and c.score >= min_score and _is_visual_candidate(c)
    ][:min_visual]
    if not visuals:
        return selected
    result = list(selected)
    for item in visuals:
        if len(result) < limit:
            result.append(item)
        elif len(result) > 1:
            replace_idx = next(
                (i for i in range(len(result) - 1, 0, -1) if not _is_visual_candidate(result[i])),
                None,
            )
            if replace_idx is not None:
                result[replace_idx] = item
    return result


def _weighted_rrf_fuse(
    dense_matches: list[tuple[Any, float]],
    sparse_matches: list[tuple[Any, float]],
    *,
    dense_weight: float = DEFAULT_DENSE_WEIGHT,
    sparse_weight: float = DEFAULT_SPARSE_WEIGHT,
    rrf_k: int = DEFAULT_RRF_K,
) -> list[tuple[Any, float]]:
    """按加权 RRF（默认 0.7 dense + 0.3 sparse）融合两路召回结果。"""
    scores: dict[str, float] = {}
    docs: dict[str, Any] = {}
    for matches, weight in ((dense_matches, dense_weight), (sparse_matches, sparse_weight)):
        for rank, (document, _raw_score) in enumerate(matches, start=1):
            key = str(document.metadata.get("chunk_id") or document.metadata.get("_id") or id(document))
            docs.setdefault(key, document)
            scores[key] = scores.get(key, 0.0) + weight / (rrf_k + rank)
    return [(docs[key], score) for key, score in sorted(scores.items(), key=lambda item: item[1], reverse=True)]


@dataclass(frozen=True)
class EvidenceWindow:
    """A matched child chunk plus nearby sibling chunks and per-child provenance."""

    page_content: str
    metadata: dict[str, Any]


@dataclass(frozen=True)
class _Candidate:
    document: Any
    score: float


@dataclass(frozen=True)
class _Child:
    page_content: str
    metadata: dict[str, Any]


class _LocalJsonDocStore:
    """原生本地 JSON 父文档存储。"""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path_for_key(self, key: str) -> Path:
        target = (self.root / key).resolve()
        if not target.is_relative_to(self.root):
            raise ValueError(f"Invalid parent store key: {key!r}")
        return target

    def mset(self, key_value_pairs: list[tuple[str, Any]]) -> None:
        for key, doc in key_value_pairs:
            target = self._path_for_key(key)
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "page_content": doc.page_content,
                "metadata": doc.metadata,
            }
            target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def mget(self, keys: list[str]) -> list[Any]:
        from langchain_core.documents import Document

        results: list[Any] = []
        for key in keys:
            target = self._path_for_key(key)
            if not target.is_file():
                results.append(None)
                continue
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and "kwargs" in raw and isinstance(raw["kwargs"], dict):
                raw = raw["kwargs"]
            results.append(Document(
                page_content=raw.get("page_content", ""),
                metadata=raw.get("metadata") or {},
            ))
        return results


def parent_docstore(path: str | Path):
    """Create the persistent store used to retain complete parent documents."""
    return _LocalJsonDocStore(Path(path))


def save_parents(parents: list, path: str | Path) -> None:
    """Persist complete parent documents independently from retrieval windows."""
    store = parent_docstore(path)
    store.mset([(_parent_store_key(parent.metadata["parent_id"],
                                  parent.metadata.get("index_generation")), parent)
                for parent in parents])


def _parent_store_key(parent_id: str, generation: str | None) -> str:
    return f"generation-{generation}/{parent_id}" if generation else parent_id


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = sum(value * value for value in left) ** 0.5
    right_norm = sum(value * value for value in right) ** 0.5
    return dot / (left_norm * right_norm) if left_norm and right_norm else 0.0


def _embedding_backend(vectorstore):
    backend = getattr(vectorstore, "embeddings", None)
    if backend is None:
        backend = getattr(vectorstore, "embedding", None)
    if backend is None:
        raise TypeError("Vector store must expose its embedding backend for MMR selection")
    return backend


def _parent_key(document: Any) -> _ParentKey:
    metadata = document.metadata
    scope = (metadata.get("doc_id"), metadata.get("release_id"), metadata.get("index_generation"))
    parent_id = metadata.get("parent_id")
    if parent_id:
        return (*scope, "parent", parent_id)
    return (*scope, "chunk", metadata.get("chunk_id") or id(document))


def _group_candidates(matches: list[tuple[Any, float]]) -> list[_Candidate]:
    best_by_parent: dict[_ParentKey, _Candidate] = {}
    for document, raw_score in matches:
        candidate = _Candidate(document, float(raw_score))
        key = _parent_key(document)
        if key not in best_by_parent or candidate.score > best_by_parent[key].score:
            best_by_parent[key] = candidate

    selected: list[_Candidate] = []
    duplicate_groups: dict[tuple[str | None, str | None, str | None, str], int] = {}
    for candidate in best_by_parent.values():
        metadata = candidate.document.metadata
        duplicate_group_id = metadata.get("duplicate_group_id")
        if not duplicate_group_id:
            selected.append(candidate)
            continue
        key = (metadata.get("doc_id"), metadata.get("release_id"), metadata.get("index_generation"), duplicate_group_id)
        selected_index = duplicate_groups.get(key)
        if selected_index is None:
            duplicate_groups[key] = len(selected)
            selected.append(candidate)
        elif candidate.score > selected[selected_index].score:
            previous = selected[selected_index]
            _merge_duplicate_candidate_metadata(candidate, previous)
            selected[selected_index] = candidate
        else:
            _merge_duplicate_candidate_metadata(selected[selected_index], candidate)
    return selected


def _merge_duplicate_candidate_metadata(winner: _Candidate, duplicate: _Candidate) -> None:
    winner_metadata = winner.document.metadata
    duplicate_metadata = duplicate.document.metadata
    for field in _DUPLICATE_CANDIDATE_FIELDS:
        values = winner_metadata.get(field, []) + duplicate_metadata.get(field, [])
        if field == "page_numbers":
            values = sorted(set(values))
        elif field == "duplicate_sources":
            values = _ordered_unique(values)
            values.sort(key=lambda source: (source.get("page_numbers", []),
                                            source.get("chunk_id", "")))
        elif values:
            values = _ordered_unique(values)
        if values:
            winner_metadata[field] = values


def _extract_dense_vector(raw_vector: Any, vector_name: str = "") -> list[float] | None:
    """Extract the dense float vector from a Qdrant point vector payload."""
    if isinstance(raw_vector, (list, tuple)) and raw_vector:
        return [float(value) for value in raw_vector]
    if isinstance(raw_vector, Mapping):
        named = raw_vector.get(vector_name)
        if isinstance(named, (list, tuple)) and named:
            return [float(value) for value in named]
        dense_candidates = [
            value for key, value in raw_vector.items()
            if key != "langchain-sparse" and isinstance(value, (list, tuple)) and value
        ]
        if len(dense_candidates) == 1:
            return [float(value) for value in dense_candidates[0]]
    return None


def _mmr_select(candidates: list[_Candidate], embeddings,
                k: int, lambda_mult: float,
                document_vectors: list[list[float]] | None = None) -> list[_Candidate]:
    """以检索融合分数衡量相关性，以文本向量衡量候选冗余。"""
    if not candidates:
        return []
    if document_vectors is None:
        document_vectors = embeddings.embed_documents(
            [candidate.document.page_content for candidate in candidates])
    minimum_score = min(candidate.score for candidate in candidates)
    score_range = max(candidate.score for candidate in candidates) - minimum_score
    relevance_scores = [
        (candidate.score - minimum_score) / score_range if score_range else 1.0
        for candidate in candidates
    ]
    selected: list[int] = []
    remaining = set(range(len(candidates)))
    while remaining and len(selected) < k:
        def mmr_score(index: int) -> tuple[float, float]:
            redundancy = max((_cosine(document_vectors[index], document_vectors[item])
                              for item in selected), default=0.0)
            return (lambda_mult * relevance_scores[index] - (1 - lambda_mult) * redundancy,
                    candidates[index].score)

        winner = max(remaining, key=mmr_score)
        selected.append(winner)
        remaining.remove(winner)
    return [candidates[index] for index in selected]


def _source_record(metadata: dict[str, Any]) -> dict[str, Any]:
    fields = ("chunk_id", "chunk_index", "parent_id", "doc_id", "release_id", "index_generation", "source", "source_path", "page_numbers",
              "source_refs", "source_spans", "source_table_ids", "table_id",
              "cell_provenance", "table_row_indices", "table_part_index", "row_image_refs",
              "block_ids", "cell_ids", "figure_ids", "asset_ref", "bboxes",
              "source_unit_ids", "heading_path", "figure_title", "source_pdf_name",
              "element_type", "image_text", "duplicate_group_id", "duplicate_sources",
              "page_equivalence_groups", "image_bindings")
    return {key: metadata[key] for key in fields if key in metadata}


def _ordered_unique(values: list[Any]) -> list[Any]:
    result = []
    seen = set()
    for value in values:
        marker = repr(value)
        if marker not in seen:
            seen.add(marker)
            result.append(value)
    return result


def quoteable_sources(matched: dict, sources: list[dict]) -> list[dict]:
    """选择命中来源及同文档、同发布、同代次且同页（或同合并表格父块）的可引用邻块。"""
    identity = ("doc_id", "release_id", "index_generation")
    is_table_parent = matched.get("element_type") == "table" and bool(matched.get("parent_id"))
    return [source for source in sources
            if all(source.get(key) == matched.get(key) for key in identity)
            and (source.get("chunk_id") == matched.get("chunk_id")
                 or (is_table_parent and source.get("parent_id") == matched.get("parent_id"))
                 or bool(matched.get("page_numbers"))
                 and source.get("page_numbers") == matched.get("page_numbers"))]


def image_matches_source(image: Any, source: dict) -> bool:
    """以正式关系或已有显式同页来源验证图片归属，允许明确的跨页绑定。"""
    if source.get("chunk_id") not in (getattr(image, "source_chunk_ids", []) or []):
        return False
    return any(binding.asset_ref == image.asset_ref and binding.page_no == image.page_no
               and (binding.figure_id is None or binding.figure_id == image.figure_id
                    or binding.figure_id in (getattr(image, "related_figure_ids", []) or []))
               for binding in select_image_bindings(source))



def _asset_ids(asset: dict) -> set:
    return {asset.get("element_id"), asset.get("figure_id"), asset.get("cell_id"),
            *(asset.get("related_figure_ids") or []), *(asset.get("related_element_ids") or [])}


def _image_metadata(source: dict, asset: dict) -> dict:
    reference = asset["asset_ref"]
    image = {"doc_id": source["doc_id"], "figure_id": asset.get("figure_id"),
             "asset_id": asset.get("element_id") or asset.get("figure_id") or asset.get("cell_id"),
             "figure_title": asset.get("figure_title"), "page_no": asset.get("page_no"),
             "asset_ref": reference, "enhanced_ref": asset.get("enhanced_ref"),
             "display_ref": asset.get("enhanced_ref") or reference,
             "heading_path": list(source.get("heading_path") or []),
             "source_chunk_ids": [source["chunk_id"]]}
    for field in ("source_pdf_name", "source_pdf_sha256", "render_method", "image_text", "bbox",
                  "related_figure_ids", "related_element_ids"):
        if asset.get(field):
            image[field] = asset[field]
    return image


def _linked_images(source: dict, data_dir: Path | None, *, assets: list[dict] | None = None) -> list[dict]:
    """按来源关系返回全部有效资产；有绑定但资产失效时显式报错。"""
    if data_dir is None:
        if select_image_bindings(source):
            raise ValueError("Bound images require data_dir")
        return []
    if not all(source.get(key) for key in ("doc_id", "chunk_id", "release_id")):
        raise ValueError("Image lookup requires document, chunk and release identity")
    if assets is None:
        assets = load_document_assets(data_dir, source["doc_id"],
                                      index_generation=source.get("index_generation"),
                                      release_id=source["release_id"])
    if "image_bindings" not in source:
        if any(source.get(key) for key in ("figure_ids", "asset_ref", "cell_ids")):
            raise ValueError("Image bindings are missing; rebuild chunk and index artifacts")
        return []
    selected = []
    for binding in select_image_bindings(source):
        matches = [asset for asset in assets
                   if asset["asset_ref"] == binding.asset_ref and asset.get("page_no") == binding.page_no
                   and (binding.figure_id is None or binding.figure_id in _asset_ids(asset))]
        if not matches:
            raise ValueError("Bound image asset is missing or has conflicting provenance")
        selected.extend(matches)
    images = {}
    for asset in selected:
        digest = asset.get("source_pdf_sha256")
        if digest not in (None, source["release_id"]) or (
                asset.get("render_method") == "pymupdf_page" and digest != source["release_id"]):
            raise ValueError("Bound image PDF release differs from the cited source")
        key = (asset["asset_ref"], asset.get("element_id") or asset.get("figure_id") or asset.get("cell_id"))
        images.setdefault(key, _image_metadata(source, asset))
    collected = list(images.values())
    pages_with_local_images = {
        (image.get("doc_id"), image.get("page_no"))
        for image in collected
        if image.get("render_method") != "pymupdf_page"
    }
    if not pages_with_local_images:
        return collected
    return [
        image for image in collected
        if not (
            image.get("render_method") == "pymupdf_page"
            and (image.get("doc_id"), image.get("page_no")) in pages_with_local_images
        )
    ]


def collect_source_images(sources: list[dict], data_dir: Path | None) -> list[dict]:
    """每个文档发布只读取一次资产清单，按来源顺序去重并保留来源块列表。"""
    if data_dir is None:
        if any(select_image_bindings(source) for source in sources):
            raise ValueError("Bound images require data_dir")
        return []
    assets_by_scope = {}
    images = {}
    for source in sources:
        scope = (source["doc_id"], source["release_id"], source.get("index_generation"))
        if scope not in assets_by_scope:
            assets_by_scope[scope] = load_document_assets(
                data_dir, scope[0], release_id=scope[1], index_generation=scope[2])
        for image in _linked_images(source, data_dir, assets=assets_by_scope[scope]):
            key = (scope, image["asset_ref"], image.get("asset_id"))
            if key in images:
                ids = images[key]["source_chunk_ids"]
                ids.extend(value for value in image["source_chunk_ids"] if value not in ids)
            else:
                images[key] = image
    collected = list(images.values())
    pages_with_local_images = {
        (image.get("doc_id"), image.get("page_no"))
        for image in collected
        if image.get("render_method") != "pymupdf_page"
    }
    if not pages_with_local_images:
        return collected
    return [
        image for image in collected
        if not (
            image.get("render_method") == "pymupdf_page"
            and (image.get("doc_id"), image.get("page_no")) in pages_with_local_images
        )
    ]


_MAX_TABLE_PARENT_CHILDREN = 20


def _window_filter(hit: Any, radius: int, *, expand_full_parent: bool = False):
    from qdrant_client import models

    metadata = hit.metadata
    center = metadata["chunk_index"]
    release_id = metadata.get("release_id")
    conditions = [
        *(models.FieldCondition(key=key, match=models.MatchValue(value=metadata[key]))
          for key in ("doc_id", "parent_id")),
        (models.IsEmptyCondition(is_empty=models.PayloadField(key="release_id"))
         if release_id is None
         else models.FieldCondition(key="release_id", match=models.MatchValue(value=release_id))),
        index_generation_condition(metadata.get("index_generation")),
    ]
    if not expand_full_parent:
        conditions.append(models.FieldCondition(key="chunk_index", range=models.Range(
            gte=max(0, center - radius), lte=center + radius)))
    return models.Filter(must=conditions)


class EvidenceRetriever:
    """Expand child candidates, deduplicate parents, apply MMR, and return evidence windows."""

    def __init__(self, vectorstore, *, docstore, k: int = DEFAULT_TOP_K,
                 candidate_k: int | None = None, window_radius: int = 1,
                 lambda_mult: float = DEFAULT_LAMBDA_MULT,
                 data_dir: str | Path | None = None,
                 active_release_ids: Mapping[str, IndexScopeValue] | None = None,
                 database_url: str | None = None,
                 reranker: Any = None,
                 dense_top_k: int = DEFAULT_DENSE_TOP_K,
                 sparse_top_k: int = DEFAULT_SPARSE_TOP_K,
                 dense_weight: float = DEFAULT_DENSE_WEIGHT,
                 sparse_weight: float = DEFAULT_SPARSE_WEIGHT,
                 min_rerank_score: float = DEFAULT_RERANK_MIN_SCORE,
                 rerank_relative_ratio: float = DEFAULT_RERANK_REL_RATIO,
                 min_rerank_reject_score: float = DEFAULT_RERANK_REJECT_SCORE):
        parameters = RetrievalParameters(
            top_k=k,
            candidate_k=candidate_k,
            window_radius=window_radius,
            lambda_mult=lambda_mult,
        )
        self.vectorstore = vectorstore
        self.docstore = docstore
        self.database_url = database_url
        self.k = parameters.top_k
        self.candidate_k = parameters.effective_candidate_k
        self.window_radius = parameters.window_radius
        self.lambda_mult = parameters.lambda_mult
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.reranker = reranker
        self.dense_top_k = dense_top_k
        self.sparse_top_k = sparse_top_k
        self.dense_weight = dense_weight
        self.sparse_weight = sparse_weight
        self.min_rerank_score = min_rerank_score
        self.rerank_relative_ratio = rerank_relative_ratio
        self.min_rerank_reject_score = min_rerank_reject_score
        self._sparse_coverage_checked: set[tuple[IndexScope, ...]] = set()
        if active_release_ids is None or any(
                not doc_id or not release_id
                for doc_id, release_id in active_release_ids.items()):
            raise ValueError("Active PDF release IDs are required for retrieval")
        self.active_release_scopes = index_scope_rows(active_release_ids)

    def get_parent(self, parent_id: str):
        """Load the complete stored parent on demand; normal retrieval returns windows."""
        if self.docstore is None:
            return None
        generations = [scope[2] if len(scope) == 3 else None for scope in self.active_release_scopes]
        keys = [_parent_store_key(parent_id, generation) for generation in dict.fromkeys(generations)]
        parents = [parent for parent in self.docstore.mget(keys) if parent is not None]
        if len(parents) > 1:
            raise ValueError(f"Ambiguous parent ID across active index generations: {parent_id}")
        return parents[0] if parents else None

    def _query_release_scopes(self,
                              active_release_ids: Mapping[str, IndexScopeValue] | None
                              ) -> list[IndexScope]:
        scopes = (index_scope_rows(active_release_ids)
                  if active_release_ids is not None else self.active_release_scopes)
        if not scopes:
            raise ValueError("Active PDF release IDs are required for retrieval")
        return scopes

    def _hybrid_rrf_matches(self, question: str, active_filter) -> list[tuple[Any, float]] | None:
        """在 Qdrant hybrid 模式下分别检索 dense top-K 与 sparse top-K，再按加权 RRF 融合。"""
        retrieval_mode = getattr(self.vectorstore, "retrieval_mode", None)
        if getattr(retrieval_mode, "value", retrieval_mode) != "hybrid":
            return None
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        embeddings = _embedding_backend(self.vectorstore)
        sparse_embedding = getattr(self.vectorstore, "sparse_embedding", None)
        if not (collection and callable(getattr(client, "query_points", None))
                and embeddings is not None and sparse_embedding is not None):
            return None
        from qdrant_client import models

        dense_vec = embeddings.embed_query(question)
        sparse_vec = sparse_embedding.embed_query(question)
        dense_using = getattr(self.vectorstore, "vector_name", "") or None
        sparse_using = getattr(self.vectorstore, "sparse_vector_name", "langchain-sparse")
        sparse_query = models.SparseVector(
            indices=list(sparse_vec.indices), values=list(sparse_vec.values),
        )
        if callable(getattr(client, "query_batch_points", None)):
            batch_res = client.query_batch_points(
                collection_name=collection,
                requests=[
                    models.QueryRequest(
                        query=dense_vec,
                        using=dense_using,
                        filter=active_filter,
                        limit=self.dense_top_k,
                        with_payload=True,
                    ),
                    models.QueryRequest(
                        query=sparse_query,
                        using=sparse_using,
                        filter=active_filter,
                        limit=self.sparse_top_k,
                        with_payload=True,
                    ),
                ],
            )
            dense_res = batch_res[0].points
            sparse_res = batch_res[1].points
        else:
            dense_res = client.query_points(
                collection_name=collection, query=dense_vec,
                using=dense_using,
                query_filter=active_filter, limit=self.dense_top_k, with_payload=True,
            ).points
            sparse_res = client.query_points(
                collection_name=collection,
                query=sparse_query,
                using=sparse_using,
                query_filter=active_filter, limit=self.sparse_top_k, with_payload=True,
            ).points
        to_matches = lambda pts: [(self._point_child(p), float(p.score)) for p in pts]
        return _weighted_rrf_fuse(
            to_matches(dense_res), to_matches(sparse_res),
            dense_weight=self.dense_weight, sparse_weight=self.sparse_weight,
        )

    def _candidates(self, question: str,
                    release_scopes: list[IndexScope]) -> list[_Candidate]:
        self._validate_sparse_coverage(release_scopes)
        active_filter = active_release_filter(
            release_scopes, exclude_element_types=("image",))
        hybrid_matches = self._hybrid_rrf_matches(question, active_filter)
        if hybrid_matches is not None:
            text_matches = [
                (document, score) for document, score in hybrid_matches
                if document.metadata.get("element_type") != "image"
            ]
            return _group_candidates(text_matches)
        requested_k = self.candidate_k
        for _ in range(_MAX_CANDIDATE_SEARCHES):
            matches = self.vectorstore.similarity_search_with_score(
                question, k=requested_k, filter=active_filter)
            text_matches = [
                (document, score) for document, score in matches
                if document.metadata.get("element_type") != "image"
            ]
            candidates = _group_candidates(text_matches)
            if len(candidates) >= self.k or len(matches) < requested_k:
                return candidates
            requested_k *= 2
        return candidates

    def _validate_sparse_coverage(self,
                                  release_scopes: list[IndexScope]) -> None:
        """只核对本次活动发布范围内的 BM25 向量覆盖情况。"""
        retrieval_mode = getattr(self.vectorstore, "retrieval_mode", None)
        if getattr(retrieval_mode, "value", retrieval_mode) != "hybrid":
            return
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        count = getattr(client, "count", None)
        if not collection or not callable(count):
            return
        scope_key = tuple(sorted(release_scopes))
        if scope_key in self._sparse_coverage_checked:
            return

        active_filter = active_release_filter(release_scopes)
        active_sparse_filter = active_release_filter(
            release_scopes, require_sparse_vector=True)
        active_points = count(
            collection_name=collection, count_filter=active_filter, exact=True).count
        sparse_points = count(
            collection_name=collection, count_filter=active_sparse_filter, exact=True).count
        if sparse_points != active_points:
            raise RuntimeError(
                "Active PDF releases have incomplete BM25 vectors. "
                "Run scripts/index_chunks.py --full-reindex before starting hybrid retrieval."
            )
        self._sparse_coverage_checked.add(scope_key)

    def _window_children(self, hit: Any) -> list[_Child]:
        metadata = hit.metadata
        parent_id, center = metadata.get("parent_id"), metadata.get("chunk_index")
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        matched = _Child(hit.page_content, dict(metadata))
        if (client is None or collection is None or not parent_id or not metadata.get("doc_id")
                or type(center) is not int or not metadata.get("chunk_id")):
            return [matched]
        expand_full_parent = metadata.get("element_type") == "table"
        scroll_limit = (
            _MAX_TABLE_PARENT_CHILDREN if expand_full_parent
            else 2 * self.window_radius + 1
        )
        points, _ = client.scroll(
            collection_name=collection,
            scroll_filter=_window_filter(hit, self.window_radius, expand_full_parent=expand_full_parent),
            limit=scroll_limit, with_payload=True, with_vectors=False)
        parent_key = _parent_key(hit)
        children = {metadata["chunk_id"]: matched}
        for point in points:
            child = self._point_child(point)
            index = child.metadata.get("chunk_index")
            chunk_id = child.metadata.get("chunk_id")
            if (_parent_key(child) == parent_key and chunk_id and type(index) is int
                    and (expand_full_parent or abs(center - index) <= self.window_radius)):
                children.setdefault(chunk_id, child)
        return sorted(children.values(), key=lambda child: child.metadata["chunk_index"])

    @staticmethod
    def _point_child(point) -> _Child:
        payload = dict(point.payload or {})
        metadata = dict(payload.get("metadata") or {})
        if getattr(point, "id", None) is not None:
            metadata["_id"] = point.id
        for key in ("parent_id", "chunk_id", "chunk_index", "doc_id", "release_id", "index_generation", "page_numbers", "bboxes"):
            if key not in metadata and key in payload:
                metadata[key] = payload[key]
        content = payload.get("page_content") or payload.get("content") or ""
        return _Child(str(content), metadata)

    def _batch_window_children(self, hits: list[Any]) -> dict[int, list[_Child]]:
        """将多个命中块的邻居块查询合并为单次 Qdrant scroll，消除 N+1 RPC。"""
        result: dict[int, list[_Child]] = {}
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        query_items: list[tuple[int, Any, _ParentKey, int, bool, Any]] = []
        total_limit = 0
        for idx, hit in enumerate(hits):
            metadata = hit.metadata
            parent_id, center = metadata.get("parent_id"), metadata.get("chunk_index")
            matched = _Child(hit.page_content, dict(metadata))
            if (client is None or collection is None or not parent_id or not metadata.get("doc_id")
                    or type(center) is not int or not metadata.get("chunk_id")):
                result[idx] = [matched]
                continue
            expand_full_parent = metadata.get("element_type") == "table"
            limit = _MAX_TABLE_PARENT_CHILDREN if expand_full_parent else 2 * self.window_radius + 1
            total_limit += limit
            query_items.append((
                idx, hit, _parent_key(hit), center, expand_full_parent,
                _window_filter(hit, self.window_radius, expand_full_parent=expand_full_parent),
            ))
        if not query_items:
            return result
        if len(query_items) == 1:
            idx, hit, *_ = query_items[0]
            result[idx] = self._window_children(hit)
            return result

        from qdrant_client import models

        combined_filter = models.Filter(should=[item[5] for item in query_items])
        points, _ = client.scroll(
            collection_name=collection,
            scroll_filter=combined_filter,
            limit=total_limit,
            with_payload=True,
            with_vectors=False,
        )
        points_by_parent: dict[_ParentKey, list[_Child]] = {}
        for point in points:
            child = self._point_child(point)
            points_by_parent.setdefault(_parent_key(child), []).append(child)

        for idx, hit, parent_key, center, expand_full_parent, _flt in query_items:
            metadata = hit.metadata
            children = {metadata["chunk_id"]: _Child(hit.page_content, dict(metadata))}
            for child in points_by_parent.get(parent_key, ()):
                index = child.metadata.get("chunk_index")
                chunk_id = child.metadata.get("chunk_id")
                if (chunk_id and type(index) is int
                        and (expand_full_parent or abs(center - index) <= self.window_radius)):
                    children.setdefault(chunk_id, child)
            result[idx] = sorted(children.values(), key=lambda child: child.metadata["chunk_index"])
        return result

    def _evidence_window(
        self,
        hit: Any,
        parent_metadata: dict | None = None,
        *,
        preloaded_children: list[_Child] | None = None,
    ) -> EvidenceWindow:
        children = preloaded_children if preloaded_children is not None else self._window_children(hit)
        metadata = dict(hit.metadata)
        matched_source = _source_record(hit.metadata)
        sources = [_source_record(child.metadata) for child in children]
        pages = _ordered_unique([page for source in sources
                                 for page in source.get("page_numbers", [])])
        selected_sources = quoteable_sources(matched_source, sources)
        if parent_metadata is not None and "image_bindings" in parent_metadata:
            for source in selected_sources:
                source["image_bindings"] = [binding.model_dump(mode="json") for binding in
                    select_image_bindings({**source, "image_bindings": parent_metadata["image_bindings"]})]
            matched_source["image_bindings"] = [binding.model_dump(mode="json") for binding in
                select_image_bindings({**matched_source, "image_bindings": parent_metadata["image_bindings"]})]
        images = collect_source_images(selected_sources, self.data_dir)
        metadata.update(
            quoteable_sources=selected_sources,
            evidence_window=True,
            matched_chunk_id=hit.metadata.get("chunk_id"),
            matched_content=hit.page_content,
            matched_source=matched_source,
            window_chunk_texts=[
                {"chunk_id": child.metadata.get("chunk_id"), "content": child.page_content}
                for child in children if child.page_content
            ],
            window_chunk_ids=[source.get("chunk_id") for source in sources],
            source_chunks=sources,
            page_numbers=pages,
            images=images,
        )
        text = "\n\n".join(child.page_content for child in children if child.page_content)
        return EvidenceWindow(text, metadata)

    def _candidate_vectors(self, candidates: list[_Candidate], embeddings) -> list[list[float]]:
        """Reuse Qdrant stored dense vectors for MMR and encode only missing candidates."""
        if not candidates:
            return []
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        vector_name = getattr(self.vectorstore, "vector_name", "")
        point_ids = [candidate.document.metadata.get("_id") for candidate in candidates]
        vectors_by_id: dict[Any, list[float]] = {}
        unique_ids = list(dict.fromkeys(pid for pid in point_ids if pid is not None))
        if unique_ids and collection and callable(getattr(client, "retrieve", None)):
            records = client.retrieve(
                collection_name=collection, ids=unique_ids,
                with_vectors=True, with_payload=False,
            )
            for record in records:
                dense = _extract_dense_vector(getattr(record, "vector", None), vector_name)
                if dense is not None:
                    vectors_by_id[record.id] = dense

        resolved: list[list[float] | None] = [
            vectors_by_id.get(pid) if pid is not None else None for pid in point_ids
        ]
        missing_indices = [idx for idx, vec in enumerate(resolved) if vec is None]
        if missing_indices:
            missing_vectors = embeddings.embed_documents(
                [candidates[idx].document.page_content for idx in missing_indices]
            )
            for idx, vec in zip(missing_indices, missing_vectors, strict=True):
                resolved[idx] = vec
        return [vec for vec in resolved if vec is not None]

    @staticmethod
    def _parent_request(metadata: dict) -> tuple:
        return (metadata.get("doc_id"), metadata.get("release_id"),
                metadata.get("index_generation"), metadata.get("parent_id"))

    def _parent_metadata(self, candidates: list[_Candidate]) -> dict:
        requests = list(dict.fromkeys(self._parent_request(candidate.document.metadata)
                                      for candidate in candidates
                                      if candidate.document.metadata.get("parent_id")))
        if not requests:
            return {}
        if self.database_url:
            from qy_rag.storage.postgres import load_retrieval_parents
            return load_retrieval_parents(self.database_url, self.vectorstore.collection_name, requests)
        if self.docstore is None:
            return {}
        keys = [_parent_store_key(request[3], request[2]) for request in requests]
        return {request: parent.metadata for request, parent in zip(requests, self.docstore.mget(keys), strict=True)
                if parent is not None}

    def invoke(self, question: str, *,
               active_release_ids: Mapping[str, IndexScopeValue] | None = None) -> list[EvidenceWindow]:
        question = str(question).strip()
        if not question:
            raise ValueError("question is required")
        release_scopes = self._query_release_scopes(active_release_ids)
        embeddings = _embedding_backend(self.vectorstore)
        scope = getattr(embeddings, "request_scope", None)
        with scope() if callable(scope) else nullcontext():
            candidates = self._candidates(question, release_scopes)
            candidates = filter_conflicting_model_candidates(question, candidates)
            if self.reranker is not None and candidates:
                scores = self.reranker.score(question, [c.document.page_content for c in candidates])
                reranked = sorted(
                    (_Candidate(c.document, float(s)) for c, s in zip(candidates, scores, strict=True)),
                    key=lambda item: item.score, reverse=True,
                )
                reranked = apply_model_score_weights(question, reranked, score_cap=1.0)
                top1 = reranked[0].score
                if top1 < self.min_rerank_reject_score:
                    selected = []
                else:
                    cutoff = (
                        max(self.min_rerank_score, top1 * self.rerank_relative_ratio)
                        if top1 >= self.min_rerank_score
                        else top1 * self.rerank_relative_ratio
                    )
                    selected = [reranked[0], *(c for c in reranked[1:self.k] if c.score >= cutoff)]
                    selected = ensure_multi_model_coverage(
                        question,
                        reranked,
                        selected,
                        limit=self.k,
                        min_score=self.min_rerank_reject_score,
                    )
                    selected = _ensure_visual_doc_coverage(
                        question,
                        reranked,
                        selected,
                        limit=self.k,
                        min_score=self.min_rerank_reject_score,
                    )
            else:
                candidates = apply_model_score_weights(question, candidates, score_cap=float("inf"))
                candidate_vectors = self._candidate_vectors(candidates, embeddings)
                selected = _mmr_select(
                    candidates, embeddings, self.k, self.lambda_mult,
                    document_vectors=candidate_vectors,
                )
        parents = self._parent_metadata(selected)
        batch_children = self._batch_window_children([candidate.document for candidate in selected])
        windows = []
        for idx, candidate in enumerate(selected):
            metadata = candidate.document.metadata
            key = self._parent_request(metadata)
            window = self._evidence_window(
                candidate.document, parents.get(key), preloaded_children=batch_children.get(idx),
            )
            window.metadata["retrieval_score"] = candidate.score
            windows.append(window)
        return windows


def make_retriever(vectorstore, *, parent_store_path: str | Path | None = None, k: int = DEFAULT_TOP_K,
                   candidate_k: int | None = None, window_radius: int = 1,
                   lambda_mult: float = DEFAULT_LAMBDA_MULT,
                   data_dir: str | Path | None = None,
                   database_url: str | None = None,
                   active_release_ids: Mapping[str, IndexScopeValue] | None = None,
                   reranker: Any = None,
                   dense_top_k: int = DEFAULT_DENSE_TOP_K,
                   sparse_top_k: int = DEFAULT_SPARSE_TOP_K,
                   dense_weight: float = DEFAULT_DENSE_WEIGHT,
                   sparse_weight: float = DEFAULT_SPARSE_WEIGHT) -> EvidenceRetriever:
    """Build an evidence-window retriever and retain access to full parent documents."""
    parameters = RetrievalParameters(
        top_k=k,
        candidate_k=candidate_k,
        window_radius=window_radius,
        lambda_mult=lambda_mult,
    )
    releases = active_release_ids
    if releases is None:
        releases = load_active_index_scopes(
            data_dir or "data", database_url=database_url,
            collection=getattr(vectorstore, "collection_name", "qy_rag_chunks_v1"),
        )
    store = parent_docstore(parent_store_path) if parent_store_path is not None else None
    return EvidenceRetriever(vectorstore, docstore=store, k=parameters.top_k,
                             candidate_k=parameters.candidate_k,
                             window_radius=parameters.window_radius,
                             lambda_mult=parameters.lambda_mult,
                             data_dir=data_dir, active_release_ids=releases, database_url=database_url,
                             reranker=reranker, dense_top_k=dense_top_k, sparse_top_k=sparse_top_k,
                             dense_weight=dense_weight, sparse_weight=sparse_weight)
