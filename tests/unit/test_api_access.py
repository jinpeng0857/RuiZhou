"""验证 HTTP 接口直接访问以及后端错误语义。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from qy_rag.api import main as api_main
from qy_rag.schemas.api import EvidenceBundle


@pytest.mark.parametrize("path,status,error", [
    ("/search", 200, None),
    ("/answer", 503, "generation_unavailable"),
    ("/answer/stream", 503, "generation_unavailable"),
])
def test_routes_without_credentials_preserve_backend_result(monkeypatch, path, status, error):
    monkeypatch.setattr(api_main, "_retrieve_evidence", lambda _request: EvidenceBundle())
    monkeypatch.setattr(api_main.app.state, "answer_graph", None, raising=False)

    response = TestClient(api_main.app).post(path, json={"question": "测试问题"})

    assert response.status_code == status
    if error:
        assert response.json()["detail"]["error"] == error
    else:
        assert response.json() == {"evidence_windows": [], "citations": []}


def test_health_and_image_bytes_are_available_without_credentials(tmp_path, monkeypatch):
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    image_bytes = b"\x89PNG\r\n\x1a\n"
    (assets_dir / "sample.png").write_bytes(image_bytes)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    client = TestClient(api_main.app)

    assert client.get("/health").status_code == 200
    response = client.get("/assets/sample.png")
    assert response.status_code == 200
    assert response.content == image_bytes
    assert client.get("/assets/missing.png").status_code == 404
