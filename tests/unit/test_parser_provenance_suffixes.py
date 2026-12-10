"""回归测试：source_pdf_path 与 pdf_discovery 共享同一套支持后缀白名单。"""
from __future__ import annotations

import pytest

from qy_rag.ingestion.parser_provenance import SUPPORTED_SOURCE_SUFFIXES, source_pdf_path
from qy_rag.ingestion.pdf_discovery import SUPPORTED_DOCUMENT_SUFFIXES


def test_supported_source_suffixes_matches_discovery_whitelist():
    assert SUPPORTED_SOURCE_SUFFIXES == SUPPORTED_DOCUMENT_SUFFIXES


@pytest.mark.parametrize("filename", [
    "sample.pdf",
    "manual.doc",
    "manual.docx",
    "diagram.jpg",
    "panel.png",
    "table.xls",
    "table.xlsx",
    "notes.md",
])
def test_source_pdf_path_accepts_all_supported_document_formats(tmp_path, filename):
    src_dir = tmp_path / "source_documents"
    src_dir.mkdir(parents=True, exist_ok=True)
    target = src_dir / filename
    target.write_bytes(b"content")

    resolved = source_pdf_path({"source_path": str(target)}, tmp_path)
    assert resolved == target.resolve()
