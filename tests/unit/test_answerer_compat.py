"""离线单元测试：验证 LLM 请求参数最小交集、可选结构化输出和无 usage 响应与 400 错误日志。"""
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


def test_default_config_disables_thinking_and_enforces_max_tokens():
    captured: list[dict] = []

    def handler(**kwargs):
        captured.append(kwargs)
        if kwargs["max_tokens"] == 256:
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="气压标准是多少？"))])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "status": "answered",
                "answer": "正常气压为0.4-0.8MPa [1]",
                "citation_numbers": [1],
            })))]
        )

    config = load_answerer_config(_base_env())
    assert config is not None
    assert config.response_format == "prompt"
    assert config.max_tokens == 2048
    answerer = OpenAICompatibleAnswerer(_MockClient(handler), config, "sys")

    answerer.rewrite_question("那气压呢？", [ChatHistoryTurn(role="user", content="切海绵吸不牢")])
    answerer("气压多少？", _evidence())

    assert len(captured) == 2
    assert captured[0]["max_tokens"] == 256
    assert captured[1]["max_tokens"] == 2048
    for req in captured:
        assert req["extra_body"] == {"enable_thinking": False}
        assert "stream_options" not in req
        assert "response_format" not in req


def test_explicit_config_attaches_max_tokens_and_response_format():
    captured = []

    def handler(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"status":"answered","answer":"ok [1]","citation_numbers":[1]}',
        ))])

    config = load_answerer_config(_base_env(
        QY_RAG_ANSWER_MAX_TOKENS="1024",
        QY_RAG_ANSWER_RESPONSE_FORMAT="json_object",
    ))
    assert config is not None
    answerer = OpenAICompatibleAnswerer(_MockClient(handler), config, "sys")

    draft = answerer("气压多少？", _evidence())

    assert captured[0]["max_tokens"] == 1024
    assert captured[0]["extra_body"] == {"enable_thinking": False}
    assert captured[0]["response_format"] == {"type": "json_object"}
    assert draft._token_usage is None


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
