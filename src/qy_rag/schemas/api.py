"""HTTP request and response contracts for search and answer endpoints."""
from __future__ import annotations

import re
from typing import Any, Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from qy_rag.schemas.retrieval import DEFAULT_TOP_K, MAX_SEARCH_TOP_K, TopKValue


class EvidenceRequest(BaseModel):
    """输入自然语言问题及需要返回的证据窗口数量。"""

    question: str = Field(min_length=1)
    top_k: TopKValue = Field(default=DEFAULT_TOP_K, le=MAX_SEARCH_TOP_K)

    @field_validator("question", mode="before")
    @classmethod
    def strip_question(cls, value: Any) -> Any:
        """在长度校验前移除问题首尾空白。"""
        return value.strip() if isinstance(value, str) else value


class ChatHistoryTurn(BaseModel):
    """单条多轮对话历史记录。"""

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)

    @field_validator("content", mode="before")
    @classmethod
    def strip_content(cls, value: Any) -> Any:
        """在长度校验前移除历史文本首尾空白。"""
        return value.strip() if isinstance(value, str) else value


class TokenUsage(BaseModel):
    """单轮问答的 LLM Token 消耗统计。"""

    model_config = ConfigDict(extra="forbid")

    prompt_tokens: Annotated[int, Field(ge=0)] = 0
    completion_tokens: Annotated[int, Field(ge=0)] = 0
    total_tokens: Annotated[int, Field(ge=0)] = 0


def combine_token_usage(
    first: TokenUsage | None,
    second: TokenUsage | None,
) -> TokenUsage | None:
    """合并两段 LLM 调用的 Token 消耗；均为空时返回 None。"""
    if first is None:
        return second
    if second is None:
        return first
    return TokenUsage(
        prompt_tokens=first.prompt_tokens + second.prompt_tokens,
        completion_tokens=first.completion_tokens + second.completion_tokens,
        total_tokens=first.total_tokens + second.total_tokens,
    )


class AnswerRequest(EvidenceRequest):
    """问答接口沿用统一检索请求字段，并支持可选多轮历史。"""

    history: list[ChatHistoryTurn] = Field(default_factory=list, max_length=12)
    include_evidence_snapshot: bool = False


class EvidenceImage(BaseModel):
    """与一个检索证据窗口明确关联的图片资产。"""

    model_config = ConfigDict(extra="allow")

    evidence_rank: Annotated[int, Field(ge=1)]
    doc_id: str = Field(min_length=1)
    asset_ref: str = Field(min_length=1)
    display_ref: str = Field(min_length=1)
    original_url: str = Field(min_length=1)
    display_url: str = Field(min_length=1)
    page_no: Annotated[int, Field(ge=1)] | None = None
    figure_id: str | None = None
    figure_title: str | None = None
    source_pdf_name: str | None = None
    source_pdf_sha256: str | None = Field(default=None, exclude=True)
    render_method: str | None = Field(default=None, exclude=True)
    image_text: str | None = Field(default=None, exclude=True)


class EvidenceWindow(BaseModel):
    """最终提供给搜索调用方或答案生成器的证据窗口。"""

    rank: Annotated[int, Field(ge=1)]
    content: str
    parent_id: str | None = None
    matched_chunk_id: str | None = None
    images: list[EvidenceImage] = Field(default_factory=list)


class SearchImage(BaseModel):
    """只包含 /search 可公开的图片来源字段。"""

    model_config = ConfigDict(extra="forbid")

    evidence_rank: Annotated[int, Field(ge=1)]
    doc_id: str = Field(min_length=1)
    asset_ref: str = Field(min_length=1)
    display_ref: str = Field(min_length=1)
    original_url: str = Field(min_length=1)
    display_url: str = Field(min_length=1)
    page_no: Annotated[int, Field(ge=1)] | None = None
    figure_id: str | None = None
    figure_title: str | None = None
    source_pdf_name: str | None = None


class EvidenceCitation(BaseModel):
    """由命中子块来源构成的可引用来源记录。"""

    model_config = ConfigDict(extra="allow")

    n: Annotated[int, Field(ge=1)]
    doc_id: str | None = None
    source: str | None = None
    parent_id: str | None = None
    matched_chunk_id: str | None = None
    page_numbers: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list)
    source_chunks: list[dict[str, Any]] = Field(default_factory=list)
    source_pdf_name: str | None = None
    section_path: list[str] | None = None
    quote: str | None = None


class SearchSourceChunk(BaseModel):
    """受限于搜索 API 来源白名单的分块血缘记录。"""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str | None = None
    chunk_index: int | None = None
    doc_id: str | None = None
    page_numbers: list[int] | None = None
    source_refs: list[str] | None = None
    source_spans: list[dict[str, Any]] | None = None
    source_table_ids: list[str] | None = None
    table_id: str | None = None
    cell_provenance: list[dict[str, Any]] | None = None
    table_row_indices: list[int] | None = None
    table_part_index: int | None = None
    row_image_refs: list[dict[str, Any]] | None = None
    block_ids: list[str] | None = None
    cell_ids: list[str] | None = None
    figure_ids: list[str] | None = None
    asset_ref: list[str] | None = None
    bboxes: list[dict[str, Any]] | None = None
    source_unit_ids: list[str] | None = None
    heading_path: list[str] | None = None
    figure_title: str | None = None
    source_pdf_name: str | None = None
    element_type: str | None = None
    image_text: str | None = None
    duplicate_group_id: str | None = None
    duplicate_sources: list[dict[str, Any]] | None = None
    page_equivalence_groups: list[dict[str, Any]] | None = None


class SearchCitation(BaseModel):
    """/search 返回的引用和已筛选来源字段。"""

    model_config = ConfigDict(extra="forbid")

    n: Annotated[int, Field(ge=1)]
    doc_id: str | None = None
    source: str | None = None
    parent_id: str | None = None
    matched_chunk_id: str | None = None
    page_numbers: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list)
    source_chunks: list[SearchSourceChunk] = Field(default_factory=list)
    source_pdf_name: str | None = None
    section_path: list[str] | None = None
    quote: str | None = None


class SearchEvidenceWindow(BaseModel):
    """/search 返回的公开证据窗口。"""

    model_config = ConfigDict(extra="forbid")

    rank: Annotated[int, Field(ge=1)]
    content: str
    parent_id: str | None = None
    matched_chunk_id: str | None = None
    images: list[SearchImage] = Field(default_factory=list)


class SearchResponse(BaseModel):
    """/search 的公开响应结构。"""

    model_config = ConfigDict(extra="forbid")

    evidence_windows: list[SearchEvidenceWindow] = Field(default_factory=list)
    citations: list[SearchCitation] = Field(default_factory=list)


class EvidenceBundle(BaseModel):
    """检索与答案生成共享的完整证据输入。"""

    evidence_windows: list[EvidenceWindow] = Field(default_factory=list)
    citations: list[EvidenceCitation] = Field(default_factory=list)
    _answer_sources: list[AnswerSourceProjection] = PrivateAttr(default_factory=list)


class AnswerContextChunk(BaseModel):
    """仅供生成器区分邻块背景的正文片段。"""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str | None = None
    content: str


class AnswerSourceProjection(BaseModel):
    """生成器可引用的命中子块及其身份。"""

    model_config = ConfigDict(extra="forbid")

    citation_number: Annotated[int, Field(ge=1)]
    source_id: str | None = None
    doc_id: str | None = None
    release_id: str | None = None
    page_numbers: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list)
    quoteable_text: str = ""
    background_context: list[AnswerContextChunk] = Field(default_factory=list)


class AnswerDraft(BaseModel):
    """答案生成器返回的答案文本及其证据选择。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["answered", "insufficient_evidence"]
    answer: str = Field(min_length=1)
    citation_numbers: list[Annotated[int, Field(ge=1)]]
    _token_usage: TokenUsage | None = PrivateAttr(default=None)

    @field_validator("answer")
    @classmethod
    def validate_answer_text(cls, value: str) -> str:
        """拒绝没有可见答案正文的草稿。"""
        if not value.strip():
            raise ValueError("answer must contain non-whitespace text")
        return value

    @model_validator(mode="after")
    def validate_insufficient_evidence(self) -> Self:
        """证据不足的草稿不得选择引用或图片。"""
        if self.status == "insufficient_evidence" and (
            self.citation_numbers or re.search(r"\[\d+\]", self.answer)
        ):
            raise ValueError("insufficient-evidence answers cannot select citations or images")
        return self


class AnswerCitation(BaseModel):
    """面向问答调用方展示的可核对来源。"""

    model_config = ConfigDict(extra="forbid")

    n: Annotated[int, Field(ge=1)]
    source_pdf_name: str | None = None
    page_numbers: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list)
    section_path: list[str] = Field(default_factory=list)


class AnswerImage(BaseModel):
    """面向问答调用方展示的图片来源和访问地址。"""

    model_config = ConfigDict(extra="forbid")

    evidence_rank: Annotated[int, Field(ge=1)]
    evidence_ranks: list[Annotated[int, Field(ge=1)]] = Field(min_length=1)
    figure_title: str | None = None
    source_pdf_name: str | None = None
    page_no: Annotated[int, Field(ge=1)] | None = None
    original_url: str = Field(min_length=1)
    display_url: str = Field(min_length=1)


class AnswerResponse(BaseModel):
    """问答接口输出的答案、实际引用来源和关联原图。"""

    status: Literal["answered", "insufficient_evidence"] = "answered"
    answer: str = Field(min_length=1)
    citations: list[AnswerCitation] = Field(default_factory=list)
    images: list[AnswerImage] = Field(default_factory=list)
    rewritten_question: str | None = None
    token_usage: TokenUsage | None = None
    retrieved_contexts: list[str] | None = None
    record_id: str | None = None


class ApiError(BaseModel):
    """稳定的 HTTP 错误响应体。"""

    error: str = Field(min_length=1)
    message: str = Field(min_length=1)
    upstream_status_code: int | None = None
    upstream_error_type: str | None = None


class ApiErrorEnvelope(BaseModel):
    """FastAPI HTTP exception response wrapper."""

    detail: ApiError
