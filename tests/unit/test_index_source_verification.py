"""入库按登记原件验证身份，不把文件格式与 PDF 资产定位混用。"""
from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from scripts import index_chunks


def _state(source_path: str, digest: str):
    rows = [{
        "doc_id": "doc001", "chunk_id": "child-1", "content": "registered content",
        "metadata": {"doc_id": "doc001", "chunk_id": "child-1", "page_numbers": [1]},
        "source_sha256": digest, "source_path": source_path,
    }]
    return SimpleNamespace(list_chunks_for_indexing=lambda *, role: rows)


@pytest.mark.parametrize("suffix", [
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".md", ".png", ".jpg",
    ".jpeg", ".svg", ".bmp", ".webp", ".tif", ".tiff",
])
def test_postgres_index_verifies_registered_original_in_each_supported_format(tmp_path, suffix):
    source = tmp_path / f"manual{suffix}"
    source.write_bytes(b"registered original bytes")
    digest = hashlib.sha256(b"registered original bytes").hexdigest()

    documents = index_chunks._postgres_documents(
        _state(str(source), digest), "child", data_dir=tmp_path)

    assert len(documents) == 1
    assert documents[0].page_content == "registered content"
    assert documents[0].metadata == {
        "doc_id": "doc001", "chunk_id": "child-1", "page_numbers": [1],
        "release_id": digest, "source_pdf_sha256": digest,
    }


@pytest.mark.parametrize("suffix", [".doc", ".jpg", ".xlsx", ".md"])
def test_postgres_index_rejects_changed_original_bytes(tmp_path, suffix):
    source = tmp_path / f"manual{suffix}"
    source.write_bytes(b"replacement bytes")
    digest = hashlib.sha256(b"registered original bytes").hexdigest()

    with pytest.raises(ValueError, match="does not match source"):
        index_chunks._postgres_documents(_state(str(source), digest), "child", data_dir=tmp_path)


def test_postgres_index_rejects_missing_registered_original(tmp_path):
    digest = hashlib.sha256(b"registered original bytes").hexdigest()
    with pytest.raises(ValueError, match="unavailable"):
        index_chunks._postgres_documents(_state("missing.md", digest), "child", data_dir=tmp_path)


def test_postgres_index_resolves_data_relative_original(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    (root / "manual.doc").write_bytes(b"registered original bytes")
    digest = hashlib.sha256(b"registered original bytes").hexdigest()

    documents = index_chunks._postgres_documents(
        _state("data/manual.doc", digest), "child", data_dir=root)

    assert documents[0].metadata["release_id"] == digest


def test_postgres_index_rejects_ambiguous_relative_original(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    for folder in (root, tmp_path):
        (folder / "manual.doc").write_bytes(b"registered original bytes")
    digest = hashlib.sha256(b"registered original bytes").hexdigest()

    with pytest.raises(ValueError, match="Ambiguous"):
        index_chunks._postgres_documents(_state("manual.doc", digest), "child", data_dir=root)
