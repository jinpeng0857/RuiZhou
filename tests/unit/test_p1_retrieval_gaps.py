"""P1 检索缺口回归测试：乱码对齐禁用、单页电路图资产绑定、低分 top1 相对阈值。"""
from __future__ import annotations

from langchain_core.documents import Document

from qy_rag.ingestion.image_binding import _bind_source
from qy_rag.parsing.router import _is_garbled_source_text, _source_alignment
from qy_rag.retrieval.retriever import EvidenceRetriever
from qy_rag.schemas.document import DocumentRecord, LayoutBlockRecord, PageRecord


def test_garbled_source_text_disables_source_alignment():
    garbled = "䬮ᶑẓԦ ↕ᑖ঻ᶯ 㹼〻ᔰޣ ᑖ䖞䈳㢲Ԧ Ӕ⍱ժᴽ⭥ᵪ(400W) 喯ᑖ䖞㓴Ԧ ᑖ䖞㍗സ਼"
    normal = "2516C型机 Y向爆炸图 交流伺服电机(400W) 同步带轮组件 行程开关座 φ42×φ15×17 ±0.05mm"
    assert _is_garbled_source_text(garbled) is True
    assert _is_garbled_source_text(normal) is False

    record = DocumentRecord(
        doc_id="c4a4734e3054cc2e",
        source_path="2516C型机-Y向爆炸图.pdf",
        title="2516C型机-Y向爆炸图",
        parser="opendataloader",
        pages=[PageRecord(page_number=1, raw_text=garbled, clean_text="(400W)", page_image="p1.png")],
        layout_blocks=[
            LayoutBlockRecord(
                block_id="b1", page_number=1, reading_order=1, page_order=1,
                kind="heading", label="heading", text="(400W)",
            )
        ],
    )
    alignment = _source_alignment(record, 1, garbled)
    assert alignment["available"] is False


def test_single_page_circuit_diagram_binds_unique_figure_asset():
    record = DocumentRecord(
        doc_id="8844c8e8188af779",
        source_path="data/converted_pdfs/振动刀电路_jpg.pdf",
        title="振动刀电路_jpg",
        parser="mineru",
        layout_blocks=[
            LayoutBlockRecord(
                block_id="b1", page_number=1, reading_order=1, page_order=1,
                kind="picture", label="image", text="", figure_id="fig_0001",
            ),
            LayoutBlockRecord(
                block_id="b2", page_number=1, reading_order=2, page_order=2,
                kind="paragraph", label="text", text="色色色色棕灰黑蓝",
            ),
        ],
    )
    metadata = {
        "source_unit_ids": ["u1"],
        "element_type": "text",
        "page_numbers": [1],
        "heading_path": ["振动刀电路_jpg"],
        "block_ids": ["b2"],
        "image_bindings": [],
        "image_binding_reviews": [],
    }
    assets = [
        {
            "asset_ref": "assets/8844c8e8188af779/fig_0001.png",
            "figure_id": "fig_0001",
            "page_no": 1,
            "render_method": "mineru_crop",
        }
    ]
    _bind_source(record, metadata, "章节路径：振动刀电路_jpg\n色色色色棕灰黑蓝", assets)
    assert metadata["asset_ref"] == ["assets/8844c8e8188af779/fig_0001.png"]


class _StubVectorStore:
    def __init__(self, docs: list[Document]) -> None:
        self._docs = docs
        self.embeddings = object()

    def similarity_search_with_score(self, query: str, k: int = 6, **kwargs):
        return [(doc, 0.9 - idx * 0.05) for idx, doc in enumerate(self._docs[:k])]


class _StubReranker:
    def __init__(self, scores: list[float]) -> None:
        self._scores = scores

    def score(self, query: str, texts: list[str]) -> list[float]:
        return self._scores[: len(texts)]


def test_reranker_relative_cutoff_when_top1_below_min_score():
    docs = [
        Document(page_content="EF型机安全保护装置(服装机带操作台)", metadata={"doc_id": "d1", "chunk_id": "c1", "parent_id": "p1", "index_release_id": "r1", "page_numbers": [1]}),
        Document(page_content="E型机安全保护装置(服装机带操作台)", metadata={"doc_id": "d2", "chunk_id": "c2", "parent_id": "p2", "index_release_id": "r2", "page_numbers": [1]}),
        Document(page_content="无关文档", metadata={"doc_id": "d3", "chunk_id": "c3", "parent_id": "p3", "index_release_id": "r3", "page_numbers": [1]}),
    ]
    retriever = EvidenceRetriever(
        vectorstore=_StubVectorStore(docs),
        docstore=None,
        k=6,
        active_release_ids={"d1": "r1", "d2": "r2", "d3": "r3"},
        reranker=_StubReranker([0.5689, 0.5100, 0.2000]),
        min_rerank_score=0.6,
        rerank_relative_ratio=0.7,
    )
    windows = retriever.invoke("查看服装机带操作台由那些零件组成？")
    assert [w.metadata["doc_id"] for w in windows] == ["d1", "d2"]
