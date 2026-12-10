"""API 的远程重排器模式、缓存身份与预热状态。"""
import httpx
import pytest

from qy_rag.api import main
from qy_rag.retrieval.reranker import CrossEncoderReranker


def test_api_uses_remote_reranker_without_local_model_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("QY_RAG_MODEL_SERVER_URL", "http://127.0.0.1:8001")
    requests = []

    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"scores": [0.8, 0.2]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
        main._clear_retrieval_caches()
        reranker = main._retrieval_reranker(str(tmp_path / "missing"), "cpu")
        assert reranker is not None
        assert reranker.score("query", ["relevant", "noise"]) == [0.8, 0.2]
        assert requests == ["/rerank"]
        main._clear_retrieval_caches()


def test_api_reranker_cache_changes_with_server_configuration(monkeypatch, tmp_path):
    main._clear_retrieval_caches()
    monkeypatch.setenv("QY_RAG_MODEL_SERVER_URL", "http://127.0.0.1:8001")
    first = main._retrieval_reranker(str(tmp_path), "cpu")
    monkeypatch.setenv("QY_RAG_MODEL_SERVER_URL", "http://127.0.0.1:8002")
    second = main._retrieval_reranker(str(tmp_path), "cpu")
    try:
        assert second is not first
        assert second._server_url == "http://127.0.0.1:8002"
    finally:
        first._client.close()
        second._client.close()
        main._clear_retrieval_caches()


def test_remote_reranker_warmup_rejects_unloaded_service(monkeypatch, tmp_path):
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={"status": "ok", "reranker_loaded": False}))) as client:
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
        reranker = CrossEncoderReranker(tmp_path, model_server_url="http://127.0.0.1:8001")
        with pytest.raises(RuntimeError, match="reranker"):
            reranker.warmup()


def test_retrieval_graph_identity_includes_remote_endpoint_and_reranker_path(monkeypatch):
    monkeypatch.setattr(main, "_retrieval_configuration", lambda: (
        "data", "embedding", "v1", "collection", "http://localhost:6333", "cpu", None))
    monkeypatch.setattr(main, "get_database_url", lambda: None)
    monkeypatch.setattr(main, "_cached_retrieval_graph", lambda *args: args)
    monkeypatch.setenv("QY_RAG_MODEL_SERVER_URL", "http://localhost:8001")
    monkeypatch.setenv("RERANKER_MODEL_PATH", "model-a")
    first = main._retrieval_graph(2)
    monkeypatch.setenv("QY_RAG_MODEL_SERVER_URL", "http://localhost:8002")
    second = main._retrieval_graph(2)
    monkeypatch.setenv("RERANKER_MODEL_PATH", "model-b")
    third = main._retrieval_graph(2)
    assert first[-2:] == ("model-a", "http://localhost:8001")
    assert second[-2:] == ("model-a", "http://localhost:8002")
    assert third[-2:] == ("model-b", "http://localhost:8002")


def test_vectorstore_cache_binds_explicit_remote_embedding_endpoint(monkeypatch):
    from types import SimpleNamespace
    from qy_rag.embedding import bge_m3
    from qy_rag.retrieval import qdrant_store

    monkeypatch.setattr(bge_m3, "BgeM3Embedder", lambda path, **kwargs:
        SimpleNamespace(embeddings=kwargs["model_server_url"]))
    monkeypatch.setattr(qdrant_store, "QdrantChunkStore", lambda **kwargs:
        SimpleNamespace(connect=lambda: kwargs["embedding"]))
    main._clear_retrieval_caches()
    args = ("embedding", "v1", "collection", "http://localhost:6333", "cpu", None)
    assert main._retrieval_vectorstore(*args, "http://localhost:8001") == "http://localhost:8001"
    assert main._retrieval_vectorstore(*args, "http://localhost:8002") == "http://localhost:8002"
    main._clear_retrieval_caches()
