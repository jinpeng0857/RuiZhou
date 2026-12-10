"""用真实 SDK 的 HTTP 请求验证普通、流式及重试的鉴权一致性。"""
import json

import httpx
from openai import OpenAI
import pytest

from qy_rag.agent.answerer import AnswererConfig, OpenAICompatibleAnswerer
from qy_rag.schemas.api import EvidenceBundle


@pytest.mark.parametrize("api_key", [None, "test-key"])
@pytest.mark.parametrize("mode", ["sync", "stream", "sync_retry"])
def test_answer_http_authorization_matches_configuration_for_all_calls(api_key, mode):
    requests = []
    draft = json.dumps({"status": "insufficient_evidence", "answer": "No evidence", "citation_numbers": []})

    def respond(request):
        body = json.loads(request.content)
        requests.append((request.headers.get("Authorization"), body.get("stream", False)))
        if body.get("stream"):
            content = draft
            chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                     "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"id": "fixture", "object": "chat.completion", "created": 0, "model": "fixture",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "invalid JSON" if mode == "sync_retry" and len(requests) == 1 else draft}, "finish_reason": "stop"}]})

    config = AnswererConfig(base_url="http://localhost/v1", model_id="fixture", api_key=api_key,
                            timeout_seconds=5, response_format="json_object")
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        with OpenAI(api_key=api_key or "EMPTY", base_url=config.base_url, http_client=transport, max_retries=0) as client:
            answerer = OpenAICompatibleAnswerer(client, config, "system")
            if mode != "stream":
                result = answerer("question", EvidenceBundle())
            else:
                result = [item for kind, item in answerer.generate_stream("question", EvidenceBundle()) if kind == "draft"][0]

    assert result.status == "insufficient_evidence"
    expected_header = f"Bearer {api_key}" if api_key else None
    assert requests == [(expected_header, flag) for flag in (
        [False] if mode == "sync" else [False, False] if mode == "sync_retry" else [True])]
