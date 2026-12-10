"""回归测试：REVIEW_REQUIRED 透传与门禁、以及 release_id 资产清单解析。"""
from __future__ import annotations

import json
from pathlib import Path

from scripts import clean_layouts
from qy_rag.storage.asset_manifest import load_document_assets, snapshot_document_assets


def test_load_document_assets_prefers_current_manifest_for_same_release(tmp_path: Path):
    doc_id = "doc123"
    release_id = "sha_same_pdf"
    asset_dir = tmp_path / "assets" / doc_id
    asset_dir.mkdir(parents=True)
    img1 = asset_dir / "fig1.png"
    img2 = asset_dir / "vector_p1.png"
    img1.write_bytes(b"png1")
    img2.write_bytes(b"png2")

    old_record = {
        "doc_id": doc_id,
        "element_id": f"{doc_id}_fig_0001",
        "asset_ref": f"assets/{doc_id}/fig1.png",
        "source_pdf_sha256": release_id,
    }
    new_record = {
        "doc_id": doc_id,
        "element_id": f"{doc_id}_vector_page_0001",
        "asset_ref": f"assets/{doc_id}/vector_p1.png",
        "source_pdf_sha256": release_id,
    }
    manifest = asset_dir / "assets.jsonl"
    manifest.write_text(json.dumps(old_record) + "\n", encoding="utf-8")
    snapshot_document_assets(tmp_path, doc_id, release_id, source_sha256=release_id)

    # 重建同一 PDF 的资产清单（新增矢量页）后，不应被陈旧的 <release_id>.jsonl 覆盖
    manifest.write_text(
        json.dumps(old_record) + "\n" + json.dumps(new_record) + "\n",
        encoding="utf-8",
    )
    loaded = load_document_assets(tmp_path, doc_id, release_id=release_id)
    assert {r["element_id"] for r in loaded} == {
        f"{doc_id}_fig_0001",
        f"{doc_id}_vector_page_0001",
    }

    # 当 assets.jsonl 已被新版本 PDF 替换时，旧 release_id 仍回退到历史快照
    newer_record = dict(old_record, source_pdf_sha256="sha_newer_pdf")
    manifest.write_text(json.dumps(newer_record) + "\n", encoding="utf-8")
    loaded_legacy = load_document_assets(tmp_path, doc_id, release_id=release_id)
    assert [r["element_id"] for r in loaded_legacy] == [f"{doc_id}_fig_0001"]


def test_clean_layouts_warns_and_optionally_blocks_review_required(tmp_path: Path, capsys):
    doc_id = "doc_review_01"
    interim = tmp_path / "interim"
    interim.mkdir(parents=True)
    (interim / f"{doc_id}_layout.json").write_text(
        json.dumps({"doc_id": doc_id, "parser": "opendataloader", "source_path": "a.pdf", "pages": []}),
        encoding="utf-8",
    )
    manifest_dir = tmp_path / "parser_runs" / doc_id
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(
        json.dumps({"doc_id": doc_id, "status": "REVIEW_REQUIRED"}),
        encoding="utf-8",
    )

    rc = clean_layouts.main(["--data-dir", str(tmp_path), "--fail-on-review-required"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "REVIEW_REQUIRED" in captured.err
    assert doc_id in captured.err
    assert not (tmp_path / "cleaned").exists()
