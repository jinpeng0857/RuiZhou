"""评审 AI 客户端：使用独立 QY_RAG_JUDGE_* 配置调用 OpenAI 兼容接口并校验结构化核验输出。"""
from __future__ import annotations

import json, math, os, re
from collections.abc import Mapping
from dataclasses import dataclass

from openai import OpenAI, OpenAIError
from pydantic import ValidationError

from evaluation.schemas.judge_evaluation import GoldCase, JudgeVerification, PredictionRecord

JUDGE_SYSTEM_PROMPT = (
    "你是工业设备 RAG 评审专家。对照 Gold 与检索原文逐条核验并只输出严格符合以下字段定义的 JSON 对象（严禁自由打总分，严禁输出未定义字段）：\n"
    "{\n"
    '  "claim_checks": [{"claim": "事实陈述(非空字符串)", "score": 1.0|0.5|0.0, "is_critical_error": false, "critical_reason": null|"严重错误原因"}],\n'
    '  "key_point_checks": [{"point_id": "对应 Gold key_points 的 point_id", "covered": true|false, "is_required": true|false}],\n'
    '  "faithfulness_checks": [{"claim": "事实陈述(非空字符串)", "supported": true|false, "reason": null|"依据说明"}],\n'
    '  "citation_checks": [{"citation_ref": "引用编号字符串如[1]", "valid": true|false, "reason": null|"核验说明"}],\n'
    '  "relevance_score": 100|75|50|25|0,\n'
    '  "abstention_correct": null|true|false,\n'
    '  "notes": null|"补充备注"\n'
    "}\n"
    "核验规则：\n"
    "1. claim_checks：逐条核对 rag_answer 的事实陈述；错误型号/错误维修/危险操作标 is_critical_error=true 并填 critical_reason。\n"
    "2. key_point_checks：当 Gold 的 key_points 非空时，逐条判定 covered 并原样保留 is_required；当 key_points 为空且 gold_answer 非空时，必须先将 gold_answer 拆解为核心要点（point_id 依次为 \"kp1\"、\"kp2\"...，安全/核心必选步骤标 is_required=true），再逐条判定 rag_answer 是否覆盖，严禁返回空列表。\n"
    "3. faithfulness_checks：对照 retrieved_contexts（带 [1]/[2] 等编号的检索原文片段）判定每条陈述是否被原文支持。\n"
    "4. citation_checks：对照 citations 编号与 retrieved_contexts 中对应 [n] 原文，核对每条引用是否实际支持答案中的对应结论；citation_ref 必须为非空字符串（如 \"[1]\" 或 \"1\"），禁止使用 citation 等其他键名。\n"
    "5. relevance_score：仅允许整数 100/75/50/25/0。\n"
    "6. abstention_correct：仅当 answerability 为 unanswerable 时填 true/false，否则填 null。"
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


def _format_validation_errors(exc: ValidationError, limit: int = 10) -> str:
    lines = []
    for err in exc.errors()[:limit]:
        loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
        lines.append(f"- {loc}: {err.get('msg', 'invalid')} ({err.get('type', 'error')})")
    return "\n".join(lines)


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
            raw_text = raw if isinstance(raw, str) else ""
            try:
                parsed = JudgeVerification.model_validate_json(_strip_json(raw_text))
            except ValidationError as exc:
                last_err = exc
                if attempt == 0:
                    if raw_text.strip():
                        messages.append({"role": "assistant", "content": raw_text})
                    messages.append({
                        "role": "user",
                        "content": (
                            f"JSON 校验失败（{exc.error_count()} 处），请严格按 schema 修正并只输出合法 JSON：\n"
                            f"{_format_validation_errors(exc)}"
                        ),
                    })
                continue
            needs_key_points = gold.answerability == "answerable" and bool((gold.gold_answer or "").strip())
            if needs_key_points and not parsed.key_point_checks:
                if attempt == 0:
                    if raw_text.strip():
                        messages.append({"role": "assistant", "content": raw_text})
                    messages.append({
                        "role": "user",
                        "content": (
                            "key_point_checks 不能为空：本题为 answerable 且 gold_answer 非空。"
                            "请从 gold_answer 拆解核心要点（kp1、kp2...），逐条判定 covered 后重新输出完整合法 JSON。"
                        ),
                    })
                    continue
                raise JudgeEvaluationError("Judge output returned empty key_point_checks for answerable case")
            return parsed
        raise JudgeEvaluationError(f"Judge output failed schema validation: {last_err}") from last_err
