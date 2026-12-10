"""内部同步证据节点与面向用户的流式回答契约。"""
import json

import pytest

from qy_rag.agent.graph import build_answer_graph
from qy_rag.api import main
from qy_rag.schemas.api import (
    AnswerDraft, AnswerRequest, AnswerSourceProjection, EvidenceBundle, EvidenceCitation, EvidenceWindow,
)


def _evidence(has_quote):
    evidence = EvidenceBundle(evidence_windows=[EvidenceWindow(rank=1, content="背景", matched_chunk_id="c1")],
        citations=[EvidenceCitation(n=1, doc_id="d1", matched_chunk_id="c1", page_numbers=[1],
            source_chunks=[{"chunk_id": "c1", "doc_id": "d1", "release_id": "a" * 64, "page_numbers": [1]}])])
    evidence._answer_sources = [AnswerSourceProjection(citation_number=1, source_id="c1", doc_id="d1",
        release_id="a" * 64, page_numbers=[1], quoteable_text="可引用正文" if has_quote else "")]
    return evidence


def _events(req):
    frames = list(main._stream_answer_events(req))
    return [(frame.splitlines()[0].removeprefix("event: "),
             json.loads(frame.splitlines()[1].removeprefix("data: "))) for frame in frames]


@pytest.mark.parametrize("evidence", [EvidenceBundle(), _evidence(False)])
def test_stream_without_quoteable_evidence_returns_same_draft_without_model_calls(monkeypatch, evidence):
    class Answerer:
        def __call__(self, *_args):
            raise AssertionError("internal gate must not call the model")

        def generate_stream(self, *_args):
            raise AssertionError("unusable evidence must not start a stream")

    answerer = Answerer()
    monkeypatch.setitem(main.app.state._state, "answerer", answerer)
    workflow = build_answer_graph(answerer)
    monkeypatch.setitem(main.app.state._state, "answer_graph", workflow)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda req: evidence)
    expected = workflow.invoke({"question": "问题", "evidence": evidence})["answer"]

    events = _events(AnswerRequest(question="问题"))

    assert [item[1]["step"] for item in events if item[0] == "progress"] == ["retrieve_start", "retrieve_done"]
    assert events[-1][0] == "result"
    assert events[-1][1] == {"status": "insufficient_evidence", "answer": expected.answer, "citations": [], "images": []}


def test_stream_uses_one_streaming_generation_after_synchronous_evidence_gate(monkeypatch):
    class Answerer:
        def __call__(self, *_args):
            raise AssertionError("user answer must not be generated twice")

        def generate_stream(self, question, evidence):
            yield "delta", "已核对[1]。"
            yield "draft", AnswerDraft(status="answered", answer="已核对[1]。", citation_numbers=[1])

    answerer = Answerer()
    monkeypatch.setitem(main.app.state._state, "answerer", answerer)
    monkeypatch.setitem(main.app.state._state, "answer_graph", build_answer_graph(answerer))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda req: _evidence(True))

    events = _events(AnswerRequest(question="问题"))

    assert [item[1]["delta"] for item in events if item[0] == "delta"] == ["已核对[1]。"]
    assert events[-1][0] == "result"
    assert events[-1][1]["answer"] == "已核对[1]。"
    assert [item["n"] for item in events[-1][1]["citations"]] == [1]
