"""FastAPI 服务入口：构建 LangGraph 检索与问答流程并返回结构化结果。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
from time import perf_counter
from traceback import extract_tb
from urllib.parse import quote

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from qy_rag.agent.answerer import (
    ANSWER_SYSTEM_PROMPT, AnswerBackendError, AnswerFormatError, AnswerGenerationResult,
    AnswererConfig, AnswererConfigurationError, MAX_MODEL_IMAGES_NON_VISUAL,
    MAX_MODEL_IMAGES_VISUAL, OpenAICompatibleAnswerer, REWRITE_TIMEOUT_SECONDS,
    create_answer_client, is_visual_query, load_answerer_config, redact_error_detail,
)
from qy_rag.agent.graph import prepare_answer
from qy_rag.api.presenters import (
    _bad_gateway, _error_payload_from_http, _format_evidence_snapshot_contexts, _format_sse,
    _public_search_response, _readable_citations, _retrieval_unavailable, _selected_citations,
    _selected_images,
)
from qy_rag.schemas.api import (
    AnswerContextChunk, AnswerDraft, AnswerImage, AnswerRequest, AnswerResponse,
    AnswerSourceProjection, ApiErrorEnvelope, EvidenceBundle, EvidenceCitation, EvidenceImage,
    EvidenceRequest, EvidenceWindow, SearchResponse, TokenUsage, combine_token_usage,
)
from qy_rag.schemas.feedback import FeedbackRequest, FeedbackResponse
from qy_rag.storage.database_config import database_target, get_database_url
from qy_rag.storage.feedback_store import save_feedback, save_qa_record
from qy_rag.storage.index_access import index_access

logger = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent / "web"
DEFAULT_RELEASE_CACHE_TTL_SECONDS = 30.0
_ANSWER_ERROR_RESPONSES = {code: {"model": ApiErrorEnvelope} for code in (500, 502, 503, 504)}
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}
_BACKEND_HTTP_ERROR_MAP: dict[int, tuple[int, str, str]] = {
    400: (502, "generation_request_rejected", "The model service rejected the request; check the model ID and response format."),
    401: (502, "generation_authentication_failed", "The model service rejected authentication; check the API key and permissions."),
    403: (502, "generation_authentication_failed", "The model service rejected authentication; check the API key and permissions."),
    404: (502, "generation_model_not_found", "The model service did not find the configured model or endpoint."),
    429: (503, "generation_rate_limited", "The model service rate limit was reached; retry later."),
    408: (504, "generation_timeout", "The model service request timed out."),
    504: (504, "generation_timeout", "The model service request timed out."),
}


@dataclass
class _RetrievalStats:
    """单次检索与窗口组装的轻量观测统计。"""
    retrieve_ms: int = 0
    window_assemble_ms: int = 0
    scores_by_rank: dict[int, float] = field(default_factory=dict)
    min_score: float | None = None


_LAST_RETRIEVAL_STATS: ContextVar[_RetrievalStats | None] = ContextVar("_LAST_RETRIEVAL_STATS", default=None)
_ACTIVE_RELEASE_CACHE: dict[tuple[str, str | None, str], tuple[float, tuple[tuple[str, str | tuple[str, str | None]], ...]]] = {}


def _set_answer_state(application: FastAPI, *, graph=None, answerer=None, client=None, model_id=None) -> None:
    application.state.answer_graph = graph
    application.state.answerer = answerer
    application.state.answer_client = client
    application.state.answer_model_id = model_id
    application.state.answer_config = answerer.config if answerer is not None else None


def _log_failure(event: str, exc: Exception, *, target: str = "", secret: str = "") -> None:
    """记录脱敏后的异常因果链与抛出位置。"""
    config: AnswererConfig | None = getattr(app.state, "answer_config", None)
    secrets = (secret, os.getenv("QDRANT_API_KEY", "").strip(),
               os.getenv("QY_RAG_PG_PASSWORD", ""), config.api_key or "" if config else "")
    chain: list[str] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < 8:
        frame = extract_tb(current.__traceback__)[-1:]
        loc = f"{Path(frame[0].filename).name}:{frame[0].lineno}:{frame[0].name}" if frame else ""
        detail = "schema validation failed" if isinstance(current, ValidationError) else str(current)
        chain.append(f"{type(current).__name__} [{loc}]: {redact_error_detail(detail, *secrets)}")
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    logger.warning("%s model_id=%s target=%s exception_chain=%s", event,
                   getattr(app.state, "answer_model_id", None),
                   redact_error_detail(target, *secrets), " <- ".join(chain))


def _preload_retrieval_models() -> None:
    """启动时默认预热本地向量库、重排器与稀疏覆盖校验，消除首查冷启动尖刺。"""
    raw_flag = os.getenv("QY_RAG_PRELOAD_MODELS", "").strip().lower()
    if raw_flag in {"0", "false", "no"} or (not raw_flag and os.getenv("PYTEST_CURRENT_TEST")):
        return
    try:
        from qy_rag.retrieval.active_releases import index_scope_rows
        from qy_rag.schemas.retrieval import DEFAULT_TOP_K

        cfg = _retrieval_configuration()
        _, embedding_path, model_config_version, collection, url, device, api_key = cfg
        model_server_url = os.getenv("QY_RAG_MODEL_SERVER_URL", "").strip()
        vectorstore = _retrieval_vectorstore(embedding_path, model_config_version, collection, url, device, api_key, model_server_url)
        reranker_path = os.getenv("RERANKER_MODEL_PATH", "models/bge-reranker-v2-m3").strip()
        if reranker_path:
            reranker = _retrieval_reranker(reranker_path, device)
            if reranker is not None:
                reranker.warmup()
        for attr in ("embeddings", "sparse_embedding"):
            emb = getattr(vectorstore, attr, None)
            if emb is not None and callable(getattr(emb, "embed_query", None)):
                emb.embed_query("warmup")
        snapshot = _active_release_snapshot()
        if snapshot:
            retriever = _cached_retriever(DEFAULT_TOP_K, *cfg, get_database_url(), reranker_path, model_server_url)
            retriever._validate_sparse_coverage(index_scope_rows(dict(snapshot)))
        logger.info("retrieval_models_preloaded device=%s", device)
    except Exception as exc:
        _log_failure("retrieval_models_preload_failed", exc)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Load generation settings once and release the shared HTTP client at shutdown."""
    client = answer_graph = answerer = model_id = None
    try:
        try:
            config = load_answerer_config()
            if config is not None:
                client = create_answer_client(config)
                answerer = OpenAICompatibleAnswerer(client, config, ANSWER_SYSTEM_PROMPT)
                from qy_rag.agent.graph import build_answer_graph

                answer_graph = build_answer_graph(answerer)
                model_id = config.model_id
                logger.info("answer_generation_configured model_id=%s", model_id)
        except AnswererConfigurationError as exc:
            _log_failure("answer_generation_unavailable", exc)
        _set_answer_state(application, graph=answer_graph, answerer=answerer, client=client, model_id=model_id)
        _preload_retrieval_models()
        yield
    finally:
        if client is not None:
            client.close()
        _set_answer_state(application)


app = FastAPI(title="qy_rag", version="0.17.80", lifespan=lifespan)


@app.get("/", response_class=FileResponse, include_in_schema=False)
def web_frontend() -> FileResponse:
    """提供静态问答页面，不暴露服务端配置。"""
    return FileResponse(WEB_DIR / "index.html")


app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")
_set_answer_state(app)


def _qdrant_configuration() -> tuple[str, str, str | None]:
    """读取检索和就绪探针共同使用的集合、服务地址及凭据。"""
    return (os.getenv("QDRANT_COLLECTION", "qy_rag_chunks_v1"),
            os.getenv("QDRANT_URL", "http://localhost:6333"),
            os.getenv("QDRANT_API_KEY", "").strip() or None)


def _retrieval_configuration() -> tuple[str, str, str, str, str, str, str | None]:
    """Return the explicit paths, model identity, and Qdrant settings for retrieval."""
    from qy_rag.embedding.bge_m3 import BgeM3Embedder

    data_dir = Path(os.getenv("DATA_DIR", "data")).expanduser().resolve()
    embedding_path = Path(os.getenv("EMBEDDING_MODEL_PATH", "models/bge-m3")).expanduser().resolve()
    collection, url, api_key = _qdrant_configuration()
    return (data_dir.as_posix(), embedding_path.as_posix(), BgeM3Embedder.config_version(embedding_path),
            collection, url, os.getenv("EMBEDDING_DEVICE", "cpu"), api_key)


@lru_cache(maxsize=4)
def _retrieval_vectorstore(embedding_path: str, model_config_version: str, collection: str,
                           url: str, device: str, api_key: str | None, model_server_url: str):
    """Reuse one vector store and loaded embedding model per retrieval configuration."""
    from qy_rag.embedding.bge_m3 import BgeM3Embedder
    from qy_rag.retrieval.qdrant_store import QdrantChunkStore

    model = BgeM3Embedder(embedding_path, device=device, model_server_url=model_server_url)
    return QdrantChunkStore(
        embedding=model.embeddings, embedding_path=embedding_path, embedding_version=model_config_version,
        collection=collection, url=url, device=device, api_key=api_key, hybrid=True,
    ).connect()


def _retrieval_reranker(model_path: str, device: str):
    """在配置边界读取模型服务地址，再按完整身份复用重排器。"""
    return _cached_retrieval_reranker(model_path, device, os.getenv("QY_RAG_MODEL_SERVER_URL", "").strip())


@lru_cache(maxsize=2)
def _cached_retrieval_reranker(model_path: str, device: str, model_server_url: str):
    """按本地目录或远程地址缓存实际重排器。"""
    from qy_rag.retrieval.reranker import load_reranker

    return load_reranker(model_path, device=device, model_server_url=model_server_url)


@lru_cache(maxsize=4)
def _cached_retriever(top_k: int, data_dir: str, embedding_path: str, model_config_version: str,
                      collection: str, url: str, device: str, api_key: str | None,
                      database_url: str | None, reranker_path: str, model_server_url: str):
    """按检索参数与模型配置缓存 EvidenceRetriever 实例，供启动预热与检索图共享。"""
    from qy_rag.retrieval.retriever import make_retriever

    vectorstore = _retrieval_vectorstore(embedding_path, model_config_version, collection, url, device, api_key, model_server_url)
    reranker = _cached_retrieval_reranker(reranker_path, device, model_server_url)
    return make_retriever(vectorstore, k=top_k, data_dir=Path(data_dir), database_url=database_url,
                          active_release_ids={}, reranker=reranker)


@lru_cache(maxsize=4)
def _cached_retrieval_graph(top_k: int, data_dir: str, embedding_path: str, model_config_version: str,
                            collection: str, url: str, device: str, api_key: str | None,
                            database_url: str | None, reranker_path: str, model_server_url: str):
    """Cache graph structure by both retrieval parameters and active model/store config."""
    from qy_rag.agent.graph import build_retrieval_graph

    retriever = _cached_retriever(top_k, data_dir, embedding_path, model_config_version, collection,
                                  url, device, api_key, database_url, reranker_path, model_server_url)
    return build_retrieval_graph(retriever)


def _retrieval_graph(top_k: int):
    """按检索参数与模型配置复用检索图；活动范围由每次调用的状态提供。"""
    return _cached_retrieval_graph(
        top_k, *_retrieval_configuration(), get_database_url(),
        os.getenv("RERANKER_MODEL_PATH", "models/bge-reranker-v2-m3").strip(),
        os.getenv("QY_RAG_MODEL_SERVER_URL", "").strip(),
    )


def _clear_retrieval_caches() -> None:
    """Clear graph structures and model clients for controlled reloads."""
    for fn in (_cached_retrieval_graph, _cached_retriever, _retrieval_vectorstore, _cached_retrieval_reranker):
        fn.cache_clear()
    _ACTIVE_RELEASE_CACHE.clear()


def _release_cache_ttl_seconds() -> float:
    raw = os.getenv("QY_RAG_RELEASE_CACHE_TTL_SECONDS", "").strip()
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_RELEASE_CACHE_TTL_SECONDS
    except ValueError:
        return DEFAULT_RELEASE_CACHE_TTL_SECONDS


def _active_release_snapshot() -> tuple[tuple[str, str | tuple[str, str | None]], ...]:
    """读取当前活动发布清单（带短 TTL 进程内缓存），返回不可变快照。"""
    from qy_rag.retrieval.active_releases import load_active_index_scopes

    data_dir = Path(os.getenv("DATA_DIR", "data"))
    database_url = get_database_url()
    collection, _, _ = _qdrant_configuration()
    cache_key = (data_dir.expanduser().resolve().as_posix(), database_url, collection)
    ttl, now = _release_cache_ttl_seconds(), perf_counter()
    if ttl > 0:
        cached = _ACTIVE_RELEASE_CACHE.get(cache_key)
        if cached is not None and cached[0] > now:
            return cached[1]
    snapshot = tuple(sorted(load_active_index_scopes(data_dir, database_url=database_url, collection=collection).items()))
    if ttl > 0:
        _ACTIVE_RELEASE_CACHE[cache_key] = (now + ttl, snapshot)
    return snapshot


@app.get("/health")
def health():
    """Report process health and whether the answer backend is configured."""
    config: AnswererConfig | None = app.state.answer_config
    answer_timeout = config.timeout_seconds if config is not None else None
    rewrite_timeout = min(answer_timeout, REWRITE_TIMEOUT_SECONDS) if answer_timeout is not None else None
    client_timeout = (answer_timeout + rewrite_timeout + 15.0) if answer_timeout is not None and rewrite_timeout is not None else None
    return {
        "status": "ok", "project": "qy_rag", "stage": "evidence_api_v1",
        "generation_configured": config is not None,
        "answer_timeout_seconds": answer_timeout,
        "rewrite_timeout_seconds": rewrite_timeout,
        "client_timeout_seconds": round(client_timeout, 2) if client_timeout is not None else None,
    }


def _check_postgres_ready() -> str:
    """探测 PostgreSQL 配置、驱动与连通性；任意异常或未配置均返回 error。"""
    target = password = ""
    try:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict

        database_url = get_database_url()
        if not database_url:
            return "error"
        configured_password = conninfo_to_dict(database_url).get("password")
        password = configured_password if isinstance(configured_password, str) else ""
        target = database_target(database_url)
        with psycopg.connect(database_url, connect_timeout=3) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return "ok"
    except Exception as exc:
        _log_failure("postgres_readiness_failed", exc, target=target, secret=password)
        return "error"


def _check_qdrant_ready() -> str:
    """探测 Qdrant 目标集合是否可达。"""
    collection, url, api_key = _qdrant_configuration()
    try:
        from qdrant_client import QdrantClient
        from qy_rag.retrieval.qdrant_store import validate_qdrant_endpoint

        validate_qdrant_endpoint(url, api_key=api_key)
        client = QdrantClient(url=url, api_key=api_key, timeout=3)
        try:
            client.get_collection(collection)
        finally:
            client.close()
        return "ok"
    except Exception as exc:
        _log_failure("qdrant_readiness_failed", exc, target=f"{url} collection={collection}")
        return "error"


@app.get("/ready")
def ready():
    """探测核心存储依赖（PostgreSQL 与 Qdrant）实际可用性。"""
    checks = {"postgres": _check_postgres_ready(), "qdrant": _check_qdrant_ready()}
    is_ready = all(state == "ok" for state in checks.values())
    return JSONResponse(status_code=200 if is_ready else 503,
                        content={"status": "ready" if is_ready else "degraded", "checks": checks})


@app.get("/assets/{asset_path:path}")
def get_asset(asset_path: str):
    """从 data/assets 提供实际图片；拒绝越界路径和非图片文件。"""
    root = (Path(os.getenv("DATA_DIR", "data")) / "assets").resolve()
    target = (root / asset_path).resolve()
    if not target.is_relative_to(root) or not target.is_file() or target.suffix.lower() not in _IMAGE_SUFFIXES:
        raise HTTPException(status_code=404, detail="Image asset not found")
    return FileResponse(target)


def _asset_url(reference: str) -> str:
    """将已校验的 assets 相对引用转成同源图片访问路径。"""
    return "/assets/" + quote(reference.removeprefix("assets/"), safe="/")


def _retrieve_evidence(req: EvidenceRequest) -> EvidenceBundle:
    """在共享集合锁内读取新鲜发布快照并完成证据组装。"""
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    collection, _, _ = _qdrant_configuration()
    with index_access(data_dir, collection, get_database_url()):
        return _assemble_evidence(req, _active_release_snapshot())


def _assemble_evidence(req: EvidenceRequest, active_release_snapshot: tuple) -> EvidenceBundle:
    """组装当前受保护快照中的证据窗口、来源和图片，并记录检索与组装耗时及分数。"""
    from qy_rag.agent.graph import citations_for_windows
    from qy_rag.retrieval.retriever import DEFAULT_RERANK_MIN_SCORE, quoteable_sources

    t0 = perf_counter()
    windows = _retrieval_graph(req.top_k).invoke(
        {"question": req.question, "active_release_snapshot": active_release_snapshot}
    )["evidence_windows"]
    retrieve_ms = round((perf_counter() - t0) * 1000)
    t1 = perf_counter()
    evidence_windows, answer_sources, scores_by_rank = [], [], {}
    for rank, window in enumerate(windows, start=1):
        meta = window.metadata
        score = meta.get("retrieval_score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            scores_by_rank[rank] = float(score)
        matched_source = meta.get("matched_source") or {}
        matched_chunk_id = meta.get("matched_chunk_id")
        images = [EvidenceImage.model_validate({
            **img, "evidence_rank": rank,
            "original_url": _asset_url(img["asset_ref"]), "display_url": _asset_url(img["display_ref"]),
        }) for img in meta.get("images", [])]
        evidence_windows.append(EvidenceWindow(
            rank=rank, content=window.page_content, parent_id=meta.get("parent_id"),
            matched_chunk_id=matched_chunk_id, images=images,
        ))
        quoteable_ids = {s.get("chunk_id") for s in quoteable_sources(matched_source, meta.get("source_chunks", []))}
        quoteable_parts, background_context = [], []
        for item in meta.get("window_chunk_texts", []):
            content = item.get("content", "")
            if not content.strip():
                continue
            item_id = item.get("chunk_id")
            if item_id in quoteable_ids:
                quoteable_parts.append(content)
            else:
                background_context.append(AnswerContextChunk(chunk_id=item_id, content=content))
        answer_sources.append(AnswerSourceProjection(
            citation_number=rank, source_id=matched_source.get("chunk_id") or matched_chunk_id,
            doc_id=matched_source.get("doc_id") or meta.get("doc_id"),
            release_id=matched_source.get("release_id") or meta.get("release_id"),
            page_numbers=matched_source.get("page_numbers") or [],
            quoteable_text="\n\n".join(quoteable_parts) or meta.get("matched_content", ""),
            background_context=background_context,
        ))
    evidence = EvidenceBundle(
        evidence_windows=evidence_windows,
        citations=[EvidenceCitation.model_validate(item) for item in citations_for_windows(windows)],
    )
    evidence._answer_sources = answer_sources
    reranker_configured = bool(os.getenv("RERANKER_MODEL_PATH", "models/bge-reranker-v2-m3").strip())
    _LAST_RETRIEVAL_STATS.set(_RetrievalStats(
        retrieve_ms=retrieve_ms, window_assemble_ms=round((perf_counter() - t1) * 1000),
        scores_by_rank=scores_by_rank, min_score=DEFAULT_RERANK_MIN_SCORE if reranker_configured else None,
    ))
    return evidence


def _require_answer_graph():
    """Return the configured answer graph or raise HTTP 503 when unavailable."""
    answer_graph = getattr(app.state, "answer_graph", None)
    if not callable(getattr(answer_graph, "invoke", None)):
        logger.warning("answer_request_complete model_id=None result=error error_type=generation_unavailable")
        raise HTTPException(status_code=503, detail={"error": "generation_unavailable",
                                                     "message": "No answer generation backend is configured"})
    return answer_graph


def _answer_backend_http_error(exc: AnswerBackendError) -> HTTPException:
    """Map safe upstream status metadata to an actionable API error."""
    status_code = exc.upstream_status_code
    http_status, error, message = _BACKEND_HTTP_ERROR_MAP.get(
        status_code or 0, (503, "generation_failed", "The answer generation backend failed."),
    )
    detail: dict[str, str | int] = {"error": error, "message": message}
    if status_code is not None:
        detail["upstream_status_code"] = status_code
    if exc.upstream_error_type:
        detail["upstream_error_type"] = exc.upstream_error_type
    return HTTPException(status_code=http_status, detail=detail)


def _generate_answer(question: str, evidence: EvidenceBundle) -> AnswerDraft:
    """Run the configured answer graph and validate its structured output."""
    answer_graph = _require_answer_graph()
    try:
        result = answer_graph.invoke({"question": question, "evidence": evidence})
    except (AnswerFormatError, ValidationError) as exc:
        _log_failure("answer_generation_failed", exc)
        raise _bad_gateway("invalid_answer_response", "The answer backend returned an invalid response") from exc
    except AnswerBackendError as exc:
        _log_failure("answer_generation_failed", exc)
        raise _answer_backend_http_error(exc) from exc
    except Exception as exc:
        _log_failure("answer_generation_failed", exc)
        raise HTTPException(status_code=503, detail={"error": "generation_failed",
                                                     "message": "The answer generation backend failed"}) from exc
    try:
        return AnswerDraft.model_validate(result["answer"])
    except (KeyError, TypeError, ValueError) as exc:
        _log_failure("answer_generation_failed", exc)
        raise _bad_gateway("invalid_answer_response", "The answer backend returned an invalid response") from exc


def _resolve_effective_question(req: AnswerRequest) -> tuple[str, str | None, TokenUsage | None]:
    """当存在多轮历史时调用问题改写，返回 (用于检索的问题, 展示用改写文本, 改写Token消耗)。"""
    if not req.history:
        return req.question, None, None
    answerer = getattr(app.state, "answerer", None)
    if answerer is None:
        raise HTTPException(status_code=503, detail={"error": "answer_backend_unconfigured",
                                                     "message": "Answer backend is not initialized"})
    try:
        rewritten, usage = answerer.rewrite_question(req.question, req.history)
    except AnswerBackendError as exc:
        _log_failure("query_rewrite_failed", exc)
        raise _answer_backend_http_error(exc) from exc
    except AnswerFormatError as exc:
        _log_failure("query_rewrite_failed", exc)
        raise _bad_gateway("invalid_answer_response", "The answer backend returned an invalid response") from exc
    except Exception as exc:
        raise _internal_answer_error(exc) from exc
    return rewritten, (rewritten if rewritten != req.question else None), usage


def _snapshot_contexts(question: str, evidence: EvidenceBundle, *, include: bool,
                       snapshot: dict | None = None) -> list[str] | None:
    """按需将与 LLM 输入一致的证据快照格式化为评测上下文。"""
    if not include:
        return None
    if snapshot is None:
        builder = getattr(getattr(app.state, "answerer", None), "build_evidence_snapshot", None)
        if not callable(builder):
            return []
        snapshot = builder(question, evidence)
    return _format_evidence_snapshot_contexts(snapshot)


def _build_answer_response(draft: AnswerDraft, evidence: EvidenceBundle, *, question: str = "",
                           rewritten_question: str | None = None, rewrite_usage: TokenUsage | None = None,
                           retrieved_contexts: list[str] | None = None) -> AnswerResponse:
    """Validate draft citations and assemble the public AnswerResponse."""
    total_usage = combine_token_usage(rewrite_usage, draft._token_usage)
    if draft.status == "insufficient_evidence":
        response = AnswerResponse(status=draft.status, answer=draft.answer, rewritten_question=rewritten_question,
                                  token_usage=total_usage, retrieved_contexts=retrieved_contexts)
    else:
        selected_citations = _selected_citations(draft, evidence)
        max_images = MAX_MODEL_IMAGES_VISUAL if is_visual_query(question) else MAX_MODEL_IMAGES_NON_VISUAL
        response = AnswerResponse(
            status=draft.status, answer=draft.answer, citations=_readable_citations(selected_citations),
            images=[AnswerImage(
                evidence_rank=img.evidence_rank, evidence_ranks=img.evidence_ranks, figure_title=img.figure_title,
                source_pdf_name=img.source_pdf_name, page_no=img.page_no,
                original_url=img.original_url, display_url=img.display_url,
            ) for img in _selected_images(draft, evidence, selected_citations, max_images=max_images)],
            rewritten_question=rewritten_question, token_usage=total_usage, retrieved_contexts=retrieved_contexts,
        )
    logger.info("answer_request_complete model_id=%s result=success", getattr(app.state, "answer_model_id", None))
    return response


def _answer_response(question: str, evidence: EvidenceBundle, *, rewritten_question: str | None = None,
                     rewrite_usage: TokenUsage | None = None, retrieved_contexts: list[str] | None = None) -> AnswerResponse:
    """Generate an answer with source pages and images selected from shared evidence."""
    return _build_answer_response(_generate_answer(question, evidence), evidence, question=question,
                                  rewritten_question=rewritten_question, rewrite_usage=rewrite_usage,
                                  retrieved_contexts=retrieved_contexts)


def search(req: EvidenceRequest):
    """Build the shared evidence bundle without generating an answer."""
    try:
        return _retrieve_evidence(req)
    except Exception as exc:
        _log_failure("search_retrieval_failed", exc)
        raise _retrieval_unavailable() from exc


@app.post("/search", response_model=SearchResponse, response_model_exclude_none=True,
          responses={503: {"model": ApiErrorEnvelope}}, name="search", operation_id="search_search_post")
def search_endpoint(req: EvidenceRequest):
    """Return the public search evidence fields without generating an answer."""
    return _public_search_response(search(req))


def _internal_answer_error(exc: Exception) -> HTTPException:
    """记录异常并保留公开问答错误契约。"""
    _log_failure("answer_request_failed", exc)
    return HTTPException(status_code=500, detail={"error": "internal_error",
                                                  "message": "The answer response could not be prepared"})


def _retrieve_answer_evidence(req: AnswerRequest, question: str) -> tuple[EvidenceBundle, _RetrievalStats]:
    """按有效问题检索，统一两个问答入口的错误、耗时与分数统计。"""
    retrieval_req = EvidenceRequest(question=question, top_k=req.top_k) if question != req.question else req
    token, started_at = _LAST_RETRIEVAL_STATS.set(None), perf_counter()
    try:
        evidence = _retrieve_evidence(retrieval_req)
        stats = _LAST_RETRIEVAL_STATS.get()
    except Exception as exc:
        _log_failure("answer_retrieval_failed", exc)
        raise _retrieval_unavailable() from exc
    finally:
        _LAST_RETRIEVAL_STATS.reset(token)
    elapsed_ms = round((perf_counter() - started_at) * 1000)
    stats = stats or _RetrievalStats(retrieve_ms=elapsed_ms)
    logger.info("answer_retrieval_complete model_id=%s elapsed_ms=%d result=success evidence_windows=%d",
                getattr(app.state, "answer_model_id", None), elapsed_ms, len(evidence.evidence_windows))
    return evidence, stats


def _short_circuit_draft(question: str, evidence: EvidenceBundle, stats: _RetrievalStats) -> AnswerDraft | None:
    """共享前置门控：证据为空、无可引用来源或全部未过及格线时直接短路拒答。"""
    return prepare_answer(question, evidence, min_score=stats.min_score, scores_by_rank=stats.scores_by_rank or None)


def _evidence_metrics(evidence: EvidenceBundle, stats: _RetrievalStats) -> tuple[list[str], float | None, float | None]:
    scores = list(stats.scores_by_rank.values())
    chunk_ids = [w.matched_chunk_id for w in evidence.evidence_windows if w.matched_chunk_id]
    return chunk_ids, (round(max(scores), 4) if scores else None), (round(min(scores), 4) if scores else None)


def _log_answer_trace(*, stream: bool, evidence: EvidenceBundle, stats: _RetrievalStats, response: AnswerResponse,
                      rewrite_ms: int, llm_ttft_ms: int | None, llm_total_ms: int, short_circuit_refusal: bool) -> None:
    """输出单次问答的轻量脱敏结构化 Trace 日志。"""
    chunk_ids, max_score, min_score = _evidence_metrics(evidence, stats)
    trace_payload = {
        "model_id": getattr(app.state, "answer_model_id", None), "stream": stream, "status": response.status,
        "short_circuit_refusal": short_circuit_refusal, "rewrite_ms": rewrite_ms,
        "retrieve_ms": stats.retrieve_ms, "window_assemble_ms": stats.window_assemble_ms,
        "llm_ttft_ms": llm_ttft_ms, "llm_total_ms": llm_total_ms, "chunk_ids": chunk_ids,
        "rerank_max_score": max_score, "rerank_min_score": min_score,
        "token_usage": response.token_usage.model_dump() if response.token_usage is not None else None,
    }
    logger.info("answer_trace %s", json.dumps(trace_payload, ensure_ascii=False))


def _persist_qa_record(*, req: AnswerRequest, effective_question: str, evidence: EvidenceBundle,
                       stats: _RetrievalStats, response: AnswerResponse, stream: bool,
                       latency_ms: int, evidence_snapshot: dict | None = None) -> None:
    """持久化单轮问答记录并将 record_id 写入响应；失败时仅记录日志，不阻塞主链路。"""
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("QY_RAG_FEEDBACK_DB_PATH", "").strip():
        return
    try:
        chunk_ids, max_score, min_score = _evidence_metrics(evidence, stats)
        contexts = response.retrieved_contexts
        if contexts is None:
            contexts = (_snapshot_contexts(effective_question, evidence, include=True, snapshot=evidence_snapshot)
                        or [w.content for w in evidence.evidence_windows if w.content])
        response.record_id = save_qa_record(
            question=req.question, rewritten_question=response.rewritten_question,
            history=[turn.model_dump() for turn in req.history], answer=response.answer,
            status=response.status, stream=stream,
            citations=[item.model_dump(exclude_none=True) for item in response.citations],
            retrieved_contexts=contexts, chunk_ids=chunk_ids,
            rerank_max_score=max_score, rerank_min_score=min_score,
            model_id=getattr(app.state, "answer_model_id", None), latency_ms=latency_ms,
            token_usage=response.token_usage.model_dump() if response.token_usage is not None else None,
        )
    except Exception as exc:
        _log_failure("qa_record_persist_failed", exc)


def _complete_answer(question: str, evidence: EvidenceBundle, rewritten_question: str | None,
                     rewrite_usage: TokenUsage | None, *, draft: AnswerDraft | None = None,
                     retrieved_contexts: list[str] | None = None) -> AnswerResponse:
    """使用同一生成及引用校验路径，统一准备回答时的异常边界。"""
    try:
        if draft is not None:
            return _build_answer_response(draft, evidence, question=question, rewritten_question=rewritten_question,
                                          rewrite_usage=rewrite_usage, retrieved_contexts=retrieved_contexts)
        return _answer_response(question, evidence, rewritten_question=rewritten_question,
                                rewrite_usage=rewrite_usage, retrieved_contexts=retrieved_contexts)
    except HTTPException:
        raise
    except Exception as exc:
        raise _internal_answer_error(exc) from exc


def _finalize_answer(req: AnswerRequest, question: str, rewritten: str | None, usage: TokenUsage | None,
                     evidence: EvidenceBundle, stats: _RetrievalStats, *, stream: bool, rewrite_ms: int,
                     draft: AnswerDraft | None = None, llm_ttft_ms: int | None = None, llm_total_ms: int = 0,
                     short_circuit_refusal: bool = False, evidence_snapshot: dict | None = None) -> AnswerResponse:
    """完成回答构建、QA 持久化与 Trace 日志记录。"""
    t0 = perf_counter()
    response = _complete_answer(
        question, evidence, rewritten, usage, draft=draft,
        retrieved_contexts=_snapshot_contexts(question, evidence, include=req.include_evidence_snapshot, snapshot=evidence_snapshot),
    )
    if draft is None and not short_circuit_refusal:
        llm_total_ms = llm_ttft_ms = round((perf_counter() - t0) * 1000)
    _persist_qa_record(
        req=req, effective_question=question, evidence=evidence, stats=stats, response=response, stream=stream,
        latency_ms=rewrite_ms + stats.retrieve_ms + stats.window_assemble_ms + llm_total_ms,
        evidence_snapshot=evidence_snapshot,
    )
    _log_answer_trace(
        stream=stream, evidence=evidence, stats=stats, response=response, rewrite_ms=rewrite_ms,
        llm_ttft_ms=llm_ttft_ms, llm_total_ms=llm_total_ms, short_circuit_refusal=short_circuit_refusal,
    )
    return response


@app.post("/answer", response_model=AnswerResponse, response_model_exclude_none=True, responses=_ANSWER_ERROR_RESPONSES)
def answer(req: AnswerRequest) -> AnswerResponse:
    """生成经过引用校验的结构化答案。"""
    _require_answer_graph()
    t0 = perf_counter()
    question, rewritten, usage = _resolve_effective_question(req)
    rewrite_ms = round((perf_counter() - t0) * 1000) if req.history else 0
    evidence, stats = _retrieve_answer_evidence(req, question)
    short_circuit = _short_circuit_draft(question, evidence, stats)
    return _finalize_answer(
        req, question, rewritten, usage, evidence, stats, stream=False, rewrite_ms=rewrite_ms,
        draft=short_circuit, short_circuit_refusal=short_circuit is not None,
    )


def _stream_answer_events(req: AnswerRequest) -> Iterator[str]:
    """推送阶段进度、实时 Markdown 文本分片，以及终态校验结果或错误。"""
    try:
        rewrite_ms = 0
        if req.history:
            yield _format_sse("progress", {"step": "rewrite_start", "message": "正在结合上下文理解问题…"})
        t0 = perf_counter()
        question, rewritten, usage = _resolve_effective_question(req)
        if req.history:
            rewrite_ms = round((perf_counter() - t0) * 1000)
            yield _format_sse("progress", {"step": "rewrite_done", "elapsed_ms": rewrite_ms, "rewritten_question": rewritten})

        yield _format_sse("progress", {"step": "retrieve_start", "message": "正在检索相关手册与图纸…"})
        t0 = perf_counter()
        evidence, stats = _retrieve_answer_evidence(req, question)
        yield _format_sse("progress", {
            "step": "retrieve_done", "hit_count": len(evidence.evidence_windows),
            "elapsed_ms": round((perf_counter() - t0) * 1000),
            "sources": [item.model_dump(exclude_none=True) for item in _readable_citations(evidence.citations)],
        })

        short_circuit = _short_circuit_draft(question, evidence, stats)
        if short_circuit is not None:
            response = _finalize_answer(req, question, rewritten, usage, evidence, stats, stream=True,
                                        rewrite_ms=rewrite_ms, draft=short_circuit, short_circuit_refusal=True)
            yield _format_sse("result", response.model_dump(exclude_none=True))
            return

        yield _format_sse("progress", {"step": "generate_start", "message": "正在结合证据生成回答…"})
        t0 = perf_counter()
        stream_fn = getattr(getattr(app.state, "answerer", None), "stream_answer", None)
        gen_result: AnswerGenerationResult | None = None
        evidence_snapshot: dict | None = None
        if callable(stream_fn):
            try:
                for event_kind, payload in stream_fn(question, evidence):
                    if event_kind == "delta":
                        yield _format_sse("delta", {"delta": payload})
                    elif event_kind == "done":
                        gen_result = payload
            except (AnswerFormatError, ValidationError) as exc:
                _log_failure("answer_generation_failed", exc)
                raise _bad_gateway("invalid_answer_response", "The answer backend returned an invalid response") from exc
            except AnswerBackendError as exc:
                _log_failure("answer_generation_failed", exc)
                raise _answer_backend_http_error(exc) from exc
            if gen_result is None:
                raise _bad_gateway("invalid_answer_response", "The answer backend ended without a final response")
            draft, llm_ttft_ms, llm_total_ms, evidence_snapshot = (
                gen_result.draft, gen_result.ttft_ms, gen_result.total_ms, gen_result.evidence_snapshot,
            )
        else:
            draft = _generate_answer(question, evidence)
            llm_total_ms = llm_ttft_ms = round((perf_counter() - t0) * 1000)

        response = _finalize_answer(
            req, question, rewritten, usage, evidence, stats, stream=True, rewrite_ms=rewrite_ms,
            draft=draft, llm_ttft_ms=llm_ttft_ms, llm_total_ms=llm_total_ms, evidence_snapshot=evidence_snapshot,
        )
        yield _format_sse("progress", {"step": "generate_done", "elapsed_ms": llm_total_ms, "message": "回答生成完成"})
        yield _format_sse("result", response.model_dump(exclude_none=True))
    except GeneratorExit:
        return
    except HTTPException as exc:
        yield _format_sse("error", _error_payload_from_http(exc))
    except Exception as exc:
        yield _format_sse("error", _error_payload_from_http(_internal_answer_error(exc)))


@app.post("/answer/stream", responses=_ANSWER_ERROR_RESPONSES)
def answer_stream(req: AnswerRequest):
    """Stream staged retrieval and generation progress via SSE, then emit the final AnswerResponse."""
    _require_answer_graph()
    return StreamingResponse(_stream_answer_events(req), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/feedback", response_model=FeedbackResponse, responses={500: {"model": ApiErrorEnvelope}})
def submit_feedback(req: FeedbackRequest) -> FeedbackResponse:
    """记录用户对单轮问答的点赞/点踩及补充意见。"""
    try:
        return save_feedback(req)
    except Exception as exc:
        _log_failure("feedback_persist_failed", exc)
        raise HTTPException(status_code=500, detail={"error": "feedback_persist_failed",
                                                     "message": "Failed to record user feedback"}) from exc
