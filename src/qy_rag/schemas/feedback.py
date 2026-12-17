"""用户反馈接口的数据契约。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

FeedbackRating = Literal["up", "down"]
BadCaseCategory = Literal[
    "knowledge_gap",
    "parse_error",
    "retrieval_failure",
    "hallucination",
    "citation_mismatch",
    "intent_error",
]
BadCaseStatus = Literal["open", "fixed", "verified", "reopened"]

BAD_CASE_CATEGORY_LABELS: dict[str, str] = {
    "knowledge_gap": "知识缺失",
    "parse_error": "解析错误",
    "retrieval_failure": "检索失败",
    "hallucination": "生成幻觉",
    "citation_mismatch": "引用错位",
    "intent_error": "意图识别错误",
}


class FeedbackRequest(BaseModel):
    """前端或调用方提交单条问答反馈的请求体。"""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=4000)
    answer: str = Field(min_length=1, max_length=20000)
    rating: FeedbackRating
    comment: str | None = Field(default=None, max_length=1000)
    status: Literal["answered", "insufficient_evidence"] = "answered"
    citations: list[dict[str, Any]] = Field(default_factory=list)
    record_id: str | None = Field(default=None, max_length=128)

    @field_validator("question", "answer", mode="before")
    @classmethod
    def strip_required_text(cls, value: Any) -> Any:
        """在长度校验前移除必填文本首尾空白。"""
        return value.strip() if isinstance(value, str) else value

    @field_validator("comment", "record_id", mode="before")
    @classmethod
    def normalize_optional_text(cls, value: Any) -> Any:
        """将纯空白可选文本归一化为 None。"""
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None


class FeedbackResponse(BaseModel):
    """反馈提交成功后的响应体。"""

    model_config = ConfigDict(extra="forbid")

    feedback_id: str = Field(min_length=1)
    status: Literal["recorded"] = "recorded"
    created_at: str = Field(min_length=1)
