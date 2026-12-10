"""Regression tests for low-top1 rerank rejection and manual_notes image binding."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from langchain_core.documents import Document

from qy_rag.retrieval.retriever import make_retriever


class _FakeEmbeddings:
    def embed_query(self, _text: str) -> list[float]:
        return [1.0, 0.0]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]


class _FakeVectorStore:
    collection_name = "test-collection"
    embeddings = _FakeEmbeddings()

    def __init__(self, docs: list[Document]):
        self._docs = docs

    def similarity_search_with_score(self, _query: str, *, k: int = 4, filter=None):
        return [(doc, 0.8) for doc in self._docs[:k]]


class _FixedReranker:
    def __init__(self, scores: list[float]):
        self._scores = scores

    def score(self, _query: str, _texts):
        return list(self._scores)


def test_reranker_rejects_all_candidates_when_top1_below_reject_threshold():
    docs = [
        Document(page_content="无关内容1", metadata={"doc_id": "d1", "chunk_id": "c1", "release_id": "a" * 64}),
        Document(page_content="无关内容2", metadata={"doc_id": "d2", "chunk_id": "c2", "release_id": "a" * 64}),
    ]
    retriever = make_retriever(
        _FakeVectorStore(docs),
        k=5,
        active_release_ids={"d1": "a" * 64, "d2": "a" * 64},
        reranker=_FixedReranker([0.01, 0.005]),
    )
    assert retriever.invoke("库外不存在的问题") == []


def test_reranker_drops_low_tail_when_between_reject_and_min_score():
    docs = [
        Document(page_content="弱相关1", metadata={"doc_id": "d1", "chunk_id": "c1", "release_id": "a" * 64}),
        Document(page_content="无关尾部", metadata={"doc_id": "d2", "chunk_id": "c2", "release_id": "a" * 64}),
    ]
    retriever = make_retriever(
        _FakeVectorStore(docs),
        k=5,
        active_release_ids={"d1": "a" * 64, "d2": "a" * 64},
        reranker=_FixedReranker([0.35, 0.15]),
    )
    windows = retriever.invoke("部分相关问题")
    assert len(windows) == 1
    assert windows[0].metadata["matched_chunk_id"] == "c1"


def test_manual_notes_chunk_without_formal_binding_does_not_attach_unbound_asset(tmp_path):
    doc_id = "doc_notes_01"
    assets_dir = tmp_path / "assets" / doc_id
    assets_dir.mkdir(parents=True)
    (assets_dir / "page1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    asset_record = {
        "doc_id": doc_id,
        "asset_ref": f"assets/{doc_id}/page1.png",
        "display_ref": f"assets/{doc_id}/page1.png",
        "page_no": 1,
        "figure_id": "fig_1",
        "figure_title": "驱动器调节图",
        "source_pdf_name": "驱动器调节.png",
    }
    (assets_dir / "assets.jsonl").write_text(
        json.dumps(asset_record, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    doc = Document(
        page_content="P1-34 加减速时间设定值",
        metadata={
            "doc_id": doc_id,
            "chunk_id": "c_notes",
            "release_id": "a" * 64,
            "page_numbers": [1],
            "block_ids": [f"{doc_id}_manual_notes"],
        },
    )
    retriever = make_retriever(
        _FakeVectorStore([doc]),
        k=3,
        data_dir=tmp_path,
        active_release_ids={doc_id: "a" * 64},
        reranker=_FixedReranker([0.92]),
    )
    windows = retriever.invoke("P1-34 设定值")
    assert len(windows) == 1
    assert windows[0].metadata["images"] == []


def test_reranker_drops_low_tail_noise_when_top1_is_strong():
    docs = [
        Document(page_content="目标爆炸图", metadata={"doc_id": "d_target", "chunk_id": "c1", "release_id": "a" * 64}),
        Document(page_content="其他机型爆炸图", metadata={"doc_id": "d_noise", "chunk_id": "c2", "release_id": "a" * 64}),
    ]
    retriever = make_retriever(
        _FakeVectorStore(docs),
        k=5,
        active_release_ids={"d_target": "a" * 64, "d_noise": "a" * 64},
        reranker=_FixedReranker([0.96, 0.40]),
    )
    windows = retriever.invoke("2516C 外壳爆炸图")
    assert [w.metadata["matched_chunk_id"] for w in windows] == ["c1"]


@pytest.mark.parametrize("use_reranker", [True, False])
def test_same_page_different_content_keeps_whole_page_ocr_evidence(use_reranker):
    """同页的局部正文不能替代整页图纸中独有的说明。"""
    docs = [
        Document(
            page_content="图片位置：第1页整页\n图片文字：刀头标号 A 为调节螺栓",
            metadata={"doc_id": "d1", "chunk_id": "drawing", "parent_id": "p-drawing",
                      "release_id": "a" * 64, "page_numbers": [1],
                      "image_text": "刀头标号 A 为调节螺栓"},
        ),
        Document(
            page_content="维护记录：清洁工作台",
            metadata={"doc_id": "d1", "chunk_id": "notes", "parent_id": "p-notes",
                      "release_id": "a" * 64, "page_numbers": [1]},
        ),
    ]
    retriever = make_retriever(
        _FakeVectorStore(docs), k=2, active_release_ids={"d1": "a" * 64},
        reranker=_FixedReranker([0.96, 0.04]) if use_reranker else None,
    )

    windows = retriever.invoke("刀头标号 A 是什么？")

    assert windows[0].metadata["matched_chunk_id"] == "drawing"
    assert "刀头标号 A 为调节螺栓" in windows[0].page_content
    assert windows[0].metadata["page_numbers"] == [1]
    if use_reranker:
        assert len(windows) == 1
