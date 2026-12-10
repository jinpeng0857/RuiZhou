"""End-to-end tests for extracted image assets in the existing chunk pipeline."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace

import pymupdf
import pytest

from qy_rag.ingestion import assets as assets_module
from qy_rag.ingestion.assets import persist_document_assets
from qy_rag.ingestion.pipeline import run_ingestion
from qy_rag.retrieval.qdrant_store import embedding_text_for
from qy_rag.schemas.document import (
    CellImageRecord, DocumentRecord, FigureRecord, LayoutBlockRecord, PageRecord,
    SectionRecord, TableCellRecord, TableRecord,
)
from scripts import build_chunks


class _Document:
    def __init__(self, page_content: str, metadata: dict):
        self.page_content = page_content
        self.metadata = metadata


def _install_lightweight_langchain(monkeypatch):
    core = ModuleType("langchain_core")
    documents = ModuleType("langchain_core.documents")
    documents.Document = _Document
    core.documents = documents
    monkeypatch.setitem(sys.modules, "langchain_core", core)
    monkeypatch.setitem(sys.modules, "langchain_core.documents", documents)


def _install_lightweight_tokenizer(monkeypatch, path):
    path.mkdir(parents=True, exist_ok=True)
    tokenizer = SimpleNamespace(name_or_path="test-tokenizer",
                                encode=lambda value, add_special_tokens=False: list(value))
    transformers = ModuleType("transformers")
    transformers.AutoTokenizer = SimpleNamespace(
        from_pretrained=lambda *_args, **_kwargs: tokenizer)
    monkeypatch.setitem(sys.modules, "transformers", transformers)


def test_ingestion_fails_when_tokenizer_directory_is_missing(tmp_path):
    with pytest.raises(FileNotFoundError, match="[Tt]okenizer"):
        run_ingestion(data_dir=tmp_path, model_path=tmp_path / "missing-tokenizer")


@pytest.mark.parametrize(
    ("page_no", "error_type", "trigger_message", "failure_reason"),
    [(None, "FileNotFoundError", None, "FileNotFoundError"),
     (1, "OSError", "Page image write failed", "OSError")],
    ids=["missing-source", "page-render-failed"],
)
def test_ingestion_reports_unbound_asset_failure(
    tmp_path, monkeypatch, capsys, page_no, error_type, trigger_message, failure_reason,
):
    from qy_rag.ingestion import assets

    tokenizer_path = tmp_path / "test-tokenizer"
    _install_lightweight_tokenizer(monkeypatch, tokenizer_path)
    pdf_name = "2516C型机-Y向爆炸图.pdf"
    source_pdf = (tmp_path if page_no is None else
                  Path(__file__).resolve().parents[1] / "data" / "source_documents") / pdf_name
    if page_no is not None:
        assert source_pdf.is_file()

        def fail_render(page, destination):
            raise OSError(trigger_message)

        monkeypatch.setattr(assets, "_render_page_image", fail_render)

    record = DocumentRecord(doc_id="drawing", source_path=str(source_pdf),
                            parser="opendataloader")
    interim = tmp_path / "interim"
    interim.mkdir()
    (interim / "drawing_layout.json").write_text(record.model_dump_json(), encoding="utf-8")

    with pytest.warns(UserWarning, match="drawing_layout.json"):
        result = run_ingestion(data_dir=tmp_path, model_path=tokenizer_path)

    assert result["documents"] == 1
    assert result["chunks"] == 0
    assert result["asset_failures"] == 0
    assert result["status"] == "partial"
    failure = {
        "doc_id": "drawing",
        "error_type": error_type,
        "failure_reason": failure_reason,
    }
    if page_no is not None:
        failure["page_no"] = page_no
    failures = json.loads(json.dumps(result))["document_asset_failures"]
    assert failures == [failure]
    assert str(source_pdf.resolve()) not in json.dumps(failures)
    with pytest.warns(UserWarning, match="drawing_layout.json"):
        assert build_chunks.main([
            "--data-dir", str(tmp_path), "--embedding-model", str(tokenizer_path)
        ]) == 1
    scope = "文档级" if page_no is None else "第 1 页"
    output = capsys.readouterr().out
    assert "状态：partial" in output
    assert f"资产失败：doc_id=drawing，{scope}，{failure_reason}" in output


def test_figure_asset_records_keep_native_title_and_sources(tmp_path):
    image_path = tmp_path / "terminal.png"
    image_path.write_bytes(b"parser image")
    data_dir = tmp_path / "data"
    record = DocumentRecord(
        doc_id="doc", source_path=r"X:\资料\Manual-图集.PDF", parser="opendataloader",
        figures=[FigureRecord(figure_id="f1", page_number=3, image_path=str(image_path),
                              bbox=[10, 20, 30, 40], source_ref="element-figure",
                              caption="图 3-5 端子布置", caption_refs=["element-title"],
                              )],
    )

    assets = persist_document_assets(record, data_dir=data_dir)
    manifest_path = data_dir / "assets" / "doc" / "assets.jsonl"
    manifest, = [json.loads(line) for line in manifest_path.read_text(encoding="utf-8").splitlines()]
    asset, = assets.records

    assert [failure["failure_reason"] for failure in assets.failures] == ["FileNotFoundError"]
    assert manifest == asset
    assert manifest["caption"] == record.figures[0].caption
    assert manifest["figure_no"] == ["3-5"]
    assert manifest["figure_title"] == "图 3-5 端子布置"
    assert manifest["source_pdf_name"] == "Manual-图集.PDF"
    assert manifest["figure_id"] == "f1"
    assert manifest["source_ref"] == "element-figure"
    assert manifest["caption_refs"] == ["element-title"]
    assert manifest["page_no"] == 3 and manifest["bbox"] == [10, 20, 30, 40]


def test_native_image_matching_reuses_page_and_image_metadata(tmp_path, monkeypatch):
    source_pdf = tmp_path / "manual.pdf"
    source_pdf.write_bytes(b"PDF fixture")
    image_bytes_by_xref = {21: b"original image one", 22: b"original image two"}
    image_info_calls = []

    class FakePage:
        def get_image_info(self, *, xrefs):
            assert xrefs is True
            image_info_calls.append(xrefs)
            return [
                {"xref": 21, "bbox": (10, 10, 50, 50)},
                {"xref": 22, "bbox": (100, 100, 150, 150)},
            ]

    class FakeDocument:
        def __init__(self):
            self.page = FakePage()
            self.page_reads = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __len__(self):
            return 1

        def __getitem__(self, index):
            assert index == 0
            self.page_reads += 1
            return self.page

        def extract_image(self, xref):
            return {"image": image_bytes_by_xref[xref], "ext": "png"}

    document = FakeDocument()
    monkeypatch.setattr(pymupdf, "open", lambda _path: document)
    record = DocumentRecord(doc_id="drawing", source_path="manual.pdf", parser="opendataloader")
    sources = [
        {"asset_kind": "figure", "element_id": "figure-one", "page_no": 1,
         "bbox": [10, 10, 50, 50]},
        {"asset_kind": "figure", "element_id": "figure-two", "page_no": 1,
         "bbox": [100, 100, 150, 150]},
    ]

    failures = assets_module._extract_native_images(record, sources, tmp_path, None)

    assert failures == []
    assert document.page_reads == 1
    assert image_info_calls == [True]
    for source, xref in zip(sources, (21, 22)):
        assert source["pdf_image_xref"] == xref
        assert source["raw_source_status"] == "matched_pdf_image_object"
        assert (tmp_path / source["raw_asset_ref"]).read_bytes() == image_bytes_by_xref[xref]


def test_pipeline_persists_image_binds_stable_markdown_asset_and_reruns_cleanly(tmp_path, monkeypatch):
    _install_lightweight_langchain(monkeypatch)
    tokenizer_path = tmp_path / "test-tokenizer"
    _install_lightweight_tokenizer(monkeypatch, tokenizer_path)
    data = tmp_path / "data"
    source_image = data / "parser_runs" / "doc001" / "imageFile1.PNG"
    source_image.parent.mkdir(parents=True)
    from PIL import Image
    Image.new("RGB", (2, 2), color="white").save(source_image, format="PNG")
    source_image_bytes = source_image.read_bytes()
    source_pdf = pymupdf.open()
    source_pdf.new_page(width=600, height=800)
    source_pdf.save(data / "manual.pdf")
    source_pdf.close()
    record = DocumentRecord(
        doc_id="doc001", source_path="manual.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=3, width=600, height=800, page_image="page3.png",
                          block_ids=["image-block"])],
        figures=[FigureRecord(figure_id="fig-1", page_number=3,
                              image_path=str(source_image),
                              bbox=[120, 250, 480, 620], source_ref="element-9",
                              engine="opendataloader")],
        layout_blocks=[LayoutBlockRecord(block_id="image-block", page_number=3,
                                         reading_order=9, page_order=1, kind="picture",
                                         label="picture", figure_id="fig-1", source_ref="element-9")],
    )
    interim = data / "interim" / "doc001_layout.json"
    cleaned = data / "cleaned" / interim.name
    interim.parent.mkdir(parents=True)
    cleaned.parent.mkdir(parents=True)
    interim.write_text(record.model_dump_json(), encoding="utf-8")
    cleaned.write_bytes(interim.read_bytes())
    report = data / "cleaned" / "doc001_clean_report.json"
    report.write_text(json.dumps({
        "schema_version": "1.5",
        "source_parser": "opendataloader",
        "source_layout_sha256": hashlib.sha256(interim.read_bytes()).hexdigest(),
        "cleaned_layout_sha256": hashlib.sha256(cleaned.read_bytes()).hexdigest(),
        "config_sha256": "fixture-config",
    }), encoding="utf-8")
    (data / "parser_runs" / "doc001" / "manifest.json").write_text(json.dumps({
        "doc_id": "doc001", "parser_versions": {"opendataloader": "2.4.1"},
        "source_pdf_sha256": hashlib.sha256((data / "manual.pdf").read_bytes()).hexdigest(),
        "page_decisions": [{"page_number": 3, "engine": "opendataloader"}],
    }), encoding="utf-8")

    first = run_ingestion(data_dir=data, model_path=tokenizer_path, require_cleaned=True)
    chunk_file = data / "processed" / "doc001_chunks.jsonl"
    row = json.loads(chunk_file.read_text(encoding="utf-8").splitlines()[0])
    asset_ref = "assets/doc001/doc001_p0003_x120_y250_x480_y620.png"
    asset_file = data / asset_ref
    assert first["chunks"] == 2
    assert first["chunk_recomputations"] == 1
    assert first["status"] == "succeeded"
    assert first["asset_failures"] == 0
    assert first["json_validated"] == 4  # 两个父块和两个子 chunk（原图 + 整页渲染图）
    assert first["duplicate_chunks_removed"] == 0
    assert asset_file.read_bytes() == source_image_bytes
    assert row["metadata"]["asset_ref"] == [asset_ref]
    assert row["metadata"]["parser_name"] == "opendataloader"
    assert row["metadata"]["parser_version"] == "2.4.1"
    assert row["page_content"].count(f"![asset]({asset_ref})") == 1
    assert str(source_image) not in row["page_content"]
    manifest_rows = [
        json.loads(line)
        for line in (data / "assets" / "doc001" / "assets.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    manifest = next(item for item in manifest_rows if item.get("figure_id") == "fig-1")
    assert any(item.get("render_method") == "pymupdf_page" for item in manifest_rows)
    assert manifest["page_no"] == 3
    assert manifest["bbox"] == [120, 250, 480, 620]
    assert manifest["asset_ref"] == asset_ref
    assert manifest["caption"] is None
    assert manifest["element_id"] == "fig-1"
    from qy_rag.storage.ingestion_state import IngestionStateStore
    state = IngestionStateStore(data / "processed" / "ingestion_state.sqlite3")
    assert state.get_chunk("doc001", row["metadata"]["chunk_id"])["metadata"]["asset_ref"] == [asset_ref]
    state.close()

    second = run_ingestion(data_dir=data, model_path=tokenizer_path, require_cleaned=True)
    rerun = json.loads(chunk_file.read_text(encoding="utf-8").splitlines()[0])
    assert second["chunks"] == 2
    assert second["chunk_recomputations"] == 1
    assert rerun["metadata"]["asset_ref"] == [asset_ref]
    assert rerun["page_content"].count(f"![asset]({asset_ref})") == 1
    changed = run_ingestion(data_dir=data, model_path=tokenizer_path,
                            require_cleaned=True, chunk_size=200)
    assert changed["chunk_recomputations"] == 1


def test_pipeline_resolves_project_relative_data_asset_paths(tmp_path, monkeypatch):
    _install_lightweight_langchain(monkeypatch)
    tokenizer_path = tmp_path / "test-tokenizer"
    _install_lightweight_tokenizer(monkeypatch, tokenizer_path)
    data = tmp_path / "data"
    source_image = data / "assets" / "figures" / "doc004" / "figure.png"
    source_image.parent.mkdir(parents=True)
    source_image.write_bytes(b"project-relative parser image")
    record = DocumentRecord(
        doc_id="doc004", source_path="manual.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="page1.png")],
        figures=[FigureRecord(figure_id="figure-1", page_number=1,
                              image_path="data/assets/figures/doc004/figure.png",
                              bbox=[10, 20, 30, 40])],
        layout_blocks=[LayoutBlockRecord(block_id="figure-block", page_number=1,
                                         reading_order=1, page_order=1, kind="picture",
                                         label="picture", figure_id="figure-1")],
    )
    interim = data / "interim" / "doc004_layout.json"
    cleaned = data / "cleaned" / interim.name
    interim.parent.mkdir(parents=True)
    cleaned.parent.mkdir(parents=True)
    interim.write_text(record.model_dump_json(), encoding="utf-8")
    cleaned.write_bytes(interim.read_bytes())
    (data / "cleaned" / "doc004_clean_report.json").write_text(json.dumps({
        "schema_version": "1.5", "source_parser": "opendataloader",
        "source_layout_sha256": hashlib.sha256(interim.read_bytes()).hexdigest(),
        "cleaned_layout_sha256": hashlib.sha256(cleaned.read_bytes()).hexdigest(),
        "config_sha256": "fixture-config",
    }), encoding="utf-8")

    result = run_ingestion(data_dir=data, model_path=tokenizer_path, require_cleaned=True)
    row = json.loads((data / "processed" / "doc004_chunks.jsonl").read_text(encoding="utf-8"))
    asset_ref = row["metadata"]["asset_ref"][0]

    assert result["asset_failures"] == 0
    assert asset_ref == "assets/doc004/doc004_p0001_x10_y20_x30_y40.png"
    assert (data / asset_ref).read_bytes() == b"project-relative parser image"
    from qy_rag.storage.ingestion_state import IngestionStateStore
    state = IngestionStateStore(data / "processed" / "ingestion_state.sqlite3")
    assert state.list_failures() == []
    state.close()


def test_retry_failed_asset_reuses_layout_and_selects_recovered_chunk(tmp_path, monkeypatch):
    _install_lightweight_langchain(monkeypatch)
    tokenizer_path = tmp_path / "test-tokenizer"
    _install_lightweight_tokenizer(monkeypatch, tokenizer_path)
    data = tmp_path / "data"
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "Source PDF")
        document.save(tmp_path / "manual.pdf")
    source_image = data / "parser_runs" / "doc002" / "figure.png"
    record = DocumentRecord(
        doc_id="doc002", source_path="manual.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="page1.png")],
        figures=[FigureRecord(figure_id="fig-retry", page_number=1,
                              image_path=str(source_image), bbox=[1, 2, 30, 40])],
        layout_blocks=[LayoutBlockRecord(block_id="image-block", page_number=1,
                                         reading_order=1, page_order=1, kind="picture",
                                         label="picture", figure_id="fig-retry")],
    )
    interim = data / "interim" / "doc002_layout.json"
    cleaned = data / "cleaned" / interim.name
    interim.parent.mkdir(parents=True)
    cleaned.parent.mkdir(parents=True)
    interim.write_text(record.model_dump_json(), encoding="utf-8")
    cleaned.write_bytes(interim.read_bytes())
    (data / "cleaned" / "doc002_clean_report.json").write_text(json.dumps({
        "schema_version": "1.5", "source_parser": "opendataloader",
        "source_layout_sha256": hashlib.sha256(interim.read_bytes()).hexdigest(),
        "cleaned_layout_sha256": hashlib.sha256(cleaned.read_bytes()).hexdigest(),
        "config_sha256": "fixture-config",
    }), encoding="utf-8")

    first = run_ingestion(data_dir=data, model_path=tokenizer_path, require_cleaned=True)
    receipt_path = data / "processed" / "doc002_chunk_cache.json"
    assert first["chunk_recomputations"] == 1
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["fingerprint"] == ""
    from qy_rag.storage.ingestion_state import IngestionStateStore
    state = IngestionStateStore(data / "processed" / "ingestion_state.sqlite3")
    assert [item["processing_stage"] for item in state.list_failures()] == ["asset_persist"]

    source_image.parent.mkdir(parents=True)
    from PIL import Image
    Image.new("RGB", (12, 8), "red").save(source_image)
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "index_chunks.py"
    spec = importlib.util.spec_from_file_location("index_chunks_script", script_path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    selected = script._retry_chunks(data, SimpleNamespace(embedding_model=str(tokenizer_path)), state)

    assert len(selected) == 1
    assert selected[0].metadata["figure_ids"] == ["fig-retry"]
    assert "![asset](assets/doc002/" in selected[0].page_content
    assert (data / selected[0].metadata["asset_ref"][0]).is_file()
    assert state.list_failures() == []

    recovered = run_ingestion(data_dir=data, model_path=tokenizer_path,
                              require_cleaned=True)
    assert recovered["chunk_recomputations"] == 1
    assert receipt_path.is_file()
    repaired_chunk = json.loads(
        (data / "processed" / "doc002_chunks.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert repaired_chunk["metadata"].get("asset_persist_failures") == []
    with Image.open(data / repaired_chunk["metadata"]["asset_ref"][0]) as recovered_image:
        assert recovered_image.size == (12, 8)
    state.close()


def test_multiple_same_bbox_assets_get_distinct_stable_names(tmp_path):
    data = tmp_path / "data"
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    (extracted / "a.png").write_bytes(b"first image")
    (extracted / "b.png").write_bytes(b"second image")
    record = DocumentRecord(
        doc_id="doc003", source_path="manual.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="page1.png")],
        figures=[FigureRecord(figure_id="figure-a", page_number=1,
                              image_path=str(extracted / "a.png"), bbox=[120, 250, 480, 620]),
                 FigureRecord(figure_id="figure-b", page_number=1,
                              image_path=str(extracted / "b.png"), bbox=[120, 250, 480, 620])],
    )
    assets = persist_document_assets(record, data_dir=data, source_base=extracted)
    refs = assets.resolve(figure_ids=["figure-a", "figure-b"])
    assert len(refs) == 2 and refs[0] != refs[1]
    assert refs[0] == "assets/doc003/doc003_p0001_x120_y250_x480_y620.png"
    assert refs[1].startswith("assets/doc003/doc003_p0001_x120_y250_x480_y620_")

    assert all((data / ref).is_file() for ref in refs)


def test_image_enhancement_creates_reusable_display_copy_without_touching_original(tmp_path):
    from PIL import Image

    source = tmp_path / "input.png"
    image = Image.new("RGB", (40, 30), "#cccccc")
    for x in range(10, 30):
        for y in range(12, 15):
            image.putpixel((x, y), (40, 40, 40))
    image.save(source)
    before = source.read_bytes()
    record = DocumentRecord(doc_id="manual-1", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="f1", page_number=2, image_path=str(source),
                     bbox=[10, 20, 30, 40], caption="图 2 刀头爆炸图")])

    first = persist_document_assets(record, data_dir=tmp_path / "data")
    asset, = first.records
    original = tmp_path / "data" / asset["asset_ref"]
    enhanced = tmp_path / "data" / asset["enhanced_ref"]
    assert source.read_bytes() == original.read_bytes() == before
    assert hashlib.sha256(before).hexdigest() == asset["content_sha256"]
    with Image.open(enhanced) as display:
        assert display.format == "PNG"
        assert display.size == (80, 60)
    enhanced_bytes = enhanced.read_bytes()

    second = persist_document_assets(record, data_dir=tmp_path / "data")
    assert second.records == first.records
    assert enhanced.read_bytes() == enhanced_bytes
    assert original.read_bytes() == before


def test_enhancement_settings_change_cache_profile_without_replacing_previous_copy(tmp_path):
    from PIL import Image
    from qy_rag.schemas.image_enhancement import ImageEnhancementSettings

    source = tmp_path / "input.png"
    Image.new("RGB", (40, 30), "#cccccc").save(source)
    record = DocumentRecord(doc_id="manual-1", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="f1", page_number=1, image_path=str(source))])
    data_dir = tmp_path / "data"
    default, = persist_document_assets(record, data_dir=data_dir).records
    settings = ImageEnhancementSettings(
        upscale_threshold=1000, upscale_factor=3, contrast=1, brightness=1,
        sharpen_radius=0, sharpen_percent=0, sharpen_threshold=0)

    customized, = persist_document_assets(
        record, data_dir=data_dir, enhancement_settings=settings).records
    reused, = persist_document_assets(
        record, data_dir=data_dir, enhancement_settings=settings).records

    old_path = data_dir / default["enhanced_ref"]
    new_path = data_dir / customized["enhanced_ref"]
    assert old_path.is_file() and new_path.is_file()
    assert customized["enhanced_ref"] != default["enhanced_ref"]
    assert customized["enhancement_settings"] == settings.model_dump(mode="json")
    assert customized["enhancement_fingerprint"] != default["enhancement_fingerprint"]
    assert reused["enhanced_ref"] == customized["enhanced_ref"]
    with Image.open(old_path) as image:
        assert image.size == (80, 60)
    with Image.open(new_path) as image:
        assert image.size == (120, 90)


def test_enhancement_algorithm_version_changes_cache_profile(tmp_path, monkeypatch):
    from PIL import Image
    from qy_rag.ingestion import assets as asset_module
    from qy_rag.schemas.image_enhancement import ImageEnhancementSettings

    source = tmp_path / "input.png"
    Image.new("RGB", (40, 30), "#cccccc").save(source)
    record = DocumentRecord(doc_id="manual-1", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="f1", page_number=1, image_path=str(source))])
    data_dir = tmp_path / "data"
    settings = ImageEnhancementSettings()
    original, = persist_document_assets(
        record, data_dir=data_dir, enhancement_settings=settings).records
    monkeypatch.setattr(asset_module, "_ENHANCEMENT_ALGORITHM_VERSION", "4")

    updated, = persist_document_assets(
        record, data_dir=data_dir, enhancement_settings=settings).records

    assert updated["enhanced_ref"] != original["enhanced_ref"]
    assert (data_dir / original["enhanced_ref"]).is_file()
    assert (data_dir / updated["enhanced_ref"]).is_file()


def test_table_image_enhancement_keeps_red_pdf_annotations(tmp_path):
    import pymupdf
    from PIL import Image, ImageDraw

    pdf_path = tmp_path / "annotated.pdf"
    document = pymupdf.open()
    page = document.new_page(width=100, height=100)
    page.draw_rect(pymupdf.Rect(10, 10, 90, 90), color=(0, 0, 1), fill=(0, 0, 1))
    native_path = tmp_path / "native.png"
    Image.new("RGB", (80, 80), "green").save(native_path)
    page.insert_image(pymupdf.Rect(10, 10, 90, 90), filename=str(native_path))
    page.draw_line(pymupdf.Point(20, 25), pymupdf.Point(70, 70),
                   color=(1, 0, 0), width=3)
    page.insert_text((35, 45), "A1", color=(1, 0, 0), fontsize=10)
    document.save(pdf_path)
    document.close()

    photo_path = tmp_path / "photo.png"
    Image.new("RGB", (80, 80), "blue").save(photo_path)
    annotation_path = tmp_path / "annotation.png"
    annotation = Image.new("RGB", (20, 20), "white")
    ImageDraw.Draw(annotation).line((0, 0, 19, 19), fill="red", width=2)
    annotation.save(annotation_path)
    record = DocumentRecord(
        doc_id="annotated-cell", source_path=str(pdf_path), tables=[TableRecord(
            table_id="table-1", num_rows=1, num_cols=1, cells=[TableCellRecord(
                cell_id="cell-1", table_id="table-1", page_number=1,
                row_index=0, column_index=0, bbox=[10, 10, 90, 90],
                images=[
                    CellImageRecord(source_ref="photo", image_path=str(photo_path),
                                    bbox=[10, 10, 90, 90]),
                    CellImageRecord(source_ref="overlay", image_path=str(annotation_path),
                                    bbox=[30, 30, 50, 50]),
                ],
            )],
        )],
    )
    original_hash = hashlib.sha256(photo_path.read_bytes()).hexdigest()

    bundle = persist_document_assets(record, data_dir=tmp_path / "data")

    primary = next(item for item in bundle.records if item["source_ref"] == "photo")
    cell_records = [item for item in bundle.records if item["asset_kind"] == "table_cell_image"]
    assert len(cell_records) == 1
    assert cell_records[0]["related_element_ids"] == ["cell-1_image_0002"]
    assert bundle.resolve(source_paths=[str(annotation_path)]) == [primary["asset_ref"]]
    assert primary["enhancement_source"] == "pdf_region"
    raw_path = tmp_path / "data" / primary["raw_asset_ref"]
    assert primary["raw_sha256"] == hashlib.sha256(raw_path.read_bytes()).hexdigest()
    assert primary["raw_sha256"] != original_hash
    assert primary["bbox"] == [10.0, 10.0, 90.0, 90.0]
    for ref_key in ("asset_ref", "enhanced_ref"):
        with Image.open(tmp_path / "data" / primary[ref_key]) as asset:
            colors = asset.convert("RGB").getcolors(maxcolors=asset.width * asset.height)
        assert colors is not None
        red_pixels = sum(
            count for count, (red, green, blue) in colors
            if red > 130 and red > green * 1.4 and red > blue * 1.4
        )
        assert red_pixels > 20, ref_key


def test_adjacent_figure_merge_lists_only_the_secondary_figure_as_related(tmp_path):
    import pymupdf
    from PIL import Image

    left_path = tmp_path / "left.png"
    right_path = tmp_path / "right.png"
    Image.new("RGB", (40, 40), "blue").save(left_path)
    Image.new("RGB", (40, 40), "green").save(right_path)

    pdf_path = tmp_path / "joined.pdf"
    document = pymupdf.open()
    page = document.new_page(width=100, height=60)
    page.insert_image(pymupdf.Rect(10, 10, 50, 50), filename=str(left_path))
    page.insert_image(pymupdf.Rect(50, 10, 90, 50), filename=str(right_path))
    document.save(pdf_path)
    document.close()

    record = DocumentRecord(doc_id="joined", source_path=str(pdf_path), figures=[
        FigureRecord(figure_id="figure-1", page_number=1, image_path=str(left_path),
                     bbox=[10, 10, 50, 50]),
        FigureRecord(figure_id="figure-2", page_number=1, image_path=str(right_path),
                     bbox=[50, 10, 90, 50]),
    ])
    bundle = persist_document_assets(record, data_dir=tmp_path / "data")

    merged, = [item for item in bundle.records if item.get("render_method") == "pymupdf_region"]
    assert merged["element_id"] == "figure-1"
    assert merged["related_element_ids"] == ["figure-2"]
    assert bundle.resolve(figure_ids=["figure-1", "figure-2"]) == [merged["asset_ref"]]


def test_image_enhancement_settings_reject_invalid_numbers():
    from qy_rag.schemas.image_enhancement import ImageEnhancementSettings

    with pytest.raises(ValueError):
        ImageEnhancementSettings(upscale_factor=0.5)
    with pytest.raises(ValueError):
        ImageEnhancementSettings(contrast=float("inf"))


def test_chunk_loader_passes_custom_enhancement_settings_to_asset_persistence(tmp_path, monkeypatch):
    from PIL import Image
    from qy_rag.ingestion.chunk_pipeline import load_documents_with_assets
    from qy_rag.schemas.image_enhancement import ImageEnhancementSettings

    _install_lightweight_langchain(monkeypatch)
    data = tmp_path / "data"
    source = tmp_path / "figure.png"
    Image.new("RGB", (40, 30), "white").save(source)
    record = DocumentRecord(doc_id="manual", source_path="manual.pdf",
                            parser="opendataloader", figures=[FigureRecord(
                                figure_id="f1", page_number=1, image_path=str(source))])
    layout = data / "interim" / "manual_layout.json"
    layout.parent.mkdir(parents=True)
    layout.write_text(record.model_dump_json(), encoding="utf-8")
    settings = ImageEnhancementSettings(upscale_factor=3, sharpen_percent=0)

    _, assets = load_documents_with_assets(
        layout, data_dir=data, enhancement_settings=settings)

    with Image.open(data / assets.records[0]["enhanced_ref"]) as display:
        assert display.size == (120, 90)
    assert assets.records[0]["enhancement_settings"] == settings.model_dump(mode="json")


def test_build_chunks_accepts_image_enhancement_parameters(monkeypatch, tmp_path):
    from qy_rag.schemas.image_enhancement import ImageEnhancementSettings

    captured = {}
    monkeypatch.setattr(build_chunks, "run_ingestion", lambda **kwargs: captured.update(kwargs) or {
        "status": "succeeded",
        "documents": 0, "parents": 0, "chunks": 0,
        "duplicate_chunks_removed": 0, "linked_image_text": 0, "json_validated": 0,
        "document_asset_failures": [],
    })

    result = build_chunks.main([
        "--data-dir", str(tmp_path), "--enhancement-upscale-threshold", "1400",
        "--enhancement-upscale-factor", "3", "--enhancement-contrast", "1.25",
        "--enhancement-brightness", "1.1", "--enhancement-sharpen-radius", "1.5",
        "--enhancement-sharpen-percent", "160", "--enhancement-sharpen-threshold", "3",
    ])

    assert result == 0
    assert captured["enhancement_settings"] == ImageEnhancementSettings(
        upscale_threshold=1400, upscale_factor=3, contrast=1.25, brightness=1.1,
        sharpen_radius=1.5, sharpen_percent=160, sharpen_threshold=3)


def test_invalid_parser_image_keeps_original_and_reports_enhancement_problem(tmp_path):
    source = tmp_path / "broken.png"
    source.write_bytes(b"parser image bytes but not a decodable png")
    record = DocumentRecord(doc_id="manual-1", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="f1", page_number=1, image_path=str(source))])

    assets = persist_document_assets(record, data_dir=tmp_path / "data")

    assert [failure["failure_reason"] for failure in assets.failures] == ["FileNotFoundError"]  # 原图存档与显示副本是独立结果
    assert (tmp_path / "data" / assets.records[0]["asset_ref"]).read_bytes() == source.read_bytes()
    assert "enhanced_ref" not in assets.records[0]
    assert "enhancement_error" in assets.records[0]


def test_parser_caption_reference_explicitly_binds_figure_to_caption_text(tmp_path, monkeypatch):
    from qy_rag.ingestion.structured_chunking import build_structured_documents
    from qy_rag.schemas.document import SectionRecord

    _install_lightweight_langchain(monkeypatch)
    image = tmp_path / "f.png"
    image.write_bytes(b"native pixels")
    record = DocumentRecord(
        doc_id="manual", source_path="manual.pdf", title="操作手册",
        sections=[SectionRecord(section_id="s1", title="刀头组件", level=1,
                                page_number=1, heading_block_id="h")],
        layout_blocks=[
            LayoutBlockRecord(block_id="h", page_number=1, reading_order=1,
                              page_order=1, kind="heading", label="heading", text="刀头组件"),
            LayoutBlockRecord(block_id="caption", page_number=1, reading_order=2,
                              page_order=2, kind="caption", label="caption", source_ref="ref-c1",
                              text="图 1 刀头爆炸图", section_id="s1"),
            LayoutBlockRecord(block_id="picture", page_number=1, reading_order=3,
                              page_order=3, kind="picture", label="picture", figure_id="f1",
                              section_id="s1"),
        ],
        figures=[FigureRecord(figure_id="f1", page_number=1, image_path=str(image),
                              caption="图 1 刀头爆炸图", caption_refs=["ref-c1"]),
                 FigureRecord(figure_id="f2", page_number=1, image_path=str(image),
                              caption="不相关的同页图片")],
    )
    assets = persist_document_assets(record, data_dir=tmp_path / "data")
    units = build_structured_documents(record, assets=assets)
    caption_text = next(unit for unit in units if unit.metadata["element_type"] == "text")

    assert caption_text.metadata["figure_ids"] == ["f1"]
    assert caption_text.metadata["asset_ref"] == assets.resolve(figure_ids=["f1"])
    assert caption_text.metadata["heading_path"] == ["刀头组件"]
    assert "![asset](" not in caption_text.page_content


def test_native_caption_text_fills_missing_figure_title_without_visual_model(tmp_path, monkeypatch):
    from qy_rag.ingestion.structured_chunking import build_structured_documents

    _install_lightweight_langchain(monkeypatch)
    image = tmp_path / "figure.png"
    image.write_bytes(b"source original")
    record = DocumentRecord(doc_id="manual", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="fig", page_number=2, image_path=str(image),
                     caption_refs=["ref-caption"], caption=None)], layout_blocks=[
        LayoutBlockRecord(block_id="image", page_number=2, reading_order=1,
                          page_order=1, kind="picture", label="picture", figure_id="fig"),
        LayoutBlockRecord(block_id="title", page_number=2, reading_order=2,
                          page_order=2, kind="caption", label="caption",
                          text="图 2 刀头爆炸图", source_ref="ref-caption"),
    ])
    assets = persist_document_assets(record, data_dir=tmp_path / "data")
    image_chunk = next(unit for unit in build_structured_documents(record, assets=assets)
                       if unit.metadata["element_type"] == "image")
    assert assets.records[0]["figure_title"] == "图 2 刀头爆炸图"
    assert image_chunk.metadata["figure_title"] == "图 2 刀头爆炸图"
    assert "图片说明：图 2 刀头爆炸图" in image_chunk.page_content


def test_uncertain_native_caption_is_not_used_as_picture_title(tmp_path):
    image = tmp_path / "figure.png"
    image.write_bytes(b"original")
    record = DocumentRecord(doc_id="m", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="f", page_number=1, image_path=str(image),
                     caption_refs=["a", "b"])], layout_blocks=[
        LayoutBlockRecord(block_id="a", page_number=1, reading_order=1, page_order=1,
                          kind="caption", label="caption", text="图 1", source_ref="a"),
        LayoutBlockRecord(block_id="b", page_number=1, reading_order=2, page_order=2,
                          kind="caption", label="caption", text="图 2", source_ref="b"),
    ])
    assets = persist_document_assets(record, data_dir=tmp_path / "data")
    assert assets.records[0]["figure_title"] is None


def test_missing_source_clears_stale_manifest_but_preserves_saved_original(tmp_path):
    source = tmp_path / "parser.png"
    source.write_bytes(b"the original")
    record = DocumentRecord(doc_id="manual", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="fig", page_number=1, image_path=str(source))])
    data = tmp_path / "data"
    first = persist_document_assets(record, data_dir=data)
    original = data / first.records[0]["asset_ref"]
    assert original.is_file()
    source.unlink()

    second = persist_document_assets(record, data_dir=data)

    assert not second.records
    assert len(second.failures) == 2
    assert any(failure.get("element_id") == "fig" for failure in second.failures)
    assert any(failure["failure_reason"] == "FileNotFoundError" for failure in second.failures)
    assert (data / "assets" / "manual" / "assets.jsonl").read_text(encoding="utf-8") == ""
    assert original.read_bytes() == b"the original"  # 历史原件本身不删除


def _write_vector_pdf(path: Path, *, width: float = 612,
                      height: float = 420) -> bytes:
    import pymupdf

    document = pymupdf.open()
    page = document.new_page(width=width, height=height)
    for index in range(10):
        y = 30 + index * 32
        page.draw_line((20, y), (580, y), color=(0, 0, 0), width=0.7)
    document.save(path)
    document.close()
    return path.read_bytes()


def _write_vector_pdf_with_raster(path: Path, image_path: Path,
                                  image_bbox: tuple[float, float, float, float]) -> bytes:
    import pymupdf

    document = pymupdf.open()
    page = document.new_page(width=612, height=420)
    for index in range(10):
        y = 30 + index * 32
        page.draw_line((20, y), (580, y), color=(0, 0, 0), width=0.7)
    page.insert_image(image_bbox, filename=str(image_path))
    document.save(path)
    document.close()
    return path.read_bytes()


def test_vector_explosion_page_renders_at_high_resolution_and_keeps_pdf_source(tmp_path):
    from PIL import Image

    source_pdf = tmp_path / "伺服轴装配爆炸图.pdf"
    source_bytes = _write_vector_pdf(source_pdf)
    record = DocumentRecord(doc_id="vector-manual", source_path=str(source_pdf))
    data_dir = tmp_path / "data"

    first = persist_document_assets(record, data_dir=data_dir)

    asset, = first.records
    image_path = data_dir / asset["asset_ref"]
    with Image.open(image_path) as image:
        assert image.format == "PNG"
        assert image.size == (2550, 1750)
    with Image.open(data_dir / asset["enhanced_ref"]) as display:
        assert display.size == (2550, 1750)
    assert asset["render_method"] == "pymupdf_page"
    assert asset["render_dpi"] == 300
    assert asset["source_pdf_name"] == source_pdf.name
    assert asset["source_pdf_sha256"] == hashlib.sha256(source_bytes).hexdigest()
    assert asset["source_pdf_path"] == str(source_pdf.resolve())
    assert source_pdf.read_bytes() == source_bytes
    assert first.resolve(figure_ids=[asset["figure_id"]]) == [asset["asset_ref"]]

    second = persist_document_assets(record, data_dir=data_dir)

    assert second.records == first.records
    assert source_pdf.read_bytes() == source_bytes


def test_ordinary_text_page_renders_pymupdf_page_asset(tmp_path):
    source_pdf = tmp_path / "ordinary_text.pdf"
    import pymupdf

    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "Ordinary text")
        document.save(source_pdf)
    record = DocumentRecord(doc_id="ordinary", source_path=str(source_pdf))

    assets = persist_document_assets(record, data_dir=tmp_path / "data")

    assert len(assets.records) == 1
    assert assets.records[0]["render_method"] == "pymupdf_page"
    assert assets.records[0]["page_no"] == 1
    assert assets.failures == []
    manifest_path = tmp_path / "data" / "assets" / "ordinary" / "assets.jsonl"
    assert manifest_path.is_file()
    assert len(manifest_path.read_text(encoding="utf-8").splitlines()) == 1


def test_vector_drawing_with_small_embedded_logo_still_renders(tmp_path):
    from PIL import Image

    source_pdf = tmp_path / "小型嵌入标识装配图.pdf"
    logo_path = tmp_path / "logo.png"
    Image.new("RGB", (40, 40), color="white").save(logo_path)
    _write_vector_pdf_with_raster(source_pdf, logo_path, (10, 10, 40, 40))
    record = DocumentRecord(doc_id="vector-logo", source_path=str(source_pdf))

    assets = persist_document_assets(record, data_dir=tmp_path / "data")

    assert len(assets.records) == 1
    assert assets.records[0]["render_dpi"] == 300


def test_full_page_raster_still_renders_pymupdf_page_asset(tmp_path):
    from PIL import Image

    source_pdf = tmp_path / "扫描版装配图.pdf"
    scan_path = tmp_path / "scan.png"
    Image.new("RGB", (612, 420), color="white").save(scan_path)
    _write_vector_pdf_with_raster(source_pdf, scan_path, (0, 0, 612, 420))
    record = DocumentRecord(doc_id="vector-scan", source_path=str(source_pdf))

    assets = persist_document_assets(record, data_dir=tmp_path / "data")

    assert len(assets.records) == 1
    assert assets.records[0]["render_method"] == "pymupdf_page"
    assert assets.records[0]["page_no"] == 1
    assert assets.failures == []


def test_multipage_pdf_renders_pymupdf_page_for_every_page(tmp_path):
    import pymupdf
    from PIL import Image

    source_pdf = tmp_path / "多页手册.pdf"
    photo_path = tmp_path / "photo.png"
    Image.new("RGB", (120, 80), color="white").save(photo_path)
    with pymupdf.open() as document:
        page1 = document.new_page(width=400, height=300)
        page1.insert_text((40, 60), "Page 1 text")
        page2 = document.new_page(width=400, height=300)
        page2.insert_image((20, 20, 200, 140), filename=str(photo_path))
        page3 = document.new_page(width=400, height=300)
        for index in range(10):
            page3.draw_line((20, 20 + index * 20), (360, 20 + index * 20))
        document.save(source_pdf)
    record = DocumentRecord(doc_id="multipage-manual", source_path=str(source_pdf))

    assets = persist_document_assets(record, data_dir=tmp_path / "data")

    page_renders = [item for item in assets.records if item.get("render_method") == "pymupdf_page"]
    assert [item["page_no"] for item in page_renders] == [1, 2, 3]
    assert assets.failures == []


def test_fractional_page_render_reuses_cache_with_one_pixel_rounding_difference(tmp_path):
    source_pdf = tmp_path / "fractional_page_exploded.pdf"
    _write_vector_pdf(source_pdf, width=841.89, height=595.276)
    record = DocumentRecord(doc_id="fractional-page", source_path=str(source_pdf))
    data_dir = tmp_path / "data"

    first = persist_document_assets(record, data_dir=data_dir)

    asset, = first.records
    image_path = data_dir / asset["asset_ref"]
    first_modified_ns = image_path.stat().st_mtime_ns
    time.sleep(0.01)
    second = persist_document_assets(record, data_dir=data_dir)

    assert second.records == first.records
    assert image_path.stat().st_mtime_ns == first_modified_ns


def test_uncaptioned_parser_figure_search_text_includes_pdf_and_section_names(tmp_path, monkeypatch):
    from PIL import Image
    from qy_rag.ingestion.chunk_pipeline import split_documents
    from qy_rag.ingestion.structured_chunking import build_structured_documents

    _install_lightweight_langchain(monkeypatch)
    source_pdf = tmp_path / "2516E-Y轴装配爆炸图.PDF"
    _write_vector_pdf(source_pdf)
    parser_image = tmp_path / "parser-figure.png"
    Image.new("RGB", (32, 32), color="white").save(parser_image)
    record = DocumentRecord(
        doc_id="parser-figure", source_path=str(source_pdf), title="Model",
        sections=[SectionRecord(section_id="s1", title="Y轴组件", level=1,
                                page_number=1, heading_block_id="heading")],
        layout_blocks=[
            LayoutBlockRecord(block_id="heading", page_number=1, reading_order=0,
                              page_order=0, kind="heading", label="heading",
                              text="Y轴组件", section_id="s1", heading_level=1),
            LayoutBlockRecord(block_id="picture", page_number=1, reading_order=1,
                              page_order=1, kind="picture", label="picture",
                              figure_id="f1", section_id="s1"),
        ],
        figures=[FigureRecord(figure_id="f1", page_number=1,
                              image_path=str(parser_image))],
    )
    assets = persist_document_assets(record, data_dir=tmp_path / "data")

    image, = [document for document in build_structured_documents(record, assets=assets)
              if document.metadata["element_type"] == "image"
              and document.metadata["figure_ids"] == ["f1"]]
    image_chunk, = split_documents([image]).children
    search_text = embedding_text_for(image_chunk)

    assert search_text is not None
    assert "2516E-Y轴装配爆炸图.PDF" in search_text
    assert "Model" not in search_text
    assert "Y轴组件" in search_text


def test_unparsed_vector_page_becomes_searchable_image_unit(tmp_path, monkeypatch):
    from qy_rag.ingestion.chunk_pipeline import split_documents
    from qy_rag.ingestion.structured_chunking import build_structured_documents

    _install_lightweight_langchain(monkeypatch)
    source_pdf = tmp_path / "2516E-Y轴装配爆炸图.PDF"
    _write_vector_pdf(source_pdf)
    record = DocumentRecord(
        doc_id="unparsed-vector", source_path=str(source_pdf), title="Model",
        sections=[SectionRecord(section_id="s1", title="Y轴组件", level=1,
                                page_number=1, heading_block_id="heading")],
        layout_blocks=[LayoutBlockRecord(
            block_id="heading", page_number=1, reading_order=0, page_order=0,
            kind="heading", label="heading", text="Y轴组件", section_id="s1",
            heading_level=1)],
    )
    assets = persist_document_assets(record, data_dir=tmp_path / "data")

    image, = [document for document in build_structured_documents(record, assets=assets)
              if document.metadata["element_type"] == "image"]
    image_chunk, = split_documents([image]).children
    search_text = embedding_text_for(image_chunk)

    assert image_chunk.metadata["asset_ref"] == [assets.records[0]["asset_ref"]]
    assert image_chunk.metadata["figure_ids"] == [assets.records[0]["figure_id"]]
    assert search_text is not None
    assert "2516E-Y轴装配爆炸图.PDF" in search_text
    assert "Model" not in search_text
    assert "Y轴组件" in search_text


def test_vector_page_with_parser_preview_still_renders_pymupdf_page(tmp_path):
    from PIL import Image

    source_pdf = tmp_path / "E型机安全保护装置组爆炸图.pdf"
    _write_vector_pdf(source_pdf, width=612, height=420)
    parser_preview = tmp_path / "page_0_image_0.jpg"
    Image.new("RGB", (612, 420), color="white").save(parser_preview)
    record = DocumentRecord(
        doc_id="e-exploded",
        source_path=str(source_pdf),
        figures=[FigureRecord(
            figure_id="e-exploded_fig_0001",
            page_number=1,
            bbox=[0.0, 0.0, 612.0, 420.0],
            image_path=str(parser_preview),
        )],
    )

    assets = persist_document_assets(record, data_dir=tmp_path / "data")

    render_methods = {item.get("render_method") for item in assets.records}
    assert "pymupdf_page" in render_methods


def test_persist_assets_resolves_data_prefixed_relative_path_without_source_base(tmp_path):
    from PIL import Image

    data_dir = tmp_path / "data"
    extracted = data_dir / "assets" / "figures" / "doc_rel" / "doc_rel_fig_0001.png"
    extracted.parent.mkdir(parents=True)
    Image.new("RGB", (32, 24), color="blue").save(extracted)
    record = DocumentRecord(
        doc_id="doc_rel",
        source_path="manual.pdf",
        parser="mineru",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="page1.png")],
        figures=[FigureRecord(
            figure_id="doc_rel_fig_0001",
            page_number=1,
            bbox=[100.0, 200.0, 300.0, 400.0],
            image_path="data/assets/figures/doc_rel/doc_rel_fig_0001.png",
        )],
    )

    assets = persist_document_assets(record, data_dir=data_dir)

    figure_failures = [item for item in assets.failures if item.get("element_id") == "doc_rel_fig_0001"]
    assert figure_failures == []
    refs = assets.resolve(figure_ids=["doc_rel_fig_0001"])
    assert len(refs) == 1
    assert (data_dir / refs[0]).is_file()


def test_persist_assets_skips_pdf_inspection_for_markdown_source(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    md_path = data_dir / "source_documents" / "wiki" / "sample.md"
    md_path.parent.mkdir(parents=True)
    md_path.write_text("# 故障排查\n\n检查电源。\n", encoding="utf-8")
    record = DocumentRecord(
        doc_id="wiki_doc",
        source_path=str(md_path),
        parser="markdown",
        pages=[PageRecord(page_number=1, page_image="")],
        layout_blocks=[LayoutBlockRecord(
            block_id="wiki_doc_b1", page_number=1, label="paragraph", kind="paragraph", text="检查电源。",
            reading_order=0, page_order=0,
        )],
    )

    def _fail_open(*_args, **_kwargs):
        raise RuntimeError("cannot open non-PDF as PDF")

    monkeypatch.setattr(pymupdf, "open", _fail_open)

    assets = persist_document_assets(record, data_dir=data_dir)

    assert assets.failures == []
