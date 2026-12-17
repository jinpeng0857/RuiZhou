"""解析来源、清洗审计和结构化分块的回归测试。"""
from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys

import pytest

from qy_rag.ingestion.parser_provenance import (
    ensure_supported_parser, file_sha256, source_pdf_path,
)
from qy_rag.schemas.document import DocumentRecord, PageRecord, LayoutBlockRecord


def _document(parser: str = "opendataloader") -> DocumentRecord:
    return DocumentRecord(doc_id="demo", source_path="manual.pdf", parser=parser,
                          pages=[PageRecord(page_number=1, width=600, height=800, page_image="p1.png")],
                          layout_blocks=[LayoutBlockRecord(
                              block_id="b1", page_number=1, reading_order=1,
                              page_order=1, kind="paragraph", label="text", text="中文清洗后分块")])


def test_source_pdf_path_resolves_project_relative_data_path(tmp_path):
    data_dir = tmp_path / "data"
    source_pdf = data_dir / "manual.pdf"
    source_pdf.parent.mkdir()
    source_pdf.write_bytes(b"PDF")

    assert source_pdf_path({"source_path": "data/manual.pdf"}, data_dir) == source_pdf.resolve()


def test_source_pdf_path_rejects_ambiguous_relative_path(tmp_path):
    data_dir = tmp_path / "data"
    data_source = data_dir / "manual.pdf"
    project_source = tmp_path / "manual.pdf"
    data_source.parent.mkdir()
    data_source.write_bytes(b"data root")
    project_source.write_bytes(b"project root")

    with pytest.raises(ValueError, match="Ambiguous source PDF path"):
        source_pdf_path({"source_path": "manual.pdf"}, data_dir)


def _write_interim(tmp_path: Path, parser: str) -> Path:
    folder = tmp_path / "interim"
    folder.mkdir(exist_ok=True)
    path = folder / "demo_layout.json"
    path.write_text(_document(parser).model_dump_json(), encoding="utf-8")
    return path


def _install_fake_langchain(monkeypatch):
    parent = ModuleType("langchain_core")
    child = ModuleType("langchain_core.documents")

    class Document:
        def __init__(self, page_content: str, metadata: dict):
            self.page_content = page_content
            self.metadata = metadata

    child.Document = Document
    parent.documents = child
    monkeypatch.setitem(sys.modules, "langchain_core", parent)
    monkeypatch.setitem(sys.modules, "langchain_core.documents", child)


def _install_fake_tokenizer(monkeypatch, path: Path):
    path.mkdir()
    tokenizer = SimpleNamespace(encode=lambda value, add_special_tokens: [value],
                                name_or_path=str(path))
    transformers = ModuleType("transformers")
    transformers.AutoTokenizer = SimpleNamespace(
        from_pretrained=lambda *_args, **_kwargs: tokenizer)
    monkeypatch.setitem(sys.modules, "transformers", transformers)


def test_cleaning_cli_rejects_unknown_parser_before_writing(tmp_path, capsys):
    from scripts.clean_layouts import main

    _write_interim(tmp_path, "obsolete-engine")
    assert main(["--data-dir", str(tmp_path), "--config", str(tmp_path / "missing.yaml")]) == 1
    error = capsys.readouterr().err
    assert "ERROR: ValueError" in error
    assert "obsolete-engine" not in error
    assert "scripts/parse_pdfs.py" not in error
    assert str(tmp_path) not in error
    assert "--quality" not in error
    assert not list((tmp_path / "cleaned").glob("*.json"))


def test_parse_cli_no_longer_accepts_the_removed_quality_option():
    from scripts.parse_pdfs import main

    with pytest.raises(SystemExit):
        main(["--quality"])


def test_source_check_accepts_supported_parsers_and_rejects_unknown():
    for parser in ("opendataloader", "mineru", "opendataloader+mineru"):
        ensure_supported_parser(parser)
    with pytest.raises(ValueError, match="不支持的解析来源"):
        ensure_supported_parser("obsolete-engine")


def test_clean_report_is_bound_to_input_and_output_hashes(tmp_path):
    from scripts.clean_layouts import main

    original = _write_interim(tmp_path, "mineru")
    assert main(["--data-dir", str(tmp_path), "--config", str(tmp_path / "missing.yaml")]) == 0
    clean = tmp_path / "cleaned" / original.name
    report = json.loads((clean.parent / "demo_clean_report.json").read_text(encoding="utf-8"))
    assert report["schema_version"] == "1.5"
    assert report["source_parser"] == "mineru"
    assert report["source_layout_sha256"] == file_sha256(original)
    assert report["cleaned_layout_sha256"] == file_sha256(clean)


def test_clean_to_structured_chunks(monkeypatch, tmp_path, stub_postgres_state):
    from scripts.clean_layouts import main as clean
    from scripts.build_chunks import main as build

    _write_interim(tmp_path, "opendataloader+mineru")
    assert clean(["--data-dir", str(tmp_path), "--config", str(tmp_path / "missing.yaml")]) == 0
    _install_fake_langchain(monkeypatch)
    tokenizer_path = tmp_path / "test-tokenizer"
    _install_fake_tokenizer(monkeypatch, tokenizer_path)
    assert build(["--data-dir", str(tmp_path), "--embedding-model", str(tokenizer_path),
                  "--database-url", stub_postgres_state,
                  "--require-cleaned"]) == 1  # 布局未提供源 PDF，资产阶段报告 partial。
    chunks = list((tmp_path / "processed").glob("*_chunks.jsonl"))
    assert len(chunks) == 1
    rows = [json.loads(line) for line in chunks[0].read_text(encoding="utf-8").splitlines()]
    assert rows and rows[0]["metadata"]["element_type"] == "text"
    assert "中文清洗后分块" in rows[0]["page_content"]


def test_tampered_cleaned_data_is_rejected(tmp_path, stub_postgres_state):
    from scripts.clean_layouts import main
    from qy_rag.ingestion.pipeline import run_ingestion

    original = _write_interim(tmp_path, "opendataloader")
    assert main(["--data-dir", str(tmp_path), "--config", str(tmp_path / "missing.yaml")]) == 0
    clean = tmp_path / "cleaned" / original.name
    content = json.loads(clean.read_text(encoding="utf-8"))
    content["layout_blocks"][0]["text"] = "tampered"
    clean.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="审计过期"):
        run_ingestion(data_dir=tmp_path, require_cleaned=True, database_url=stub_postgres_state)
