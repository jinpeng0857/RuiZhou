"""离线单元测试：验证 LLM 请求参数最小交集、可选开关、无 usage 流式兼容与 400 错误日志。"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from openai import BadRequestError

from qy_rag.agent.answerer import (
    AnswerBackendError,
    OpenAICompatibleAnswerer,
    load_answerer_config,
)
from qy_rag.schemas.api import (
    AnswerSourceProjection,
    ChatHistoryTurn,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceWindow,
)


def _evidence() -> EvidenceBundle:
    bundle = EvidenceBundle(
        evidence_windows=[
            EvidenceWindow(rank=1, content="正常气压为 0.4-0.8MPa。", parent_id="p1", matched_chunk_id="c1")
        ],
        citations=[
            EvidenceCitation(
                n=1,
                doc_id="d1",
                source="manual.pdf",
                parent_id="p1",
                matched_chunk_id="c1",
                page_numbers=[1],
                source_chunks=[{
                    "chunk_id": "c1",
                    "doc_id": "d1",
                    "release_id": "r1",
                    "page_numbers": [1],
                    "source_path": "manual.pdf",
                }],
            )
        ],
    )
    bundle._answer_sources = [
        AnswerSourceProjection(
            citation_number=1,
            source_id="c1",
            doc_id="d1",
            release_id="r1",
            page_numbers=[1],
            quoteable_text="正常气压为 0.4-0.8MPa。",
        )
    ]
    return bundle


class _MockClient:
    def __init__(self, handler):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=handler))


def _base_env(**extra: str) -> dict[str, str]:
    return {
        "QY_RAG_ANSWER_API_URL": "http://127.0.0.1:9000/v1",
        "QY_RAG_ANSWER_MODEL_ID": "deepseek-ai/DeepSeek-V4-Flash",
        "QY_RAG_ANSWER_API_KEY": "sk-test-secret-12345678",
        **extra,
    }


def test_default_config_omits_extra_body_and_stream_options():
    captured: list[dict] = []

    def handler(**kwargs):
        captured.append(kwargs)
        if kwargs.get("stream"):
            return iter([
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content='{"status":"answered","answer":"正常气压为0.4-0.8MPa [1]","citation_numbers":[1]}'))]),
            ])
        if kwargs["max_tokens"] == 256:
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="气压标准是多少？"))])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "status": "answered",
                "answer": "正常气压为0.4-0.8MPa [1]",
                "citation_numbers": [1],
            })))]
        )

    config = load_answerer_config(_base_env(QY_RAG_ANSWER_RESPONSE_FORMAT="prompt"))
    assert config is not None
    answerer = OpenAICompatibleAnswerer(_MockClient(handler), config, "sys")

    answerer.rewrite_question("那气压呢？", [ChatHistoryTurn(role="user", content="切海绵吸不牢")])
    answerer("气压多少？", _evidence())
    events = list(answerer.generate_stream("气压多少？", _evidence()))

    assert len(captured) == 3
    for req in captured:
        assert "extra_body" not in req
        assert "stream_options" not in req
        assert "response_format" not in req
    assert any(kind == "draft" for kind, _ in events)


def test_explicit_env_flags_attach_extra_body_and_stream_options():
    captured: list[dict] = []

    def handler(**kwargs):
        captured.append(kwargs)
        if kwargs.get("stream"):
            return iter([
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content='{"status":"answered","answer":"ok [1]","citation_numbers":[1]}'))]),
            ])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"status":"answered","answer":"ok [1]","citation_numbers":[1]}'))]
        )

    config = load_answerer_config(_base_env(
        QY_RAG_ANSWER_DISABLE_THINKING="1",
        QY_RAG_ANSWER_STREAM_INCLUDE_USAGE="1",
    ))
    assert config is not None
    answerer = OpenAICompatibleAnswerer(_MockClient(handler), config, "sys")

    answerer("气压多少？", _evidence())
    list(answerer.generate_stream("气压多少？", _evidence()))

    assert captured[0]["extra_body"] == {"enable_thinking": False}
    assert "stream_options" not in captured[0]
    assert captured[1]["extra_body"] == {"enable_thinking": False}
    assert captured[1]["stream_options"] == {"include_usage": True}


def test_stream_without_usage_completes_cleanly():
    def handler(**kwargs):
        return iter([
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content='{"status":"answered","answer":"正常气压为0.4-0.8MPa [1]","citation_numbers":[1]}'))]),
        ])

    config = load_answerer_config(_base_env())
    assert config is not None
    answerer = OpenAICompatibleAnswerer(_MockClient(handler), config, "sys")
    drafts = [item for kind, item in answerer.generate_stream("气压多少？", _evidence()) if kind == "draft"]
    assert len(drafts) == 1
    assert drafts[0]._token_usage is None


def test_bad_request_error_logs_upstream_detail_without_secret(caplog):
    def handler(**kwargs):
        req = httpx.Request("POST", "http://127.0.0.1:9000/v1/chat/completions")
        resp = httpx.Response(400, request=req)
        raise BadRequestError(
            "Unrecognized request argument: enable_thinking (Bearer sk-secret-99999999)",
            response=resp,
            body={"error": {"message": "Unrecognized request argument: enable_thinking", "param": "enable_thinking"}},
        )

    config = load_answerer_config(_base_env())
    assert config is not None
    answerer = OpenAICompatibleAnswerer(_MockClient(handler), config, "sys")

    with caplog.at_level(logging.WARNING, logger="qy_rag.agent.answerer"):
        with pytest.raises(AnswerBackendError):
            answerer("气压多少？", _evidence())

    assert "Unrecognized request argument: enable_thinking" in caplog.text
    assert "sk-secret-99999999" not in caplog.text
