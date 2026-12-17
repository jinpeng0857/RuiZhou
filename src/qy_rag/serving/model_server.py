"""本地常驻 Embedding 与 Reranker 模型服务。

一次性将 BGE-M3 与 BGE-Reranker 加载并常驻显存/内存，供主 API 与 CLI 脚本复用，
避免重启主服务或反复执行脚本时的模型冷启动开销。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from qy_rag.embedding.bge_m3 import BgeM3Embedder
from qy_rag.retrieval.reranker import CrossEncoderReranker


class EmbedRequest(BaseModel):
    texts: list[str] = Field(default_factory=list)


class EmbedResponse(BaseModel):
    vectors: list[list[float]]


class RerankRequest(BaseModel):
    query: str
    texts: list[str] = Field(default_factory=list)


class RerankResponse(BaseModel):
    scores: list[float]


def create_model_server_app(
    *,
    embedding_model: str | Path = "models/bge-m3",
    reranker_model: str | Path = "models/bge-reranker-v2-m3",
    device: str = "cuda",
    embedder: Any | None = None,
    reranker: Any | None = None,
) -> FastAPI:
    """创建本地常驻模型服务 FastAPI 应用。"""

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        loaded_embedder = embedder or BgeM3Embedder(
            embedding_model, device=device, model_server_url="",
        )
        loaded_reranker = reranker
        if loaded_reranker is None and str(reranker_model).strip():
            loaded_reranker = CrossEncoderReranker(
                reranker_model, device=device, model_server_url="",
            )
            loaded_reranker.warmup()
        application.state.embedder = loaded_embedder
        application.state.reranker = loaded_reranker
        yield

    app = FastAPI(title="qy_rag_model_server", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "device": device,
            "embedding_model": str(embedding_model),
            "reranker_model": str(reranker_model),
            "embedding_loaded": getattr(app.state, "embedder", None) is not None,
            "reranker_loaded": getattr(app.state, "reranker", None) is not None,
        }

    @app.post("/embed", response_model=EmbedResponse)
    def embed(req: EmbedRequest) -> EmbedResponse:
        if not req.texts:
            return EmbedResponse(vectors=[])
        vectors = app.state.embedder.embeddings.embed_documents(req.texts)
        return EmbedResponse(vectors=vectors)

    @app.post("/rerank", response_model=RerankResponse)
    def rerank(req: RerankRequest) -> RerankResponse:
        if not req.texts:
            return RerankResponse(scores=[])
        active_reranker = getattr(app.state, "reranker", None)
        if active_reranker is None:
            raise HTTPException(status_code=503, detail="Reranker model is not loaded")
        scores = active_reranker.score(req.query, req.texts)
        return RerankResponse(scores=scores)

    return app
