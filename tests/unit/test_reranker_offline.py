"""Unit tests for CrossEncoderReranker offline loading constraints."""
from __future__ import annotations

import sys
import types

from qy_rag.retrieval.reranker import CrossEncoderReranker


def test_reranker_loads_with_offline_and_safe_flags(tmp_path, monkeypatch):
    """CrossEncoderReranker._load must enforce local_files_only=True and trust_remote_code=False."""
    captured: dict[str, object] = {}

    class FakeCrossEncoder:
        def __init__(self, model_name, **kwargs):
            captured["model_name"] = model_name
            captured["kwargs"] = kwargs

        def predict(self, pairs):
            return [0.75 for _ in pairs]

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.CrossEncoder = FakeCrossEncoder
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)

    reranker = CrossEncoderReranker(tmp_path, device="cpu", model_server_url="")
    scores = reranker.score("q", ["doc1", "doc2"])

    assert scores == [0.75, 0.75]
    assert captured["model_name"] == str(tmp_path.resolve())
    assert captured["kwargs"] == {
        "local_files_only": True,
        "trust_remote_code": False,
        "device": "cpu",
    }
