"""新 RAG 评审体系数据契约：Gold 样本、评审 AI 逐条核验结果、单题与汇总评分。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Answerability = Literal["answerable", "unanswerable", "insufficient_gold"]
ClaimScore = Literal[0.0, 0.5, 1.0]
RelevanceLevel = Literal[0, 25, 50, 75, 100]
CaseStatus = Literal["scored", "abstention_passed", "abstention_failed", "N/A"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GoldKeyPoint(_StrictModel):
    point_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    is_required: bool = False


class GoldCase(_StrictModel):
    case_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    answerability: Answerability = "answerable"
    gold_answer: str | None = None
    key_points: list[GoldKeyPoint] = Field(default_factory=list)
    require_citations: bool = True
    review_reason: str | None = None


class PredictionRecord(_StrictModel):
    case_id: str = Field(min_length=1)
    answer: str = ""
    status: Literal["answered", "insufficient_evidence"] = "answered"
    retrieved_contexts: list[str] = Field(default_factory=list)
    citations: list[dict] = Field(default_factory=list)


class ClaimCheck(_StrictModel):
    claim: str = Field(min_length=1)
    score: ClaimScore
    is_critical_error: bool = False
    critical_reason: str | None = None


class KeyPointCheck(_StrictModel):
    point_id: str = Field(min_length=1)
    covered: bool
    is_required: bool = False


class FaithfulnessCheck(_StrictModel):
    claim: str = Field(min_length=1)
    supported: bool
    reason: str | None = None


class CitationCheck(_StrictModel):
    citation_ref: str = Field(min_length=1)
    valid: bool
    reason: str | None = None


class JudgeVerification(_StrictModel):
    claim_checks: list[ClaimCheck] = Field(default_factory=list)
    key_point_checks: list[KeyPointCheck] = Field(default_factory=list)
    faithfulness_checks: list[FaithfulnessCheck] = Field(default_factory=list)
    citation_checks: list[CitationCheck] = Field(default_factory=list)
    relevance_score: RelevanceLevel = 0
    abstention_correct: bool | None = None
    notes: str | None = None


class DimensionScores(_StrictModel):
    accuracy_c: float = Field(ge=0.0, le=100.0)
    completeness_m: float = Field(ge=0.0, le=100.0)
    faithfulness_f: float = Field(ge=0.0, le=100.0)
    citation_accuracy_a: float = Field(ge=0.0, le=100.0)
    relevance_r: float = Field(ge=0.0, le=100.0)
    weighted_score_s: float = Field(ge=0.0, le=100.0)


class CaseEvaluationResult(_StrictModel):
    case_id: str
    question: str
    status: CaseStatus
    passed: bool | None = None
    scores: DimensionScores | None = None
    has_critical_error: bool = False
    critical_errors: list[str] = Field(default_factory=list)
    missing_required_points: list[str] = Field(default_factory=list)
    abstention_correct: bool | None = None
    review_reason: str | None = None
    verification: JudgeVerification | None = None


class EvaluationSummary(_StrictModel):
    total_cases: int
    scored_cases: int
    na_cases: int
    unanswerable_cases: int
    abstention_accuracy: float | None = None
    critical_error_cases: int
    missing_required_step_cases: int
    pass_rate: float | None = None
    mean_accuracy_c: float | None = None
    mean_completeness_m: float | None = None
    mean_faithfulness_f: float | None = None
    mean_citation_accuracy_a: float | None = None
    mean_relevance_r: float | None = None
    mean_weighted_score_s: float | None = None
