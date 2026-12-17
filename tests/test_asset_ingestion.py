from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from PIL import Image, ImageDraw
import pymupdf
import pytest

from qy_rag.ingestion.assets import persist_document_assets
from qy_rag.ingestion.pipeline import run_ingestion
from qy_rag.retrieval.qdrant_store import embedding_text_for
from qy_rag.schemas.document import (
    CellImageRecord,
    DocumentRecord,
    FigureRecord,
    LayoutBlockRecord,
    PageRecord,
    SectionRecord,
    TableCellRecord,
    TableRecord,
)
from qy_rag.schemas.image_enhancement import ImageEnhancementSettings
from scripts import build_chunks


class _Document:
    def __init__(self, page_content: str, metadata: dict):
        self.page_content, self.metadata = page_content, metadata


def _install_lightweight_langchain(monkeypatch):
    core, docs = ModuleType("langchain_core"), ModuleType("langchain_core.documents")
    docs.Document = _Document
    core.documents = docs
    monkeypatch.setitem(sys.modules, "langchain_core", core)
    monkeypatch.setitem(sys.modules, "langchain_core.documents", docs)


def _install_lightweight_tokenizer(monkeypatch, path: Path):
    path.mkdir(parents=True, exist_ok=True)
    tok = SimpleNamespace(name_or_path="test-tokenizer", encode=lambda v, add_special_tokens=False: list(v))
    tf = ModuleType("transformers")
    tf.AutoTokenizer = SimpleNamespace(from_pretrained=lambda *_a, **_kw: tok)
    monkeypatch.setitem(sys.modules, "transformers", tf)


def _install_in_memory_postgres(monkeypatch):
    from qy_rag.storage import postgres

    chunks: dict[tuple[str, str], dict] = {}
    failures: dict[tuple[str, str, str], dict] = {}

    class _FakePostgresState:
        uses_postgres = True

        def __init__(self, _url: str, *, collection: str = "qy_rag_chunks_v1"):
            self.collection = collection

        def close(self): return None
        def acquire_document_locks(self, _ids): return None
        def release_document_lock(self, _id): return None
        def list_active_index_scopes(self): return []
        def list_sync_doc_ids(self): return set()
        def list_chunks(self, *, doc_id=None): return [r for r in chunks.values() if doc_id is None or r["doc_id"] == doc_id]
        def start_run(self, doc_id, *_a, **_kw): return f"run-{doc_id}"
        def record_artifact(self, *_a, **_kw): return None
        def save_parent(self, _p): return None
        def save_assets(self, *_a, **_kw): return None
        def remove_stale_parents(self, *_a): return None
        def finish_run(self, *_a, **_kw): return None

        def save_chunk(self, doc):
            m = dict(doc.metadata)
            chunks[(m["doc_id"], m["chunk_id"])] = {"doc_id": m["doc_id"], "chunk_id": m["chunk_id"], "content": doc.page_content, "metadata": m, "status": "pending"}

        def get_chunk(self, doc_id, chunk_id): return chunks.get((doc_id, chunk_id))

        def record_failure(self, doc_id, chunk_id, stage, reason, err_type, *, details=None):
            failures[(doc_id, chunk_id, stage)] = {"doc_id": doc_id, "chunk_id": chunk_id, "processing_stage": stage, "failure_reason": reason, "error_type": err_type, "status": "failed", "details": details or {}}

        def list_failures(self, *, stages=None, status="failed"):
            return [r for r in failures.values() if r["status"] == status and (not stages or r["processing_stage"] in stages)]

        def mark_stage_succeeded(self, doc_id, chunk_id, stage):
            if (doc_id, chunk_id, stage) in failures:
                failures[(doc_id, chunk_id, stage)]["status"] = "resolved"

        def remove_stale_chunks(self, doc_id, active_ids):
            for k in [k for k in chunks if k[0] == doc_id and k[1] not in active_ids]:
                chunks.pop(k, None)
            for k in [k for k in failures if k[0] == doc_id and k[1] not in active_ids]:
                failures[k]["status"] = "resolved"

    monkeypatch.setattr(postgres, "PostgresIngestionStateStore", _FakePostgresState)
    return _FakePostgresState("postgresql://stub/qy_rag")


def _write_cleaned_layout(data: Path, doc_id: str, record: DocumentRecord) -> None:
    interim, cleaned = data / "interim" / f"{doc_id}_layout.json", data / "cleaned" / f"{doc_id}_layout.json"
    interim.parent.mkdir(parents=True, exist_ok=True)
    cleaned.parent.mkdir(parents=True, exist_ok=True)
    interim.write_text(record.model_dump_json(), encoding="utf-8")
    cleaned.write_bytes(interim.read_bytes())
    (data / "cleaned" / f"{doc_id}_clean_report.json").write_text(json.dumps({
        "schema_version": "1.5", "source_parser": "opendataloader",
        "source_layout_sha256": hashlib.sha256(interim.read_bytes()).hexdigest(),
        "cleaned_layout_sha256": hashlib.sha256(cleaned.read_bytes()).hexdigest(),
        "config_sha256": "fixture-config",
    }), encoding="utf-8")


def _write_vector_pdf(path: Path, *, width: float = 612, height: float = 420) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page(width=width, height=height)
        for i in range(10):
            page.draw_line((20, 30 + i * 32), (580, 30 + i * 32), color=(0, 0, 0), width=0.7)
        doc.save(path)
    return path.read_bytes()


def test_ingestion_fails_when_tokenizer_directory_is_missing(tmp_path):
    with pytest.raises(FileNotFoundError, match="[Tt]okenizer"):
        run_ingestion(data_dir=tmp_path, model_path=tmp_path / "missing-tokenizer")


@pytest.mark.parametrize(("page_no", "error_type", "failure_reason"), [
    (None, "FileNotFoundError", "FileNotFoundError"),
    (1, "OSError", "OSError"),
], ids=["missing-source", "page-render-failed"])
def test_ingestion_reports_unbound_asset_failure(tmp_path, monkeypatch, capsys, page_no, error_type, failure_reason):
    from qy_rag.ingestion import assets

    tok = tmp_path / "tok"
    _install_lightweight_tokenizer(monkeypatch, tok)
    pdf_name = "2516C型机-Y向爆炸图.pdf"
    src = (tmp_path if page_no is None else Path(__file__).resolve().parents[1] / "data" / "source_documents") / pdf_name
    if page_no is not None:
        assert src.is_file()
        monkeypatch.setattr(assets, "_render_page_image", lambda *_a: (_ for _ in ()).throw(OSError("render failed")))

    interim = tmp_path / "interim"
    interim.mkdir()
    (interim / "drawing_layout.json").write_text(
        DocumentRecord(doc_id="drawing", source_path=str(src), parser="opendataloader").model_dump_json(), encoding="utf-8",
    )
    _install_in_memory_postgres(monkeypatch)
    with pytest.warns(UserWarning, match="drawing_layout.json"):
        res = run_ingestion(data_dir=tmp_path, model_path=tok, database_url="postgresql://stub/qy_rag")

    assert res["status"] == "partial" and res["chunks"] == 0
    expected = {"doc_id": "drawing", "error_type": error_type, "failure_reason": failure_reason}
    if page_no is not None:
        expected["page_no"] = page_no
    assert res["document_asset_failures"] == [expected]
    assert str(src.resolve()) not in json.dumps(res["document_asset_failures"])
    with pytest.warns(UserWarning, match="drawing_layout.json"):
        assert build_chunks.main(["--data-dir", str(tmp_path), "--embedding-model", str(tok), "--database-url", "postgresql://stub/qy_rag"]) == 1


def test_figure_asset_records_naming_and_missing_source_manifest_cleanup(tmp_path):
    img_a, img_b = tmp_path / "a.png", tmp_path / "b.png"
    img_a.write_bytes(b"first image")
    img_b.write_bytes(b"second image")
    data = tmp_path / "data"
    rec = DocumentRecord(
        doc_id="doc003", source_path=r"X:\资料\Manual-图集.PDF", parser="opendataloader",
        figures=[
            FigureRecord(figure_id="fa", page_number=3, image_path=str(img_a), bbox=[120, 250, 480, 620],
                         source_ref="el-a", caption="图 3-5 端子布置", caption_refs=["el-title"]),
            FigureRecord(figure_id="fb", page_number=3, image_path=str(img_b), bbox=[120, 250, 480, 620]),
        ],
    )
    assets = persist_document_assets(rec, data_dir=data)
    refs = assets.resolve(figure_ids=["fa", "fb"])
    assert len(refs) == 2 and refs[0] != refs[1]
    assert assets.records[0]["figure_no"] == ["3-5"] and assets.records[0]["source_pdf_name"] == "Manual-图集.PDF"

    # 源文件丢失时清空旧清单但保留已存档原件
    orig_file = data / refs[0]
    img_a.unlink(); img_b.unlink()
    second = persist_document_assets(rec, data_dir=data)
    assert not second.records and orig_file.read_bytes() == b"first image"


def test_pipeline_persists_image_binds_stable_markdown_asset_and_reruns_cleanly(tmp_path, monkeypatch):
    _install_lightweight_langchain(monkeypatch)
    tok = tmp_path / "tok"
    _install_lightweight_tokenizer(monkeypatch, tok)
    data = tmp_path / "data"
    src_img = data / "parser_runs" / "doc001" / "imageFile1.PNG"
    src_img.parent.mkdir(parents=True)
    Image.new("RGB", (2, 2), color="white").save(src_img, format="PNG")
    with pymupdf.open() as pdf:
        pdf.new_page(width=600, height=800)
        pdf.save(data / "manual.pdf")
    rec = DocumentRecord(
        doc_id="doc001", source_path="manual.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=3, width=600, height=800, page_image="p3.png", block_ids=["img-b"])],
        figures=[FigureRecord(figure_id="fig-1", page_number=3, image_path=str(src_img), bbox=[120, 250, 480, 620], engine="opendataloader")],
        layout_blocks=[LayoutBlockRecord(block_id="img-b", page_number=3, reading_order=9, page_order=1, kind="picture", label="picture", figure_id="fig-1")],
    )
    _write_cleaned_layout(data, "doc001", rec)
    (data / "parser_runs" / "doc001" / "manifest.json").write_text(json.dumps({
        "doc_id": "doc001", "parser_versions": {"opendataloader": "2.4.1"},
        "source_pdf_sha256": hashlib.sha256((data / "manual.pdf").read_bytes()).hexdigest(),
        "page_decisions": [{"page_number": 3, "engine": "opendataloader"}],
    }), encoding="utf-8")

    state = _install_in_memory_postgres(monkeypatch)
    first = run_ingestion(data_dir=data, model_path=tok, require_cleaned=True, database_url="postgresql://stub/qy_rag")
    assert first["status"] == "succeeded" and first["chunks"] == 2 and first["asset_failures"] == 0
    row = json.loads((data / "processed" / "doc001_chunks.jsonl").read_text(encoding="utf-8").splitlines()[0])
    asset_ref = "assets/doc001/doc001_p0003_x120_y250_x480_y620.png"
    assert row["metadata"]["asset_ref"] == [asset_ref] and row["metadata"]["parser_version"] == "2.4.1"
    assert state.get_chunk("doc001", f"{row['metadata']['chunk_id']}@run-doc001")["metadata"]["asset_ref"] == [asset_ref]


def test_retry_failed_asset_reuses_layout_and_recovers_chunk(tmp_path, monkeypatch):
    _install_lightweight_langchain(monkeypatch)
    tok = tmp_path / "tok"
    _install_lightweight_tokenizer(monkeypatch, tok)
    data = tmp_path / "data"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Source PDF")
        pdf.save(tmp_path / "manual.pdf")
    src_img = data / "parser_runs" / "doc002" / "figure.png"
    rec = DocumentRecord(
        doc_id="doc002", source_path="manual.pdf", parser="opendataloader",
        pages=[PageRecord(page_number=1, width=600, height=800, page_image="p1.png")],
        figures=[FigureRecord(figure_id="fig-retry", page_number=1, image_path=str(src_img), bbox=[1, 2, 30, 40])],
        layout_blocks=[LayoutBlockRecord(block_id="img-b", page_number=1, reading_order=1, page_order=1, kind="picture", label="picture", figure_id="fig-retry")],
    )
    _write_cleaned_layout(data, "doc002", rec)
    state = _install_in_memory_postgres(monkeypatch)
    run_ingestion(data_dir=data, model_path=tok, require_cleaned=True, database_url="postgresql://stub/qy_rag")
    assert [i["processing_stage"] for i in state.list_failures()] == ["asset_persist"]

    src_img.parent.mkdir(parents=True)
    Image.new("RGB", (12, 8), "red").save(src_img)
    spec = importlib.util.spec_from_file_location("index_chunks_script", Path(__file__).resolve().parents[1] / "scripts" / "index_chunks.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    script._retry_chunks(data, SimpleNamespace(embedding_model=str(tok), database_url="postgresql://stub/qy_rag", collection="qy_rag_chunks_v1"), state)
    assert state.list_failures() == []


def test_image_enhancement_display_copy_settings_and_invalid_image(tmp_path):
    src = tmp_path / "input.png"
    Image.new("RGB", (40, 30), "#cccccc").save(src)
    before = src.read_bytes()
    rec = DocumentRecord(doc_id="m1", source_path="manual.pdf", figures=[
        FigureRecord(figure_id="f1", page_number=2, image_path=str(src), bbox=[10, 20, 30, 40]),
    ])
    data = tmp_path / "data"
    default, = persist_document_assets(rec, data_dir=data).records
    assert (data / default["asset_ref"]).read_bytes() == before
    with Image.open(data / default["enhanced_ref"]) as disp:
        assert disp.size == (80, 60)

    custom_cfg = ImageEnhancementSettings(upscale_threshold=1000, upscale_factor=3, contrast=1, brightness=1,
                                          sharpen_radius=0, sharpen_percent=0, sharpen_threshold=0)
    custom, = persist_document_assets(rec, data_dir=data, enhancement_settings=custom_cfg).records
    assert custom["enhanced_ref"] != default["enhanced_ref"]
    with Image.open(data / custom["enhanced_ref"]) as disp2:
        assert disp2.size == (120, 90)

    with pytest.raises(ValueError):
        ImageEnhancementSettings(upscale_factor=0.5)

    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not a png")
    b_res = persist_document_assets(DocumentRecord(doc_id="m2", source_path="m.pdf", figures=[
        FigureRecord(figure_id="f1", page_number=1, image_path=str(broken)),
    ]), data_dir=data)
    assert "enhanced_ref" not in b_res.records[0] and "enhancement_error" in b_res.records[0]


@pytest.mark.parametrize("fail_region", [False, True], ids=["composed", "render-failed"])
def test_table_image_enhancement_keeps_red_pdf_annotations(tmp_path, monkeypatch, fail_region):
    pdf_path, native_path, photo_path, ann_path = tmp_path / "ann.pdf", tmp_path / "nat.png", tmp_path / "photo.png", tmp_path / "ann.png"
    Image.new("RGB", (80, 80), "green").save(native_path)
    Image.new("RGB", (80, 80), "blue").save(photo_path)
    ann = Image.new("RGB", (20, 20), "white")
    ImageDraw.Draw(ann).line((0, 0, 19, 19), fill="red", width=2)
    ann.save(ann_path)
    with pymupdf.open() as doc:
        p = doc.new_page(width=100, height=100)
        p.insert_image(pymupdf.Rect(10, 10, 90, 90), filename=str(native_path))
        p.draw_line(pymupdf.Point(20, 25), pymupdf.Point(70, 70), color=(1, 0, 0), width=3)
        doc.save(pdf_path)

    rec = DocumentRecord(doc_id="ann-cell", source_path=str(pdf_path), tables=[TableRecord(
        table_id="t1", num_rows=1, num_cols=1, cells=[TableCellRecord(
            cell_id="c1", table_id="t1", page_number=1, row_index=0, column_index=0, bbox=[10, 10, 90, 90],
            images=[CellImageRecord(source_ref="photo", image_path=str(photo_path), bbox=[10, 10, 90, 90]),
                    CellImageRecord(source_ref="overlay", image_path=str(ann_path), bbox=[30, 30, 50, 50])],
        )],
    )])
    if fail_region:
        orig = pymupdf.Page.get_pixmap
        monkeypatch.setattr(pymupdf.Page, "get_pixmap", lambda p, *a, **kw: (_ for _ in ()).throw(RuntimeError("fail")) if kw.get("clip") is not None else orig(p, *a, **kw))
    bundle = persist_document_assets(rec, data_dir=tmp_path / "data")
    if fail_region:
        assert any(i.get("element_id") == "c1_image_0001" and i["error_type"] == "RuntimeError" for i in bundle.failures)
        return
    primary = next(i for i in bundle.records if i["source_ref"] == "photo")
    assert primary["enhancement_source"] == "pdf_region"
    with Image.open(tmp_path / "data" / primary["enhanced_ref"]) as asset:
        colors = asset.convert("RGB").getcolors(maxcolors=asset.width * asset.height)
    assert sum(c for c, (r, g, b) in colors if r > 130 and r > g * 1.4 and r > b * 1.4) > 20


@pytest.mark.parametrize("fail_region", [False, True], ids=["composed", "render-failed"])
def test_adjacent_figure_merge_lists_secondary_figure_as_related(tmp_path, monkeypatch, fail_region):
    left, right, pdf_path = tmp_path / "l.png", tmp_path / "r.png", tmp_path / "j.pdf"
    Image.new("RGB", (40, 40), "blue").save(left)
    Image.new("RGB", (40, 40), "green").save(right)
    with pymupdf.open() as doc:
        p = doc.new_page(width=100, height=60)
        p.insert_image(pymupdf.Rect(10, 10, 50, 50), filename=str(left))
        p.insert_image(pymupdf.Rect(50, 10, 90, 50), filename=str(right))
        doc.save(pdf_path)

    rec = DocumentRecord(doc_id="joined", source_path=str(pdf_path), figures=[
        FigureRecord(figure_id="f1", page_number=1, image_path=str(left), bbox=[10, 10, 50, 50]),
        FigureRecord(figure_id="f2", page_number=1, image_path=str(right), bbox=[50, 10, 90, 50]),
    ])
    if fail_region:
        orig = pymupdf.Page.get_pixmap
        monkeypatch.setattr(pymupdf.Page, "get_pixmap", lambda p, *a, **kw: (_ for _ in ()).throw(RuntimeError("fail")) if kw.get("clip") is not None else orig(p, *a, **kw))
    bundle = persist_document_assets(rec, data_dir=tmp_path / "data")
    if fail_region:
        assert not any(i.get("render_method") == "pymupdf_region" for i in bundle.records)
        return
    merged, = [i for i in bundle.records if i.get("render_method") == "pymupdf_region"]
    assert merged["element_id"] == "f1" and merged["related_element_ids"] == ["f2"]


def test_caption_binding_native_title_and_uncertain_caption_guard(tmp_path, monkeypatch):
    from qy_rag.ingestion.structured_chunking import build_structured_documents

    _install_lightweight_langchain(monkeypatch)
    img = tmp_path / "f.png"
    img.write_bytes(b"pixels")
    rec = DocumentRecord(
        doc_id="m", source_path="manual.pdf",
        figures=[FigureRecord(figure_id="f1", page_number=1, image_path=str(img), caption_refs=["c1"], caption=None),
                 FigureRecord(figure_id="f2", page_number=1, image_path=str(img), caption_refs=["c1", "c2"], caption=None)],
        layout_blocks=[
            LayoutBlockRecord(block_id="pic1", page_number=1, reading_order=1, page_order=1, kind="picture", label="picture", figure_id="f1"),
            LayoutBlockRecord(block_id="cap1", page_number=1, reading_order=2, page_order=2, kind="caption", label="caption", text="图 1 刀头", source_ref="c1"),
            LayoutBlockRecord(block_id="cap2", page_number=1, reading_order=3, page_order=3, kind="caption", label="caption", text="图 2 电机", source_ref="c2"),
        ],
    )
    assets = persist_document_assets(rec, data_dir=tmp_path / "data")
    by_id = {r["figure_id"]: r for r in assets.records}
    assert by_id["f1"]["figure_title"] == "图 1 刀头"
    assert by_id["f2"]["figure_title"] is None
    units = build_structured_documents(rec, assets=assets)
    cap_text = next(u for u in units if u.metadata["element_type"] == "text" and "图 1 刀头" in u.page_content)
    assert "f1" in cap_text.metadata["figure_ids"] and "![asset](" not in cap_text.page_content


def test_vector_and_multipage_pdf_rendering_and_markdown_skip(tmp_path, monkeypatch):
    from qy_rag.ingestion.chunk_pipeline import split_documents
    from qy_rag.ingestion.structured_chunking import build_structured_documents

    _install_lightweight_langchain(monkeypatch)
    src_pdf = tmp_path / "2516E-Y轴装配爆炸图.PDF"
    _write_vector_pdf(src_pdf)
    rec = DocumentRecord(
        doc_id="vec", source_path=str(src_pdf), title="Model",
        sections=[SectionRecord(section_id="s1", title="Y轴组件", level=1, page_number=1, heading_block_id="h")],
        layout_blocks=[LayoutBlockRecord(block_id="h", page_number=1, reading_order=0, page_order=0,
                                         kind="heading", label="heading", text="Y轴组件", section_id="s1", heading_level=1)],
    )
    assets = persist_document_assets(rec, data_dir=tmp_path / "data")
    assert assets.records[0]["render_method"] == "pymupdf_page" and assets.records[0]["render_dpi"] == 300
    img_unit, = [u for u in build_structured_documents(rec, assets=assets) if u.metadata["element_type"] == "image"]
    search_text = embedding_text_for(split_documents([img_unit]).children[0])
    assert "2516E-Y轴装配爆炸图.PDF" in search_text and "Y轴组件" in search_text and "Model" not in search_text

    # Markdown 源跳过 PDF 检查
    md_path = tmp_path / "data" / "source_documents" / "wiki" / "sample.md"
    md_path.parent.mkdir(parents=True)
    md_path.write_text("# 故障排查\n\n检查电源。\n", encoding="utf-8")
    monkeypatch.setattr(pymupdf, "open", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("not a PDF")))
    md_rec = DocumentRecord(doc_id="wiki", source_path=str(md_path), parser="markdown", pages=[PageRecord(page_number=1, page_image="")])
    assert persist_document_assets(md_rec, data_dir=tmp_path / "data").failures == []
