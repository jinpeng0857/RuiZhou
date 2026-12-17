from contextlib import nullcontext
import json
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.testclient import TestClient
from image_binding_fixtures import bind_evidence_images
from openai import OpenAIError
import pytest

from qy_rag.agent import graph
from qy_rag.agent.answerer import AnswererConfig
from qy_rag.api import main
from qy_rag.retrieval.retriever import EvidenceWindow as RetrievedWindow
from qy_rag.schemas.api import (
    AnswerContextChunk,
    AnswerRequest,
    AnswerSourceProjection,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceImage,
    EvidenceRequest,
    EvidenceWindow,
)


@pytest.fixture(autouse=True)
def _stub_index_access(monkeypatch):
    monkeypatch.setattr(main, "index_access", lambda *_args, **_kwargs: nullcontext())


def _img(rank=1, ref="assets/manual/page-6.png", page_no=6, title="第六页接线图", chunk_ids=("hit-6",)):
    return EvidenceImage(
        evidence_rank=rank, doc_id="manual-1", asset_ref=ref, display_ref=ref,
        original_url=f"/{ref}", display_url=f"/{ref}", page_no=page_no,
        figure_title=title, render_method="pymupdf_page", source_chunk_ids=list(chunk_ids),
    )


def _evidence(*, image=True):
    ev = EvidenceBundle(
        evidence_windows=[EvidenceWindow(
            rank=1, content="第五页相邻背景\n\n第六页命中正文", matched_chunk_id="hit-6",
            images=[_img()] if image else [],
        )],
        citations=[EvidenceCitation(
            n=1, doc_id="manual-1", source="manual.pdf", matched_chunk_id="hit-6", page_numbers=[6],
            source_chunks=[{"chunk_id": "hit-6", "doc_id": "manual-1", "release_id": "release-1", "page_numbers": [6]}],
        )],
    )
    ev._answer_sources = [AnswerSourceProjection(
        citation_number=1, source_id="hit-6", doc_id="manual-1", release_id="release-1",
        page_numbers=[6], quoteable_text="第六页命中正文",
        background_context=[AnswerContextChunk(chunk_id="neighbor-5", content="第五页相邻背景")],
    )]
    return bind_evidence_images(ev)


def _config():
    return AnswererConfig(base_url="https://model.example/v1", model_id="test-model", api_key="test-secret", timeout_seconds=5.0)


def _completion(content, *, usage=None):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=usage)


def _stream_chunks(*texts, usage=None):
    chunks = [SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=t))], usage=None) for t in texts]
    if usage is not None:
        chunks.append(SimpleNamespace(choices=[], usage=usage))
    return iter(chunks)


class _FakeOpenAIClient:
    def __init__(self, handler):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **req: handler(req)))
        self.is_closed = False

    def close(self):
        self.is_closed = True


def _install_mock_model(monkeypatch, handler):
    client = _FakeOpenAIClient(handler)
    monkeypatch.setattr(main, "load_answerer_config", lambda: _config())
    monkeypatch.setattr(main, "create_answer_client", lambda _cfg: client)
    return client


def _parse_sse_events(body: str) -> list[tuple[str, dict]]:
    events = []
    for frame in body.strip().split("\n\n"):
        if not frame.strip():
            continue
        event_name, data_lines = "message", []
        for line in frame.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_retrieve_evidence_projects_hit_body_merges_siblings_and_sanitizes_search_schema(monkeypatch):
    window = RetrievedWindow(
        page_content="第1页第1条\n\n第1页第2条\n\n第2页邻页内容",
        metadata={
            "doc_id": "manual-1", "parent_id": "p1", "matched_chunk_id": "hit-1", "matched_content": "第1页第1条",
            "matched_source": {
                "chunk_id": "hit-1", "doc_id": "manual-1", "release_id": "r1",
                "source": r"C:\private\manual.pdf", "source_path": r"C:\private\manual.pdf",
                "source_pdf_name": r"C:\private\manual.pdf", "page_numbers": [1],
                "source_spans": [{"element_id": "b1", "start": 0, "end": 6}],
                "asset_ref": ["assets/manual-1/p1.png"], "unexpected_source_field": "private",
            },
            "source_chunks": [
                {"chunk_id": "hit-1", "doc_id": "manual-1", "release_id": "r1", "page_numbers": [1]},
                {"chunk_id": "sib-1", "doc_id": "manual-1", "release_id": "r1", "page_numbers": [1]},
                {"chunk_id": "sib-2", "doc_id": "manual-1", "release_id": "r1", "page_numbers": [2]},
            ],
            "window_chunk_texts": [
                {"chunk_id": "hit-1", "content": "第1页第1条"},
                {"chunk_id": "sib-1", "content": "第1页第2条"},
                {"chunk_id": "sib-2", "content": "第2页邻页内容"},
            ],
            "images": [{"doc_id": "manual-1", "asset_ref": "assets/manual-1/p1.png", "display_ref": "assets/manual-1/p1.png",
                        "page_no": 1, "figure_id": "f1", "figure_title": "图1", "source_pdf_name": r"C:\private\manual.pdf",
                        "source_chunk_ids": ["hit-1"], "unexpected_image_field": "private"}],
        },
    )
    monkeypatch.setattr(main, "_active_release_snapshot", lambda: (("manual-1", "a" * 64),))
    monkeypatch.setattr(main, "_retrieval_graph", lambda _k: SimpleNamespace(invoke=lambda _s: {"evidence_windows": [window]}))

    ev = main._retrieve_evidence(EvidenceRequest(question="如何操作？"))
    proj, = ev._answer_sources
    assert proj.quoteable_text == "第1页第1条\n\n第1页第2条"
    assert [i.content for i in proj.background_context] == ["第2页邻页内容"]

    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: ev)
    with TestClient(main.app) as client:
        resp = client.post("/search", json={"question": "如何操作？"})
    assert resp.status_code == 200
    for forbidden in ("quoteable_text", "background_context", r"C:\private", "unexpected_source_field", "unexpected_image_field"):
        assert forbidden not in resp.text
    assert resp.json()["citations"][0]["source_pdf_name"] == "manual.pdf"


def test_active_release_snapshot_caches_and_refreshes_on_clear(monkeypatch, tmp_path):
    from qy_rag.retrieval import active_releases

    calls = 0
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "get_database_url", lambda: "postgresql://test-db")
    monkeypatch.setenv("QDRANT_COLLECTION", "test-collection")

    def fake_loader(_dir, **_kw):
        nonlocal calls
        calls += 1
        return {"doc-b": "b" * 64, "doc-a": f"{calls}" * 64}

    monkeypatch.setattr(active_releases, "load_active_index_scopes", fake_loader)
    main._clear_retrieval_caches()
    try:
        assert main._active_release_snapshot() == (("doc-a", "1" * 64), ("doc-b", "b" * 64))
        assert main._active_release_snapshot() == (("doc-a", "1" * 64), ("doc-b", "b" * 64))
        assert calls == 1
        main._clear_retrieval_caches()
        assert main._active_release_snapshot()[0] == ("doc-a", "2" * 64)
        assert calls == 2
    finally:
        main._clear_retrieval_caches()


def test_unconfigured_and_configured_startup_health_and_answer_lifecycle(monkeypatch):
    monkeypatch.setattr(main, "load_answerer_config", lambda: None)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: pytest.fail("retrieval should not run"))
    with TestClient(main.app) as client:
        assert client.get("/health").json()["generation_configured"] is False
        resp = client.post("/answer", json={"question": "问题"})
        assert resp.status_code == 503 and resp.json()["detail"]["error"] == "generation_unavailable"

    mock_client = _install_mock_model(monkeypatch, lambda _req: _completion("已核对第六页。[1]"))
    compile_calls = []
    orig_build = graph.build_answer_graph
    monkeypatch.setattr(graph, "build_answer_graph", lambda ans: (compile_calls.append(ans), orig_build(ans))[1])
    with TestClient(main.app) as client:
        health = client.get("/health").json()
        assert health["generation_configured"] is True and health["answer_timeout_seconds"] == 5.0
        monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _evidence())
        resp = client.post("/answer", json={"question": "检查什么？", "top_k": 6})
        assert resp.status_code == 200 and resp.json()["citations"][0]["page_numbers"] == [6]
    assert len(compile_calls) == 1 and mock_client.is_closed

    monkeypatch.setattr(main.app.state, "answerer", None, raising=False)
    with pytest.raises(HTTPException) as exc:
        main._resolve_effective_question(AnswerRequest(question="下一步？", history=[{"role": "user", "content": "2516E"}]))
    assert exc.value.status_code == 503 and exc.value.detail["error"] == "answer_backend_unconfigured"


def test_answer_api_citations_marker_order_sanitization_and_image_dedup(monkeypatch):
    ev = _evidence(image=True)
    ev.evidence_windows.append(EvidenceWindow(rank=2, content="第八页", matched_chunk_id="hit-8", images=[_img(2, chunk_ids=("hit-8",))]))
    ev.citations.append(EvidenceCitation(n=2, doc_id="manual-1", source="manual.pdf", matched_chunk_id="hit-8", page_numbers=[8],
                                         source_chunks=[{"chunk_id": "hit-8", "doc_id": "manual-1", "release_id": "release-1", "page_numbers": [8]}]))
    ev._answer_sources.append(AnswerSourceProjection(citation_number=2, source_id="hit-8", doc_id="manual-1", release_id="release-1",
                                                     page_numbers=[8], quoteable_text="第八页命中正文"))
    _install_mock_model(monkeypatch, lambda _req: _completion("报警[0]与[100]，先看[2]，再看[1]，忽略越界[8]。"))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: bind_evidence_images(ev))

    with TestClient(main.app) as client:
        resp = client.post("/answer", json={"question": "比较两处"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "answered" and "[8]" not in body["answer"]
    assert [c["n"] for c in body["citations"]] == [2, 1]
    assert len(body["images"]) == 1 and body["images"][0]["figure_title"] == "第六页接线图"


def test_answer_api_insufficient_evidence_whitespace_and_fallback_guards(monkeypatch):
    calls = []
    _install_mock_model(monkeypatch, lambda req: (calls.append(req), _completion("设备供电 220 V。"))[1])
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: EvidenceBundle())

    with TestClient(main.app) as client:
        for route in ("/search", "/answer"):
            assert client.post(route, json={"question": " \t\n"}).status_code == 422

        empty = client.post("/answer", json={"question": "没有资料的问题"})
        assert empty.status_code == 200 and empty.json()["status"] == "insufficient_evidence" and calls == []

        monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _evidence())
        citationless = client.post("/answer", json={"question": "电压多少？"})
        assert citationless.status_code == 200 and citationless.json()["status"] == "insufficient_evidence"
        assert citationless.json()["citations"] == []


def test_retrieval_and_unexpected_errors_return_stable_http_status(monkeypatch):
    _install_mock_model(monkeypatch, lambda _req: pytest.fail("model should not run"))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: (_ for _ in ()).throw(RuntimeError("down")))
    with TestClient(main.app) as client:
        for route in ("/search", "/answer"):
            r = client.post(route, json={"question": "问题"})
            assert r.status_code == 503 and r.json()["detail"]["error"] == "evidence_unavailable"

    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _evidence())
    monkeypatch.setattr(main, "_answer_response", lambda *_a: (_ for _ in ()).throw(RuntimeError("private secret")))
    with TestClient(main.app, raise_server_exceptions=False) as client:
        r = client.post("/answer", json={"question": "问题"})
    assert r.status_code == 500 and r.json()["detail"]["error"] == "internal_error" and "private secret" not in r.text


def _raise_upstream(status_code):
    class _UpstreamError(OpenAIError):
        def __init__(self):
            super().__init__("private provider response")
            self.status_code = status_code

    raise _UpstreamError()


@pytest.mark.parametrize(("handler", "expected_status", "expected_error", "upstream_status"), [
    (lambda req: _stream_chunks("   ") if req.get("stream") else _completion("   "), 502, "invalid_answer_response", None),
    (lambda _req: (_ for _ in ()).throw(OpenAIError("timed out")), 503, "generation_failed", None),
    (lambda _req: _raise_upstream(401), 502, "generation_authentication_failed", 401),
    (lambda _req: _raise_upstream(429), 503, "generation_rate_limited", 429),
])
def test_answer_api_maps_format_and_backend_failures(monkeypatch, handler, expected_status, expected_error, upstream_status):
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _evidence())
    _install_mock_model(monkeypatch, handler)
    with TestClient(main.app) as client:
        resp = client.post("/answer", json={"question": "检查什么？"})
        streamed = client.post("/answer/stream", json={"question": "检查什么？"})
    assert resp.status_code == expected_status
    detail = resp.json()["detail"]
    assert detail["error"] == expected_error and detail.get("upstream_status_code") == upstream_status
    assert "private provider response" not in resp.text
    assert _parse_sse_events(streamed.text)[-1] == ("error", {"status": expected_status, **detail})


def test_answer_stream_progress_deltas_error_and_json_parity(monkeypatch):
    chunks = ("请检查第6页", "接线[1]。")
    _install_mock_model(monkeypatch, lambda req: _stream_chunks(*chunks) if req.get("stream") else _completion("".join(chunks)))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _evidence(image=True))

    with TestClient(main.app) as client:
        regular = client.post("/answer", json={"question": "怎么接线？"})
        streamed = client.post("/answer/stream", json={"question": "怎么接线？"})
    assert streamed.status_code == 200 and streamed.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse_events(streamed.text)
    assert [p["step"] for n, p in events if n == "progress"] == ["retrieve_start", "retrieve_done", "generate_start", "generate_done"]
    assert [p["delta"] for n, p in events if n == "delta"] == list(chunks)
    assert events[-1] == ("result", regular.json())

    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: (_ for _ in ()).throw(RuntimeError("qdrant down")))
    with TestClient(main.app) as client:
        err_events = _parse_sse_events(client.post("/answer/stream", json={"question": "怎么接线？"}).text)
    assert err_events[-1][0] == "error" and err_events[-1][1]["status"] == 503


def test_multi_turn_rewrite_token_usage_and_invalid_rewrite_guard(monkeypatch):
    # 1. 多轮流式改写与 token 累计
    n = 0

    def fake_model(req):
        nonlocal n
        n += 1
        if n == 1:
            return _completion("2516E 接线检查步骤", usage=SimpleNamespace(prompt_tokens=30, completion_tokens=10, total_tokens=40))
        return _stream_chunks("已核对", "第六页。[1]", usage=SimpleNamespace(prompt_tokens=150, completion_tokens=25, total_tokens=175))

    _install_mock_model(monkeypatch, fake_model)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _evidence(image=False))
    with TestClient(main.app) as client:
        resp = client.post("/answer/stream", json={
            "question": "那怎么查接线？",
            "history": [{"role": "user", "content": "2516E 开机无响应"}],
        })
    events = _parse_sse_events(resp.text)
    assert [p["step"] for n_, p in events if n_ == "progress"][:2] == ["rewrite_start", "rewrite_done"]
    res_ev = next(p for n_, p in events if n_ == "result")
    assert res_ev["rewritten_question"] == "2516E 接线检查步骤"
    assert res_ev["token_usage"] == {"prompt_tokens": 180, "completion_tokens": 35, "total_tokens": 215}

    # 2. 非法改写结果在检索前拦截并返回 502
    bad = _completion("<think>incomplete")
    bad.choices[0].finish_reason = "stop"
    _install_mock_model(monkeypatch, lambda _req: bad)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: pytest.fail("must not retrieve"))
    with TestClient(main.app) as client:
        r = client.post("/answer", json={"question": "那怎么查？", "history": [{"role": "user", "content": "2516E"}]})
    assert r.status_code == 502 and r.json()["detail"]["error"] == "invalid_answer_response"


def test_qdrant_ready_uses_retrieval_target_and_logs_sanitized_chain(monkeypatch, caplog):
    import qdrant_client

    calls = []
    monkeypatch.delenv("QDRANT_URL", raising=False)
    monkeypatch.setenv("QDRANT_COLLECTION", "manual-fixture")
    monkeypatch.setenv("QDRANT_API_KEY", " fixture-private-token ")

    class _Probe:
        def __init__(self, **kw): calls.append(kw)
        def get_collection(self, name):
            calls.append(name)
            try:
                raise OSError("socket unavailable")
            except OSError as exc:
                raise RuntimeError("request rejected: fixture-private-token") from exc
        def close(self): calls.append("closed")

    monkeypatch.setattr(qdrant_client, "QdrantClient", _Probe, raising=False)
    _, _, _, collection, url, _, api_key = main._retrieval_configuration()
    assert main._check_qdrant_ready() == "error"
    assert calls == [{"url": url, "api_key": api_key, "timeout": 3}, collection, "closed"]
    assert "socket unavailable" in caplog.text and "fixture-private-token" not in caplog.text
