from __future__ import annotations

import pytest

from scripts import build_chunks

_RAW_LAYOUT_WARNING = r"^doc_layout\.json 未有最新清洗结果，暂使用原始布局。"


def test_build_chunks_help_describes_row_grouped_tables(capsys):
    with pytest.raises(SystemExit) as exc_info:
        build_chunks.main(["--help"])

    assert exc_info.value.code == 0
    assert "完整逻辑行" in capsys.readouterr().out


def test_oversized_table_notice_describes_complete_row_groups(monkeypatch, capsys):
    monkeypatch.setattr(
        build_chunks,
        "run_ingestion",
        lambda **kwargs: {
            "status": "succeeded",
            "documents": 1,
            "parents": 2,
            "chunks": 2,
            "duplicate_chunks_removed": 0,
            "duplicate_page_groups": 0,
            "linked_image_text": 0,
            "json_validated": 4,
            "asset_failures": 0,
            "document_asset_failures": [],
            "binding_failures": 0,
            "oversized_tables": 1,
        },
    )

    assert build_chunks.main([]) == 0
    output = capsys.readouterr().out
    assert "表格检索块仍超过指定 chunk_size" in output
    assert "按完整数据行分组保留" in output
    assert "oversized_atomic" in output


def test_build_chunks_limits_generation_to_selected_document(monkeypatch):
    calls = []
    monkeypatch.setattr(build_chunks, "run_ingestion", lambda **kwargs: calls.append(kwargs) or {
        "status": "succeeded",
        "documents": 0, "parents": 0, "chunks": 0, "duplicate_chunks_removed": 0,
        "duplicate_page_groups": 0, "linked_image_text": 0, "json_validated": 0,
        "asset_failures": 0, "document_asset_failures": [], "binding_failures": 0,
        "oversized_tables": 0,
    })

    assert build_chunks.main(["--doc-id", "doc-a", "--doc-id", "doc-b"]) == 0

    assert calls[0]["doc_ids"] == {"doc-a", "doc-b"}

def test_postgres_chunk_run_rejects_missing_pdf_before_registering(tmp_path):
    import json
    from types import SimpleNamespace
    import pytest
    from qy_rag.ingestion.pipeline import _start_postgres_chunk_run

    layout = tmp_path / "doc_layout.json"
    layout.write_text(json.dumps({"doc_id": "doc", "source_path": "missing.pdf"}),
                      encoding="utf-8")
    state = SimpleNamespace(uses_postgres=True, start_run=lambda *args, **kwargs: None)
    with pytest.raises(FileNotFoundError, match="PDF"):
        _start_postgres_chunk_run(state, layout, tmp_path, model_path="model",
                                  chunk_size=500, chunk_overlap=0,
                                  require_cleaned=False, business_version=None)


def test_rechunking_restores_source_identity_and_publishes_valid_pair(tmp_path, monkeypatch):
    from copy import deepcopy
    import json
    from types import SimpleNamespace
    import pymupdf
    from qy_rag.ingestion import pipeline
    from qy_rag.ingestion.assets import AssetBundle
    from qy_rag.ingestion.chunk_pipeline import (
        read_published_chunk_pair, write_documents_jsonl,
    )
    from qy_rag.storage.stage_cache import save_stage_receipt

    source_pdf = tmp_path / "manual.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(source_pdf)
    layout = tmp_path / "interim" / "doc_layout.json"
    layout.parent.mkdir()
    layout.write_text(json.dumps({"doc_id": "doc", "source_path": "manual.pdf",
                                  "parser": "opendataloader"}), encoding="utf-8")
    parent = SimpleNamespace(page_content="parent", metadata={"parent_id": "p"})
    child = SimpleNamespace(page_content="child", metadata={
        "doc_id": "doc", "chunk_id": "c", "parent_id": "p",
    })
    monkeypatch.setattr(pipeline, "load_documents_with_assets",
                        lambda *args, **kwargs: ([], AssetBundle()))
    monkeypatch.setattr(pipeline, "split_documents",
                        lambda *args, **kwargs: pipeline.DocumentBundle([deepcopy(parent)], [deepcopy(child)]))
    monkeypatch.setattr(pipeline, "validate_chunk_documents", lambda *args, **kwargs: None)
    monkeypatch.setattr(pipeline, "clean_chunk_documents", lambda chunks, **kwargs: (
        chunks, {"binding_failures": [], "duplicate_chunks_removed": 0, "linked_image_text": 0}))
    with pytest.warns(UserWarning, match=_RAW_LAYOUT_WARNING):
        pipeline.run_ingestion(data_dir=tmp_path)

    processed = tmp_path / "processed"
    parents_path = processed / "doc_parents.jsonl"
    children_path = processed / "doc_chunks.jsonl"
    receipt_path = processed / "doc_chunk_cache.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    bundle = read_published_chunk_pair(children_path)
    for document in [*bundle.parents, *bundle.children]:
        document.metadata.pop("source_pdf_sha256")
    write_documents_jsonl(bundle.parents, parents_path)
    write_documents_jsonl(bundle.children, children_path)
    save_stage_receipt(receipt_path, receipt["fingerprint"],
                       [parents_path, children_path], receipt["result"])
    with pytest.warns(UserWarning, match=_RAW_LAYOUT_WARNING):
        result = pipeline.run_ingestion(data_dir=tmp_path)

    upgraded = read_published_chunk_pair(children_path)
    expected_hash = pipeline.file_sha256(source_pdf)
    assert result["chunk_recomputations"] == 1
    assert [document.page_content for document in upgraded.parents] == ["parent"]
    assert [document.page_content for document in upgraded.children] == ["child"]
    assert all(document.metadata["source_pdf_sha256"] == expected_hash
               for document in [*upgraded.parents, *upgraded.children])


@pytest.mark.parametrize("failure", ["serialization", "child-install", "receipt-install", "interrupt"])
def test_chunk_replacement_preserves_previous_pair(tmp_path, monkeypatch, failure):
    import json
    from types import SimpleNamespace
    import pytest
    from qy_rag.ingestion import pipeline
    from qy_rag.ingestion.assets import AssetBundle
    from qy_rag.ingestion.chunk_pipeline import read_published_chunk_pair

    source_pdf = tmp_path / "manual.pdf"
    import pymupdf
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(source_pdf)
    layout = tmp_path / "interim" / "doc_layout.json"
    layout.parent.mkdir()
    layout.write_text(json.dumps({"doc_id": "doc", "source_path": "manual.pdf",
                                  "parser": "opendataloader"}), encoding="utf-8")
    parent = SimpleNamespace(page_content="parent", metadata={"parent_id": "p"})
    child = SimpleNamespace(page_content="child", metadata={"doc_id": "doc", "chunk_id": "c", "parent_id": "p"})
    monkeypatch.setattr(pipeline, "load_documents_with_assets",
                        lambda *args, **kwargs: ([], AssetBundle()))
    monkeypatch.setattr(pipeline, "split_documents",
                        lambda *args, **kwargs: pipeline.DocumentBundle([parent], [child]))
    monkeypatch.setattr(pipeline, "validate_chunk_documents", lambda *args, **kwargs: None)
    monkeypatch.setattr(pipeline, "clean_chunk_documents", lambda chunks, **kwargs: (
        chunks, {"binding_failures": [], "duplicate_chunks_removed": 0, "linked_image_text": 0}))
    with pytest.warns(UserWarning, match=_RAW_LAYOUT_WARNING):
        pipeline.run_ingestion(data_dir=tmp_path)
    previous = {path: path.read_bytes() for path in (tmp_path / "processed").glob("doc_*")}
    assert len(previous) == 3
    parent.page_content = "replacement"
    child.page_content = "replacement"
    if failure == "serialization":
        child.metadata["invalid"] = object()
        error = TypeError
    else:
        target = "doc_chunk_cache.json" if failure == "receipt-install" else "doc_chunks.jsonl"
        error = KeyboardInterrupt if failure == "interrupt" else OSError
        replace = pipeline.os.replace

        def fail_install(candidate, destination):
            if destination.name == target and candidate.name == target:
                if failure == "interrupt":
                    replace(candidate, destination)
                raise error("injected install failure")
            replace(candidate, destination)

        monkeypatch.setattr(pipeline.os, "replace", fail_install)
    with pytest.warns(UserWarning, match=_RAW_LAYOUT_WARNING), pytest.raises(error):
        pipeline.run_ingestion(data_dir=tmp_path, chunk_size=501)
    assert {path: path.read_bytes() for path in previous} == previous
    children = tmp_path / "processed" / "doc_chunks.jsonl"
    published = read_published_chunk_pair(children).children[0]
    assert published.page_content == "child"
    assert published.metadata["source_pdf_sha256"] == pipeline.file_sha256(source_pdf)
    children.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid chunk publication") as exc_info:
        read_published_chunk_pair(children)
    assert "digest mismatch" not in str(exc_info.value)
    assert str(children) not in str(exc_info.value)
    children.write_bytes(previous[children])
    source_pdf.unlink()
    with pytest.warns(UserWarning, match=_RAW_LAYOUT_WARNING), pytest.raises(
        FileNotFoundError, match="Source PDF"
    ):
        pipeline.run_ingestion(data_dir=tmp_path)
    assert {path: path.read_bytes() for path in previous} == previous
    receipt = tmp_path / "processed" / "doc_chunk_cache.json"
    receipt.unlink()
    with pytest.warns(UserWarning, match=_RAW_LAYOUT_WARNING), pytest.raises(
        FileNotFoundError, match="Source PDF"
    ):
        pipeline.run_ingestion(data_dir=tmp_path)
    assert (tmp_path / "processed" / "doc_chunks.jsonl").read_bytes() == previous[
        tmp_path / "processed" / "doc_chunks.jsonl"]


def test_failed_chunk_preparation_does_not_start_postgres_publication(tmp_path, monkeypatch):
    import json
    import pymupdf

    from qy_rag.ingestion import pipeline
    from qy_rag.storage import postgres

    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(tmp_path / "manual.pdf")
    layout = tmp_path / "interim" / "doc_layout.json"
    layout.parent.mkdir()
    layout.write_text(json.dumps({"doc_id": "doc", "source_path": "manual.pdf",
                                  "parser": "opendataloader"}), encoding="utf-8")
    events = []

    class State:
        uses_postgres = True

        def acquire_document_locks(self, doc_ids):
            events.append(("lock", doc_ids))

        def start_run(self, *_args, **_kwargs):
            pytest.fail("preparation must finish before opening the publication run")

        def close(self):
            events.append(("close", None))

    def fail_preparation(*_args, **_kwargs):
        raise OSError("cannot read chunk input")

    monkeypatch.setattr(postgres, "PostgresIngestionStateStore", lambda *_a, **_k: State())
    monkeypatch.setattr(pipeline, "_chunk_stage_fingerprint", fail_preparation)
    with pytest.warns(UserWarning, match=_RAW_LAYOUT_WARNING):
        with pytest.raises(OSError, match="cannot read chunk input"):
            pipeline.run_ingestion(data_dir=tmp_path, database_url="test")
    assert events == [("lock", {"doc"}), ("close", None)]

def test_local_publication_compare_and_set_prevents_stale_cutover(tmp_path):
    from qy_rag.storage.ingestion_state import IngestionStateStore, read_local_index_scopes

    path = tmp_path / "ingestion.sqlite3"
    state = IngestionStateStore(path)
    try:
        old_release = "a" * 64
        state.ensure_index_publications("manuals", [("doc", old_release, None)])
        stale_scope = (old_release, None)
        state.publish_index_scope("manuals", "doc", old_release, "latest",
                                  expected_scope=stale_scope)
        with pytest.raises(RuntimeError, match="changed concurrently"):
            state.publish_index_scope("manuals", "doc", old_release, "stale",
                                      expected_scope=stale_scope)
        assert read_local_index_scopes(path, "manuals") == [("doc", old_release, "latest")]
    finally:
        state.close()


def test_previous_generation_keeps_its_asset_manifest(tmp_path):
    import json
    from qy_rag.storage.asset_manifest import load_document_assets, snapshot_document_assets

    assets = tmp_path / "assets" / "doc"
    assets.mkdir(parents=True)
    manifest = assets / "assets.jsonl"
    for name in ("old", "new"):
        (assets / f"{name}.png").write_bytes(name.encode())
        manifest.write_text(json.dumps({
            "doc_id": "doc", "asset_ref": f"assets/doc/{name}.png",
        }), encoding="utf-8")
        snapshot_document_assets(tmp_path, "doc", name)
    assert [item["asset_ref"] for item in load_document_assets(
        tmp_path, "doc", index_generation="old")] == ["assets/doc/old.png"]
    assert [item["asset_ref"] for item in load_document_assets(
        tmp_path, "doc", index_generation="new")] == ["assets/doc/new.png"]
