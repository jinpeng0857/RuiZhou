"""Unit tests for QY_RAG_ANSWER_ALLOWED_HOSTS endpoint allowlist."""
from __future__ import annotations

import pytest

from qy_rag.agent.answerer import AnswererConfigurationError, load_answerer_config


def test_answerer_allows_host_in_allowlist():
    cfg = load_answerer_config({
        "QY_RAG_ANSWER_API_URL": "https://llm.internal.example/v1",
        "QY_RAG_ANSWER_MODEL_ID": "qwen-plus",
        "QY_RAG_ANSWER_ALLOWED_HOSTS": "localhost, LLM.INTERNAL.EXAMPLE ",
    })
    assert cfg is not None
    assert cfg.base_url == "https://llm.internal.example/v1"


def test_answerer_rejects_host_outside_allowlist():
    with pytest.raises(AnswererConfigurationError, match="QY_RAG_ANSWER_ALLOWED_HOSTS"):
        load_answerer_config({
            "QY_RAG_ANSWER_API_URL": "https://api.public-cloud.example/v1",
            "QY_RAG_ANSWER_MODEL_ID": "qwen-plus",
            "QY_RAG_ANSWER_ALLOWED_HOSTS": "localhost,127.0.0.1,llm.internal.example",
        })


def test_answerer_allows_any_https_host_when_allowlist_unset():
    cfg = load_answerer_config({
        "QY_RAG_ANSWER_API_URL": "https://api.example.com/v1",
        "QY_RAG_ANSWER_MODEL_ID": "qwen-plus",
    })
    assert cfg is not None
    assert cfg.base_url == "https://api.example.com/v1"
