"""验证 SSE Token 级增量提取与可选模型预热开关。"""
from __future__ import annotations

from types import SimpleNamespace
import pytest

from qy_rag.agent.answerer import (
    AnswererConfig,
    AnswerFormatError,
    OpenAICompatibleAnswerer,
    _extract_json_string_field_partial,
)
from qy_rag.api import main
from qy_rag.schemas.api import EvidenceBundle


def test_extract_json_string_field_partial_decodes_escapes():
    raw = '{"status":"answered","answer":"步骤1：检查气压\\n步骤2：确认\\"OK\\" [1]'
    assert _extract_json_string_field_partial(raw, "answer") == '步骤1：检查气压\n步骤2：确认"OK" [1]'
    assert _extract_json_string_field_partial('{"status":"answered"}', "answer") == ""


def test_generate_stream_emits_deltas_and_valid_draft():
    pieces = [
        '{"status":"answered","answer":"',
        '先关闭电源',
        '\\n再检查端子 [1]","citation_numbers":[1]}',
    ]

    class _FakeCompletions:
        def create(self, **kwargs):
            assert kwargs.get("stream") is True
            for text in pieces:
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    config = AnswererConfig(
        base_url="http://127.0.0.1:8000/v1",
        model_id="test-model",
        api_key=None,
        timeout_seconds=30.0,
        response_format="json_object",
    )
    answerer = OpenAICompatibleAnswerer(client, config, "sys")
    evidence = EvidenceBundle(evidence_windows=[], citations=[])

    events = list(answerer.generate_stream("怎么检查？", evidence))
    deltas = [item for kind, item in events if kind == "delta"]
    drafts = [item for kind, item in events if kind == "draft"]

    assert "".join(deltas) == "先关闭电源\n再检查端子 [1]"
    assert len(drafts) == 1
    assert drafts[0].status == "answered"
    assert drafts[0].citation_numbers == [1]


def test_preload_retrieval_models_respects_env_flag(monkeypatch):
    called = []
    monkeypatch.setenv("QY_RAG_PRELOAD_MODELS", "0")
    monkeypatch.setattr(main, "_retrieval_configuration", lambda: called.append("cfg"))
    main._preload_retrieval_models()
    assert called == []

    monkeypatch.setenv("QY_RAG_PRELOAD_MODELS", "1")
    monkeypatch.setattr(
        main,
        "_retrieval_configuration",
        lambda: ("data", "models/bge-m3", "v1", "col", "http://localhost:6333", "cpu", None),
    )
    monkeypatch.setattr(main, "_retrieval_vectorstore", lambda *args: called.append("vs"))
    monkeypatch.setattr(main, "_retrieval_reranker", lambda *args: called.append("rr"))
    main._preload_retrieval_models()
    assert called == ["vs", "rr"]


def test_malformed_stream_reports_error_without_regenerating_another_answer():
    requests = []

    class Completions:
        def create(self, **kwargs):
            requests.append(kwargs.get("stream", False))
            if kwargs.get("stream"):
                return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content='{"status":"answered","answer":"partial'))])])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=
                '{"status":"insufficient_evidence","answer":"different","citation_numbers":[]}'))])

    config = AnswererConfig(base_url="http://localhost/v1", model_id="fixture", api_key=None,
                            timeout_seconds=5, response_format="json_object")
    answerer = OpenAICompatibleAnswerer(SimpleNamespace(chat=SimpleNamespace(completions=Completions())), config, "sys")
    with pytest.raises(AnswerFormatError):
        list(answerer.generate_stream("question", EvidenceBundle()))
    assert requests == [True]
