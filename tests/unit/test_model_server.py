"""Tests for local persistent embedding/rerank model server and HTTP clients."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from qy_rag.embedding.bge_m3 import BgeM3Embedder
from qy_rag.retrieval.reranker import CrossEncoderReranker
from qy_rag.serving.model_server import create_model_server_app


class _FakeEmbeddings:
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(text)), 1.0] for text in texts]


class _FakeReranker:
    def score(self, query: str, texts: list[str]) -> list[float]:
        return [float(len(query) + len(text)) for text in texts]


def test_model_server_endpoints_health_embed_and_rerank() -> None:
    app = create_model_server_app(
        embedder=SimpleNamespace(embeddings=_FakeEmbeddings()),
        reranker=_FakeReranker(),
        device="cpu",
    )
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["embedding_loaded"] is True
        assert body["reranker_loaded"] is True

        embed = client.post("/embed", json={"texts": ["abc", "hello"]})
        assert embed.status_code == 200
        assert embed.json() == {"vectors": [[3.0, 1.0], [5.0, 1.0]]}
        assert client.post("/embed", json={"texts": []}).json() == {"vectors": []}

        rerank = client.post("/rerank", json={"query": "q", "texts": ["ab", "cdef"]})
        assert rerank.status_code == 200
        assert rerank.json() == {"scores": [3.0, 5.0]}
        assert client.post("/rerank", json={"query": "q", "texts": []}).json() == {"scores": []}


def test_embedder_and_reranker_use_remote_model_server(monkeypatch) -> None:
    app = create_model_server_app(
        embedder=SimpleNamespace(embeddings=_FakeEmbeddings()),
        reranker=_FakeReranker(),
        device="cpu",
    )
    with TestClient(app) as test_client:
        monkeypatch.setattr(
            httpx, "Client",
            lambda *args, **kwargs: test_client,
        )
        embedder = BgeM3Embedder("models/nonexistent", model_server_url="http://127.0.0.1:8001")
        assert embedder.embeddings.embed_query("abc") == [3.0, 1.0]
        assert embedder.embeddings.embed_documents(["a", "bc"]) == [[1.0, 1.0], [2.0, 1.0]]

        reranker = CrossEncoderReranker("models/nonexistent", model_server_url="http://127.0.0.1:8001")
        reranker.warmup()
        assert reranker.score("q", ["ab", "cdef"]) == [3.0, 5.0]


def test_model_server_url_rejects_remote_http() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        BgeM3Embedder("models/bge-m3", model_server_url="http://10.0.0.5:8001")
    with pytest.raises(ValueError, match="HTTPS"):
        CrossEncoderReranker("models/bge-reranker-v2-m3", model_server_url="http://example.com:8001")


def test_model_server_rerank_returns_503_when_reranker_disabled() -> None:
    app = create_model_server_app(
        embedder=SimpleNamespace(embeddings=_FakeEmbeddings()),
        reranker_model="",
        device="cpu",
    )
    with TestClient(app) as client:
        resp = client.post("/rerank", json={"query": "q", "texts": ["doc1"]})
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Reranker model is not loaded"
