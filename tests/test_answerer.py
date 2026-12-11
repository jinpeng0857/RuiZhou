from image_binding_fixtures import bind_evidence_images
import json
import logging
from types import SimpleNamespace

from openai import APIResponseValidationError, Omit, OpenAIError
import pytest

from qy_rag.agent import answerer as answerer_module
from qy_rag.agent.answerer import (
    AnswerBackendError,
    AnswerFormatError,
    AnswererConfigurationError,
    AnswererConfig,
    OpenAICompatibleAnswerer,
    ANSWER_SYSTEM_PROMPT,
    create_answer_client,
    load_answerer_config,
)
from qy_rag.schemas.api import (
    AnswerContextChunk,
    AnswerDraft,
    AnswerSourceProjection,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceImage,
    EvidenceWindow,
)


def _evidence() -> EvidenceBundle:
    evidence = EvidenceBundle(
        evidence_windows=[EvidenceWindow(
            rank=1,
            content="邻页背景与命中正文的旧拼接形式",
            matched_chunk_id="hit-6",
            images=[EvidenceImage(
                evidence_rank=1,
                doc_id="manual-1",
                asset_ref="assets/manual/page-6.png",
                display_ref="assets/manual/page-6.png",
                original_url="/assets/manual/page-6.png",
                display_url="/assets/manual/page-6.png",
                page_no=6,
                figure_title="第六页接线图",
                source_chunk_ids=["hit-6"],
            )],
        )],
        citations=[EvidenceCitation(
            n=1,
            doc_id="manual-1",
            source="manual.pdf",
            matched_chunk_id="hit-6",
            page_numbers=[6],
            source_chunks=[{
                "chunk_id": "hit-6",
                "doc_id": "manual-1",
                "release_id": "release-1",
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
        quoteable_text="命中页步骤六：确认端子电压。",
        background_context=[AnswerContextChunk(
            chunk_id="neighbor-7",
            content="邻页步骤七：恢复护罩。",
        )],
    )]
    return bind_evidence_images(evidence)


def _config(*, response_format="json_object", api_key="test-secret") -> AnswererConfig:
    return AnswererConfig(
        base_url="https://model.example/v1",
        model_id="test-model",
        api_key=api_key,
        timeout_seconds=5.0,
        response_format=response_format,
    )


def _completion(content):
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=content),
    )])


class _FakeCompletions:
    def __init__(self, handler):
        self.handler = handler
        self.requests = []

    def create(self, **request):
        self.requests.append(request)
        return self.handler(request)


class _FakeOpenAIClient:
    def __init__(self, handler):
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))
        self.is_closed = False

    def close(self):
        self.is_closed = True


def test_answerer_sends_matched_body_and_neighbor_background_separately():
    requests = []

    def handle(request):
        requests.append(request)
        return _completion(json.dumps({
            "status": "answered",
            "answer": "步骤六确认端子电压。[1]",
            "citation_numbers": [1],
        }))

    client = _FakeOpenAIClient(handle)
    answerer = OpenAICompatibleAnswerer(client, _config(), "system rules")
    result = answerer("如何检查？", _evidence())

    assert result.answer == "步骤六确认端子电压。[1]"
    request = requests[0]
    assert request["model"] == "test-model"
    assert request["temperature"] == 0.0
    assert request["extra_body"] == {"enable_thinking": False}
    assert request["messages"][0] == {"role": "system", "content": "system rules"}
    payload = json.loads(request["messages"][1]["content"])
    source = payload["evidence"]["evidence_windows"][0]["quoteable_source"]
    assert source["page_numbers"] == [6]
    assert source["content"] == "命中页步骤六：确认端子电压。"
    assert payload["evidence"]["evidence_windows"][0]["background_context"] == [{
        "content": "邻页步骤七：恢复护罩。",
    }]
    assert payload["evidence"]["citations"][0]["page_numbers"] == [6]


def test_native_image_text_is_exposed_without_becoming_quoteable_body():
    evidence = _evidence()
    evidence._answer_sources[0].quoteable_text = ""
    image = evidence.evidence_windows[0].images[0]
    image.image_text = "VALVE-123-A: filter regulator"
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _: _completion("{}")), _config(), "system rules")

    bind_evidence_images(evidence)
    payload = answerer._evidence_payload("Find VALVE-123-A", evidence)

    window, = payload["evidence_windows"]
    assert window["quoteable_source"] is None
    assert window["images"][0]["image_text"] == "VALVE-123-A: filter regulator"
    assert window["images"][0]["page_no"] == 6
    assert evidence._answer_sources[0].quoteable_text == ""
    assert "image_text" not in image.model_dump()


def test_native_image_part_number_does_not_bypass_source_association():
    evidence = _evidence()
    image = evidence.evidence_windows[0].images[0]
    image.image_text = "VALVE-123-A"
    image.source_chunk_ids = ["unrelated-chunk"]
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _: _completion("{}")), _config(), "system rules")

    bind_evidence_images(evidence)
    payload = answerer._evidence_payload("Find VALVE-123-A", evidence)

    assert payload["evidence_windows"] == []
    assert payload["citations"] == []


@pytest.mark.real_pdf
def test_real_drawing_native_part_number_reaches_model_without_body_copy():
    import hashlib
    from pathlib import Path
    import pymupdf

    pdf_path = Path(__file__).resolve().parents[1] / "data" / "source_documents" / "2516E-X轴装配爆炸图.PDF"
    if not pdf_path.is_file():
        pytest.skip("real drawing PDF unavailable")
    with pymupdf.open(pdf_path) as document:
        native_text = document[0].get_text("text")
    assert "3616A-X-014" in native_text
    evidence = _evidence()
    release_id = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    projection = evidence._answer_sources[0]
    projection.quoteable_text = ""
    projection.page_numbers = [1]
    projection.release_id = release_id
    citation = evidence.citations[0]
    citation.page_numbers = [1]
    citation.source = pdf_path.name
    citation.source_chunks[0].update(page_numbers=[1], release_id=release_id)
    image = evidence.evidence_windows[0].images[0]
    image.page_no = 1
    image.source_pdf_name = pdf_path.name
    image.source_pdf_sha256 = release_id
    image.image_text = native_text
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _: _completion("{}")), _config(), "system rules")

    bind_evidence_images(evidence)
    payload = answerer._evidence_payload("Find 3616A-X-014", evidence)

    window, = payload["evidence_windows"]
    assert window["quoteable_source"] is None
    assert "3616A-X-014" in window["images"][0]["image_text"]
    assert window["images"][0]["page_no"] == 1


def test_exact_part_number_filters_sources_but_retains_all_bound_images():
    question = "3.编号 3616A-X-014 出现在哪张图片或图纸中？请给出该图原图及其标题、页码。"
    original_ref = "assets/manual-1/page-1.png"
    unrelated_ref = "assets/manual-2/exploded-view.png"
    crop_ref = "assets/manual-1/detail-a.png"
    evidence = EvidenceBundle(
        evidence_windows=[
            EvidenceWindow(rank=1, content="零件表", matched_chunk_id="table-hit", images=[
                EvidenceImage(
                    evidence_rank=1, doc_id="manual-1", asset_ref=original_ref,
                    display_ref=original_ref, original_url=f"/{original_ref}",
                    display_url=f"/{original_ref}", page_no=1,
                    figure_title="横梁组爆炸图", render_method="pymupdf_page",
                    source_chunk_ids=["table-hit"],
                ),
                EvidenceImage(
                    evidence_rank=1, doc_id="manual-1", asset_ref=crop_ref,
                    display_ref=crop_ref, original_url=f"/{crop_ref}",
                    display_url=f"/{crop_ref}", page_no=1,
                    figure_title="局部图 A", render_method="pymupdf_region",
                    source_chunk_ids=["table-hit"],
                ),
            ]),
            EvidenceWindow(rank=2, content="另一设备爆炸图", matched_chunk_id="foreign-hit", images=[
                EvidenceImage(
                    evidence_rank=2, doc_id="manual-2", asset_ref=unrelated_ref,
                    display_ref=unrelated_ref, original_url=f"/{unrelated_ref}",
                    display_url=f"/{unrelated_ref}", page_no=1,
                    figure_title="其他设备爆炸图", render_method="pymupdf_page",
                    source_chunk_ids=["foreign-hit"],
                ),
            ]),
        ],
        citations=[
            EvidenceCitation(
                n=1, doc_id="manual-1", source="manual-1.pdf",
                matched_chunk_id="table-hit", page_numbers=[1],
                source_chunks=[{"chunk_id": "table-hit", "doc_id": "manual-1",
                               "release_id": "release-1", "page_numbers": [1]}],
            ),
            EvidenceCitation(
                n=2, doc_id="manual-2", source="manual-2.pdf",
                matched_chunk_id="foreign-hit", page_numbers=[1],
                source_chunks=[{"chunk_id": "foreign-hit", "doc_id": "manual-2",
                               "release_id": "release-2", "page_numbers": [1]}],
            ),
        ],
    )
    evidence._answer_sources = [
        AnswerSourceProjection(
            citation_number=1, source_id="table-hit", doc_id="manual-1",
            release_id="release-1", page_numbers=[1],
            quoteable_text="项目号：28；电机顶紧件；编号：3616A-X-014。",
        ),
        AnswerSourceProjection(
            citation_number=2, source_id="foreign-hit", doc_id="manual-2",
            release_id="release-2", page_numbers=[1],
            quoteable_text="2516C 型机 X 向爆炸图。",
        ),
    ]
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _request: _completion("{}")), _config(), "system rules")

    bind_evidence_images(evidence)
    payload = json.loads(answerer._request_kwargs(question, evidence)["messages"][1]["content"])

    images_by_rank = {
        item["rank"]: item["images"] for item in payload["evidence"]["evidence_windows"]
    }
    assert [image["asset_ref"] for image in images_by_rank[1]] == [original_ref, crop_ref]
    assert list(images_by_rank) == [1]
    assert [citation["n"] for citation in payload["evidence"]["citations"]] == [1]

    page_two_ref = "assets/manual-1/page-2.png"
    evidence.evidence_windows[0].images.append(EvidenceImage(
        evidence_rank=1, doc_id="manual-1", asset_ref=page_two_ref,
        display_ref=page_two_ref, original_url=f"/{page_two_ref}",
        display_url=f"/{page_two_ref}", page_no=2,
        figure_title="其他页图纸", render_method="pymupdf_page",
        source_chunk_ids=["table-hit"],
    ))
    evidence._answer_sources[0].page_numbers = [1, 2]
    evidence.citations[0].page_numbers = [1, 2]
    evidence.citations[0].source_chunks[0]["page_numbers"] = [1, 2]
    bind_evidence_images(evidence)
    multipage_payload = json.loads(
        answerer._request_kwargs(question, evidence)["messages"][1]["content"])
    multipage_images = [
        image
        for item in multipage_payload["evidence"]["evidence_windows"]
        for image in item["images"]
    ]
    assert [image["asset_ref"] for image in multipage_images] == [original_ref, crop_ref, page_two_ref]

    evidence._answer_sources[0].quoteable_text = "没有匹配到这个零件号的正文。"
    unmatched_payload = json.loads(
        answerer._request_kwargs(question, evidence)["messages"][1]["content"])
    assert unmatched_payload["evidence"]["evidence_windows"] == []
    assert unmatched_payload["evidence"]["citations"] == []


def test_answerer_rejects_malformed_or_invalid_drafts():
    for content in ("not-json", "{}", '{"answer":"   "}', '{"answer":"ok","image_refs":[1]}'):
        answerer = OpenAICompatibleAnswerer(
            _FakeOpenAIClient(lambda _request, body=content: _completion(body)),
            _config(),
            "system rules",
        )
        with pytest.raises(AnswerFormatError):
            answerer("问题", _evidence())


def test_answerer_validates_model_payload_before_normalizing():
    cases = [
        ({"status": None}, "status", "literal_error"),
        ({"citation_numbers": "1"}, "citation_numbers", "list_type"),
        ({"extra": True}, "extra", "extra_forbidden"),
        ({"image_refs": []}, "image_refs", "extra_forbidden"),
        ({"answer": " "}, "answer", "value_error"),
        ({"status": "insufficient_evidence", "citation_numbers": []}, "", "value_error"),
    ]
    for change, field, code in cases:
        payload = {"status": "answered", "answer": "ok [1]", "citation_numbers": [1]}
        payload.update(change)
        answerer = OpenAICompatibleAnswerer(
            _FakeOpenAIClient(lambda _request, body=payload: _completion(json.dumps(body))),
            _config(),
            "system rules",
        )
        with pytest.raises(AnswerFormatError) as error:
            answerer("question", _evidence())
        loc = (field,) if field else ()
        assert any(
            item["loc"][:len(loc)] == loc and item["type"] == code
            for item in error.value.__cause__.errors()
        )


def test_answerer_requires_every_draft_field():
    for field in ("status", "answer", "citation_numbers"):
        payload = {"status": "answered", "answer": "ok [1]", "citation_numbers": [1]}
        del payload[field]
        answerer = OpenAICompatibleAnswerer(
            _FakeOpenAIClient(lambda _request, body=payload: _completion(json.dumps(body))),
            _config(),
            "system rules",
        )
        with pytest.raises(AnswerFormatError) as error:
            answerer("question", _evidence())
        assert [(item["loc"], item["type"]) for item in error.value.__cause__.errors()] == [
            ((field,), "missing")
        ]


def test_answerer_accepts_fenced_json_with_all_required_fields():
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _request: _completion(
            '```json\n{"status":"answered","answer":"已核对。[1]","citation_numbers":[1]}\n```',
        )),
        _config(),
        "system rules",
    )

    result = answerer("问题", _evidence())

    assert result.status == "answered"
    assert result.answer == "已核对。[1]"
    assert result.citation_numbers == [1]


def test_answerer_rebuilds_citation_numbers_from_answer_markers():
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _request: _completion(json.dumps({
            "status": "answered",
            "answer": "先看第二条[2]，再看第一条[1]，最后回到第二条[2]。",
            "citation_numbers": [1, 1, 999],
        }))),
        _config(),
        "system rules",
    )

    result = answerer("问题", _evidence())

    assert result.citation_numbers == [2, 1]


def test_answerer_maps_openai_sdk_failures_to_backend_errors():
    def handle(_request):
        raise OpenAIError("offline")

    client = _FakeOpenAIClient(handle)
    answerer = OpenAICompatibleAnswerer(client, _config(), "system rules")
    with pytest.raises(AnswerBackendError):
        answerer("问题", _evidence())


def test_answerer_preserves_upstream_status_and_error_type():
    for status_code in (400, 401, 429):
        class UpstreamError(OpenAIError):
            def __init__(self, code=status_code):
                super().__init__("private provider response")
                self.status_code = code

        answerer = OpenAICompatibleAnswerer(
            _FakeOpenAIClient(lambda _request, err=UpstreamError: (_ for _ in ()).throw(err())),
            _config(),
            "system rules",
        )

        with pytest.raises(AnswerBackendError) as captured:
            answerer("问题", _evidence())

        assert captured.value.upstream_status_code == status_code
        assert captured.value.upstream_error_type == "UpstreamError"
        assert "private provider response" not in str(captured.value)


def test_answerer_maps_invalid_sdk_response_to_format_error():
    error_factories = [
        lambda: json.JSONDecodeError("invalid response JSON", "{", 1),
        lambda: UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        lambda: APIResponseValidationError(
            response=SimpleNamespace(
                request=SimpleNamespace(url="https://model.example/v1/chat/completions"),
                status_code=200,
            ),
            body="invalid response",
        ),
    ]
    for error_factory in error_factories:
        answerer = OpenAICompatibleAnswerer(
            _FakeOpenAIClient(lambda _request, factory=error_factory: (_ for _ in ()).throw(factory())),
            _config(),
            "system rules",
        )
        with pytest.raises(AnswerFormatError):
            answerer("问题", _evidence())


def test_answerer_uses_answer_draft_schema_when_enabled():
    observed = {}

    def handle(request):
        observed.update(request)
        return _completion(json.dumps({
            "status": "answered",
            "answer": "已核对。[1]", "citation_numbers": [1],
        }))

    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(handle), _config(response_format="json_schema"), "system rules",
    )
    answerer("问题", _evidence())

    response_format = observed["response_format"]
    assert response_format["type"] == "json_schema"
    schema = response_format["json_schema"]["schema"]
    assert set(schema["required"]) == {"status", "answer", "citation_numbers"}
    local_schema = AnswerDraft.model_json_schema()
    assert schema["required"] == local_schema["required"]
    assert schema["additionalProperties"] == local_schema["additionalProperties"]
    assert schema["properties"].keys() == local_schema["properties"].keys()
    for name, prop in schema["properties"].items():
        local_prop = local_schema["properties"][name]
        assert prop["type"] == local_prop["type"]
        if "items" in prop:
            assert prop["items"]["type"] == local_prop["items"]["type"]
        if "enum" in prop:
            assert prop["enum"] == local_prop["enum"]
    assert "default" not in json.dumps(schema)
    assert "minimum" not in json.dumps(schema)
    assert "minLength" not in json.dumps(schema)


def test_answerer_uses_json_object_response_mode_by_default():
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _request: _completion(json.dumps({
            "answer": "已核对。[1]", "citation_numbers": [1],
        }))),
        _config(),
        "system rules",
    )

    request = answerer._request_kwargs("问题", _evidence())

    assert request["response_format"] == {"type": "json_object"}


def test_answerer_logs_model_timing_without_credentials_or_payload(caplog):
    def handle(_request):
        return _completion(json.dumps({
            "status": "answered",
            "answer": "已核对。[1]", "citation_numbers": [1],
        }))

    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(handle), _config(), "private system prompt",
    )
    with caplog.at_level(logging.INFO, logger="qy_rag.agent.answerer"):
        answerer("private question", _evidence())

    assert "model_id=test-model" in caplog.text
    assert "elapsed_ms=" in caplog.text
    assert "test-secret" not in caplog.text
    assert "private system prompt" not in caplog.text
    assert "private question" not in caplog.text
    assert "命中页步骤六" not in caplog.text
    assert "已核对" not in caplog.text


def test_create_answer_client_uses_openai_sdk_base_url_and_timeout(monkeypatch):
    captured = {}

    def create_client(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(answerer_module, "OpenAI", create_client)
    create_answer_client(_config())

    assert captured["base_url"] == "https://model.example/v1"
    assert captured["timeout"] == 5.0
    assert captured["api_key"] == "test-secret"
    assert captured["max_retries"] == 0


def test_answerer_omits_authorization_when_api_key_is_not_configured():
    requests = []

    def handle(request):
        requests.append(request)
        return _completion(json.dumps({
            "status": "answered",
            "answer": "已核对。[1]", "citation_numbers": [1],
        }))

    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(handle), _config(api_key=None), "system rules",
    )
    answerer("问题", _evidence())

    assert isinstance(requests[0]["extra_headers"]["Authorization"], Omit)


def test_answerer_config_requires_endpoint_and_model():
    assert load_answerer_config({}) is None
    config = load_answerer_config({
        "QY_RAG_ANSWER_API_URL": "https://model.example/v1/",
        "QY_RAG_ANSWER_MODEL_ID": "test-model",
        "QY_RAG_ANSWER_TIMEOUT_SECONDS": "12",
        "QY_RAG_ANSWER_RESPONSE_FORMAT": "json_schema",
    })
    assert config is not None
    assert config.base_url == "https://model.example/v1"
    assert config.timeout_seconds == 12
    assert config.response_format == "json_schema"
    assert config.api_key is None


def test_answerer_config_accepts_supported_response_formats():
    for response_format in ("prompt", "json_object", "json_schema"):
        config = load_answerer_config({
            "QY_RAG_ANSWER_API_URL": "https://model.example/v1",
            "QY_RAG_ANSWER_MODEL_ID": "test-model",
            "QY_RAG_ANSWER_RESPONSE_FORMAT": response_format,
        })

        assert config is not None
        assert config.response_format == response_format


def test_answerer_config_rejects_unsupported_response_format():
    with pytest.raises(AnswererConfigurationError, match="QY_RAG_ANSWER_RESPONSE_FORMAT"):
        load_answerer_config({
            "QY_RAG_ANSWER_API_URL": "https://model.example/v1",
            "QY_RAG_ANSWER_MODEL_ID": "test-model",
            "QY_RAG_ANSWER_RESPONSE_FORMAT": "schema-ish",
        })


def test_answerer_config_rejects_a_chat_completions_request_url():
    with pytest.raises(AnswererConfigurationError, match="base URL"):
        load_answerer_config({
            "QY_RAG_ANSWER_API_URL": "https://model.example/v1/chat/completions",
            "QY_RAG_ANSWER_MODEL_ID": "test-model",
        })


def test_answerer_config_rejects_invalid_base_urls():
    invalid_urls = (
        "http://model.example:bad/v1",
        "http://model.example:0/v1",
        "https://model.example/v1?version=5",
        "https://model.example/v1#fragment",
        "https://user:password@model.example/v1",
    )
    for base_url in invalid_urls:
        with pytest.raises(AnswererConfigurationError):
            load_answerer_config({
                "QY_RAG_ANSWER_API_URL": base_url,
                "QY_RAG_ANSWER_MODEL_ID": "test-model",
            })


def test_explicit_part_numbers_ignores_cjk_prefixed_models_and_short_codes():
    assert OpenAICompatibleAnswerer._explicit_part_numbers("2516E-X轴装配爆炸图有哪些零件？") == set()
    assert OpenAICompatibleAnswerer._explicit_part_numbers("V8变频器PP-01参数怎么恢复出厂设置？") == set()
    assert OpenAICompatibleAnswerer._explicit_part_numbers("BPS3M-TDTL对射开关装在哪个组件上？") == set()
    assert OpenAICompatibleAnswerer._explicit_part_numbers("编号3616A-X-014和XRZ-TY-01-023在哪里") == {
        "3616a-x-014", "xrz-ty-01-023",
    }
    assert OpenAICompatibleAnswerer._explicit_part_numbers("独立型号 HTD-3M-348 在哪页") == {"htd-3m-348"}
    assert OpenAICompatibleAnswerer._explicit_part_numbers("BPS3M-TDTL 对射开关装在哪个组件上？") == set()
    assert OpenAICompatibleAnswerer._explicit_part_numbers("2516E-X 轴装配与 RZCRT5-1825E 参数") == set()

    evidence = _evidence()
    evidence.evidence_windows[0].images[0].render_method = "pymupdf_page"
    answerer = OpenAICompatibleAnswerer(_FakeOpenAIClient(lambda _req: _completion("{}")), _config(), "sys")
    payload = json.loads(answerer._request_kwargs("如何检查？", evidence)["messages"][1]["content"])
    assert payload["evidence"]["evidence_windows"][0]["images"][0]["render_method"] == "pymupdf_page"

    # 真实样本：问题带空格分隔型号“BPS3M-TDTL 对射开关”不应误清空可用证据；
    # 明确多段零件号“3616A-X-999”未在任何证据命中时仍应拦截。
    non_part_payload = json.loads(
        answerer._request_kwargs("BPS3M-TDTL 对射开关装在哪个组件上？", evidence)["messages"][1]["content"]
    )
    assert [c["n"] for c in non_part_payload["evidence"]["citations"]] == [1]

    unmatched_part_payload = json.loads(
        answerer._request_kwargs("编号 3616A-X-999 在哪里？", evidence)["messages"][1]["content"]
    )
    assert unmatched_part_payload["evidence"]["evidence_windows"] == []


def test_answerer_retries_once_on_format_error():
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return _completion('{"status": "answered", "answer": "ok [1]", "image_refs": []}')
        return _completion('{"status": "answered", "answer": "ok [1]", "citation_numbers": [1]}')

    answerer = OpenAICompatibleAnswerer(_FakeOpenAIClient(handle), _config(), "sys")
    draft = answerer("问题", _evidence())
    assert len(calls) == 2
    assert draft.status == "answered"
    assert draft.citation_numbers == [1]


def test_answerer_format_retry_sends_field_feedback_and_logs_safely(caplog):
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return _completion(json.dumps({
                "status": "answered",
                "answer": "SECRET_RAW_CONTENT [1]",
                "citation_numbers": "1",
            }))
        return _completion('{"status": "answered", "answer": "已修正 [1]", "citation_numbers": [1]}')

    answerer = OpenAICompatibleAnswerer(_FakeOpenAIClient(handle), _config(), "sys")
    with caplog.at_level("WARNING", logger="qy_rag.agent.answerer"):
        draft = answerer("问题", _evidence())

    assert len(calls) == 2
    assert draft.status == "answered"
    assert len(calls[1]["messages"]) == len(calls[0]["messages"]) + 1
    feedback = calls[1]["messages"][-1]["content"]
    assert "citation_numbers:list_type" in feedback
    assert "SECRET_RAW_CONTENT" not in feedback
    retry_logs = [rec.getMessage() for rec in caplog.records if "answer_format_retry" in rec.getMessage()]
    assert len(retry_logs) == 1
    assert "fields=citation_numbers:list_type" in retry_logs[0]
    assert "SECRET_RAW_CONTENT" not in retry_logs[0]


def test_rewrite_question_uses_bounded_timeout():
    from qy_rag.agent.answerer import REWRITE_TIMEOUT_SECONDS
    from qy_rag.schemas.api import ChatHistoryTurn

    calls = []

    def handle(request):
        calls.append(request)
        return _completion("2516E 报错怎么处理？")

    from dataclasses import replace

    cfg = replace(_config(), timeout_seconds=180.0)
    answerer = OpenAICompatibleAnswerer(_FakeOpenAIClient(handle), cfg, "sys")
    rewritten, _ = answerer.rewrite_question(
        "那怎么调？",
        [ChatHistoryTurn(role="user", content="2516E 报错了")],
    )
    assert rewritten == "2516E 报错怎么处理？"
    assert calls[0]["timeout"] == REWRITE_TIMEOUT_SECONDS


def test_answer_system_prompt_enforces_compact_engineering_scope_rules():
    assert "紧凑工程格式" in ANSWER_SYSTEM_PROMPT
    assert "严禁寒暄、客套、复述用户问题" in ANSWER_SYSTEM_PROMPT
    assert "通用免责声明" in ANSWER_SYSTEM_PROMPT
    assert "严禁将同页 BOM 明细表中的无关零件整表展开或顺带列举" in ANSWER_SYSTEM_PROMPT
    assert "严禁将其他机型的售后工单" in ANSWER_SYSTEM_PROMPT
    assert "严禁在 citation_numbers 中引用这些无关窗口" in ANSWER_SYSTEM_PROMPT
    assert "严禁补写设计者、日期、比例、数量、改型说明等未问及的图签字段" in ANSWER_SYSTEM_PROMPT
    assert "不得把索引路径当作原文章节" in ANSWER_SYSTEM_PROMPT
    assert "严禁给原文无单位的数值自行补写单位" in ANSWER_SYSTEM_PROMPT


def test_evidence_payload_trims_background_and_deduplicates_images():
    from qy_rag.agent.answerer import MAX_BACKGROUND_ITEM_CHARS, MAX_IMAGE_TEXT_CHARS

    evidence = _evidence()
    evidence._answer_sources[0].background_context = [
        AnswerContextChunk(chunk_id="bg-1", content="A" * 600),
        AnswerContextChunk(chunk_id="bg-2", content="B" * 600),
        AnswerContextChunk(chunk_id="bg-3", content="C" * 600),
    ]
    evidence.evidence_windows[0].images[0].image_text = "X" * 2000
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _: _completion("{}")), _config(), "sys",
    )
    payload = answerer._evidence_payload("如何检查？", evidence)
    win = payload["evidence_windows"][0]
    assert len(win["background_context"]) == 2
    assert len(win["background_context"][0]["content"]) == MAX_BACKGROUND_ITEM_CHARS
    assert len(win["images"][0]["image_text"]) == MAX_IMAGE_TEXT_CHARS


def test_reranker_defaults_to_bounded_max_length():
    from qy_rag.retrieval.reranker import CrossEncoderReranker, DEFAULT_RERANKER_MAX_LENGTH

    reranker = CrossEncoderReranker("models/bge-reranker-v2-m3", model_server_url="")
    assert reranker.max_length == DEFAULT_RERANKER_MAX_LENGTH == 1024


def test_non_visual_query_caps_images_for_model_and_presenter():
    from qy_rag.agent.answerer import MAX_MODEL_IMAGES_NON_VISUAL, is_visual_query
    from qy_rag.api.presenters import _selected_images

    assert not is_visual_query("F 机型垫板在传送过程中出现跑偏怎么调整？")
    assert is_visual_query("请提供 2516C 型机 Y 向爆炸图的完整原图")

    evidence = _evidence()
    evidence.evidence_windows[0].images = [
        EvidenceImage(
            evidence_rank=1,
            doc_id="manual-1",
            asset_ref=f"assets/manual/page-{i}.png",
            display_ref=f"assets/manual/page-{i}.png",
            original_url=f"/assets/manual/page-{i}.png",
            display_url=f"/assets/manual/page-{i}.png",
            page_no=6,
            figure_title=f"图 {i}",
            source_chunk_ids=["hit-6"],
        )
        for i in range(1, 8)
    ]
    evidence = bind_evidence_images(evidence)
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _: _completion("{}")), _config(), "sys",
    )
    payload = answerer._evidence_payload("垫板跑偏怎么调整？", evidence)
    assert len(payload["evidence_windows"][0]["images"]) == MAX_MODEL_IMAGES_NON_VISUAL

    draft = AnswerDraft(status="answered", answer="先调螺栓。[1]", citation_numbers=[1])
    capped = _selected_images(draft, evidence, max_images=MAX_MODEL_IMAGES_NON_VISUAL)
    assert len(capped) == MAX_MODEL_IMAGES_NON_VISUAL


def test_explicit_part_numbers_excludes_machine_model_names():
    found = OpenAICompatibleAnswerer._explicit_part_numbers(
        "RZCUT-3616E-2H 和 RZCUT-1607-2H 的 3616A-X-014 与 AR3032EF-2H-02-055-B"
    )
    assert "rzcut-3616e-2h" not in found
    assert "rzcut-1607-2h" not in found
    assert "3616a-x-014" in found
    assert "ar3032ef-2h-02-055-b" in found


def test_selected_images_round_robin_preserves_second_citation_full_page():
    """多图配置表窗口不应占满 max_images 配额而截断后续引用的爆炸图原图（Q33）。"""
    from qy_rag.api.presenters import _selected_images

    evidence = _evidence()
    win1 = evidence.evidence_windows[0]
    cit1 = evidence.citations[0]
    win2 = win1.model_copy(deep=True, update={"rank": 2, "matched_chunk_id": "hit-7"})
    cit2 = cit1.model_copy(deep=True, update={
        "n": 2,
        "source": "XRZ-CXA爆炸图.pdf",
        "page_numbers": [7],
        "matched_chunk_id": "hit-7",
        "source_chunks": [{
            **cit1.source_chunks[0],
            "chunk_id": "hit-7",
            "page_numbers": [7],
        }],
    })
    win1.images = [
        EvidenceImage(
            evidence_rank=1,
            doc_id="manual-1",
            asset_ref=f"assets/table/crop-{i}.png",
            display_ref=f"assets/table/crop-{i}.png",
            original_url=f"/assets/table/crop-{i}.png",
            display_url=f"/assets/table/crop-{i}.png",
            page_no=6,
            render_method="mineru_crop",
            source_chunk_ids=["hit-6"],
        )
        for i in range(6)
    ]
    win2.images = [
        EvidenceImage(
            evidence_rank=2,
            doc_id="manual-1",
            asset_ref="assets/exploded/page-7.png",
            display_ref="assets/exploded/page-7.png",
            original_url="/assets/exploded/page-7.png",
            display_url="/assets/exploded/page-7.png",
            page_no=7,
            render_method="pymupdf_page",
            source_chunk_ids=["hit-7"],
        )
    ]
    evidence.evidence_windows.append(win2)
    evidence.citations.append(cit2)
    evidence = bind_evidence_images(evidence)

    draft = AnswerDraft(status="answered", answer="配置见 [1]，爆炸图见 [2]。", citation_numbers=[1, 2])
    picked = _selected_images(draft, evidence, citations=evidence.citations, max_images=6)

    assert len(picked) == 6
    assert any(img.asset_ref == "assets/exploded/page-7.png" for img in picked)


def test_evidence_payload_exposes_source_pdf_name_and_section_path():
    """_evidence_payload 须透出纯 PDF 文件名与原文章节列表，方便准确回答文档名与无独立章节（Q11）。"""
    evidence = _evidence()
    evidence.citations[0].source = "/data/raw/2516C型机-外壳爆炸图.pdf"
    evidence.citations[0].source_chunks[0]["source_path"] = "/data/raw/2516C型机-外壳爆炸图.pdf"
    evidence.citations[0].source_chunks[0]["heading_path"] = []
    answerer = OpenAICompatibleAnswerer(
        _FakeOpenAIClient(lambda _: _completion("{}")), _config(), "sys",
    )
    payload = answerer._evidence_payload("2516C 外壳爆炸图在哪个文档哪个章节", evidence)
    assert payload["citations"][0]["source_pdf_name"] == "2516C型机-外壳爆炸图.pdf"
    assert payload["citations"][0]["section_path"] == []
