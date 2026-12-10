"""评审 AI 客户端：使用独立 QY_RAG_JUDGE_* 配置调用 OpenAI 兼容接口并校验结构化核验输出。"""
from __future__ import annotations

import json, math, os, re
from collections.abc import Mapping
from dataclasses import dataclass

from openai import OpenAI, OpenAIError
from pydantic import ValidationError

from evaluation.schemas.judge_evaluation import GoldCase, JudgeVerification, PredictionRecord

JUDGE_SYSTEM_PROMPT = (
    "你是工业设备 RAG 评审专家。对照 Gold 与检索原文逐条核验并只输出 JSON（严禁自由打总分）：\n"
    "1. claim_checks: 逐条事实陈述得分 1.0/0.5/0.0；错误型号/错误维修/危险操作标 is_critical_error=true 及 critical_reason。\n"
    "2. key_point_checks: 对照 Gold key_points 判定 covered(true/false) 并保留 is_required。\n"
    "3. faithfulness_checks: 对照 retrieved_contexts 判定每条陈述 supported(true/false)。\n"
    "4. citation_checks: 核对 citations 是否实际支持结论 valid(true/false)。\n"
    "5. relevance_score: 固定档位 100/75/50/25/0；6. abstention_correct: 仅 unanswerable 填 true/false，否则 null。"
)


class JudgeConfigurationError(ValueError): ...
class JudgeEvaluationError(RuntimeError): ...


@dataclass(frozen=True)
class JudgeConfig:
    api_url: str
    model_id: str
    api_key: str
    timeout_seconds: float = 120.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "JudgeConfig":
        vals = os.environ if env is None else env
        req = {k: vals.get(k, "").strip() for k in ("QY_RAG_JUDGE_API_URL", "QY_RAG_JUDGE_MODEL_ID", "QY_RAG_JUDGE_API_KEY")}
        for k, v in req.items():
            if not v:
                raise JudgeConfigurationError(f"{k} is required")
        try:
            timeout = float(vals.get("QY_RAG_JUDGE_TIMEOUT_SECONDS", "120").strip())
        except ValueError as exc:
            raise JudgeConfigurationError("QY_RAG_JUDGE_TIMEOUT_SECONDS must be numeric") from exc
        if not math.isfinite(timeout) or timeout <= 0:
            raise JudgeConfigurationError("QY_RAG_JUDGE_TIMEOUT_SECONDS must be positive")
        return cls(req["QY_RAG_JUDGE_API_URL"], req["QY_RAG_JUDGE_MODEL_ID"], req["QY_RAG_JUDGE_API_KEY"], timeout)


def _strip_json(text: str) -> str:
    cleaned = re.sub(r"^\s*<think>.*?</think>\s*", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, flags=re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else cleaned


class OpenAIJudgeClient:
    def __init__(self, config: JudgeConfig, client: OpenAI | None = None):
        self.config = config
        self._client = client or OpenAI(base_url=config.api_url, api_key=config.api_key, timeout=config.timeout_seconds)

    def verify(self, gold: GoldCase, prediction: PredictionRecord) -> JudgeVerification:
        payload = {
            **gold.model_dump(mode="json", include={"question", "answerability", "gold_answer", "key_points", "require_citations"}),
            "rag_status": prediction.status, "rag_answer": prediction.answer,
            "retrieved_contexts": prediction.retrieved_contexts, "citations": prediction.citations,
        }
        messages = [{"role": "system", "content": JUDGE_SYSTEM_PROMPT}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                raw = self._client.chat.completions.create(
                    model=self.config.model_id, messages=messages, temperature=0.0, response_format={"type": "json_object"},
                ).choices[0].message.content
            except OpenAIError as exc:
                raise JudgeEvaluationError(f"Judge API request failed: {type(exc).__name__}") from exc
            except (AttributeError, IndexError, TypeError) as exc:
                raise JudgeEvaluationError("Judge API returned empty response") from exc
            try:
                return JudgeVerification.model_validate_json(_strip_json(raw if isinstance(raw, str) else ""))
            except ValidationError as exc:
                last_err = exc
                if attempt == 0:
                    messages.append({"role": "user", "content": f"JSON 校验失败（{exc.error_count()} 处），请只输出合法 JSON。"})
        raise JudgeEvaluationError(f"Judge output failed schema validation: {last_err}") from last_err
