from image_binding_fixtures import bind_evidence_images
import pytest

from qy_rag.agent.graph import build_answer_graph, build_retrieval_graph
from qy_rag.schemas.api import (
    AnswerContextChunk,
    AnswerDraft,
    AnswerSourceProjection,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceImage,
    EvidenceWindow,
)


def _evidence(*, quoteable_text, images=None, background=None):
    evidence = EvidenceBundle(
        evidence_windows=[EvidenceWindow(
            rank=1, content="窗口拼接内容", matched_chunk_id="chunk-1", images=images or [],
        )],
        citations=[EvidenceCitation(
            n=1,
            doc_id="manual-1",
            matched_chunk_id="chunk-1",
            page_numbers=[6],
            source_chunks=[{
                "chunk_id": "chunk-1", "doc_id": "manual-1", "release_id": "release-1",
                "page_numbers": [6],
            }],
        )],
    )
    evidence._answer_sources = [AnswerSourceProjection(
        citation_number=1,
        source_id="chunk-1",
        doc_id="manual-1",
        release_id="release-1",
        page_numbers=[6],
        quoteable_text=quoteable_text,
        background_context=[AnswerContextChunk(chunk_id="chunk-2", content=background)]
        if background else [],
    )]
    return bind_evidence_images(evidence)


def test_retrieval_graph_keeps_cli_default_scope_and_accepts_request_scope():
    class Retriever:
        def __init__(self):
            self.calls = []

        def invoke(self, question, *, active_release_ids=None):
            self.calls.append((question, active_release_ids))
            return []

    retriever = Retriever()
    graph = build_retrieval_graph(retriever)

    graph.invoke({"question": "CLI query"})
    graph.invoke({
        "question": "API query",
        "active_release_snapshot": (("doc-a", "release-a"),),
    })

    assert retriever.calls == [
        ("CLI query", None),
        ("API query", {"doc-a": "release-a"}),
    ]
    with pytest.raises(ValueError, match="active release snapshot is required"):
        graph.invoke({"question": "empty explicit scope", "active_release_snapshot": ()})


def test_answer_graph_returns_insufficient_evidence_without_calling_model():
    calls = []

    def answerer(question, evidence):
        calls.append((question, evidence))
        return AnswerDraft(status="answered", answer="Generated", citation_numbers=[1])

    graph = build_answer_graph(answerer)
    result = graph.invoke({"question": "无法确认的问题", "evidence": EvidenceBundle()})

    assert calls == []
    assert result["answer"].status == "insufficient_evidence"
    assert result["answer"].answer
    assert result["answer"].citation_numbers == []
    assert "image_refs" not in result["answer"].model_dump()


def test_answer_graph_does_not_generate_for_a_source_without_a_window():
    calls = []
    evidence = _evidence(quoteable_text="有效命中正文")
    evidence.evidence_windows = []

    def answerer(question, provided_evidence):
        calls.append((question, provided_evidence))
        return AnswerDraft(status="answered", answer="Generated", citation_numbers=[1])

    graph = build_answer_graph(answerer)
    result = graph.invoke({"question": "第六页是什么？", "evidence": evidence})

    assert calls == []
    assert result["answer"].status == "insufficient_evidence"
    assert result["answer"].citation_numbers == []
    assert "image_refs" not in result["answer"].model_dump()


def test_answer_graph_generates_from_the_matched_child_body():
    evidence = _evidence(quoteable_text="命中正文")
    calls = []

    def answerer(question, provided_evidence):
        calls.append((question, provided_evidence))
        return AnswerDraft(status="answered", answer="有依据的答案[1]", citation_numbers=[1])

    result = build_answer_graph(answerer).invoke({"question": "问题", "evidence": evidence})

    assert len(calls) == 1
    assert calls[0][0] == "问题"
    assert result["answer"].answer == "有依据的答案[1]"


def test_answer_graph_ignores_neighbor_background_without_text_or_image_evidence():
    evidence = _evidence(quoteable_text="", background="不可用作引用的邻块内容")
    calls = []

    def answerer(question, provided_evidence):
        calls.append((question, provided_evidence))
        return AnswerDraft(status="answered", answer="Generated", citation_numbers=[1])

    result = build_answer_graph(answerer).invoke({"question": "问题", "evidence": evidence})

    assert calls == []
    assert result["answer"].citation_numbers == []


def test_answer_graph_generates_for_a_valid_image_only_source():
    image = EvidenceImage(
        evidence_rank=1,
        doc_id="manual-1",
        asset_ref="assets/manual/page-6.png",
        display_ref="assets/manual/page-6.png",
        original_url="/assets/manual/page-6.png",
        display_url="/assets/manual/page-6.png",
        page_no=6,
        source_chunk_ids=["chunk-1"],
    )
    evidence = _evidence(quoteable_text="", images=[image])
    calls = []

    def answerer(question, provided_evidence):
        calls.append((question, provided_evidence))
        return AnswerDraft(
            status="answered", answer="已找到原图[1]", citation_numbers=[1],
        )

    result = build_answer_graph(answerer).invoke({"question": "查看图纸", "evidence": evidence})

    assert len(calls) == 1
    assert result["answer"].citation_numbers == [1]

