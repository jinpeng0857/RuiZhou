"""试点运维安全网单元测试：/ready 依赖探活与 Qdrant 历史代次清理。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from qy_rag.api import main


def _load_cleanup_module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "cleanup_stale_qdrant_points.py"
    spec = importlib.util.spec_from_file_location("cleanup_stale_qdrant_points", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_health_timeout_falls_back_to_60_without_reading_dotenv_or_db(monkeypatch):
    for bad_value in ("", "abc", "nan", "inf", "0", "-5"):
        if bad_value == "":
            monkeypatch.delenv("QY_RAG_ANSWER_TIMEOUT_SECONDS", raising=False)
        else:
            monkeypatch.setenv("QY_RAG_ANSWER_TIMEOUT_SECONDS", bad_value)
        response = TestClient(main.app).get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["answer_timeout_seconds"] == 60.0
        assert body["rewrite_timeout_seconds"] == 30.0
        assert body["client_timeout_seconds"] == 105.0

    monkeypatch.setenv("QY_RAG_ANSWER_TIMEOUT_SECONDS", "90")
    response = TestClient(main.app).get("/health")
    assert response.status_code == 200
    assert response.json()["answer_timeout_seconds"] == 90.0


def test_ready_returns_200_when_dependencies_ok(monkeypatch):
    monkeypatch.setattr(main, "_check_postgres_ready", lambda: "ok")
    monkeypatch.setattr(main, "_check_qdrant_ready", lambda: "ok")

    response = TestClient(main.app).get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"postgres": "ok", "qdrant": "ok"}}


def test_ready_returns_503_when_postgres_config_missing_or_raises(monkeypatch):
    from qy_rag.storage import database_config

    monkeypatch.setattr(main, "_check_qdrant_ready", lambda: "ok")
    monkeypatch.setattr(database_config, "get_database_url", lambda: None)
    resp_missing = TestClient(main.app).get("/ready")
    assert resp_missing.status_code == 503
    assert resp_missing.json() == {"status": "degraded", "checks": {"postgres": "error", "qdrant": "ok"}}

    def _boom():
        raise RuntimeError("postgresql://admin:secret_pw@db:5432/qy_rag")

    monkeypatch.setattr(database_config, "get_database_url", _boom)
    resp_err = TestClient(main.app).get("/ready")
    assert resp_err.status_code == 503
    assert resp_err.json() == {"status": "degraded", "checks": {"postgres": "error", "qdrant": "ok"}}
    assert "secret_pw" not in resp_err.text


def test_ready_returns_503_when_qdrant_fails(monkeypatch):
    monkeypatch.setattr(main, "_check_postgres_ready", lambda: "ok")
    monkeypatch.setattr(main, "_check_qdrant_ready", lambda: "error")

    response = TestClient(main.app).get("/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "checks": {"postgres": "ok", "qdrant": "error"}}


def test_cleanup_stale_qdrant_points_dry_run_and_apply(monkeypatch, tmp_path):
    mod = _load_cleanup_module()
    active_scopes = {"doc1": ("a" * 64, "gen-2")}
    monkeypatch.setattr(mod, "load_active_index_scopes", lambda *_a, **_kw: active_scopes)

    points = [
        SimpleNamespace(id="p-active", payload={"metadata": {"doc_id": "doc1", "release_id": "a" * 64, "index_generation": "gen-2"}}),
        SimpleNamespace(id="p-old-gen", payload={"metadata": {"doc_id": "doc1", "release_id": "a" * 64, "index_generation": "gen-1"}}),
        SimpleNamespace(id="p-old-doc", payload={"metadata": {"doc_id": "doc2", "release_id": "b" * 64, "index_generation": "gen-1"}}),
    ]

    class _FakeClient:
        def __init__(self):
            self.deleted = []

        def scroll(self, **_kw):
            return points, None

        def delete(self, *, collection_name, points_selector, wait):
            self.deleted.extend(points_selector.points)
            return SimpleNamespace(status="completed")

        def close(self):
            pass

    client = _FakeClient()
    dry = mod.cleanup_stale_points(
        data_dir=tmp_path, qdrant_url="http://127.0.0.1:6333", collection="c", apply=False, client=client,
    )
    assert dry == {"total_points": 3, "active_points": 1, "protected_points": 0, "stale_points": 2, "deleted_points": 0, "applied": False}
    assert client.deleted == []

    applied = mod.cleanup_stale_points(
        data_dir=tmp_path, qdrant_url="http://127.0.0.1:6333", collection="c", apply=True, client=client,
    )
    assert applied == {"total_points": 3, "active_points": 1, "protected_points": 0, "stale_points": 2, "deleted_points": 2, "applied": True}
    assert client.deleted == ["p-old-gen", "p-old-doc"]


def test_cleanup_refuses_when_active_scopes_empty(monkeypatch, tmp_path):
    mod = _load_cleanup_module()
    monkeypatch.setattr(mod, "load_active_index_scopes", lambda *_a, **_kw: {})
    with pytest.raises(RuntimeError, match="No active releases"):
        mod.cleanup_stale_points(
            data_dir=tmp_path, qdrant_url="http://127.0.0.1:6333", collection="c", apply=True,
        )


def _write_staged_bundle(root, doc_id, release_id, generation):
    import hashlib
    import json
    processed = root / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    metadata = {"doc_id": doc_id, "release_id": release_id,
                "index_generation": generation, "chunk_id": "staged-child"}
    outputs = {}
    for suffix in ("parents", "chunks"):
        path = processed / f"{doc_id}_{suffix}.jsonl"
        content = json.dumps({"page_content": "staged", "metadata": metadata}) + "\n"
        path.write_text(content, encoding="utf-8")
        outputs[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (processed / f"{doc_id}_chunk_cache.json").write_text(
        json.dumps({"outputs": outputs}), encoding="utf-8")


def test_cleanup_preserves_unpublished_local_generation(monkeypatch, tmp_path):
    mod = _load_cleanup_module()
    monkeypatch.setattr(mod, "load_active_index_scopes", lambda *_a, **_kw: {"doc1": ("a" * 64, "old")})
    _write_staged_bundle(tmp_path, "doc1", "a" * 64, "staged")
    deleted = []
    points = [SimpleNamespace(id="new-point", payload={"metadata": {
        "doc_id": "doc1", "release_id": "a" * 64, "index_generation": "staged"}})]
    client = SimpleNamespace(
        scroll=lambda **_kw: (points, None),
        delete=lambda **kw: deleted.extend(kw["points_selector"].points),
    )
    result = mod.cleanup_stale_points(data_dir=tmp_path, qdrant_url="http://127.0.0.1:6333",
                                      collection="c", apply=True, client=client)
    assert deleted == []
    assert result["protected_points"] == 1


def test_cleanup_preserves_points_without_verifiable_identity(monkeypatch, tmp_path):
    mod = _load_cleanup_module()
    monkeypatch.setattr(mod, "load_active_index_scopes", lambda *_a, **_kw: {"doc1": ("a" * 64, "current")})
    deleted = []
    points = [SimpleNamespace(id="unknown", payload={"metadata": {"doc_id": "doc2"}})]
    client = SimpleNamespace(scroll=lambda **_kw: (points, None),
                             delete=lambda **kw: deleted.extend(kw["points_selector"].points))
    result = mod.cleanup_stale_points(data_dir=tmp_path, qdrant_url="http://127.0.0.1:6333",
                                      collection="c", apply=True, client=client)
    assert deleted == []
    assert result["protected_points"] == 1


@pytest.mark.parametrize("nested_generation", ["old", None])
def test_cleanup_preserves_conflicting_top_level_and_nested_scope(monkeypatch, tmp_path, nested_generation):
    mod = _load_cleanup_module()
    monkeypatch.setattr(mod, "load_active_index_scopes", lambda *_a, **_kw: {"doc1": ("a" * 64, "current")})
    point = SimpleNamespace(id="conflict", payload={
        "doc_id": "doc1", "release_id": "a" * 64, "index_generation": "current",
        "metadata": {"doc_id": "doc1", "release_id": "a" * 64, "index_generation": nested_generation}})
    client = SimpleNamespace(scroll=lambda **_kw: ([point], None))
    result = mod.cleanup_stale_points(data_dir=tmp_path, qdrant_url="http://localhost:6333",
                                      collection="collection", client=client)
    assert result["stale_points"] == 0
    assert result["protected_points"] == 1
