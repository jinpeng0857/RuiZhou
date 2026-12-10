from image_binding_fixtures import bind_evidence_images
import json
from types import SimpleNamespace

import pytest
from openai import OpenAIError
from fastapi.testclient import TestClient

from qy_rag.agent import graph
from qy_rag.agent import answerer as answerer_module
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


def _evidence(*, image=True):
    images = [EvidenceImage(
        evidence_rank=1,
        doc_id="manual-1",
        asset_ref="assets/manual/page-6.png",
        display_ref="assets/manual/page-6.png",
        original_url="/assets/manual/page-6.png",
        display_url="/assets/manual/page-6.png",
        page_no=6,
        figure_title="第六页接线图",
        source_chunk_ids=["hit-6"],
    )] if image else []
    evidence = EvidenceBundle(
        evidence_windows=[EvidenceWindow(
            rank=1,
            content="第五页相邻背景\n\n第六页命中正文",
            matched_chunk_id="hit-6",
            images=images,
        )],
        citations=[EvidenceCitation(
            n=1,
            doc_id="manual-1",
            source="manual.pdf",
            matched_chunk_id="hit-6",
            page_numbers=[6],
            source_chunks=[{
                "chunk_id": "hit-6", "doc_id": "manual-1", "release_id": "release-1",
                "page_numbers": [6],
            }],
        )],
    )
    evidence._answer_sources = [AnswerSourceProjection(
        citation_number=1,
        source_id="hit-6",
        doc_id="manual-1",
        release_id="release-1",
        page_numbers=[6],
        quoteable_text="第六页命中正文",
        background_context=[AnswerContextChunk(chunk_id="neighbor-5", content="第五页相邻背景")],
    )]
    return bind_evidence_images(evidence)


def _mixed_evidence():
    evidence = _evidence(image=False)
    evidence.evidence_windows.append(EvidenceWindow(
        rank=2,
        content="",
        matched_chunk_id="empty-2",
    ))
    evidence.citations.append(EvidenceCitation(
        n=2,
        doc_id="manual-1",
        source="manual.pdf",
        matched_chunk_id="empty-2",
        page_numbers=[2],
        source_chunks=[{
            "chunk_id": "empty-2", "doc_id": "manual-1", "release_id": "release-1",
            "page_numbers": [2],
        }],
    ))
    evidence._answer_sources.append(AnswerSourceProjection(
        citation_number=2,
        source_id="empty-2",
        doc_id="manual-1",
        release_id="release-1",
        page_numbers=[2],
    ))
    return bind_evidence_images(evidence)


def _two_valid_text_sources():
    evidence = _evidence(image=False)
    evidence.evidence_windows.append(EvidenceWindow(
        rank=2,
        content="第八页命中正文",
        matched_chunk_id="hit-8",
    ))
    evidence.citations.append(EvidenceCitation(
        n=2,
        doc_id="manual-1",
        source="manual.pdf",
        matched_chunk_id="hit-8",
        page_numbers=[8],
        source_chunks=[{
            "chunk_id": "hit-8", "doc_id": "manual-1", "release_id": "release-1",
            "page_numbers": [8],
        }],
    ))
    evidence._answer_sources.append(AnswerSourceProjection(
        citation_number=2,
        source_id="hit-8",
        doc_id="manual-1",
        release_id="release-1",
        page_numbers=[8],
        quoteable_text="第八页命中正文",
    ))
    return bind_evidence_images(evidence)


def _fallback_image_evidence():
    evidence = _evidence(image=False)
    citation = evidence.citations[0]
    citation.page_numbers = [2]
    citation.source_chunks[0]["page_numbers"] = [2]
    projection = evidence._answer_sources[0]
    projection.page_numbers = [2]
    projection.quoteable_text = ""
    evidence.evidence_windows[0].content = ""
    evidence.evidence_windows[0].images = [EvidenceImage(
        evidence_rank=1,
        doc_id="manual-1",
        asset_ref="assets/manual/page-6.png",
        display_ref="assets/manual/page-6.png",
        original_url="/assets/manual/page-6.png",
        display_url="/assets/manual/page-6.png",
        page_no=6,
        source_chunk_ids=[],
    )]
    return bind_evidence_images(evidence)


def _unknown_page_image_evidence():
    evidence = _evidence(image=False)
    evidence.evidence_windows[0].content = ""
    evidence._answer_sources[0].quoteable_text = ""
    evidence.evidence_windows[0].images = [EvidenceImage(
        evidence_rank=1,
        doc_id="manual-1",
        asset_ref="assets/manual/unknown-page.png",
        display_ref="assets/manual/unknown-page.png",
        original_url="/assets/manual/unknown-page.png",
        display_url="/assets/manual/unknown-page.png",
        page_no=None,
        source_chunk_ids=["hit-6"],
    )]
    return bind_evidence_images(evidence)


def _config():
    return AnswererConfig(
        base_url="https://model.example/v1",
        model_id="test-model",
        api_key="test-secret",
        timeout_seconds=5.0,
        response_format="json_object",
    )


def _draft(*, answer="已核对第六页。[1]", citations=None):
    return {
        "status": "answered",
        "answer": answer,
        "citation_numbers": [1] if citations is None else citations,
    }


def _completion(content):
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=content),
    )])


class _FakeOpenAIClient:
    def __init__(self, handler):
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))
        self.is_closed = False

    def close(self):
        self.is_closed = True


class _FakeCompletions:
    def __init__(self, handler):
        self.handler = handler

    def create(self, **request):
        return self.handler(request)


def _install_mock_model(monkeypatch, handler):
    client = _FakeOpenAIClient(handler)
    monkeypatch.setattr(main, "load_answerer_config", lambda: _config())
    monkeypatch.setattr(main, "create_answer_client", lambda _config: client)
    return client


def test_retrieve_evidence_projects_hit_body_without_changing_public_schema(monkeypatch):
    window = RetrievedWindow(
        page_content="第五页相邻背景\n\n第六页命中正文",
        metadata={
            "doc_id": "manual-1",
            "parent_id": "parent-1",
            "matched_chunk_id": "hit-6",
            "matched_content": "第六页命中正文",
            "matched_source": {
                "chunk_id": "hit-6", "doc_id": "manual-1", "release_id": "release-1",
                "source": r"C:\private\manual.pdf",
                "source_path": r"C:\private\manual.pdf",
                "source_pdf_name": r"C:\private\manual.pdf",
                "page_numbers": [6],
                "source_spans": [{"element_id": "block-6", "start": 0, "end": 9}],
                "asset_ref": ["assets/manual-1/page-6.png"],
                "unexpected_source_field": "private value",
            },
            "source_chunks": [
                {"chunk_id": "neighbor-5", "doc_id": "manual-1", "release_id": "release-1",
                 "source": "manual.pdf", "page_numbers": [5]},
                {"chunk_id": "hit-6", "doc_id": "manual-1", "release_id": "release-1",
                 "source": "manual.pdf", "page_numbers": [6]},
            ],
            "window_chunk_texts": [
                {"chunk_id": "neighbor-5", "content": "第五页相邻背景"},
                {"chunk_id": "hit-6", "content": "第六页命中正文"},
            ],
            "images": [{
                "doc_id": "manual-1",
                "asset_ref": "assets/manual-1/page-6.png",
                "display_ref": "assets/manual-1/page-6.png",
                "page_no": 6,
                "figure_id": "figure-6",
                "figure_title": "第六页接线图",
                "source_pdf_name": r"C:\private\manual.pdf",
                "source_path": r"C:\private\manual.pdf",
                "source_chunk_ids": ["hit-6"],
                "unexpected_image_field": "private value",
            }],
        },
    )
    monkeypatch.setattr(main, "_active_release_snapshot", lambda: (("manual-1", "a" * 64),))
    monkeypatch.setattr(main, "_retrieval_graph", lambda _top_k: type("Graph", (), {
        "invoke": lambda _self, _state: {"evidence_windows": [window]},
    })())

    evidence = main._retrieve_evidence(EvidenceRequest(question="如何操作？"))

    projection, = evidence._answer_sources
    assert projection.quoteable_text == "第六页命中正文"
    assert [item.content for item in projection.background_context] == ["第五页相邻背景"]
    public_data = evidence.model_dump()
    assert "_answer_sources" not in public_data
    assert "quoteable_text" not in json.dumps(public_data, ensure_ascii=False)
    assert evidence.citations[0].page_numbers == [6]
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: evidence)
    with TestClient(main.app) as client:
        response = client.post("/search", json={"question": "如何操作？"})
    assert response.status_code == 200
    assert "quoteable_text" not in response.text
    assert "background_context" not in response.text
    assert r"C:\private" not in response.text
    assert "unexpected_source_field" not in response.text
    assert "unexpected_image_field" not in response.text
    citation, = response.json()["citations"]
    assert citation["source"] == "manual.pdf"
    assert citation["source_pdf_name"] == "manual.pdf"
    source_chunk, = citation["source_chunks"]
    assert source_chunk == {
        "chunk_id": "hit-6",
        "doc_id": "manual-1",
        "page_numbers": [6],
        "source_spans": [{"element_id": "block-6", "start": 0, "end": 9}],
        "asset_ref": ["assets/manual-1/page-6.png"],
        "source_pdf_name": "manual.pdf",
    }
    image, = response.json()["evidence_windows"][0]["images"]
    assert set(image) == {
        "evidence_rank", "doc_id", "asset_ref", "display_ref", "original_url",
        "display_url", "page_no", "figure_id", "figure_title", "source_pdf_name",
    }
    assert image["source_pdf_name"] == "manual.pdf"


def test_search_and_answer_refresh_and_share_active_scope(monkeypatch):
    from qy_rag.retrieval import qdrant_store, retriever as retriever_module

    old_scope = (("doc-a", "a" * 64),)
    current_scope = (("doc-a", "b" * 64), ("doc-b", "c" * 64))
    snapshots = iter([old_scope, old_scope, current_scope, current_scope])
    graph_top_ks = []

    class VectorStore:
        collection_name = "test-collection"
        embeddings = object()

        def __init__(self):
            self.filters = []

        def connect(self):
            return self

        def similarity_search_with_score(self, _question, *, k, filter):
            self.filters.append(filter)
            return []

    vector_store = VectorStore()
    vector_store.connect_calls = 0
    vector_store.connect = lambda: setattr(vector_store, "connect_calls",
                                           vector_store.connect_calls + 1) or vector_store
    make_retriever = retriever_module.make_retriever

    def build_retriever(store, **kwargs):
        graph_top_ks.append((kwargs["k"], kwargs["active_release_ids"]))
        return make_retriever(store, **kwargs)

    monkeypatch.setattr(main, "_active_release_snapshot", lambda: next(snapshots))
    monkeypatch.setattr(qdrant_store, "QdrantChunkStore",
                        lambda **_kwargs: vector_store)
    monkeypatch.setattr(retriever_module, "parent_docstore", lambda _path: object())
    monkeypatch.setattr(retriever_module, "load_active_index_scopes",
                        lambda *_args, **_kwargs: pytest.fail("API graph must not reload scope"))
    monkeypatch.setattr(
        retriever_module,
        "make_retriever",
        build_retriever,
    )
    main._clear_retrieval_caches()
    try:
        main._retrieve_evidence(EvidenceRequest(question="before release change", top_k=5))
        main._retrieve_evidence(EvidenceRequest(question="warm another k", top_k=8))
        search_result = main.search(EvidenceRequest(question="search", top_k=5))
        monkeypatch.setattr(main.app.state, "answer_graph", SimpleNamespace(invoke=lambda _state: {}))
        monkeypatch.setattr(main, "_answer_response", lambda _question, evidence: evidence)
        answer_result = main.answer(AnswerRequest(question="answer", top_k=8))
    finally:
        main._clear_retrieval_caches()

    assert isinstance(search_result, EvidenceBundle)
    assert isinstance(answer_result, EvidenceBundle)
    assert graph_top_ks == [(5, {}), (8, {})]
    assert vector_store.connect_calls == 1
    observed_scopes = [
        sorted(tuple((item.key, item.match.value) for item in branch.must)
               for branch in (query_filter.should or query_filter.must[0].should))
        for query_filter in vector_store.filters
    ]
    old_scope_filter = [(("doc_id", "doc-a"), ("release_id", "a" * 64))]
    new_scope_filter = [
        (("doc_id", "doc-a"), ("release_id", "b" * 64)),
        (("doc_id", "doc-b"), ("release_id", "c" * 64)),
    ]
    assert observed_scopes == [old_scope_filter, old_scope_filter, new_scope_filter, new_scope_filter]


def test_active_release_snapshot_uses_shared_release_loader(monkeypatch, tmp_path):
    from qy_rag.retrieval import active_releases

    calls = []
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "get_database_url", lambda: "postgresql://test-db")
    monkeypatch.setenv("QDRANT_COLLECTION", "test-collection")
    monkeypatch.setattr(
        active_releases,
        "load_active_index_scopes",
        lambda data_dir, **kwargs: calls.append((data_dir, kwargs)) or {
            "doc-b": "b" * 64, "doc-a": "a" * 64,
        },
    )

    snapshot = main._active_release_snapshot()

    assert snapshot == (("doc-a", "a" * 64), ("doc-b", "b" * 64))
    assert calls == [(tmp_path, {
        "database_url": "postgresql://test-db", "collection": "test-collection",
    })]


def test_search_returns_cited_evidence_without_credentials(monkeypatch):
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())

    with TestClient(main.app) as client:
        response = client.post("/search", json={"question": "测试问题"})

    assert response.status_code == 200
    assert response.json()["citations"][0]["n"] == 1


def test_unconfigured_answer_graph_returns_503_without_retrieving(monkeypatch):
    monkeypatch.setattr(main, "load_answerer_config", lambda: None)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: pytest.fail("retrieval should not run"))

    with TestClient(main.app) as client:
        health = client.get("/health").json()
        assert health["generation_configured"] is False
        assert "generation_ready" not in health
        response = client.post("/answer", json={"question": "问题"})

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "generation_unavailable"


def test_startup_compiles_answer_graph_once_and_closes_model_client(monkeypatch):
    client = _install_mock_model(
        monkeypatch, lambda _request: _completion(json.dumps(_draft())),
    )
    compile_calls = []
    original_build = graph.build_answer_graph

    def build_once(answerer):
        compile_calls.append(answerer)
        return original_build(answerer)

    monkeypatch.setattr(graph, "build_answer_graph", build_once)

    with TestClient(main.app) as api_client:
        health = api_client.get("/health").json()
        assert health["generation_configured"] is True
        assert "generation_ready" not in health
        monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())
        response = api_client.post("/answer", json={"question": "检查什么？", "top_k": 6})
        assert response.status_code == 200
        body = response.json()
        assert body["citations"][0]["page_numbers"] == [6]
        assert body["images"][0]["original_url"] == "/assets/manual/page-6.png"
        assert body["images"][0]["evidence_rank"] == 1

    assert len(compile_calls) == 1
    assert client.is_closed


def test_answer_api_uses_embedded_prompt_without_reading_docs(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return _completion(json.dumps(_draft()))

    _install_mock_model(monkeypatch, handle)
    monkeypatch.setattr(
        main, "load_system_prompt",
        lambda _path: pytest.fail("system prompt must come from code"),
        raising=False,
    )
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "检查什么？"})

    assert response.status_code == 200
    assert requests[0]["messages"][0] == {
        "role": "system",
        "content": answerer_module.ANSWER_SYSTEM_PROMPT,
    }


def test_answer_api_accepts_fenced_json_with_all_required_fields(monkeypatch):
    _install_mock_model(monkeypatch, lambda _request: _completion(
        '```json\n{"status":"answered","answer":"已核对第六页。[1]","citation_numbers":[1]}\n```',
    ))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "检查什么？"})

    assert response.status_code == 200
    assert response.json()["answer"] == "已核对第六页。[1]"
    assert response.json()["status"] == "answered"
    assert response.json()["citations"][0]["page_numbers"] == [6]
    assert response.json()["images"][0]["evidence_ranks"] == [1]


def test_empty_evidence_returns_200_without_calling_model(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return _completion("unused")

    _install_mock_model(monkeypatch, handle)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: EvidenceBundle())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "没有资料的问题"})

    assert response.status_code == 200
    assert response.json()["answer"] == main.INSUFFICIENT_EVIDENCE_ANSWER
    assert response.json()["status"] == "insufficient_evidence"
    assert response.json()["citations"] == []
    assert response.json()["images"] == []
    assert requests == []


def test_answer_api_preserves_model_insufficient_evidence_answer(monkeypatch):
    _install_mock_model(monkeypatch, lambda _request: _completion(json.dumps({
        "status": "insufficient_evidence",
        "answer": "当前资料未包含该型号的相关说明，请提供具体机型或图号。",
        "citation_numbers": [],
    })))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "问题"})

    assert response.status_code == 200
    assert response.json()["status"] == "insufficient_evidence"
    assert response.json()["answer"] == "当前资料未包含该型号的相关说明，请提供具体机型或图号。"
    assert response.json()["citations"] == []
    assert response.json()["images"] == []


def test_answer_api_rejects_substantive_answer_without_citations(monkeypatch):
    _install_mock_model(monkeypatch, lambda _request: _completion(json.dumps({
        "status": "answered",
        "answer": "设备供电为 220 V。",
        "citation_numbers": [],
    })))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "供电电压是多少？"})

    assert response.status_code == 502
    assert response.json()["detail"]["error"] == "invalid_answer_citations"


def test_search_and_answer_reject_whitespace_questions_before_retrieval(monkeypatch):
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: pytest.fail("retrieval must not run"))

    with TestClient(main.app) as client:
        for route in ("/search", "/answer"):
            for question in (" ", "\t\r\n"):
                response = client.post(route, json={"question": question})
                assert response.status_code == 422


def test_answer_api_maps_invalid_citation_marker_to_502(monkeypatch):
    for marker in ("0", "9" * 4301):
        draft = _draft(answer=f"[{marker}]", citations=[])
        _install_mock_model(monkeypatch, lambda _request, body=draft: _completion(json.dumps(body)))
        monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())

        with TestClient(main.app, raise_server_exceptions=False) as client:
            response = client.post("/answer", json={"question": "问题"})

        assert response.status_code == 502
        assert response.json()["detail"]["error"] == "invalid_answer_citations"


def test_same_pdf_fallback_image_does_not_trigger_answer_generation(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return _completion("unused")

    _install_mock_model(monkeypatch, handle)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _fallback_image_evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "查看第六页图纸"})

    assert response.status_code == 200
    assert response.json()["citations"] == []
    assert response.json()["images"] == []
    assert requests == []


def test_unknown_page_image_does_not_trigger_answer_generation(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return _completion("unused")

    _install_mock_model(monkeypatch, handle)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _unknown_page_image_evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "查看相關圖紙"})

    assert response.status_code == 200
    assert response.json()["citations"] == []
    assert response.json()["images"] == []
    assert requests == []


def test_retrieval_failure_returns_503(monkeypatch):
    _install_mock_model(monkeypatch, lambda _request: pytest.fail("model should not run"))

    def fail_retrieval(_request):
        raise RuntimeError("retrieval unavailable")

    monkeypatch.setattr(main, "_retrieve_evidence", fail_retrieval)
    with TestClient(main.app) as client:
        for route in ("/search", "/answer"):
            response = client.post(route, json={"question": "问题"})
            assert response.status_code == 503
            assert response.json() == {"detail": {
                "error": "evidence_unavailable",
                "message": "The retrieval backend is unavailable",
            }}


def test_answer_api_returns_stable_500_for_unexpected_response_error(monkeypatch):
    _install_mock_model(monkeypatch, lambda _request: pytest.fail("model should not run"))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())

    def fail_response(_question, _evidence):
        raise RuntimeError("private exception text")

    monkeypatch.setattr(main, "_answer_response", fail_response)
    with TestClient(main.app, raise_server_exceptions=False) as client:
        response = client.post("/answer", json={"question": "问题"})

    assert response.status_code == 500
    assert response.json() == {"detail": {
        "error": "internal_error",
        "message": "The answer response could not be prepared",
    }}
    assert "private exception text" not in response.text


def test_answer_api_rejects_unknown_citations_and_retired_image_field(monkeypatch):
    cases = [
        (_draft(answer="无效引用 [8]", citations=[8]), "invalid_answer_citations"),
        ({**_draft(), "image_refs": ["assets/not-in-evidence.png"]}, "invalid_answer_response"),
    ]
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())
    for draft, expected_error in cases:
        _install_mock_model(monkeypatch, lambda _request, body=draft: _completion(json.dumps(body)))

        with TestClient(main.app) as client:
            response = client.post("/answer", json={"question": "检查什么？"})

        assert response.status_code == 502
        assert response.json()["detail"]["error"] == expected_error


def test_answer_api_rejects_a_draft_without_a_required_answer(monkeypatch):
    _install_mock_model(monkeypatch, lambda _request: _completion(json.dumps({"status": "answered"})))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "检查什么？"})

    assert response.status_code == 502
    assert response.json()["detail"]["error"] == "invalid_answer_response"


def test_answer_api_rejects_a_citation_with_no_supplied_body_or_image(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return _completion(json.dumps({
            "status": "answered",
            "answer": "没有实际正文支撑。[2]",
            "citation_numbers": [2],
        }))

    _install_mock_model(monkeypatch, handle)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _mixed_evidence())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "问题"})

    assert response.status_code == 502
    assert response.json()["detail"]["error"] == "invalid_answer_citations"
    payload = json.loads(requests[0]["messages"][1]["content"])
    assert [item["n"] for item in payload["evidence"]["citations"]] == [1]


def test_answer_api_uses_answer_marker_order_when_model_list_disagrees(monkeypatch):
    draft = _draft(
        answer="先依据第二条[2]，再依据第一条[1]。",
        citations=[1, 2],
    )
    _install_mock_model(monkeypatch, lambda _request: _completion(json.dumps(draft)))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _two_valid_text_sources())

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "比较两处内容"})

    assert response.status_code == 200
    assert [citation["n"] for citation in response.json()["citations"]] == [2, 1]


def test_answer_api_maps_format_and_backend_failures(monkeypatch):
    cases = [
        (lambda _request: _completion("not-json"), 502, "invalid_answer_response", None),
        (_raise_timeout, 503, "generation_failed", None),
        (lambda request: _raise_upstream(request, 400), 502, "generation_request_rejected", 400),
        (lambda request: _raise_upstream(request, 401), 502, "generation_authentication_failed", 401),
        (lambda request: _raise_upstream(request, 429), 503, "generation_rate_limited", 429),
    ]
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _request: _evidence())
    for handler, expected_status, expected_error, upstream_status in cases:
        _install_mock_model(monkeypatch, handler)

        with TestClient(main.app) as client:
            response = client.post("/answer", json={"question": "检查什么？"})

        assert response.status_code == expected_status
        detail = response.json()["detail"]
        assert detail["error"] == expected_error
        assert detail.get("upstream_status_code") == upstream_status
        if upstream_status is not None:
            assert detail["upstream_error_type"] == "UpstreamError"
            assert "private provider response" not in response.text


def _raise_timeout(request):
    raise OpenAIError("timed out")


def _raise_upstream(request, status_code):
    class UpstreamError(OpenAIError):
        def __init__(self):
            super().__init__("private provider response")
            self.status_code = status_code

    raise UpstreamError()


def test_answer_exposes_real_pdf_source_and_manifest_image(monkeypatch):
    import hashlib
    from pathlib import Path

    import pymupdf
    from langchain_core.documents import Document
    from qy_rag.retrieval.retriever import EvidenceRetriever

    data_dir = Path(__file__).resolve().parents[1] / "data"
    pdf = data_dir / "source_documents" / "固高常见问题解析.pdf"
    doc_id = "417ac9b898fe7e2f"
    chunk_path = data_dir / "processed" / f"{doc_id}_chunks.jsonl"
    manifest_path = data_dir / "assets" / doc_id / "assets.jsonl"
    if not all(path.is_file() for path in (pdf, chunk_path, manifest_path)):
        pytest.skip("本地设备 PDF、子块或图片清单缺失")

    chunks = [Document(**json.loads(line)) for line in chunk_path.read_text(encoding="utf-8").splitlines()]
    text_hit = next(chunk for chunk in chunks if chunk.metadata["chunk_id"] == "138013e663cc46bcf643")
    figure_hit = next(chunk for chunk in chunks if chunk.metadata["chunk_id"] == "780d19b6b64b04b52c00")
    from qy_rag.ingestion.assets import AssetBundle
    from qy_rag.ingestion.image_binding import attach_image_bindings
    from qy_rag.schemas.document import DocumentRecord
    layout_path = data_dir / "cleaned" / f"{doc_id}_layout.json"
    record = DocumentRecord.model_validate_json(layout_path.read_text(encoding="utf-8"))
    asset_records = list(map(json.loads, manifest_path.read_text(encoding="utf-8").splitlines()))
    attach_image_bindings(record, [text_hit, figure_hit], AssetBundle(records=asset_records))
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    retriever = EvidenceRetriever(None, docstore=None, data_dir=data_dir,
                                  active_release_ids={doc_id: digest})
    windows = []
    for hit in (text_hit, figure_hit):
        hit.metadata["release_id"] = digest
        windows.append(retriever._evidence_window(hit))
    asset, = windows[1].metadata["images"]
    manifest = next(row for row in map(json.loads, manifest_path.read_text(encoding="utf-8").splitlines())
                    if row["asset_ref"] == asset["asset_ref"])
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setattr(main, "_active_release_snapshot", lambda: ((doc_id, digest),))
    monkeypatch.setattr(main, "_retrieval_graph", lambda _top_k: SimpleNamespace(
        invoke=lambda _state: {"evidence_windows": windows}))
    draft = _draft(answer="参见正文[1]及配图[2]。", citations=[1, 2])
    _install_mock_model(monkeypatch, lambda _request: _completion(json.dumps(draft)))

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "软件无法打开时检查哪些按钮？"})
        assert response.status_code == 200, response.text
        text_citation, figure_citation = response.json()["citations"]
        images = response.json()["images"]
        expected_refs = [
            "assets/417ac9b898fe7e2f/417ac9b898fe7e2f_p0001_x132_y150p25_x515p15_y399p35.png",
            "assets/417ac9b898fe7e2f/derived/417ac9b898fe7e2f_p0001_composite_4d18ac1a90a9.png",
        ]
        assert [image["original_url"] for image in images] == ["/" + ref for ref in expected_refs]
        assert [image["evidence_ranks"] for image in images] == [[1], [2]]
        for image, ref in zip(images, expected_refs, strict=True):
            original = client.get(image["original_url"])
            assert original.status_code == 200
            assert original.content == (data_dir / ref).read_bytes()
            assert image["source_pdf_name"] == pdf.name
            assert image["page_no"] == 1
        image = images[1]

        # 同文件同页的清单命中也不能跨 PDF 发布代次使用。
        asset["source_pdf_sha256"] = "f" * 64
        rejected = client.post("/answer", json={"question": "软件无法打开时检查哪些按钮？"})
        assert rejected.status_code == 200
        assert [item["original_url"] for item in rejected.json()["images"]] == ["/" + expected_refs[0]]
        windows[0].metadata["images"][0]["source_pdf_sha256"] = "f" * 64
        rejected = client.post("/answer", json={"question": "软件无法打开时检查哪些按钮？"})
        assert rejected.status_code == 200
        assert rejected.json()["images"] == []

    assert manifest["source_pdf_sha256"] == digest
    assert text_citation["source_pdf_name"] == figure_citation["source_pdf_name"] == pdf.name
    assert image["source_pdf_name"] == manifest["source_pdf_name"] == pdf.name
    assert text_citation["section_path"][-1] == "一、软件无法打开"
    assert text_citation["page_numbers"] == figure_citation["page_numbers"] == [manifest["page_no"]] == [1]
    assert image["page_no"] == 1
    assert image["figure_title"] == manifest["figure_title"]
    assert image["original_url"]
    assert image["display_url"]
    for citation in (text_citation, figure_citation):
        assert "doc_id" not in citation
        assert "matched_chunk_id" not in citation
        assert "source_chunks" not in citation
        assert "quote" not in citation
    assert "doc_id" not in image
    assert "figure_id" not in image
    assert "asset_ref" not in image
    assert "file_path" not in image
    with pymupdf.open(pdf) as document:
        page_text = "".join(document[0].get_text().split())
    assert "软件无法打开" in page_text


def test_active_release_snapshot_refreshes_each_call(monkeypatch, tmp_path):
    from qy_rag.retrieval import active_releases

    calls = 0
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "get_database_url", lambda: "postgresql://ttl-test-db")
    monkeypatch.setenv("QDRANT_COLLECTION", "ttl-test-collection")

    def fake_loader(_data_dir, **_kwargs):
        nonlocal calls
        calls += 1
        return {"doc-a": f"{calls}" * 64}

    monkeypatch.setattr(active_releases, "load_active_index_scopes", fake_loader)
    main._clear_retrieval_caches()
    try:
        first = main._active_release_snapshot()
        second = main._active_release_snapshot()
        assert first == (("doc-a", "1" * 64),)
        assert second == (("doc-a", "2" * 64),)
        assert calls == 2

        main._clear_retrieval_caches()
        third = main._active_release_snapshot()
        assert third == (("doc-a", "3" * 64),)
        assert calls == 3
    finally:
        main._clear_retrieval_caches()


def test_retrieve_evidence_merges_same_page_sibling_chunks_into_quoteable_text(monkeypatch):
    window = RetrievedWindow(
        page_content="第1页第1条\n\n第1页第2条\n\n第2页邻页内容",
        metadata={
            "doc_id": "manual-1",
            "parent_id": "parent-1",
            "matched_chunk_id": "hit-1",
            "matched_content": "第1页第1条",
            "matched_source": {
                "chunk_id": "hit-1", "doc_id": "manual-1", "release_id": "release-1",
                "source": "manual.pdf", "page_numbers": [1],
            },
            "source_chunks": [
                {"chunk_id": "hit-1", "doc_id": "manual-1", "release_id": "release-1", "page_numbers": [1]},
                {"chunk_id": "sib-1", "doc_id": "manual-1", "release_id": "release-1", "page_numbers": [1]},
                {"chunk_id": "sib-2", "doc_id": "manual-1", "release_id": "release-1", "page_numbers": [2]},
            ],
            "window_chunk_texts": [
                {"chunk_id": "hit-1", "content": "第1页第1条"},
                {"chunk_id": "sib-1", "content": "第1页第2条"},
                {"chunk_id": "sib-2", "content": "第2页邻页内容"},
            ],
            "images": [],
        },
    )
    monkeypatch.setattr(main, "_active_release_snapshot", lambda: (("manual-1", "a" * 64),))
    monkeypatch.setattr(main, "_retrieval_graph", lambda _top_k: type("Graph", (), {
        "invoke": lambda _self, _state: {"evidence_windows": [window]},
    })())

    evidence = main._retrieve_evidence(EvidenceRequest(question="注意事项？"))
    projection, = evidence._answer_sources
    assert projection.quoteable_text == "第1页第1条\n\n第1页第2条"
    assert [item.content for item in projection.background_context] == ["第2页邻页内容"]


def test_answer_api_deduplicates_selected_images_and_preserves_figure_title(monkeypatch):
    shared_ref = "assets/manual/page-1.png"
    evidence = EvidenceBundle(
        evidence_windows=[
            EvidenceWindow(
                rank=1, content="窗口1", matched_chunk_id="c1",
                images=[EvidenceImage(
                    evidence_rank=1, doc_id="manual-1", asset_ref=shared_ref, display_ref=shared_ref,
                    original_url=f"/{shared_ref}", display_url=f"/{shared_ref}", page_no=1,
                    figure_title="整页装配图", render_method="pymupdf_page", source_chunk_ids=["c1"],
                )],
            ),
            EvidenceWindow(
                rank=2, content="窗口2", matched_chunk_id="c2",
                images=[EvidenceImage(
                    evidence_rank=2, doc_id="manual-1", asset_ref=shared_ref, display_ref=shared_ref,
                    original_url=f"/{shared_ref}", display_url=f"/{shared_ref}", page_no=1,
                    figure_title="整页装配图", render_method="pymupdf_page", source_chunk_ids=["c2"],
                )],
            ),
        ],
        citations=[
            EvidenceCitation(n=1, doc_id="manual-1", source="manual.pdf", matched_chunk_id="c1",
                             page_numbers=[1], source_chunks=[{"chunk_id": "c1", "doc_id": "manual-1", "release_id": "r1", "page_numbers": [1]}]),
            EvidenceCitation(n=2, doc_id="manual-1", source="manual.pdf", matched_chunk_id="c2",
                             page_numbers=[1], source_chunks=[{"chunk_id": "c2", "doc_id": "manual-1", "release_id": "r1", "page_numbers": [1]}]),
        ],
    )
    evidence._answer_sources = [
        AnswerSourceProjection(citation_number=1, source_id="c1", doc_id="manual-1", release_id="r1", page_numbers=[1], quoteable_text="文字1"),
        AnswerSourceProjection(citation_number=2, source_id="c2", doc_id="manual-1", release_id="r1", page_numbers=[1], quoteable_text="文字2"),
    ]
    _install_mock_model(monkeypatch, lambda _req: _completion(json.dumps({
        "status": "answered", "answer": "见图[1][2]。", "citation_numbers": [1, 2],
    })))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: bind_evidence_images(evidence))

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "看图"})

    assert response.status_code == 200
    images = response.json()["images"]
    assert len(images) == 1
    assert images[0]["figure_title"] == "整页装配图"


def _parse_sse_events(body: str) -> list[tuple[str, dict]]:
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


def test_answer_stream_emits_progress_and_final_result(monkeypatch):
    evidence = _evidence(image=True)
    def stream_response(req):
        assert req["stream"] is True
        content = json.dumps({"status": "answered", "answer": "请检查第6页接线[1]。", "citation_numbers": [1]})
        return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])])

    _install_mock_model(monkeypatch, stream_response)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: bind_evidence_images(evidence))

    with TestClient(main.app) as client:
        response = client.post("/answer/stream", json={"question": "怎么接线？"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse_events(response.text)
    steps = [payload["step"] for name, payload in events if name == "progress"]
    assert steps == ["retrieve_start", "retrieve_done", "generate_start", "generate_done"]
    retrieve_done = next(payload for name, payload in events if name == "progress" and payload["step"] == "retrieve_done")
    assert retrieve_done["hit_count"] == 1
    assert retrieve_done["sources"][0]["source_pdf_name"] == "manual.pdf"
    result_event = next(payload for name, payload in events if name == "result")
    assert result_event["status"] == "answered"
    assert result_event["answer"] == "请检查第6页接线[1]。"
    assert len(result_event["citations"]) == 1
    assert len(result_event["images"]) == 1


def test_answer_stream_emits_error_event_when_retrieval_fails(monkeypatch):
    _install_mock_model(monkeypatch, lambda _req: _completion(json.dumps({
        "status": "insufficient_evidence", "answer": "无法确认", "citation_numbers": [],
    })))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: (_ for _ in ()).throw(RuntimeError("qdrant down")))

    with TestClient(main.app) as client:
        response = client.post("/answer/stream", json={"question": "怎么接线？"})

    assert response.status_code == 200
    events = _parse_sse_events(response.text)
    assert events[0][0] == "progress"
    assert events[0][1]["step"] == "retrieve_start"
    assert events[-1][0] == "error"
    assert events[-1][1]["status"] == 503
    assert events[-1][1]["error"] == "evidence_unavailable"


def test_health_reports_answer_and_client_timeout_seconds(monkeypatch):
    monkeypatch.setenv("QY_RAG_ANSWER_TIMEOUT_SECONDS", "90")
    with TestClient(main.app) as client:
        body = client.get("/health").json()

    assert body["answer_timeout_seconds"] == 90.0
    assert body["rewrite_timeout_seconds"] == 30.0
    assert body["client_timeout_seconds"] == 135.0


def test_answer_api_ignores_non_citation_bracket_numbers_like_zero_or_hundred(monkeypatch):
    draft = {
        "status": "answered",
        "answer": "报警代码[0]与参数组[100]及寄存器[21]处理步骤见第6页[1]。",
        "citation_numbers": [1],
    }
    _install_mock_model(monkeypatch, lambda _req: _completion(json.dumps(draft)))
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _evidence(image=False))

    with TestClient(main.app) as client:
        response = client.post("/answer", json={"question": "报警代码如何处理？"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "answered"
    assert [c["n"] for c in body["citations"]] == [1]


def test_answer_multi_turn_rewrites_question_and_accumulates_token_usage(monkeypatch):
    seen_retrieval_questions: list[str] = []
    call_count = 0

    def fake_model(req):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="2516E 切割海绵时边缘毛刺的原因和处理方法"))],
                usage=SimpleNamespace(prompt_tokens=40, completion_tokens=15, total_tokens=55),
            )
        draft = {
            "status": "answered",
            "answer": "请检查第6页接线[1]。",
            "citation_numbers": [1],
        }
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(draft)))],
            usage=SimpleNamespace(prompt_tokens=200, completion_tokens=30, total_tokens=230),
        )

    _install_mock_model(monkeypatch, fake_model)

    def fake_retrieve(req):
        seen_retrieval_questions.append(req.question)
        return _evidence(image=False)

    monkeypatch.setattr(main, "_retrieve_evidence", fake_retrieve)

    with TestClient(main.app) as client:
        response = client.post(
            "/answer",
            json={
                "question": "2516E 切海绵，边缘有毛刺",
                "history": [
                    {"role": "user", "content": "切片不规整"},
                    {"role": "assistant", "content": "请补充设备型号、材料及具体表现。"},
                ],
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert seen_retrieval_questions == ["2516E 切割海绵时边缘毛刺的原因和处理方法"]
    assert body["rewritten_question"] == "2516E 切割海绵时边缘毛刺的原因和处理方法"
    assert body["token_usage"] == {
        "prompt_tokens": 240,
        "completion_tokens": 45,
        "total_tokens": 285,
    }


def test_answer_stream_multi_turn_emits_rewrite_progress_and_token_usage(monkeypatch):
    call_count = 0

    def fake_model(req):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            assert req.get("stream") is not True
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="2516E 接线检查步骤"))],
                usage=SimpleNamespace(prompt_tokens=30, completion_tokens=10, total_tokens=40),
            )
        assert req["stream"] is True
        content = json.dumps({"status": "answered", "answer": "请检查第6页接线[1]。", "citation_numbers": [1]})
        return iter([
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))]),
            SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(prompt_tokens=150, completion_tokens=25, total_tokens=175),
            ),
        ])

    _install_mock_model(monkeypatch, fake_model)
    monkeypatch.setattr(main, "_retrieve_evidence", lambda _req: _evidence(image=False))

    with TestClient(main.app) as client:
        response = client.post(
            "/answer/stream",
            json={
                "question": "那怎么查接线？",
                "history": [
                    {"role": "user", "content": "2516E 开机无响应"},
                    {"role": "assistant", "content": "请先检查电源与接线。"},
                ],
            },
        )

    assert response.status_code == 200
    events = _parse_sse_events(response.text)
    steps = [payload["step"] for name, payload in events if name == "progress"]
    assert steps == [
        "rewrite_start",
        "rewrite_done",
        "retrieve_start",
        "retrieve_done",
        "generate_start",
        "generate_done",
    ]
    result_event = next(payload for name, payload in events if name == "result")
    assert result_event["rewritten_question"] == "2516E 接线检查步骤"
    assert result_event["token_usage"] == {
        "prompt_tokens": 180,
        "completion_tokens": 35,
        "total_tokens": 215,
    }
