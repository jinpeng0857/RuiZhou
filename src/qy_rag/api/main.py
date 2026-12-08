"""FastAPI 服务入口。
接收查询参数，构建 LangGraph 检索流程，并将结果作为 JSON 返回。
启动接口依赖向量库及相应的模型配置。

原有技术备注（保留供进一步查阅）：
Lightweight API. Heavy embedding/retriever models are lazy-loaded per process.
"""
from __future__ import annotations
from contextlib import asynccontextmanager
import logging
import math
import os
from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import monotonic, perf_counter
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from urllib.parse import quote
from qy_rag.agent.answerer import (
    ANSWER_SYSTEM_PROMPT,
    AnswerBackendError,
    AnswerFormatError,
    AnswererConfigurationError,
    OpenAICompatibleAnswerer,
    create_answer_client,
    load_answerer_config,
)
from qy_rag.schemas.api import (
    AnswerDraft,
    AnswerContextChunk,
    AnswerImage,
    AnswerRequest,
    AnswerResponse,
    AnswerSourceProjection,
    ApiErrorEnvelope,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceImage,
    EvidenceRequest,
    EvidenceWindow,
    SearchResponse,
)
from qy_rag.api.presenters import (
    _bad_gateway,
    _error_payload_from_http,
    _format_sse,
    _public_search_response,
    _readable_citations,
    _retrieval_unavailable,
    _selected_citations,
    _selected_images,
)
from qy_rag.storage.database_config import get_database_url

logger = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent / "web"
INSUFFICIENT_EVIDENCE_ANSWER = "无法从当前检索到的可引用资料中确认这个问题。"


def _preload_retrieval_models() -> None:
    """可选预热本地向量库与重排器，避免首个在线请求叠加模型冷启动延迟。"""
    if os.getenv("QY_RAG_PRELOAD_MODELS", "").strip().lower() not in {"1", "true", "yes"}:
        return
    try:
        _, embedding_path, model_config_version, collection, url, device, api_key = _retrieval_configuration()
        _retrieval_vectorstore(embedding_path, model_config_version, collection, url, device, api_key)
        reranker_path = os.getenv("RERANKER_MODEL_PATH", "models/bge-reranker-v2-m3").strip()
        if reranker_path:
            _retrieval_reranker(reranker_path, device)
        logger.info("retrieval_models_preloaded device=%s", device)
    except Exception as exc:
        logger.warning("retrieval_models_preload_failed error_type=%s", type(exc).__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Load generation settings once and release the shared HTTP client at shutdown."""
    client = None
    answer_graph = None
    answerer = None
    model_id = None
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
            logger.error("answer_generation_unavailable error_type=%s", type(exc).__name__)
        application.state.answer_graph = answer_graph
        application.state.answerer = answerer
        application.state.answer_client = client
        application.state.answer_model_id = model_id
        _preload_retrieval_models()
        yield
    finally:
        if client is not None:
            client.close()
        application.state.answer_graph = None
        application.state.answerer = None
        application.state.answer_client = None
        application.state.answer_model_id = None


app = FastAPI(title="qy_rag", version="0.17.36", lifespan=lifespan)


@app.get("/", response_class=FileResponse, include_in_schema=False)
def web_frontend() -> FileResponse:
    """提供静态问答页面，不暴露服务端配置。"""
    return FileResponse(WEB_DIR / "index.html")


app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")
app.state.answer_graph = None
app.state.answer_client = None
app.state.answer_model_id = None



def _retrieval_configuration() -> tuple[str, str, str, str, str, str, str | None]:
    """Return the explicit paths, model identity, and Qdrant settings for retrieval."""
    from qy_rag.embedding.bge_m3 import BgeM3Embedder

    data_dir = Path(os.getenv("DATA_DIR", "data")).expanduser().resolve()
    embedding_path = Path(os.getenv("EMBEDDING_MODEL_PATH", "models/bge-m3")).expanduser().resolve()
    return (
        data_dir.as_posix(),
        embedding_path.as_posix(),
        BgeM3Embedder.config_version(embedding_path),
        os.getenv("QDRANT_COLLECTION", "qy_rag_chunks_v1"),
        os.getenv("QDRANT_URL", "http://localhost:6333"),
        os.getenv("EMBEDDING_DEVICE", "cpu"),
        os.getenv("QDRANT_API_KEY", "").strip() or None,
    )


@lru_cache(maxsize=4)
def _retrieval_vectorstore(embedding_path: str, model_config_version: str,
                           collection: str, url: str, device: str, api_key: str | None):
    """Reuse one vector store and loaded embedding model per retrieval configuration."""
    from qy_rag.retrieval.qdrant_store import QdrantChunkStore

    store = QdrantChunkStore(
        embedding_path=embedding_path,
        embedding_version=model_config_version,
        collection=collection,
        url=url,
        device=device,
        api_key=api_key,
        hybrid=True,
    )
    return store.connect()


@lru_cache(maxsize=2)
def _retrieval_reranker(model_path: str, device: str):
    """按配置懒加载并复用本地 CrossEncoder 重排器。"""
    path = Path(model_path).expanduser().resolve()
    if not path.is_dir():
        return None
    from qy_rag.retrieval.reranker import CrossEncoderReranker

    return CrossEncoderReranker(path, device=device)


@lru_cache(maxsize=4)
def _cached_retrieval_graph(top_k: int, data_dir: str, embedding_path: str,
                            model_config_version: str, collection: str, url: str,
                            device: str, api_key: str | None, database_url: str | None):
    """Cache graph structure by both retrieval parameters and active model/store config."""
    from qy_rag.retrieval.retriever import make_retriever
    from qy_rag.agent.graph import build_retrieval_graph

    vectorstore = _retrieval_vectorstore(
        embedding_path, model_config_version, collection, url, device, api_key)
    reranker_path = os.getenv("RERANKER_MODEL_PATH", "models/bge-reranker-v2-m3").strip()
    reranker = _retrieval_reranker(reranker_path, device) if reranker_path else None
    data = Path(data_dir)
    retriever = make_retriever(vectorstore, parent_store_path=None,
                               k=top_k, data_dir=data, database_url=database_url,
                               active_release_ids={}, reranker=reranker)
    return build_retrieval_graph(retriever)


def _retrieval_graph(top_k: int):
    """按检索参数与模型配置复用检索图；活动范围由每次调用的状态提供。"""
    return _cached_retrieval_graph(top_k, *_retrieval_configuration(), get_database_url())


_ACTIVE_RELEASE_CACHE_TTL_SECONDS = 5.0
_active_release_cache_lock = Lock()
_active_release_cache: dict[
    tuple[str, str, str | None],
    tuple[float, tuple[tuple[str, str | tuple[str, str | None]], ...]],
] = {}


def _clear_retrieval_caches() -> None:
    """Clear graphs, vector stores, and active release snapshots for controlled reloads."""
    _cached_retrieval_graph.cache_clear()
    _retrieval_vectorstore.cache_clear()
    _retrieval_reranker.cache_clear()
    with _active_release_cache_lock:
        _active_release_cache.clear()


def _active_release_snapshot() -> tuple[tuple[str, str | tuple[str, str | None]], ...]:
    """读取当前活动发布清单，并返回可传给检索图的不可变快照。"""
    from qy_rag.retrieval.active_releases import load_active_index_scopes

    data_dir = Path(os.getenv("DATA_DIR", "data"))
    database_url = get_database_url()
    collection = os.getenv("QDRANT_COLLECTION", "qy_rag_chunks_v1")
    ttl = float(os.getenv(
        "QY_RAG_ACTIVE_RELEASE_CACHE_TTL_SECONDS", str(_ACTIVE_RELEASE_CACHE_TTL_SECONDS)
    ))
    cache_key = (str(data_dir.expanduser().resolve()), collection, database_url)
    if ttl > 0:
        now = monotonic()
        with _active_release_cache_lock:
            cached = _active_release_cache.get(cache_key)
            if cached is not None and now - cached[0] < ttl:
                return cached[1]
    releases = load_active_index_scopes(
        data_dir,
        database_url=database_url,
        collection=collection,
    )
    snapshot = tuple(sorted(releases.items()))
    if ttl > 0:
        with _active_release_cache_lock:
            _active_release_cache[cache_key] = (monotonic(), snapshot)
    return snapshot


def _answer_timeout_seconds() -> float:
    """Resolve configured answer model timeout in seconds, falling back to 60s."""
    raw = os.getenv("QY_RAG_ANSWER_TIMEOUT_SECONDS", "").strip()
    if not raw:
        raw = (dotenv_values(PROJECT_ENV_PATH).get("QY_RAG_ANSWER_TIMEOUT_SECONDS") or "").strip()
    if not raw:
        return 60.0
    try:
        parsed = float(raw)
    except ValueError:
        return 60.0
    if not math.isfinite(parsed) or parsed <= 0:
        return 60.0
    return parsed


@app.get("/health")
def health():
    """Report process health and whether the answer backend is configured."""
    answer_graph = getattr(app.state, "answer_graph", None)
    answer_timeout_seconds = _answer_timeout_seconds()
    return {
        "status": "ok",
        "project": "qy_rag",
        "stage": "evidence_api_v1",
        "generation_configured": callable(getattr(answer_graph, "invoke", None)),
        "answer_timeout_seconds": answer_timeout_seconds,
        "client_timeout_seconds": round(answer_timeout_seconds + 15.0, 2),
    }


def _check_postgres_ready() -> str:
    """探测 PostgreSQL 连通性；未配置数据库时返回 skipped。"""
    from qy_rag.storage.database_config import get_database_url

    database_url = get_database_url()
    if not database_url:
        return "skipped"
    try:
        import psycopg
        with psycopg.connect(database_url, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return "ok"
    except Exception:
        return "error"


def _check_qdrant_ready() -> str:
    """探测 Qdrant 目标集合是否可达。"""
    url = os.getenv("QDRANT_URL", "http://127.0.0.1:6333")
    collection = os.getenv("QDRANT_COLLECTION", "qy_rag_chunks_v1")
    api_key = os.getenv("QDRANT_API_KEY") or None
    try:
        from qdrant_client import QdrantClient
        client = QdrantClient(url=url, api_key=api_key, timeout=3)
        try:
            client.get_collection(collection)
        finally:
            client.close()
        return "ok"
    except Exception:
        return "error"


@app.get("/ready")
def ready():
    """探测核心存储依赖（PostgreSQL 与 Qdrant）实际可用性。"""
    checks = {
        "postgres": _check_postgres_ready(),
        "qdrant": _check_qdrant_ready(),
    }
    is_ready = all(state in {"ok", "skipped"} for state in checks.values())
    payload = {"status": "ready" if is_ready else "degraded", "checks": checks}
    return JSONResponse(status_code=200 if is_ready else 503, content=payload)


@app.get("/assets/{asset_path:path}")
def get_asset(asset_path: str):
    """从 data/assets 提供实际图片；拒绝越界路径和非图片文件。"""
    root = (Path(os.getenv("DATA_DIR", "data")) / "assets").resolve()
    target = (root / asset_path).resolve()
    if (not target.is_relative_to(root) or not target.is_file()
            or target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}):
        raise HTTPException(status_code=404, detail="Image asset not found")
    return FileResponse(target)


def _asset_url(reference: str) -> str:
    """将已校验的 assets 相对引用转成同源图片访问路径。"""
    return "/assets/" + quote(reference.removeprefix("assets/"), safe="/")


def _retrieve_evidence(req: EvidenceRequest) -> EvidenceBundle:
    """为搜索与问答路由提供相同的证据窗口、来源和图片数据。"""
    from qy_rag.agent.graph import citations_for_windows

    active_release_snapshot = _active_release_snapshot()
    result = _retrieval_graph(req.top_k).invoke({
        "question": req.question,
        "active_release_snapshot": active_release_snapshot,
    })
    windows = result["evidence_windows"]
    evidence_windows = []
    answer_sources = []
    for rank, window in enumerate(windows, start=1):
        matched_source = window.metadata.get("matched_source") or {}
        matched_chunk_id = window.metadata.get("matched_chunk_id")
        images = [EvidenceImage.model_validate({
            **image,
            "evidence_rank": rank,
            "original_url": _asset_url(image["asset_ref"]),
            "display_url": _asset_url(image["display_ref"]),
        }) for image in window.metadata.get("images", [])]
        evidence_windows.append(EvidenceWindow(
            rank=rank,
            content=window.page_content,
            parent_id=window.metadata.get("parent_id"),
            matched_chunk_id=matched_chunk_id,
            images=images,
        ))
        matched_pages = matched_source.get("page_numbers") or []
        from qy_rag.retrieval.retriever import quoteable_sources
        quoteable = quoteable_sources(matched_source, window.metadata.get("source_chunks", []))
        quoteable_ids = {source.get("chunk_id") for source in quoteable}
        quoteable_parts: list[str] = []
        background_context: list[AnswerContextChunk] = []
        for item in window.metadata.get("window_chunk_texts", []):
            content = item.get("content", "")
            if not content.strip():
                continue
            item_id = item.get("chunk_id")
            if item_id in quoteable_ids:
                quoteable_parts.append(content)
            else:
                background_context.append(AnswerContextChunk(chunk_id=item_id, content=content))
        answer_sources.append(AnswerSourceProjection(
            citation_number=rank,
            source_id=matched_source.get("chunk_id") or matched_chunk_id,
            doc_id=matched_source.get("doc_id") or window.metadata.get("doc_id"),
            release_id=matched_source.get("release_id") or window.metadata.get("release_id"),
            page_numbers=matched_pages,
            quoteable_text="\n\n".join(quoteable_parts) or window.metadata.get("matched_content", ""),
            background_context=background_context,
        ))
    citations = [EvidenceCitation.model_validate(item)
                 for item in citations_for_windows(windows)]
    evidence = EvidenceBundle(evidence_windows=evidence_windows, citations=citations)
    evidence._answer_sources = answer_sources
    return evidence


_BACKEND_HTTP_ERROR_MAP: dict[int, tuple[int, str, str]] = {
    400: (502, "generation_request_rejected",
          "The model service rejected the request; check the model ID and response format."),
    401: (502, "generation_authentication_failed",
          "The model service rejected authentication; check the API key and permissions."),
    403: (502, "generation_authentication_failed",
          "The model service rejected authentication; check the API key and permissions."),
    404: (502, "generation_model_not_found",
          "The model service did not find the configured model or endpoint."),
    429: (503, "generation_rate_limited",
          "The model service rate limit was reached; retry later."),
    408: (504, "generation_timeout", "The model service request timed out."),
    504: (504, "generation_timeout", "The model service request timed out."),
}


def _require_answer_graph():
    """Return the configured answer graph or raise HTTP 503 when unavailable."""
    answer_graph = getattr(app.state, "answer_graph", None)
    if not callable(getattr(answer_graph, "invoke", None)):
        logger.warning("answer_request_complete model_id=None result=error error_type=generation_unavailable")
        raise HTTPException(
            status_code=503,
            detail={"error": "generation_unavailable",
                    "message": "No answer generation backend is configured"},
        )
    return answer_graph


def _generate_answer(question: str, evidence: EvidenceBundle) -> AnswerDraft:
    """Run the configured answer graph and validate its structured output."""
    answer_graph = _require_answer_graph()
    model_id = getattr(app.state, "answer_model_id", None)
    try:
        result = answer_graph.invoke({"question": question, "evidence": evidence})
    except (AnswerFormatError, ValidationError) as exc:
        logger.warning("answer_generation_failed model_id=%s error_type=%s", model_id, type(exc).__name__)
        raise _bad_gateway("invalid_answer_response", "The answer backend returned an invalid response") from exc
    except AnswerBackendError as exc:
        logger.warning("answer_generation_failed model_id=%s error_type=%s", model_id, type(exc).__name__)
        raise _answer_backend_http_error(exc) from exc
    except Exception as exc:
        logger.warning("answer_generation_failed model_id=%s error_type=%s", model_id, type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail={"error": "generation_failed", "message": "The answer generation backend failed"},
        ) from exc
    try:
        return AnswerDraft.model_validate(result["answer"])
    except (KeyError, TypeError, ValueError) as exc:
        raise _bad_gateway("invalid_answer_response", "The answer backend returned an invalid response") from exc


def _answer_backend_http_error(exc: AnswerBackendError) -> HTTPException:
    """Map safe upstream status metadata to an actionable API error."""
    status_code = exc.upstream_status_code
    http_status, error, message = _BACKEND_HTTP_ERROR_MAP.get(
        status_code, (503, "generation_failed", "The answer generation backend failed."),
    )
    detail: dict[str, str | int] = {"error": error, "message": message}
    if status_code is not None:
        detail["upstream_status_code"] = status_code
    if exc.upstream_error_type:
        detail["upstream_error_type"] = exc.upstream_error_type
    return HTTPException(status_code=http_status, detail=detail)


def _build_answer_response(draft: AnswerDraft, evidence: EvidenceBundle) -> AnswerResponse:
    """Validate draft citations and assemble the public AnswerResponse."""
    if draft.status == "insufficient_evidence":
        response = AnswerResponse(
            status=draft.status,
            answer=draft.answer,
        )
    else:
        selected_citations = _selected_citations(draft, evidence)
        response = AnswerResponse(
            status=draft.status,
            answer=draft.answer,
            citations=_readable_citations(selected_citations),
            images=[AnswerImage(
                evidence_rank=image.evidence_rank,
                evidence_ranks=image.evidence_ranks,
                figure_title=image.figure_title,
                source_pdf_name=image.source_pdf_name,
                page_no=image.page_no,
                original_url=image.original_url,
                display_url=image.display_url,
            ) for image in _selected_images(draft, evidence, selected_citations)],
        )
    logger.info(
        "answer_request_complete model_id=%s result=success",
        getattr(app.state, "answer_model_id", None),
    )
    return response


def _answer_response(question: str, evidence: EvidenceBundle) -> AnswerResponse:
    """Generate an answer with source pages and images selected from shared evidence."""
    return _build_answer_response(_generate_answer(question, evidence), evidence)


def search(req: EvidenceRequest):
    """Build the shared evidence bundle without generating an answer."""
    try:
        return _retrieve_evidence(req)
    except Exception as exc:
        logger.warning("search_retrieval_failed error_type=%s", type(exc).__name__)
        raise _retrieval_unavailable() from exc


@app.post("/search", response_model=SearchResponse, response_model_exclude_none=True,
          responses={503: {"model": ApiErrorEnvelope}}, name="search",
          operation_id="search_search_post")
def search_endpoint(req: EvidenceRequest):
    """Return the public search evidence fields without generating an answer."""
    return _public_search_response(search(req))


@app.post("/answer", response_model=AnswerResponse, response_model_exclude_none=True,
          responses={502: {"model": ApiErrorEnvelope}, 503: {"model": ApiErrorEnvelope},
                     504: {"model": ApiErrorEnvelope}, 500: {"model": ApiErrorEnvelope}})
def answer(req: AnswerRequest):
    """Generate a cited answer using the same evidence returned by ``/search``."""
    _require_answer_graph()
    started_at = perf_counter()
    try:
        evidence = _retrieve_evidence(req)
    except Exception as exc:
        logger.warning(
            "answer_retrieval_complete model_id=%s elapsed_ms=%d result=error error_type=%s",
            getattr(app.state, "answer_model_id", None),
            round((perf_counter() - started_at) * 1000),
            type(exc).__name__,
        )
        raise _retrieval_unavailable() from exc
    logger.info(
        "answer_retrieval_complete model_id=%s elapsed_ms=%d result=success evidence_windows=%d",
        getattr(app.state, "answer_model_id", None),
        round((perf_counter() - started_at) * 1000),
        len(evidence.evidence_windows),
    )
    try:
        return _answer_response(req.question, evidence)
    except HTTPException as exc:
        error_type = exc.detail.get("error", "HTTPException") if isinstance(exc.detail, dict) else "HTTPException"
        logger.warning(
            "answer_request_complete model_id=%s result=error error_type=%s",
            getattr(app.state, "answer_model_id", None), error_type,
        )
        raise
    except Exception as exc:
        logger.warning(
            "answer_request_complete model_id=%s result=error error_type=%s",
            getattr(app.state, "answer_model_id", None), type(exc).__name__,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "error": "internal_error",
                "message": "The answer response could not be prepared",
            },
        ) from exc


def _stream_answer_events(req: AnswerRequest):
    """Yield staged retrieval/generation progress events and the final answer payload."""
    model_id = getattr(app.state, "answer_model_id", None)
    yield _format_sse("progress", {"step": "retrieve_start", "message": "正在检索相关手册与图纸…"})
    retrieval_started = perf_counter()
    try:
        evidence = _retrieve_evidence(req)
    except Exception as exc:
        logger.warning(
            "answer_retrieval_complete model_id=%s elapsed_ms=%d result=error error_type=%s",
            model_id,
            round((perf_counter() - retrieval_started) * 1000),
            type(exc).__name__,
        )
        yield _format_sse("error", {
            "status": 503,
            "error": "evidence_unavailable",
            "message": "The retrieval backend is unavailable",
        })
        return

    retrieval_elapsed_ms = round((perf_counter() - retrieval_started) * 1000)
    logger.info(
        "answer_retrieval_complete model_id=%s elapsed_ms=%d result=success evidence_windows=%d",
        model_id,
        retrieval_elapsed_ms,
        len(evidence.evidence_windows),
    )
    readable_hits = _readable_citations(evidence.citations)
    yield _format_sse("progress", {
        "step": "retrieve_done",
        "hit_count": len(evidence.evidence_windows),
        "elapsed_ms": retrieval_elapsed_ms,
        "sources": [item.model_dump(exclude_none=True) for item in readable_hits],
    })

    yield _format_sse("progress", {"step": "generate_start", "message": "正在结合证据生成回答…"})
    generation_started = perf_counter()
    try:
        answerer = getattr(app.state, "answerer", None)
        if answerer is not None and hasattr(answerer, "generate_stream"):
            draft = None
            try:
                for kind, item in answerer.generate_stream(req.question, evidence):
                    if kind == "delta":
                        yield _format_sse("delta", {"delta": item})
                    elif kind == "draft":
                        draft = item
            except (AnswerFormatError, ValidationError) as exc:
                logger.warning("answer_generation_failed model_id=%s error_type=%s", model_id, type(exc).__name__)
                raise _bad_gateway("invalid_answer_response", "The answer backend returned an invalid response") from exc
            except AnswerBackendError as exc:
                logger.warning("answer_generation_failed model_id=%s error_type=%s", model_id, type(exc).__name__)
                raise _answer_backend_http_error(exc) from exc
            if draft is None:
                raise _bad_gateway("invalid_answer_response", "The answer backend returned an invalid response")
            response = _build_answer_response(draft, evidence)
        else:
            response = _answer_response(req.question, evidence)
    except HTTPException as exc:
        error_payload = _error_payload_from_http(exc)
        logger.warning(
            "answer_request_complete model_id=%s result=error error_type=%s",
            model_id, error_payload["error"],
        )
        yield _format_sse("error", error_payload)
        return
    except Exception as exc:
        logger.warning(
            "answer_request_complete model_id=%s result=error error_type=%s",
            model_id, type(exc).__name__,
        )
        yield _format_sse("error", {
            "status": 500,
            "error": "internal_error",
            "message": "The answer response could not be prepared",
        })
        return

    yield _format_sse("progress", {
        "step": "generate_done",
        "elapsed_ms": round((perf_counter() - generation_started) * 1000),
        "message": "回答生成完成",
    })
    yield _format_sse("result", response.model_dump(exclude_none=True))


@app.post("/answer/stream",
          responses={502: {"model": ApiErrorEnvelope}, 503: {"model": ApiErrorEnvelope},
                     504: {"model": ApiErrorEnvelope}, 500: {"model": ApiErrorEnvelope}})
def answer_stream(req: AnswerRequest):
    """Stream staged retrieval and generation progress via SSE, then emit the final AnswerResponse."""
    _require_answer_graph()
    return StreamingResponse(
        _stream_answer_events(req),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
