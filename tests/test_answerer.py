from dataclasses import replace
import json
import logging
from types import SimpleNamespace

from image_binding_fixtures import bind_evidence_images
from openai import APIResponseValidationError, Omit, OpenAIError
import pytest

from qy_rag.agent import answerer as answerer_module
from qy_rag.agent.answerer import (
    AnswerBackendError,
    AnswerFormatError,
    AnswererConfig,
    AnswererConfigurationError,
    MAX_BACKGROUND_ITEM_CHARS,
    MAX_IMAGE_TEXT_CHARS,
    MAX_MODEL_IMAGES_NON_VISUAL,
    OpenAICompatibleAnswerer,
    REWRITE_TIMEOUT_SECONDS,
    create_answer_client,
    is_visual_query,
    load_answerer_config,
)
from qy_rag.api.presenters import _selected_images
from qy_rag.schemas.api import (
    AnswerContextChunk,
    AnswerDraft,
    AnswerSourceProjection,
    ChatHistoryTurn,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceImage,
    EvidenceWindow,
)


def _img(rank=1, doc_id="manual-1", ref="assets/manual/page-6.png", page_no=6,
         title="第六页接线图", chunk_ids=("hit-6",), render_method="pymupdf_page", **kw):
    return EvidenceImage(
        evidence_rank=rank, doc_id=doc_id, asset_ref=ref, display_ref=ref,
        original_url=f"/{ref}", display_url=f"/{ref}", page_no=page_no,
        figure_title=title, render_method=render_method, source_chunk_ids=list(chunk_ids), **kw,
    )


def _evidence() -> EvidenceBundle:
    ev = EvidenceBundle(
        evidence_windows=[EvidenceWindow(
            rank=1, content="邻页背景与命中正文的旧拼接形式", matched_chunk_id="hit-6",
            images=[_img()],
        )],
        citations=[EvidenceCitation(
            n=1, doc_id="manual-1", source="manual.pdf", matched_chunk_id="hit-6",
            page_numbers=[6],
            source_chunks=[{"chunk_id": "hit-6", "doc_id": "manual-1",
                            "release_id": "release-1", "page_numbers": [6]}],
        )],
    )
    ev._answer_sources = [AnswerSourceProjection(
        citation_number=1, source_id="hit-6", doc_id="manual-1", release_id="release-1",
        page_numbers=[6], quoteable_text="命中页步骤六：确认端子电压。",
        background_context=[AnswerContextChunk(chunk_id="neighbor-7", content="邻页步骤七：恢复护罩。")],
    )]
    return bind_evidence_images(ev)


def _config(*, api_key="test-secret") -> AnswererConfig:
    return AnswererConfig(
        base_url="https://model.example/v1", model_id="test-model",
        api_key=api_key, timeout_seconds=5.0,
    )


def _completion(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


class _FakeOpenAIClient:
    def __init__(self, handler):
        self.requests = []
        self.is_closed = False

        def _create(**req):
            self.requests.append(req)
            return handler(req)

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=_create))

    def close(self):
        self.is_closed = True


def _answerer(handler=None, *, api_key="test-secret", prompt="system rules"):
    client = _FakeOpenAIClient(handler or (lambda _: _completion("{}")))
    return OpenAICompatibleAnswerer(client, _config(api_key=api_key), prompt), client


def test_answerer_sends_matched_body_and_neighbor_background_separately():
    answerer, client = _answerer(lambda _: _completion("步骤六确认端子电压。[1]"))
    result = answerer("如何检查？", _evidence())

    assert result.answer == "步骤六确认端子电压。[1]"
    assert result.citation_numbers == [1]
    req = client.requests[0]
    assert "response_format" not in req
    assert req["model"] == "test-model" and req["temperature"] == 0.0
    assert req["extra_body"] == {"enable_thinking": False}
    payload = json.loads(req["messages"][1]["content"])
    win = payload["evidence"]["evidence_windows"][0]
    assert win["quoteable_source"]["content"] == "命中页步骤六：确认端子电压。"
    assert win["background_context"] == [{"content": "邻页步骤七：恢复护罩。"}]


def test_native_image_text_respects_source_association_without_copying_to_body():
    answerer, _ = _answerer()
    ev = _evidence()
    ev._answer_sources[0].quoteable_text = ""
    img = ev.evidence_windows[0].images[0]
    img.image_text = "VALVE-123-A: filter regulator"
    bind_evidence_images(ev)

    payload = answerer._evidence_payload("Find VALVE-123-A", ev)
    win, = payload["evidence_windows"]
    assert win["quoteable_source"] is None
    assert win["images"][0]["image_text"] == "VALVE-123-A: filter regulator"
    assert "image_text" not in img.model_dump()

    img.source_chunk_ids = ["unrelated-chunk"]
    bind_evidence_images(ev)
    assert answerer._evidence_payload("Find VALVE-123-A", ev)["evidence_windows"] == []


def test_exact_part_number_filters_sources_and_retains_bound_images():
    question = "编号 3616A-X-014 出现在哪张图片或图纸中？"
    ev = EvidenceBundle(
        evidence_windows=[
            EvidenceWindow(rank=1, content="零件表", matched_chunk_id="table-hit", images=[
                _img(1, "manual-1", "assets/manual-1/page-1.png", 1, "横梁组爆炸图", ("table-hit",)),
                _img(1, "manual-1", "assets/manual-1/detail-a.png", 1, "局部图 A", ("table-hit",), "pymupdf_region"),
            ]),
            EvidenceWindow(rank=2, content="另一设备爆炸图", matched_chunk_id="foreign-hit", images=[
                _img(2, "manual-2", "assets/manual-2/exploded.png", 1, "其他设备", ("foreign-hit",)),
            ]),
        ],
        citations=[
            EvidenceCitation(n=1, doc_id="manual-1", source="manual-1.pdf", matched_chunk_id="table-hit",
                             page_numbers=[1], source_chunks=[{"chunk_id": "table-hit", "doc_id": "manual-1",
                                                               "release_id": "r1", "page_numbers": [1]}]),
            EvidenceCitation(n=2, doc_id="manual-2", source="manual-2.pdf", matched_chunk_id="foreign-hit",
                             page_numbers=[1], source_chunks=[{"chunk_id": "foreign-hit", "doc_id": "manual-2",
                                                               "release_id": "r2", "page_numbers": [1]}]),
        ],
    )
    ev._answer_sources = [
        AnswerSourceProjection(citation_number=1, source_id="table-hit", doc_id="manual-1",
                               release_id="r1", page_numbers=[1], quoteable_text="编号：3616A-X-014。"),
        AnswerSourceProjection(citation_number=2, source_id="foreign-hit", doc_id="manual-2",
                               release_id="r2", page_numbers=[1], quoteable_text="2516C 型机 X 向爆炸图。"),
    ]
    bind_evidence_images(ev)
    answerer, _ = _answerer()

    payload = json.loads(answerer._request_kwargs(question, ev)["messages"][1]["content"])
    assert [c["n"] for c in payload["evidence"]["citations"]] == [1]
    assert [i["asset_ref"] for i in payload["evidence"]["evidence_windows"][0]["images"]] == [
        "assets/manual-1/page-1.png", "assets/manual-1/detail-a.png",
    ]

    ev._answer_sources[0].quoteable_text = "没有匹配到这个零件号的正文。"
    unmatched = json.loads(answerer._request_kwargs(question, ev)["messages"][1]["content"])
    assert unmatched["evidence"]["evidence_windows"] == []


@pytest.mark.parametrize("content", ["", "   ", "<think>内部思考未闭合", None])
def test_answerer_rejects_empty_or_unclosed_think_responses(content):
    answerer, _ = _answerer(lambda _: _completion(content))
    with pytest.raises(AnswerFormatError):
        answerer("问题", _evidence())


def test_answerer_citation_extraction_and_insufficient_evidence():
    ev = _evidence()
    ev.evidence_windows.append(EvidenceWindow(rank=2, content="第二条证据", matched_chunk_id="hit-7"))
    ev.citations.append(EvidenceCitation(
        n=2, doc_id="manual-1", source="manual.pdf", matched_chunk_id="hit-7", page_numbers=[7],
        source_chunks=[{"chunk_id": "hit-7", "doc_id": "manual-1", "release_id": "release-1", "page_numbers": [7]}],
    ))
    ev._answer_sources.append(AnswerSourceProjection(
        citation_number=2, source_id="hit-7", doc_id="manual-1", release_id="release-1",
        page_numbers=[7], quoteable_text="第二条证据正文。",
    ))
    ans, _ = _answerer(lambda _: _completion("先看[2]，再看[1]，忽略越界[9]。"))
    res = ans("问题", ev)
    assert res.status == "answered" and res.citation_numbers == [2, 1] and "[9]" not in res.answer

    ans_empty, _ = _answerer(lambda _: _completion("当前检索资料未提及该参数，请补充设备型号。"))
    res_empty = ans_empty("问题", _evidence())
    assert res_empty.status == "insufficient_evidence" and res_empty.citation_numbers == []


@pytest.mark.parametrize("status_code", [400, 401, 429])
def test_answerer_maps_openai_errors_and_preserves_status(status_code):
    class _UpstreamError(OpenAIError):
        def __init__(self):
            super().__init__("private provider response")
            self.status_code = status_code

    answerer, _ = _answerer(lambda _: (_ for _ in ()).throw(_UpstreamError()))
    with pytest.raises(AnswerBackendError) as cap:
        answerer("问题", _evidence())
    assert cap.value.upstream_status_code == status_code
    assert "private provider response" not in str(cap.value)


@pytest.mark.parametrize("factory", [
    lambda: json.JSONDecodeError("bad", "{", 1),
    lambda: UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
    lambda: APIResponseValidationError(
        response=SimpleNamespace(request=SimpleNamespace(url="https://model.example/v1/chat/completions"), status_code=200),
        body="invalid",
    ),
])
def test_answerer_maps_invalid_sdk_response_to_format_error(factory):
    answerer, _ = _answerer(lambda _: (_ for _ in ()).throw(factory()))
    with pytest.raises(AnswerFormatError):
        answerer("问题", _evidence())


def test_answerer_logs_timing_without_credentials_or_payload(caplog):
    answerer, _ = _answerer(lambda _: _completion("已核对。[1]"), prompt="private system prompt")
    with caplog.at_level(logging.INFO, logger="qy_rag.agent.answerer"):
        answerer("private question", _evidence())
    assert "model_id=test-model" in caplog.text and "elapsed_ms=" in caplog.text
    for secret in ("test-secret", "private system prompt", "private question", "命中页步骤六", "已核对"):
        assert secret not in caplog.text


def test_answerer_config_and_client(monkeypatch):
    assert load_answerer_config({}) is None
    cfg = load_answerer_config({
        "QY_RAG_ANSWER_API_URL": "https://model.example/v1/",
        "QY_RAG_ANSWER_MODEL_ID": "test-model",
        "QY_RAG_ANSWER_TIMEOUT_SECONDS": "12",
    })
    assert cfg is not None and cfg.base_url == "https://model.example/v1" and cfg.api_key is None

    for bad_url in (
        "https://model.example/v1/chat/completions",
        "http://model.example:bad/v1",
        "https://model.example/v1?version=5",
        "https://user:password@model.example/v1",
    ):
        with pytest.raises(AnswererConfigurationError):
            load_answerer_config({"QY_RAG_ANSWER_API_URL": bad_url, "QY_RAG_ANSWER_MODEL_ID": "m"})

    captured = {}
    monkeypatch.setattr(answerer_module, "OpenAI", lambda **kw: captured.update(kw) or object())
    create_answer_client(_config())
    assert captured["base_url"] == "https://model.example/v1" and captured["max_retries"] == 0

    answerer, client = _answerer(lambda _: _completion("已核对。[1]"), api_key=None)
    answerer("问题", _evidence())
    assert isinstance(client.requests[0]["extra_headers"]["Authorization"], Omit)


def test_explicit_part_numbers_and_model_exclusions():
    extract = OpenAICompatibleAnswerer._explicit_part_numbers
    assert extract("2516E-X轴装配爆炸图有哪些零件？") == set()
    assert extract("BPS3M-TDTL 对射开关装在哪个组件上？") == set()
    assert extract("RZCUT-3616E-2H 和 3616A-X-014 与 AR3032EF-2H-02-055-B") == {
        "3616a-x-014", "ar3032ef-2h-02-055-b",
    }
    assert extract("独立型号 HTD-3M-348 在哪页") == {"htd-3m-348"}


def test_rewrite_question_uses_bounded_timeout():
    cfg = replace(_config(), timeout_seconds=180.0)
    client = _FakeOpenAIClient(lambda _: _completion("2516E 报错怎么处理？"))
    answerer = OpenAICompatibleAnswerer(client, cfg, "sys")
    rewritten, _ = answerer.rewrite_question("那怎么调？", [ChatHistoryTurn(role="user", content="2516E 报错了")])
    assert rewritten == "2516E 报错怎么处理？"
    assert client.requests[0]["timeout"] == REWRITE_TIMEOUT_SECONDS


def test_evidence_payload_trims_caps_images_and_exposes_source_metadata():
    assert not is_visual_query("F 机型垫板在传送过程中出现跑偏怎么调整？")
    assert is_visual_query("请提供 2516C 型机 Y 向爆炸图的完整原图")

    ev = _evidence()
    ev.citations[0].source = "/data/raw/2516C型机-外壳爆炸图.pdf"
    ev.citations[0].source_chunks[0]["heading_path"] = []
    ev._answer_sources[0].background_context = [
        AnswerContextChunk(chunk_id=f"bg-{i}", content="A" * 600) for i in range(3)
    ]
    ev.evidence_windows[0].images = [
        _img(ref=f"assets/manual/page-{i}.png", title=f"图 {i}", image_text="X" * 2000) for i in range(1, 8)
    ]
    ev = bind_evidence_images(ev)
    answerer, _ = _answerer()

    payload = answerer._evidence_payload("垫板跑偏怎么调整？", ev)
    win = payload["evidence_windows"][0]
    assert len(win["background_context"]) == 2
    assert len(win["background_context"][0]["content"]) == MAX_BACKGROUND_ITEM_CHARS
    assert len(win["images"]) == MAX_MODEL_IMAGES_NON_VISUAL
    assert len(win["images"][0]["image_text"]) == MAX_IMAGE_TEXT_CHARS
    assert payload["citations"][0]["source_pdf_name"] == "2516C型机-外壳爆炸图.pdf"
    assert payload["citations"][0]["section_path"] == []


def test_selected_images_round_robin_preserves_second_citation_full_page():
    ev = _evidence()
    win1, cit1 = ev.evidence_windows[0], ev.citations[0]
    win2 = win1.model_copy(deep=True, update={"rank": 2, "matched_chunk_id": "hit-7"})
    cit2 = cit1.model_copy(deep=True, update={
        "n": 2, "source": "XRZ-CXA爆炸图.pdf", "page_numbers": [7], "matched_chunk_id": "hit-7",
        "source_chunks": [{**cit1.source_chunks[0], "chunk_id": "hit-7", "page_numbers": [7]}],
    })
    win1.images = [_img(1, ref=f"assets/table/crop-{i}.png", render_method="mineru_crop") for i in range(6)]
    win2.images = [_img(2, ref="assets/exploded/page-7.png", page_no=7, chunk_ids=("hit-7",))]
    ev.evidence_windows.append(win2)
    ev.citations.append(cit2)
    ev = bind_evidence_images(ev)

    draft = AnswerDraft(status="answered", answer="配置见 [1]，爆炸图见 [2]。", citation_numbers=[1, 2])
    picked = _selected_images(draft, ev, citations=ev.citations, max_images=6)
    assert len(picked) == 6
    assert any(img.asset_ref == "assets/exploded/page-7.png" for img in picked)
