"""跨文档综合问答修复回归测试：图纸槽位保底、复合问题部分回答规则、Wiki 来源名回退。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from qy_rag.agent.answerer import ANSWER_SYSTEM_PROMPT
from qy_rag.api.presenters import _readable_citations
from qy_rag.retrieval.retriever import _Candidate, _ensure_visual_doc_coverage
from qy_rag.schemas.api import EvidenceCitation


@dataclass
class _StubDoc:
    page_content: str
    metadata: dict[str, Any]


def _cand(doc_id: str, score: float, *, has_img: bool = False, name: str = "") -> _Candidate:
    meta: dict[str, Any] = {"doc_id": doc_id, "source_pdf_name": name}
    if has_img:
        meta["asset_ref"] = [f"assets/{doc_id}/p1.png"]
    return _Candidate(_StubDoc(page_content=doc_id, metadata=meta), score)


def test_ensure_visual_doc_coverage_rescues_diagram_when_work_orders_fill_slots():
    wiki_top = [_cand(f"wiki_{i}", 0.9 - i * 0.05, name=f"wiki_{i}.md") for i in range(4)]
    diagrams = [
        _cand("diag_1", 0.30, has_img=True, name="2516E平台爆炸图.pdf"),
        _cand("diag_2", 0.20, has_img=True, name="1622SM平台爆炸图.pdf"),
        _cand("diag_low", 0.01, has_img=True, name="low.pdf"),
    ]
    reranked = wiki_top + diagrams
    selected = list(wiki_top)

    result = _ensure_visual_doc_coverage(
        "搬机后不吸风，工单怎么处理？平台图能定位到哪里？",
        reranked,
        selected,
        limit=4,
        min_score=0.05,
    )
    ids = [c.document.metadata["doc_id"] for c in result]
    assert len(result) == 4
    assert ids[0] == "wiki_0"  # top-1 工单受保护
    assert "diag_1" in ids and "diag_2" in ids
    assert "diag_low" not in ids


def test_ensure_visual_doc_coverage_noop_for_non_visual_query():
    wiki_top = [_cand(f"wiki_{i}", 0.9 - i * 0.05, name=f"wiki_{i}.md") for i in range(3)]
    diagrams = [_cand("diag_1", 0.30, has_img=True, name="2516E平台爆炸图.pdf")]
    result = _ensure_visual_doc_coverage(
        "搬机后不吸风，工单怎么处理？",
        wiki_top + diagrams,
        list(wiki_top),
        limit=3,
        min_score=0.05,
    )
    assert [c.document.metadata["doc_id"] for c in result] == ["wiki_0", "wiki_1", "wiki_2"]


def test_readable_citations_falls_back_to_markdown_wiki_filename():
    cit = EvidenceCitation(
        n=1,
        doc_id="abc123",
        source="data/source_documents/wiki/wiki_RZCRT-2516E.md",
        matched_chunk_id="c1",
        page_numbers=[1],
        source_chunks=[{
            "chunk_id": "c1",
            "doc_id": "abc123",
            "release_id": "r1",
            "page_numbers": [1],
            "source_path": "data/source_documents/wiki/wiki_RZCRT-2516E.md",
            "heading_path": ["RZCRT-2516E 常见故障与排查指南"],
        }],
    )
    readable = _readable_citations([cit])
    assert readable[0].source_pdf_name == "wiki_RZCRT-2516E.md"
    assert readable[0].section_path == ["RZCRT-2516E 常见故障与排查指南"]


def test_answer_prompt_forbids_whole_abstention_on_partial_compound_question():
    assert "严禁因某一子问题无答案而整题拒答" in ANSWER_SYSTEM_PROMPT
