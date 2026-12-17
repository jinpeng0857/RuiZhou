"""Retrieve diverse child evidence windows while retaining complete parent records."""
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
import re
from typing import Any

from qy_rag.retrieval.active_releases import (
    IndexScope, IndexScopeValue, active_release_filter, index_generation_condition,
    index_scope_rows, load_active_index_scopes,
)
from qy_rag.retrieval.model_matching import (
    apply_model_score_weights, ensure_multi_model_coverage, filter_conflicting_model_candidates,
)
from qy_rag.schemas.retrieval import (
    DEFAULT_LAMBDA_MULT, DEFAULT_TOP_K, RetrievalParameters, select_image_bindings,
)
from qy_rag.storage.asset_manifest import load_document_assets

_ParentKey = tuple[str | None, str | None, str | None, str, str | int]
_MAX_CANDIDATE_SEARCHES = 4
_DRAWING_SCROLL_LIMIT = 256
_MAX_TABLE_PARENT_CHILDREN = 20
DEFAULT_DENSE_TOP_K = 20
DEFAULT_SPARSE_TOP_K = 20
DEFAULT_DENSE_WEIGHT = 0.7
DEFAULT_SPARSE_WEIGHT = 0.3
DEFAULT_RRF_K = 60
DEFAULT_RERANK_TOP_N = 18
DEFAULT_RERANK_MIN_SCORE = 0.45
DEFAULT_PER_DOC_CAP = 2

_DUPLICATE_CANDIDATE_FIELDS = ("page_numbers", "source_unit_ids", "page_equivalence_groups", "duplicate_sources")
_MERGE_LIST_FIELDS = ("source_unit_ids", "block_ids", "cell_ids", "figure_ids", "source_spans", "image_bindings")
_SOURCE_RECORD_FIELDS = (
    "chunk_id", "chunk_index", "parent_id", "doc_id", "release_id", "index_generation", "source", "source_path",
    "page_numbers", "source_refs", "source_spans", "source_table_ids", "table_id", "cell_provenance",
    "table_row_indices", "table_part_index", "row_image_refs", "block_ids", "cell_ids", "figure_ids", "asset_ref",
    "bboxes", "source_unit_ids", "heading_path", "figure_title", "source_pdf_name", "element_type", "image_text",
    "duplicate_group_id", "duplicate_sources", "page_equivalence_groups", "image_bindings",
)
_VISUAL_DRAWING_QUERY_RE = re.compile(
    r"(原图|图纸|爆炸图|装配图|电路图|原理图|接线图|示意图|工艺图|尺寸图|结构图|调取.*图|查看.*图|提供.*图|展示.*图)")
_DRAWING_EXT_RE = re.compile(
    r"(?:_(?:jpe?g|png|bmp|webp|tiff?|svg))?(?:\.(?:pdf|jpe?g|png|bmp|webp|tiff?|svg))+$", flags=re.IGNORECASE)
_DRAWING_TARGET_RE = re.compile(
    r"([\u4e00-\u9fffA-Za-z0-9\-_]{2,32}?)(?:原图|图纸|图)(?=[，。、；！？\s,.;!?]|原图|图纸|$)")
_LEADING_REQUEST_VERBS_RE = re.compile(
    r"^(?:请|帮我|麻烦|能否|可以|给我|我要|想要|需要|调取|查看|提供|展示|找出|查找|出示|看一下|看看|获取|显示|关于|的)+")
_DRAWING_NOISE_CHARS_RE = re.compile(r"[\s_\-—·•()（）\[\]【】《》<>:：,，.。/\\]+")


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


def is_visual_drawing_query(question: str) -> bool:
    """判断用户是否明确要求查看图纸或原图。"""
    return bool(question and _VISUAL_DRAWING_QUERY_RE.search(question))


def normalize_drawing_name(name: str | None) -> str:
    """将文件名或图题归一化为可比对的核心图纸名称。"""
    if not isinstance(name, str) or not name.strip():
        return ""
    base = _DRAWING_EXT_RE.sub("", PureWindowsPath(name.strip()).name)
    return re.sub(r"(?:原图|图纸|图)+$", "", base).strip().casefold()


def extract_drawing_query_target(question: str) -> str:
    """从明确索要图纸的问题中提取归一化后的目标图纸名称。"""
    if not is_visual_drawing_query(question):
        return ""
    for match in _DRAWING_TARGET_RE.finditer(question):
        cleaned = re.sub(r"(?:原图|图纸|图)+$", "", _LEADING_REQUEST_VERBS_RE.sub("", match.group(1).strip())).strip()
        if len(cleaned) >= 2:
            return cleaned.casefold()
    return ""


def _drawing_name_match_score(target: str, metadata: Mapping[str, Any]) -> float:
    compact_target = _DRAWING_NOISE_CHARS_RE.sub("", target) if len(target) >= 2 else ""
    if len(compact_target) < 2:
        return 0.0
    raw_names = [v for k in ("source_pdf_name", "source_path", "figure_title", "document_title")
                 if isinstance(v := metadata.get(k), str) and v.strip()]
    raw_names.extend(x for x in (metadata.get("heading_path") or ()) if isinstance(x, str) and x.strip())
    for raw in raw_names:
        compact = _DRAWING_NOISE_CHARS_RE.sub("", normalize_drawing_name(raw))
        if compact and (compact_target == compact
                        or (len(compact_target) >= 3 and compact_target in compact)
                        or (len(compact) >= 3 and compact in compact_target)):
            return 1.0
    return 0.0


def _rerank_scoring_text(document: Any) -> str:
    content = str(getattr(document, "page_content", "") or "")
    metadata = getattr(document, "metadata", None) or {}
    head = content[:200]
    prefix: list[str] = []
    raw_models = metadata.get("applicable_models")
    if isinstance(raw_models, (list, tuple)):
        model_text = ", ".join(str(x).strip() for x in raw_models if str(x).strip())
    elif isinstance(raw_models, str):
        model_text = raw_models.strip()
    else:
        model_text = ""
    if model_text and model_text not in head:
        prefix.append(f"适用机型: {model_text}")
    headings = [str(x).strip() for x in (metadata.get("heading_path") or ()) if str(x).strip()]
    if headings and (h_text := " > ".join(headings)) not in head:
        prefix.append(h_text)
    return "\n".join(prefix) + "\n" + content if prefix else content


def _ordered_unique(values: list[Any]) -> list[Any]:
    result, seen = [], set()
    for value in values:
        marker = repr(value)
        if marker not in seen:
            seen.add(marker)
            result.append(value)
    return result


def _merge_candidate_cluster(cluster: list[_Candidate]) -> _Candidate:
    if len(cluster) == 1:
        return cluster[0]
    winner = max(cluster, key=lambda c: c.score)
    ordered = sorted(
        cluster,
        key=lambda c: (c.document.metadata.get("chunk_index") is None,
                       c.document.metadata.get("chunk_index") if isinstance(c.document.metadata.get("chunk_index"), int) else 0),
    )
    merged_text = "\n\n".join(_ordered_unique([c.document.page_content for c in ordered if c.document.page_content]))
    merged_meta = dict(winner.document.metadata)
    if pages := sorted({p for c in ordered for p in (c.document.metadata.get("page_numbers") or [])}):
        merged_meta["page_numbers"] = pages
    for field in _MERGE_LIST_FIELDS:
        if combined := [item for c in ordered for item in (c.document.metadata.get(field) or [])]:
            merged_meta[field] = _ordered_unique(combined)
    if merged_ids := _ordered_unique([cid for c in ordered if (cid := c.document.metadata.get("chunk_id"))]):
        merged_meta["merged_chunk_ids"] = merged_ids
    return _Candidate(_Child(merged_text, merged_meta), winner.score)


def _merge_adjacent_candidates(candidates: list[_Candidate]) -> list[_Candidate]:
    if len(candidates) <= 1:
        return list(candidates)
    by_doc: dict[tuple[Any, Any, Any], list[_Candidate]] = {}
    for c in candidates:
        m = c.document.metadata
        by_doc.setdefault((m.get("doc_id"), m.get("release_id"), m.get("index_generation")), []).append(c)
    merged: list[_Candidate] = []
    for group in by_doc.values():
        clusters: list[list[_Candidate]] = []
        for c in group:
            m = c.document.metadata
            pid, cidx = m.get("parent_id"), m.get("chunk_index")
            has_idx = type(cidx) is int
            matched = [
                i for i, cl in enumerate(clusters)
                if (bool(pid) and any(x.document.metadata.get("parent_id") == pid for x in cl))
                or (has_idx and any(
                    not (pid and x.document.metadata.get("parent_id") and x.document.metadata.get("parent_id") != pid)
                    and type(x.document.metadata.get("chunk_index")) is int
                    and abs(x.document.metadata["chunk_index"] - cidx) <= 1
                    for x in cl))
            ]
            if not matched:
                clusters.append([c])
            else:
                primary = clusters[matched[0]]
                primary.append(c)
                for extra in reversed(matched[1:]):
                    primary.extend(clusters.pop(extra))
        merged.extend(_merge_candidate_cluster(cl) for cl in clusters)
    return sorted(merged, key=lambda item: item.score, reverse=True)


def _select_with_doc_quota(candidates: list[_Candidate], *, limit: int, min_score: float,
                           per_doc_cap: int = DEFAULT_PER_DOC_CAP) -> list[_Candidate]:
    passing = [c for c in candidates if c.score >= min_score] if limit > 0 else []
    if not passing:
        return []
    cap = max(1, per_doc_cap)
    selected, overflow, doc_counts = [], [], {}
    for c in passing:
        doc_key = str(c.document.metadata.get("doc_id") or id(c.document))
        if len(selected) < limit and doc_counts.get(doc_key, 0) < cap:
            selected.append(c)
            doc_counts[doc_key] = doc_counts.get(doc_key, 0) + 1
        else:
            overflow.append(c)
    if len(selected) < limit and overflow:
        selected.extend(overflow[: limit - len(selected)])
    return sorted(selected, key=lambda item: item.score, reverse=True)


def _weighted_rrf_fuse(dense_matches: list[tuple[Any, float]], sparse_matches: list[tuple[Any, float]], *,
                       dense_weight: float = DEFAULT_DENSE_WEIGHT, sparse_weight: float = DEFAULT_SPARSE_WEIGHT,
                       rrf_k: int = DEFAULT_RRF_K) -> list[tuple[Any, float]]:
    scores: dict[str, float] = {}
    docs: dict[str, Any] = {}
    for matches, weight in ((dense_matches, dense_weight), (sparse_matches, sparse_weight)):
        for rank, (doc, _) in enumerate(matches, start=1):
            key = str(doc.metadata.get("chunk_id") or doc.metadata.get("_id") or id(doc))
            docs.setdefault(key, doc)
            scores[key] = scores.get(key, 0.0) + weight / (rrf_k + rank)
    return [(docs[k], s) for k, s in sorted(scores.items(), key=lambda item: item[1], reverse=True)]


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    ln, rn = sum(v * v for v in left) ** 0.5, sum(v * v for v in right) ** 0.5
    return dot / (ln * rn) if ln and rn else 0.0


def _embedding_backend(vectorstore):
    backend = getattr(vectorstore, "embeddings", None) or getattr(vectorstore, "embedding", None)
    if backend is None:
        raise TypeError("Vector store must expose its embedding backend for MMR selection")
    return backend


def _parent_key(document: Any) -> _ParentKey:
    m = document.metadata
    scope = (m.get("doc_id"), m.get("release_id"), m.get("index_generation"))
    return (*scope, "parent", m["parent_id"]) if m.get("parent_id") else (*scope, "chunk", m.get("chunk_id") or id(document))


def _merge_duplicate_candidate_metadata(winner: _Candidate, duplicate: _Candidate) -> None:
    wm, dm = winner.document.metadata, duplicate.document.metadata
    for field in _DUPLICATE_CANDIDATE_FIELDS:
        values = wm.get(field, []) + dm.get(field, [])
        if field == "page_numbers":
            values = sorted(set(values))
        elif field == "duplicate_sources":
            values = sorted(_ordered_unique(values), key=lambda s: (s.get("page_numbers", []), s.get("chunk_id", "")))
        elif values:
            values = _ordered_unique(values)
        if values:
            wm[field] = values


def _group_candidates(matches: list[tuple[Any, float]]) -> list[_Candidate]:
    best_by_parent: dict[_ParentKey, _Candidate] = {}
    for doc, raw_score in matches:
        c = _Candidate(doc, float(raw_score))
        key = _parent_key(doc)
        if key not in best_by_parent or c.score > best_by_parent[key].score:
            best_by_parent[key] = c
    selected: list[_Candidate] = []
    dup_groups: dict[tuple[str | None, str | None, str | None, str], int] = {}
    for c in best_by_parent.values():
        m = c.document.metadata
        dgid = m.get("duplicate_group_id")
        if not dgid:
            selected.append(c)
            continue
        key = (m.get("doc_id"), m.get("release_id"), m.get("index_generation"), dgid)
        idx = dup_groups.get(key)
        if idx is None:
            dup_groups[key] = len(selected)
            selected.append(c)
        elif c.score > selected[idx].score:
            _merge_duplicate_candidate_metadata(c, selected[idx])
            selected[idx] = c
        else:
            _merge_duplicate_candidate_metadata(selected[idx], c)
    return selected


def _extract_dense_vector(raw_vector: Any, vector_name: str = "") -> list[float] | None:
    if isinstance(raw_vector, (list, tuple)) and raw_vector:
        return [float(v) for v in raw_vector]
    if isinstance(raw_vector, Mapping):
        named = raw_vector.get(vector_name)
        if isinstance(named, (list, tuple)) and named:
            return [float(v) for v in named]
        cands = [v for k, v in raw_vector.items() if k != "langchain-sparse" and isinstance(v, (list, tuple)) and v]
        if len(cands) == 1:
            return [float(v) for v in cands[0]]
    return None


def _mmr_select(candidates: list[_Candidate], embeddings, k: int, lambda_mult: float,
                document_vectors: list[list[float]] | None = None) -> list[_Candidate]:
    if not candidates:
        return []
    if document_vectors is None:
        document_vectors = embeddings.embed_documents([c.document.page_content for c in candidates])
    min_s = min(c.score for c in candidates)
    span = max(c.score for c in candidates) - min_s
    rel = [(c.score - min_s) / span if span else 1.0 for c in candidates]
    selected: list[int] = []
    remaining = set(range(len(candidates)))
    while remaining and len(selected) < k:
        winner = max(
            remaining,
            key=lambda i: (lambda_mult * rel[i] - (1 - lambda_mult) * max(
                (_cosine(document_vectors[i], document_vectors[j]) for j in selected), default=0.0),
                candidates[i].score),
        )
        selected.append(winner)
        remaining.remove(winner)
    return [candidates[i] for i in selected]


def _source_record(metadata: dict[str, Any]) -> dict[str, Any]:
    return {k: metadata[k] for k in _SOURCE_RECORD_FIELDS if k in metadata}


def quoteable_sources(matched: dict, sources: list[dict]) -> list[dict]:
    """选择命中来源及同文档、同发布、同代次且同页（或同合并表格父块）的可引用邻块。"""
    identity = ("doc_id", "release_id", "index_generation")
    is_table_parent = matched.get("element_type") == "table" and bool(matched.get("parent_id"))
    return [
        s for s in sources
        if all(s.get(k) == matched.get(k) for k in identity)
        and (s.get("chunk_id") == matched.get("chunk_id")
             or (is_table_parent and s.get("parent_id") == matched.get("parent_id"))
             or (bool(matched.get("page_numbers")) and s.get("page_numbers") == matched.get("page_numbers")))
    ]


def image_matches_source(image: Any, source: dict) -> bool:
    """以正式关系或已有显式同页来源验证图片归属，允许明确的跨页绑定。"""
    if source.get("chunk_id") not in (getattr(image, "source_chunk_ids", []) or []):
        return False
    related = getattr(image, "related_figure_ids", []) or []
    return any(
        b.asset_ref == image.asset_ref and b.page_no == image.page_no
        and (b.figure_id is None or b.figure_id == image.figure_id or b.figure_id in related)
        for b in select_image_bindings(source)
    )


def _asset_ids(asset: dict) -> set:
    return {asset.get("element_id"), asset.get("figure_id"), asset.get("cell_id"),
            *(asset.get("related_figure_ids") or []), *(asset.get("related_element_ids") or [])}


def _image_metadata(source: dict, asset: dict) -> dict:
    ref = asset["asset_ref"]
    image = {
        "doc_id": source["doc_id"], "figure_id": asset.get("figure_id"),
        "asset_id": asset.get("element_id") or asset.get("figure_id") or asset.get("cell_id"),
        "figure_title": asset.get("figure_title"), "page_no": asset.get("page_no"),
        "asset_ref": ref, "enhanced_ref": asset.get("enhanced_ref"),
        "display_ref": asset.get("enhanced_ref") or ref,
        "heading_path": list(source.get("heading_path") or []),
        "source_chunk_ids": [source["chunk_id"]],
    }
    for f in ("source_pdf_name", "source_pdf_sha256", "render_method", "image_text", "bbox",
              "related_figure_ids", "related_element_ids"):
        if asset.get(f):
            image[f] = asset[f]
    return image


def filter_page_render_images(images: list[Any]) -> list[Any]:
    """同页存在局部图时，过滤掉整页 pymupdf_page 渲染图（兼容 dict 与模型对象）。"""
    get = lambda item, name: item.get(name) if isinstance(item, dict) else getattr(item, name, None)
    local_pages = {(get(im, "doc_id"), get(im, "page_no")) for im in images if get(im, "render_method") != "pymupdf_page"}
    if not local_pages:
        return images
    return [im for im in images if not (get(im, "render_method") == "pymupdf_page" and (get(im, "doc_id"), get(im, "page_no")) in local_pages)]


def _linked_images(source: dict, data_dir: Path | None, *, assets: list[dict] | None = None) -> list[dict]:
    if data_dir is None:
        if select_image_bindings(source):
            raise ValueError("Bound images require data_dir")
        return []
    if not all(source.get(k) for k in ("doc_id", "chunk_id", "release_id")):
        raise ValueError("Image lookup requires document, chunk and release identity")
    if assets is None:
        assets = load_document_assets(
            data_dir, source["doc_id"], index_generation=source.get("index_generation"), release_id=source["release_id"])
    if "image_bindings" not in source:
        if any(source.get(k) for k in ("figure_ids", "asset_ref", "cell_ids")):
            raise ValueError("Image bindings are missing; rebuild chunk and index artifacts")
        return []
    selected = []
    for b in select_image_bindings(source):
        matches = [a for a in assets if a["asset_ref"] == b.asset_ref and a.get("page_no") == b.page_no
                   and (b.figure_id is None or b.figure_id in _asset_ids(a))]
        if not matches:
            raise ValueError("Bound image asset is missing or has conflicting provenance")
        selected.extend(matches)
    images = {}
    for a in selected:
        digest = a.get("source_pdf_sha256")
        if digest not in (None, source["release_id"]) or (a.get("render_method") == "pymupdf_page" and digest != source["release_id"]):
            raise ValueError("Bound image PDF release differs from the cited source")
        key = (a["asset_ref"], a.get("element_id") or a.get("figure_id") or a.get("cell_id"))
        images.setdefault(key, _image_metadata(source, a))
    return filter_page_render_images(list(images.values()))


def collect_source_images(sources: list[dict], data_dir: Path | None) -> list[dict]:
    """每个文档发布只读取一次资产清单，按来源顺序去重并保留来源块列表。"""
    if data_dir is None:
        if any(select_image_bindings(s) for s in sources):
            raise ValueError("Bound images require data_dir")
        return []
    assets_by_scope, images = {}, {}
    for s in sources:
        scope = (s["doc_id"], s["release_id"], s.get("index_generation"))
        if scope not in assets_by_scope:
            assets_by_scope[scope] = load_document_assets(data_dir, scope[0], release_id=scope[1], index_generation=scope[2])
        for img in _linked_images(s, data_dir, assets=assets_by_scope[scope]):
            key = (scope, img["asset_ref"], img.get("asset_id"))
            if key in images:
                ids = images[key]["source_chunk_ids"]
                ids.extend(v for v in img["source_chunk_ids"] if v not in ids)
            else:
                images[key] = img
    return filter_page_render_images(list(images.values()))


def _window_filter(hit: Any, radius: int, *, expand_full_parent: bool = False):
    from qdrant_client import models
    m = hit.metadata
    center, release_id = m["chunk_index"], m.get("release_id")
    conds = [
        *(models.FieldCondition(key=k, match=models.MatchValue(value=m[k])) for k in ("doc_id", "parent_id")),
        (models.IsEmptyCondition(is_empty=models.PayloadField(key="release_id")) if release_id is None
         else models.FieldCondition(key="release_id", match=models.MatchValue(value=release_id))),
        index_generation_condition(m.get("index_generation")),
    ]
    if not expand_full_parent:
        conds.append(models.FieldCondition(key="chunk_index", range=models.Range(gte=max(0, center - radius), lte=center + radius)))
    return models.Filter(must=conds)


class EvidenceRetriever:
    """Expand child candidates, deduplicate parents, apply MMR, and return evidence windows."""

    def __init__(self, vectorstore, *, k: int = DEFAULT_TOP_K, candidate_k: int | None = None,
                 window_radius: int = 1, lambda_mult: float = DEFAULT_LAMBDA_MULT,
                 data_dir: str | Path | None = None, active_release_ids: Mapping[str, IndexScopeValue] | None = None,
                 database_url: str | None = None, reranker: Any = None,
                 dense_top_k: int = DEFAULT_DENSE_TOP_K, sparse_top_k: int = DEFAULT_SPARSE_TOP_K,
                 dense_weight: float = DEFAULT_DENSE_WEIGHT, sparse_weight: float = DEFAULT_SPARSE_WEIGHT,
                 min_rerank_score: float = DEFAULT_RERANK_MIN_SCORE, per_doc_cap: int = DEFAULT_PER_DOC_CAP,
                 rerank_top_n: int = DEFAULT_RERANK_TOP_N):
        params = RetrievalParameters(top_k=k, candidate_k=candidate_k, window_radius=window_radius, lambda_mult=lambda_mult)
        self.vectorstore, self.database_url = vectorstore, database_url
        self.k, self.candidate_k = params.top_k, params.effective_candidate_k
        self.window_radius, self.lambda_mult = params.window_radius, params.lambda_mult
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.reranker = reranker
        self.dense_top_k, self.sparse_top_k = dense_top_k, sparse_top_k
        self.dense_weight, self.sparse_weight = dense_weight, sparse_weight
        self.min_rerank_score, self.per_doc_cap, self.rerank_top_n = min_rerank_score, per_doc_cap, rerank_top_n
        self._sparse_coverage_checked: set[tuple[IndexScope, ...]] = set()
        if active_release_ids is None or any(not d or not r for d, r in active_release_ids.items()):
            raise ValueError("Active PDF release IDs are required for retrieval")
        self.active_release_scopes = index_scope_rows(active_release_ids)

    def _query_release_scopes(self, active_release_ids: Mapping[str, IndexScopeValue] | None) -> list[IndexScope]:
        scopes = index_scope_rows(active_release_ids) if active_release_ids is not None else self.active_release_scopes
        if not scopes:
            raise ValueError("Active PDF release IDs are required for retrieval")
        return scopes

    def _hybrid_rrf_matches(self, question: str, active_filter) -> list[tuple[Any, float]] | None:
        mode = getattr(self.vectorstore, "retrieval_mode", None)
        if getattr(mode, "value", mode) != "hybrid":
            return None
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        embeddings = _embedding_backend(self.vectorstore)
        sparse_emb = getattr(self.vectorstore, "sparse_embedding", None)
        if not (collection and callable(getattr(client, "query_points", None)) and embeddings and sparse_emb):
            return None
        from qdrant_client import models
        with ThreadPoolExecutor(max_workers=2) as pool:
            df = pool.submit(embeddings.embed_query, question)
            sf = pool.submit(sparse_emb.embed_query, question)
            dense_vec, sparse_vec = df.result(), sf.result()
        dense_using = getattr(self.vectorstore, "vector_name", "") or None
        sparse_using = getattr(self.vectorstore, "sparse_vector_name", "langchain-sparse")
        sparse_query = models.SparseVector(indices=list(sparse_vec.indices), values=list(sparse_vec.values))
        if callable(getattr(client, "query_batch_points", None)):
            res = client.query_batch_points(collection_name=collection, requests=[
                models.QueryRequest(query=dense_vec, using=dense_using, filter=active_filter, limit=self.dense_top_k, with_payload=True),
                models.QueryRequest(query=sparse_query, using=sparse_using, filter=active_filter, limit=self.sparse_top_k, with_payload=True),
            ])
            dense_pts, sparse_pts = res[0].points, res[1].points
        else:
            dense_pts = client.query_points(collection_name=collection, query=dense_vec, using=dense_using,
                                            query_filter=active_filter, limit=self.dense_top_k, with_payload=True).points
            sparse_pts = client.query_points(collection_name=collection, query=sparse_query, using=sparse_using,
                                             query_filter=active_filter, limit=self.sparse_top_k, with_payload=True).points
        to_m = lambda pts: [(self._point_child(p), float(p.score)) for p in pts]
        return _weighted_rrf_fuse(to_m(dense_pts), to_m(sparse_pts),
                                  dense_weight=self.dense_weight, sparse_weight=self.sparse_weight)

    def _recall_matching_drawing_candidates(self, question: str, release_scopes: list[IndexScope]) -> list[_Candidate]:
        target = extract_drawing_query_target(question)
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        if len(target) < 2 or not collection or not callable(getattr(client, "scroll", None)):
            return []
        from qdrant_client import models
        scroll_filter = models.Filter(must=[
            active_release_filter(release_scopes),
            models.FieldCondition(key="metadata.element_type", match=models.MatchValue(value="image")),
        ])
        points, _ = client.scroll(collection_name=collection, scroll_filter=scroll_filter,
                                  limit=_DRAWING_SCROLL_LIMIT, with_payload=True, with_vectors=False)
        matched = []
        for point in points:
            child = self._point_child(point)
            meta = child.metadata
            if meta.get("element_type") == "image" and select_image_bindings(meta):
                if (score := _drawing_name_match_score(target, meta)) >= 1.0:
                    matched.append((child, score))
        return _group_candidates(matched)

    def _apply_visual_drawing_protection(self, question: str, candidates: list[_Candidate]) -> list[_Candidate]:
        target = extract_drawing_query_target(question)
        if len(target) < 2 or not candidates:
            return list(candidates)
        protected, changed = [], False
        for c in candidates:
            meta = c.document.metadata
            if (c.score < self.min_rerank_score and _drawing_name_match_score(target, meta) >= 1.0
                    and bool(select_image_bindings(meta))):
                protected.append(_Candidate(c.document, self.min_rerank_score))
                changed = True
            else:
                protected.append(c)
        return sorted(protected, key=lambda item: item.score, reverse=True) if changed else list(candidates)

    def _candidates(self, question: str, release_scopes: list[IndexScope]) -> list[_Candidate]:
        self._validate_sparse_coverage(release_scopes)
        active_filter = active_release_filter(release_scopes, exclude_element_types=("image",))
        hybrid_matches = self._hybrid_rrf_matches(question, active_filter)
        if hybrid_matches is not None:
            candidates = _group_candidates([(d, s) for d, s in hybrid_matches if d.metadata.get("element_type") != "image"])
        else:
            requested_k, candidates = self.candidate_k, []
            for _ in range(_MAX_CANDIDATE_SEARCHES):
                matches = self.vectorstore.similarity_search_with_score(question, k=requested_k, filter=active_filter)
                candidates = _group_candidates([(d, s) for d, s in matches if d.metadata.get("element_type") != "image"])
                if len(candidates) >= self.k or len(matches) < requested_k:
                    break
                requested_k *= 2
        if drawing_candidates := self._recall_matching_drawing_candidates(question, release_scopes):
            seen_ids = {cid for c in candidates if (cid := c.document.metadata.get("chunk_id"))}
            for item in drawing_candidates:
                cid = item.document.metadata.get("chunk_id")
                if not cid or cid not in seen_ids:
                    candidates.append(item)
                    if cid:
                        seen_ids.add(cid)
        return candidates

    def _validate_sparse_coverage(self, release_scopes: list[IndexScope]) -> None:
        mode = getattr(self.vectorstore, "retrieval_mode", None)
        if getattr(mode, "value", mode) != "hybrid":
            return
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        count = getattr(client, "count", None)
        if not collection or not callable(count):
            return
        scope_key = tuple(sorted(release_scopes))
        if scope_key in self._sparse_coverage_checked:
            return
        active_pts = count(collection_name=collection, count_filter=active_release_filter(release_scopes), exact=True).count
        sparse_pts = count(collection_name=collection, count_filter=active_release_filter(release_scopes, require_sparse_vector=True), exact=True).count
        if sparse_pts != active_pts:
            raise RuntimeError("Active PDF releases have incomplete BM25 vectors. "
                               "Run scripts/index_chunks.py --full-reindex before starting hybrid retrieval.")
        self._sparse_coverage_checked.add(scope_key)

    @staticmethod
    def _point_child(point) -> _Child:
        payload = dict(point.payload or {})
        metadata = dict(payload.get("metadata") or {})
        if getattr(point, "id", None) is not None:
            metadata["_id"] = point.id
        for k in ("parent_id", "chunk_id", "chunk_index", "doc_id", "release_id", "index_generation", "page_numbers", "bboxes"):
            if k not in metadata and k in payload:
                metadata[k] = payload[k]
        return _Child(str(payload.get("page_content") or payload.get("content") or ""), metadata)

    def _window_children(self, hit: Any) -> list[_Child]:
        return self._batch_window_children([hit])[0]

    def _batch_window_children(self, hits: list[Any]) -> dict[int, list[_Child]]:
        """将多个命中块的邻居块查询合并为单次 Qdrant scroll，消除 N+1 RPC。"""
        result: dict[int, list[_Child]] = {}
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        query_items: list[tuple[int, Any, _ParentKey, int, bool, Any]] = []
        total_limit = 0
        for idx, hit in enumerate(hits):
            m = hit.metadata
            parent_id, center = m.get("parent_id"), m.get("chunk_index")
            if (client is None or collection is None or not parent_id or not m.get("doc_id")
                    or type(center) is not int or not m.get("chunk_id")):
                result[idx] = [_Child(hit.page_content, dict(m))]
                continue
            expand = m.get("element_type") == "table"
            total_limit += _MAX_TABLE_PARENT_CHILDREN if expand else 2 * self.window_radius + 1
            query_items.append((idx, hit, _parent_key(hit), center, expand,
                                _window_filter(hit, self.window_radius, expand_full_parent=expand)))
        if not query_items:
            return result
        from qdrant_client import models
        scroll_filter = query_items[0][5] if len(query_items) == 1 else models.Filter(should=[it[5] for it in query_items])
        points, _ = client.scroll(collection_name=collection, scroll_filter=scroll_filter,
                                  limit=total_limit, with_payload=True, with_vectors=False)
        by_parent: dict[_ParentKey, list[_Child]] = {}
        for p in points:
            child = self._point_child(p)
            by_parent.setdefault(_parent_key(child), []).append(child)
        for idx, hit, pkey, center, expand, _ in query_items:
            m = hit.metadata
            children = {m["chunk_id"]: _Child(hit.page_content, dict(m))}
            for child in by_parent.get(pkey, ()):
                cidx, cid = child.metadata.get("chunk_index"), child.metadata.get("chunk_id")
                if cid and type(cidx) is int and (expand or abs(center - cidx) <= self.window_radius):
                    children.setdefault(cid, child)
            result[idx] = sorted(children.values(), key=lambda c: c.metadata["chunk_index"])
        return result

    def _evidence_window(self, hit: Any, parent_metadata: dict | None = None, *,
                         preloaded_children: list[_Child] | None = None) -> EvidenceWindow:
        children = preloaded_children if preloaded_children is not None else self._window_children(hit)
        metadata = dict(hit.metadata)
        matched_source = _source_record(hit.metadata)
        sources = [_source_record(c.metadata) for c in children]
        pages = _ordered_unique([p for s in sources for p in s.get("page_numbers", [])])
        selected_sources = quoteable_sources(matched_source, sources)
        if parent_metadata is not None and "image_bindings" in parent_metadata:
            p_bindings = parent_metadata["image_bindings"]
            for s in (*selected_sources, matched_source):
                s["image_bindings"] = [b.model_dump(mode="json") for b in select_image_bindings({**s, "image_bindings": p_bindings})]
        metadata.update(
            quoteable_sources=selected_sources,
            evidence_window=True,
            matched_chunk_id=hit.metadata.get("chunk_id"),
            matched_content=hit.page_content,
            matched_source=matched_source,
            window_chunk_texts=[{"chunk_id": c.metadata.get("chunk_id"), "content": c.page_content}
                                for c in children if c.page_content],
            window_chunk_ids=[s.get("chunk_id") for s in sources],
            source_chunks=sources,
            page_numbers=pages,
            images=collect_source_images(selected_sources, self.data_dir),
        )
        return EvidenceWindow("\n\n".join(c.page_content for c in children if c.page_content), metadata)

    def _candidate_vectors(self, candidates: list[_Candidate], embeddings) -> list[list[float]]:
        if not candidates:
            return []
        client = getattr(self.vectorstore, "client", None)
        collection = getattr(self.vectorstore, "collection_name", None)
        vector_name = getattr(self.vectorstore, "vector_name", "")
        point_ids = [c.document.metadata.get("_id") for c in candidates]
        vectors_by_id: dict[Any, list[float]] = {}
        unique_ids = list(dict.fromkeys(pid for pid in point_ids if pid is not None))
        if unique_ids and collection and callable(getattr(client, "retrieve", None)):
            for rec in client.retrieve(collection_name=collection, ids=unique_ids, with_vectors=True, with_payload=False):
                if (dense := _extract_dense_vector(getattr(rec, "vector", None), vector_name)) is not None:
                    vectors_by_id[rec.id] = dense
        resolved = [vectors_by_id.get(pid) if pid is not None else None for pid in point_ids]
        missing = [i for i, v in enumerate(resolved) if v is None]
        if missing:
            for i, v in zip(missing, embeddings.embed_documents([candidates[i].document.page_content for i in missing]), strict=True):
                resolved[i] = v
        return [v for v in resolved if v is not None]

    @staticmethod
    def _parent_request(metadata: dict) -> tuple:
        return (metadata.get("doc_id"), metadata.get("release_id"),
                metadata.get("index_generation"), metadata.get("parent_id"))

    def _parent_metadata(self, candidates: list[_Candidate]) -> dict:
        requests = list(dict.fromkeys(
            self._parent_request(c.document.metadata) for c in candidates if c.document.metadata.get("parent_id")))
        if not requests or not self.database_url:
            return {}
        from qy_rag.storage.postgres import load_retrieval_parents
        return load_retrieval_parents(self.database_url, self.vectorstore.collection_name, requests)

    def _preload_asset_manifests(self, candidates: list[_Candidate]) -> None:
        if self.data_dir is None or not candidates:
            return
        seen: set[tuple[str, str | None, str | None]] = set()
        for c in candidates:
            m = c.document.metadata
            if not (doc_id := m.get("doc_id")):
                continue
            scope = (doc_id, m.get("release_id"), m.get("index_generation"))
            if scope not in seen:
                seen.add(scope)
                load_document_assets(self.data_dir, scope[0], release_id=scope[1], index_generation=scope[2])

    def invoke(self, question: str, *, active_release_ids: Mapping[str, IndexScopeValue] | None = None) -> list[EvidenceWindow]:
        question = str(question).strip()
        if not question:
            raise ValueError("question is required")
        release_scopes = self._query_release_scopes(active_release_ids)
        embeddings = _embedding_backend(self.vectorstore)
        scope = getattr(embeddings, "request_scope", None)
        with scope() if callable(scope) else nullcontext():
            candidates = filter_conflicting_model_candidates(question, self._candidates(question, release_scopes))
            if self.reranker is not None and candidates:
                to_rerank = candidates[:self.rerank_top_n] if self.rerank_top_n > 0 else candidates
                scores = self.reranker.score(question, [_rerank_scoring_text(c.document) for c in to_rerank])
                reranked = sorted((_Candidate(c.document, float(s)) for c, s in zip(to_rerank, scores, strict=True)),
                                  key=lambda item: item.score, reverse=True)
                reranked = apply_model_score_weights(question, reranked, score_cap=1.0)
                merged = self._apply_visual_drawing_protection(question, _merge_adjacent_candidates(reranked))
                selected = _select_with_doc_quota(merged, limit=self.k, min_score=self.min_rerank_score, per_doc_cap=self.per_doc_cap)
                if selected:
                    selected = ensure_multi_model_coverage(question, merged, selected, limit=self.k, min_score=self.min_rerank_score)
            else:
                candidates = apply_model_score_weights(question, candidates, score_cap=float("inf"))
                selected = _mmr_select(candidates, embeddings, self.k, self.lambda_mult,
                                       document_vectors=self._candidate_vectors(candidates, embeddings))
        if not selected:
            return []
        with ThreadPoolExecutor(max_workers=3) as pool:
            pf = pool.submit(self._parent_metadata, selected)
            cf = pool.submit(self._batch_window_children, [c.document for c in selected])
            af = pool.submit(self._preload_asset_manifests, selected)
            parents, batch_children = pf.result(), cf.result()
            af.result()
        windows = []
        for idx, c in enumerate(selected):
            w = self._evidence_window(c.document, parents.get(self._parent_request(c.document.metadata)),
                                      preloaded_children=batch_children.get(idx))
            w.metadata["retrieval_score"] = c.score
            windows.append(w)
        return windows


def make_retriever(vectorstore, *, k: int = DEFAULT_TOP_K, candidate_k: int | None = None,
                   window_radius: int = 1, lambda_mult: float = DEFAULT_LAMBDA_MULT,
                   data_dir: str | Path | None = None, database_url: str | None = None,
                   active_release_ids: Mapping[str, IndexScopeValue] | None = None,
                   reranker: Any = None, dense_top_k: int = DEFAULT_DENSE_TOP_K,
                   sparse_top_k: int = DEFAULT_SPARSE_TOP_K, dense_weight: float = DEFAULT_DENSE_WEIGHT,
                   sparse_weight: float = DEFAULT_SPARSE_WEIGHT, rerank_top_n: int = DEFAULT_RERANK_TOP_N) -> EvidenceRetriever:
    """Build an evidence-window retriever backed by Qdrant and PostgreSQL parent metadata."""
    params = RetrievalParameters(top_k=k, candidate_k=candidate_k, window_radius=window_radius, lambda_mult=lambda_mult)
    releases = active_release_ids if active_release_ids is not None else load_active_index_scopes(
        data_dir or "data", database_url=database_url,
        collection=getattr(vectorstore, "collection_name", "qy_rag_chunks_v1"))
    return EvidenceRetriever(
        vectorstore, k=params.top_k, candidate_k=params.candidate_k, window_radius=params.window_radius,
        lambda_mult=params.lambda_mult, data_dir=data_dir, active_release_ids=releases, database_url=database_url,
        reranker=reranker, dense_top_k=dense_top_k, sparse_top_k=sparse_top_k,
        dense_weight=dense_weight, sparse_weight=sparse_weight, rerank_top_n=rerank_top_n,
    )
