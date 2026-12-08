"""问答答案与检索基准的输入、指标和报告契约。"""
from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator
from qy_rag.schemas.retrieval import (
    DEFAULT_TOP_K, TopKValue,
)
from qy_rag.schemas.deduplication import PageEquivalenceGroup


class GoldCitation(BaseModel):
    """Gold 指定的一组来源页码。"""

    model_config = ConfigDict(extra="ignore")

    doc_id: str = Field(min_length=1)
    pages: list[Annotated[int, Field(ge=1)]] = Field(min_length=1)


class ExpectedAsset(BaseModel):
    """答案需要返回的精确资产路径。"""

    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1)


class AnswerQualityQuestion(BaseModel):
    """答案质量 Gold 中的一道问题。"""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    required_facts: list[str] = Field(min_length=1)
    expected_status: Literal["answered", "insufficient_evidence"] = "answered"
    citations: list[GoldCitation] = Field(default_factory=list)
    expected_assets: list[ExpectedAsset] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_citations_when_answered(self) -> AnswerQualityQuestion:
        if self.expected_status != "insufficient_evidence" and not self.citations:
            raise ValueError("answered question must include at least one citation")
        return self


class OverlapGroup(BaseModel):
    """Gold 标记的相关问题集合，用于宏平均去重。"""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    question_ids: list[str] = Field(min_length=2)


class AnswerQualityGold(BaseModel):
    """冻结答案质量 Gold 的评分所需字段。"""

    model_config = ConfigDict(extra="ignore")

    benchmark_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    status: Literal["frozen_gold"]
    questions: list[AnswerQualityQuestion] = Field(min_length=1)
    overlap_groups: list[OverlapGroup] = Field(default_factory=list)


class CitationReference(BaseModel):
    """一次模型回答返回的来源及页码。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    pages: list[Annotated[int, Field(ge=1)]] = Field(min_length=1)


class FactJudgment(BaseModel):
    """外部裁判对一个必含事实的判断；序号从零开始。"""

    model_config = ConfigDict(extra="forbid")

    fact_index: int = Field(ge=0)
    verdict: Literal["supported", "partial", "missing", "contradicted"]
    rationale: str | None = None


class ClaimJudgment(BaseModel):
    """外部裁判对答案中的一个可核验主张的判断。"""

    model_config = ConfigDict(extra="forbid")

    claim_index: int = Field(ge=0)
    claim: str = Field(min_length=1)
    verdict: Literal["supported", "unsupported", "contradicted"]
    rationale: str | None = None


class AnswerPrediction(BaseModel):
    """单题模型答案、引用及逐事实/逐主张裁判标签。"""

    model_config = ConfigDict(extra="forbid")

    question_id: str = Field(min_length=1)
    answer: str = ""
    citations: list[CitationReference] = Field(default_factory=list)
    asset_references: list[str] = Field(default_factory=list)
    fact_judgments: list[FactJudgment] = Field(min_length=1)
    claim_judgments: list[ClaimJudgment] = Field(default_factory=list)


class AnswerPredictionSet(BaseModel):
    """一次模型回答与外部裁判的可复现输入。"""

    model_config = ConfigDict(extra="forbid")

    benchmark_id: str = Field(min_length=1)
    benchmark_version: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    system_name: str = Field(min_length=1)
    answer_model: str = Field(min_length=1)
    judgment_method: Literal["human", "llm_judge", "hybrid"]
    judgment_model: str | None = None
    predictions: list[AnswerPrediction] = Field(min_length=1)


class RatioMetric(BaseModel):
    """保留分子、分母和不可计算状态的比率指标。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["available", "not_scored", "no_denominator"]
    numerator: float | None = Field(default=None, ge=0)
    denominator: float | None = Field(default=None, ge=0)
    value: float | None = Field(default=None, ge=0, le=1)


class AnswerQuestionScore(BaseModel):
    """单题答案质量分数及其原始计数。"""

    question_id: str
    answer_present: bool
    supported_fact_count: int = Field(ge=0)
    partial_fact_count: int = Field(ge=0)
    missing_fact_count: int = Field(ge=0)
    contradicted_fact_count: int = Field(ge=0)
    fact_coverage: RatioMetric
    strict_fact_coverage: RatioMetric
    contradiction_rate: RatioMetric
    gold_page_anchor_precision: RatioMetric
    gold_page_anchor_recall: RatioMetric
    gold_page_anchor_f1: RatioMetric
    claim_support_rate: RatioMetric
    unsupported_claim_rate: RatioMetric
    asset_reference_precision: RatioMetric
    asset_reference_recall: RatioMetric


class AnswerQualitySummary(BaseModel):
    """全量问答答案指标，比例均附带分子和分母。"""

    evaluated_questions: int = Field(ge=0)
    independent_question_units: int = Field(ge=0)
    required_fact_count: int = Field(ge=0)
    answered_questions: RatioMetric
    fact_coverage_micro: RatioMetric
    strict_fact_coverage_micro: RatioMetric
    fact_coverage_macro: RatioMetric
    fact_coverage_overlap_adjusted_macro: RatioMetric
    contradiction_rate_micro: RatioMetric
    gold_page_anchor_precision_micro: RatioMetric
    gold_page_anchor_recall_micro: RatioMetric
    gold_page_anchor_f1_micro: RatioMetric
    claim_support_rate: RatioMetric
    unsupported_claim_rate: RatioMetric
    asset_reference_precision_micro: RatioMetric
    asset_reference_recall_micro: RatioMetric


class AnswerQualityEvaluationReport(BaseModel):
    """答案质量评分结果及输入快照来源。"""

    benchmark_id: str
    benchmark_version: str
    gold_sha256: str
    run_id: str
    system_name: str
    answer_model: str
    judgment_method: str
    judgment_model: str | None
    scoring_version: str
    overlap_groups: list[OverlapGroup]
    whole_page_asset_aliases: list[dict[str, Any]] = Field(default_factory=list)
    summary: AnswerQualitySummary
    questions: list[AnswerQuestionScore]


class RetrievalEvidence(BaseModel):
    """一次向量查询返回的原始文本证据。"""

    rank: int = Field(ge=1)
    score: float
    parent_id: str | None = None
    doc_id: str | None = None
    chunk_id: str | None = None
    page_numbers: list[int] = Field(default_factory=list)
    asset_references: list[str] = Field(default_factory=list)
    text: str = ""

    @computed_field(return_type=float)
    @property
    def similarity(self) -> float:
        """保留 score 字段兼容性，同时显式输出检索相似度。"""
        return self.score


class RetrievalGoldAnchor(BaseModel):
    """Gold 标注的一条来源文档与页码锚点。"""

    doc_id: str
    page_no: int = Field(ge=1)


class RetrievalQuestionEvidence(BaseModel):
    """一题的 dense top-k 原始命中列表。"""

    question_id: str
    evidence: list[RetrievalEvidence]


class RetrievalQuestionScore(BaseModel):
    """单题检索结果及 Gold 页锚点指标。"""

    question_id: str
    question: str
    gold_anchors: list[RetrievalGoldAnchor]
    gold_anchor_count: int = Field(ge=0)
    retrieved_anchor_count: int = Field(ge=0)
    matched_anchor_count: int = Field(ge=0)
    hit_at_k: bool
    reciprocal_rank: float = Field(ge=0, le=1)
    anchor_precision: RatioMetric
    anchor_recall: RatioMetric
    expected_image_asset_count: int = Field(ge=0)
    matched_image_asset_count: int = Field(ge=0)
    image_asset_recall: RatioMetric
    evidence: list[RetrievalEvidence]


class RetrievalFalseNegative(BaseModel):
    """未被 top-k 返回的 Gold 文档页锚点及对应问题的检索候选。"""

    question_id: str
    question: str
    doc_id: str
    page_no: int = Field(ge=1)
    returned_chunks: list[RetrievalEvidence]


class RetrievalFalsePositive(BaseModel):
    """top-k 返回但不在该题 Gold 中的文档页锚点及对应命中。"""

    question_id: str
    question: str
    doc_id: str
    page_no: int = Field(ge=1)
    gold_anchors: list[RetrievalGoldAnchor]
    returned_chunks: list[RetrievalEvidence]


class RetrievalRunMetadata(BaseModel):
    """真实模型与向量库运行参数。"""

    model_name: str
    model_path: str
    model_config_sha256: str
    embedding_dimension: int = Field(gt=0)
    device: str
    retrieval_mode: Literal["dense", "hybrid"]
    qdrant_url: str
    collection: str
    collection_points: int = Field(ge=0)
    active_point_count: int = Field(ge=1)
    active_release_count: int = Field(ge=1)
    active_release_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    top_k: TopKValue
    reranker_model_path: str | None
    dense_weight: float | None
    sparse_weight: float | None
    min_rerank_score: float | None
    rerank_relative_ratio: float | None
    page_equivalence_groups: list[PageEquivalenceGroup] = Field(default_factory=list)
    whole_page_asset_aliases: list[dict[str, Any]] = Field(default_factory=list)
    started_at: str


class RetrievalRunSettings(BaseModel):
    """一次本地检索评分的执行参数。"""

    model_config = ConfigDict(extra="forbid")

    model_path: Path
    qdrant_url: str = Field(min_length=1)
    collection: str = Field(min_length=1)
    device: str = Field(min_length=1)
    top_k: TopKValue = DEFAULT_TOP_K
    retrieval_mode: Literal["dense", "hybrid"] = "hybrid"
    data_dir: Path = Path("data")
    database_url: str | None = Field(default=None, exclude=True)


class RetrievalSummary(BaseModel):
    """全量检索 Gold 页锚点评分。"""

    evaluated_questions: int = Field(ge=0)
    gold_anchor_count: int = Field(ge=0)
    matched_anchor_count: int = Field(ge=0)
    retrieved_anchor_count: int = Field(ge=0)
    citation_anchor_hit_rate_at_k: RatioMetric
    anchor_precision_micro: RatioMetric
    anchor_recall_micro: RatioMetric
    anchor_f1_micro: RatioMetric
    anchor_precision_macro: RatioMetric
    anchor_recall_macro: RatioMetric
    mean_reciprocal_rank_at_k: RatioMetric
    expected_image_asset_count: int = Field(ge=0)
    matched_image_asset_count: int = Field(ge=0)
    image_asset_hit_rate: RatioMetric
    whole_page_image_hit_rate: RatioMetric | None = None
    retrieved_image_asset_count: int = Field(default=0, ge=0)
    image_asset_precision: RatioMetric | None = None


class RetrievalBaselineReport(BaseModel):
    """冻结 Gold 上的真实 dense 检索基线报告。"""

    benchmark_id: str
    benchmark_version: str
    gold_sha256: str
    report_type: Literal["retrieval_only"]
    limitation: str
    metadata: RetrievalRunMetadata
    summary: RetrievalSummary
    questions: list[RetrievalQuestionScore]
    false_negatives: list[RetrievalFalseNegative]
    false_positives: list[RetrievalFalsePositive]
