"""验证原图服务与检索图片元数据，不启动真实向量库。"""
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from qy_rag.api import main
from qy_rag.retrieval.retriever import EvidenceWindow

def test_search_returns_original_and_enhanced_urls_and_serves_bytes(tmp_path, monkeypatch):
    source_dir = tmp_path / "assets" / "manual"
    (source_dir / "enhanced").mkdir(parents=True)
    (source_dir / "original.png").write_bytes(b"original")
    (source_dir / "enhanced" / "display.png").write_bytes(b"enhanced")
    image = {"doc_id": "manual", "figure_id": "f1", "figure_title": "图 1 刀头爆炸图",
             "heading_path": ["刀头"], "page_no": 1,
             "asset_ref": "assets/manual/original.png",
             "enhanced_ref": "assets/manual/enhanced/display.png",
             "display_ref": "assets/manual/enhanced/display.png",
             "source_chunk_ids": ["c1"]}
    window = EvidenceWindow(page_content="刀头说明", metadata={
        "doc_id": "manual", "parent_id": "p1", "matched_chunk_id": "c1",
        "images": [image], "page_numbers": [1], "source_chunks": []})
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "_active_release_snapshot", lambda: (("manual", "a" * 64),))
    monkeypatch.setattr(main, "_retrieval_graph", lambda top_k: SimpleNamespace(
        invoke=lambda query: {"evidence_windows": [window]}))
    client = TestClient(main.app)

    result = client.post("/search", json={"question": "刀头"})
    assert result.status_code == 200
    returned = result.json()["evidence_windows"][0]["images"][0]
    assert returned["figure_title"] == "图 1 刀头爆炸图"
    assert returned["original_url"] == "/assets/manual/original.png"
    assert returned["display_url"] == "/assets/manual/enhanced/display.png"
    assert client.get(returned["original_url"]).content == b"original"
    assert client.get(returned["display_url"]).content == b"enhanced"


def test_asset_endpoint_does_not_serve_nonimage_or_link_escape(tmp_path, monkeypatch, link_directory):
    folder = tmp_path / "assets" / "manual"
    folder.mkdir(parents=True)
    (folder / "secret.txt").write_text("do not expose", encoding="utf-8")
    outside_dir = tmp_path / "private"
    outside_dir.mkdir()
    private = outside_dir / "outside.png"
    private.write_bytes(b"outside")
    link_directory(folder / "escape", outside_dir)
    assert (folder / "escape" / private.name).resolve() == private
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    client = TestClient(main.app)

    assert client.get("/assets/manual/secret.txt").status_code == 404
    assert client.get("/assets/manual/escape/outside.png").status_code == 404
    assert client.get("/assets/manual/missing.png").status_code == 404
