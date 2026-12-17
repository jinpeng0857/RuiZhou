"""内部同步证据节点、Markdown 真流式回答契约、拒答短路与结构化 Trace 离线单元测试。"""
import json
import logging
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from qy_rag.agent.answerer import AnswererConfig, OpenAICompatibleAnswerer
from qy_rag.agent.graph import build_answer_graph, prepare_answer
from qy_rag.api import main
from qy_rag.schemas.api import (
    AnswerDraft,
    AnswerRequest,
    AnswerSourceProjection,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceWindow,
)


def _evidence(has_quote):
    evidence = EvidenceBundle(
        evidence_windows=[EvidenceWindow(rank=1, content="背景", matched_chunk_id="c1")],
        citations=[EvidenceCitation(
            n=1,
            doc_id="d1",
            source="manual.pdf",
            matched_chunk_id="c1",
            page_numbers=[1],
            source_chunks=[{"chunk_id": "c1", "doc_id": "d1", "release_id": "a" * 64, "page_numbers": [1]}],
        )],
    )
    evidence._answer_sources = [AnswerSourceProjection(
        citation_number=1,
        source_id="c1",
        doc_id="d1",
        release_id="a" * 64,
        page_numbers=[1],
        quoteable_text="可引用正文" if has_quote else "",
    )]
    return evidence


def _two_source_evidence() -> EvidenceBundle:
    evidence = _evidence(True)
    evidence.evidence_windows.append(EvidenceWindow(rank=2, content="第二段", matched_chunk_id="c2"))
    evidence.citations.append(EvidenceCitation(
        n=2,
        doc_id="d1",
        source="manual.pdf",
        matched_chunk_id="c2",
        page_numbers=[2],
        source_chunks=[{"chunk_id": "c2", "doc_id": "d1", "release_id": "a" * 64, "page_numbers": [2]}],
    ))
    evidence._answer_sources.append(AnswerSourceProjection(
        citation_number=2,
        source_id="c2",
        doc_id="d1",
        release_id="a" * 64,
        page_numbers=[2],
        quoteable_text="第二页可引用正文",
    ))
    return evidence


def _events(req):
    frames = list(main._stream_answer_events(req))
    return [(frame.splitlines()[0].removeprefix("event: "),
             json.loads(frame.splitlines()[1].removeprefix("data: "))) for frame in frames]


def _parse_sse(body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for raw_frame in body.strip().split("\n\n"):
        if not raw_frame.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in raw_frame.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def _mock_stream_chunks(*texts: str, usage=None):
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=text))],
            usage=None,
        )
        for text in texts
    ]
    if usage is not None:
        chunks.append(SimpleNamespace(choices=[], usage=usage))
    return iter(chunks)


class _MockOpenAIClient:
    def __init__(self, handler):
        self.calls: list[dict] = []

        def create(**kwargs):
            self.calls.append(kwargs)
            return handler(kwargs)

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

    def close(self):
        return None


def _install_mock_answerer(monkeypatch, handler) -> _MockOpenAIClient:
    config = AnswererConfig(
        base_url="https://model.example/v1",
        model_id="test-stream-model",
        api_key="sk-test-secret-0000",
        timeout_seconds=10.0,
    )
    client = _MockOpenAIClient(handler)
    monkeypatch.setattr(main, "load_answerer_config", lambda: config)
    monkeypatch.setattr(main, "create_answer_client", lambda _cfg: client)
    return client


@pytest.mark.parametrize("evidence", [EvidenceBundle(), _evidence(False)])
def test_stream_without_quoteable_evidence_returns_same_draft_without_model_calls(monkeypatch, evidence):
    class Answerer:
        def __call__(self, *_args):
            raise AssertionError("internal gate must not call the model")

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


def test_stream_calls_shared_answerer_once_for_usable_evidence(monkeypatch):
    calls = []

    def answerer(question, evidence):
        calls.append((question, evidence))
        return AnswerDraft(status="answered", answer="已核对[1]。", citation_numbers=[1])

    evidence = _evidence(True)
    monkeypatch.setitem(main.app.state._state, "answer_graph", build_answer_graph(answerer))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda req: evidence)

    events = _events(AnswerRequest(question="问题"))

    assert calls == [("问题", evidence)]
    assert [name for name, _ in events] == ["progress"] * 4 + ["result"]
    assert events[-1][1]["answer"] == "已核对[1]。"
    assert [item["n"] for item in events[-1][1]["citations"]] == [1]


def test_stream_emoji_and_non_bmp_markdown_yields_realtime_deltas_and_validates_citations(monkeypatch):
    chunks = ("### 排查步骤 🔧\n", "1. 检查气压 ⚡ [1]\n", "2. 核对字形 𠀀 [2]")

    def handler(req):
        assert req.get("stream") is True
        return _mock_stream_chunks(
            *chunks,
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30, total_tokens=150),
        )

    _install_mock_answerer(monkeypatch, handler)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _two_source_evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer/stream", json={"question": "气压如何排查？"})

    assert response.status_code == 200
    events = _parse_sse(response.text)
    deltas = [payload["delta"] for name, payload in events if name == "delta"]
    assert deltas == list(chunks)
    result = next(payload for name, payload in events if name == "result")
    assert result["status"] == "answered"
    assert result["answer"] == "".join(chunks)
    assert [c["n"] for c in result["citations"]] == [1, 2]
    assert result["token_usage"] == {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}


@pytest.mark.parametrize(
    ("chunks", "expected_status", "expected_citations"),
    [
        (("步骤一：检查电源 [1]，", "步骤二：检查接线 [2]。"), "answered", [1, 2]),
        (("未查到对应机型参数，", "请补充设备型号。"), "insufficient_evidence", []),
        (("仅依据第一条[1]，", "剔除越界引用[9]。"), "answered", [1]),
    ],
)
def test_answer_and_stream_have_identical_citations_and_refusal_semantics(
    monkeypatch, chunks, expected_status, expected_citations,
):
    full_text = "".join(chunks)

    def handler(req):
        if req.get("stream"):
            return _mock_stream_chunks(*chunks)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=full_text))],
            usage=None,
        )

    _install_mock_answerer(monkeypatch, handler)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _two_source_evidence())

    with TestClient(main.app) as client:
        regular = client.post("/answer", json={"question": "如何检查？"})
        streamed = client.post("/answer/stream", json={"question": "如何检查？"})

    assert regular.status_code == 200
    assert streamed.status_code == 200
    regular_body = regular.json()
    stream_result = next(payload for name, payload in _parse_sse(streamed.text) if name == "result")
    assert regular_body["status"] == stream_result["status"] == expected_status
    assert regular_body["answer"] == stream_result["answer"]
    assert [c["n"] for c in regular_body["citations"]] == [c["n"] for c in stream_result["citations"]] == expected_citations


def test_short_circuit_refusal_on_empty_or_below_threshold_never_calls_llm(monkeypatch):
    client_mock = _install_mock_answerer(
        monkeypatch,
        lambda _req: pytest.fail("LLM must not be called on short-circuit refusal"),
    )

    # 1. 空证据短路
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: EvidenceBundle())
    with TestClient(main.app) as client:
        regular = client.post("/answer", json={"question": "未入库问题"})
        streamed = client.post("/answer/stream", json={"question": "未入库问题"})

    assert len(client_mock.calls) == 0
    assert regular.status_code == 200
    assert regular.json()["status"] == "insufficient_evidence"
    stream_result = next(payload for name, payload in _parse_sse(streamed.text) if name == "result")
    assert stream_result == regular.json()

    # 2. 全部未过重排及格线短路
    evidence = _evidence(True)
    short_circuit = prepare_answer("未过阈值问题", evidence, min_score=0.45, scores_by_rank={1: 0.21})
    assert short_circuit is not None
    assert short_circuit.status == "insufficient_evidence"
    assert short_circuit.citation_numbers == []

    def fake_retrieve_low_score(_req):
        main._LAST_RETRIEVAL_STATS.set(main._RetrievalStats(
            retrieve_ms=12,
            window_assemble_ms=3,
            scores_by_rank={1: 0.21},
            min_score=0.45,
        ))
        return evidence

    monkeypatch.setattr(main, "_retrieve_evidence", fake_retrieve_low_score)
    with TestClient(main.app) as client:
        regular_low = client.post("/answer", json={"question": "未过阈值问题"})
        streamed_low = client.post("/answer/stream", json={"question": "未过阈值问题"})

    assert len(client_mock.calls) == 0
    assert regular_low.json()["status"] == "insufficient_evidence"
    stream_low_result = next(payload for name, payload in _parse_sse(streamed_low.text) if name == "result")
    assert stream_low_result["status"] == "insufficient_evidence"


def test_structured_trace_log_contains_timings_chunk_ids_scores_and_refusal_flag(monkeypatch, caplog):
    def handler(req):
        assert req.get("stream") is True
        return _mock_stream_chunks(
            "检查主电源 [1]",
            usage=SimpleNamespace(prompt_tokens=80, completion_tokens=12, total_tokens=92),
        )

    _install_mock_answerer(monkeypatch, handler)
    evidence = _two_source_evidence()

    def fake_retrieve(_req):
        main._LAST_RETRIEVAL_STATS.set(main._RetrievalStats(
            retrieve_ms=35,
            window_assemble_ms=4,
            scores_by_rank={1: 0.91, 2: 0.62},
            min_score=0.45,
        ))
        return evidence

    monkeypatch.setattr(main, "_retrieve_evidence", fake_retrieve)

    with caplog.at_level(logging.INFO, logger="qy_rag.api.main"):
        with TestClient(main.app) as client:
            response = client.post("/answer/stream", json={"question": "怎么查主电源？"})

    assert response.status_code == 200
    trace_lines = [rec.getMessage() for rec in caplog.records if rec.getMessage().startswith("answer_trace ")]
    assert len(trace_lines) == 1
    trace = json.loads(trace_lines[0].removeprefix("answer_trace "))
    assert trace["stream"] is True
    assert trace["status"] == "answered"
    assert trace["short_circuit_refusal"] is False
    assert trace["chunk_ids"] == ["c1", "c2"]
    assert trace["rerank_max_score"] == 0.91
    assert trace["rerank_min_score"] == 0.62
    assert trace["retrieve_ms"] == 35
    assert trace["window_assemble_ms"] == 4
    assert isinstance(trace["rewrite_ms"], int)
    assert isinstance(trace["llm_ttft_ms"], int)
    assert isinstance(trace["llm_total_ms"], int)
    assert trace["token_usage"] == {"prompt_tokens": 80, "completion_tokens": 12, "total_tokens": 92}
    assert "sk-test-secret-0000" not in trace_lines[0]


def test_generation_metrics_track_text_gaps_and_usage_without_logging_content(monkeypatch, caplog):
    from qy_rag.agent.answerer import ANSWER_SYSTEM_PROMPT
    assert "手册已答全时" in ANSWER_SYSTEM_PROMPT
    assert "不重复总结" in ANSWER_SYSTEM_PROMPT
    captured = []

    def handler(req):
        captured.append(req)
        return _mock_stream_chunks("正文秘密", " [1]", usage=SimpleNamespace(
            prompt_tokens=40, completion_tokens=9, total_tokens=49))
    _install_mock_answerer(monkeypatch, handler)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda req: _two_source_evidence())
    with caplog.at_level(logging.INFO, logger="qy_rag.agent.answerer"):
        with TestClient(main.app) as client:
            response = client.post("/answer/stream", json={"question": "怎么查主电源？"})
    assert response.status_code == 200
    assert captured[0]["stream_options"] == {"include_usage": True}
    line, = [r.message for r in caplog.records if r.message.startswith("generation_metrics ")]
    metrics = json.loads(line.split(" ", 1)[1])
    assert metrics["completion_tokens"] == 9 and metrics["prompt_tokens"] == 40
    assert metrics["delta_count"] == 2 and metrics["max_gap_ms"] >= 0
    assert metrics["total_ms"] >= metrics["ttft_ms"] >= 0
    assert "正文秘密" not in line


def test_stream_metrics_missing_usage_and_single_delta():
    from qy_rag.agent.answerer import _StreamMetrics
    metrics = _StreamMetrics()
    metrics.record_delta(1.0)
    report = metrics.report(2.0)
    assert report["max_gap_ms"] is None and report["completion_tokens"] is None
    assert report["output_tokens_per_s"] is None
    metrics.record_delta(1.125)
    metrics.record_delta(1.375)
    assert metrics.report(2.0)["max_gap_ms"] == 250


def test_metrics_exclude_usage_only_chunks_and_recognize_truncation():
    from qy_rag.agent.answerer import _StreamMetrics

    metrics = _StreamMetrics()
    metrics.record_chunk(SimpleNamespace(choices=[SimpleNamespace(finish_reason="length")]))
    metrics.record_chunk(SimpleNamespace(choices=[], usage=SimpleNamespace(
        completion_tokens=50, completion_tokens_details={"reasoning_tokens": 3})))
    report = metrics.report(2.0)
    assert report["prompt_tokens"] is None
    assert report["finish_reason"] == "length"
    assert report["reasoning_tokens"] == 3
    assert report["delta_count"] == 0
    assert report["output_tokens_per_s"] == 25


def test_stream_answer_exports_same_evidence_snapshot_when_requested(monkeypatch):
    retrieve_calls = 0

    def _fake_retrieve(req):
        nonlocal retrieve_calls
        retrieve_calls += 1
        return _two_source_evidence()

    monkeypatch.setattr(main, "_retrieve_evidence", _fake_retrieve)
    client = _install_mock_answerer(
        monkeypatch,
        lambda kwargs: _mock_stream_chunks("检查电源[1]，再看参数[2]。"),
    )

    # 默认不导出 retrieved_contexts，保持 Web 前端响应体不变
    with TestClient(main.app) as http_client:
        default_resp = http_client.post("/answer/stream", json={"question": "怎么排查？"})
        assert default_resp.status_code == 200
        default_result = dict(_parse_sse(default_resp.text))["result"]
        assert "retrieved_contexts" not in default_result

        # 开启 include_evidence_snapshot 时，同一次请求导出与 LLM 输入一致的证据快照
        snapshot_resp = http_client.post(
            "/answer/stream",
            json={"question": "怎么排查？", "include_evidence_snapshot": True},
        )
        assert snapshot_resp.status_code == 200
        snapshot_result = dict(_parse_sse(snapshot_resp.text))["result"]
        assert retrieve_calls == 2
        assert snapshot_result["retrieved_contexts"] == [
            "[1] 《manual.pdf》 第 1 页\n可引用正文",
            "[2] 《manual.pdf》 第 2 页\n第二页可引用正文",
        ]
    # 校验 LLM 实际收到的 evidence 快照编号与导出一致
    llm_payload = json.loads(client.calls[-1]["messages"][1]["content"])
    llm_numbers = [w["citation_number"] for w in llm_payload["evidence"]["evidence_windows"]]
    assert llm_numbers == [1, 2]
