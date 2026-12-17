"""机型结构化解析、Wiki 双轨提取与 5 档隔离/加权计算。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum
import re
from typing import Any, Protocol, TypeVar


_FULL_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9])(RZ[A-Z]{2,5})(\d?)[-\s]?(\d{4})([A-Z]{0,2}(?:-\dH)?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SPEC_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d{4})([A-Z]{1,2})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# 物料号在规格后还有分组和数字序号，如 -X-014、-02-005-A、-2H-X-003-1。
# 保留只有轴名的图纸标题（2516E-X轴）以及整机配置（3016EF-2H-30C）。
_PART_NUMBER_SUFFIX_RE = re.compile(
    r"(?:-\dH)?-(?:[A-Z]+|\d+)-\d+(?:-[A-Z0-9]+)*(?![A-Z0-9])",
    re.IGNORECASE | re.ASCII,
)
_SERIES_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9])(EF|E|F|C)\s*(?:型机|机型|型)",
    re.IGNORECASE,
)
_WIKI_MODELS_LINE_RE = re.compile(r"适用机型[:：]\s*([^\n|]+)")
_GENERIC_TOKENS = frozenset({"通用", "ALL", "GENERIC", "UNIVERSAL"})


class ModelMatchTier(IntEnum):
    """5 档机型匹配优先级（数值越小优先级越高）。"""

    T1_EXACT = 1
    T2_SERIES_COMPAT = 2
    T3_GENERIC = 3
    T4_DIFF_GEN_OR_SPEC = 4
    T5_DIFF_FAMILY = 5


TIER_MULTIPLIERS: dict[ModelMatchTier, float] = {
    ModelMatchTier.T1_EXACT: 1.20,
    ModelMatchTier.T2_SERIES_COMPAT: 1.08,
    ModelMatchTier.T3_GENERIC: 1.00,
    ModelMatchTier.T4_DIFF_GEN_OR_SPEC: 0.35,
    ModelMatchTier.T5_DIFF_FAMILY: 0.15,
}


@dataclass(frozen=True)
class ModelSpec:
    """归一化后的设备机型结构。"""

    family: str
    generation: str
    size_code: str
    variant: str

    @property
    def canonical(self) -> str:
        prefix = f"{self.family}{self.generation}"
        body = f"{self.size_code}{self.variant}"
        if prefix and body:
            return f"{prefix}-{body}"
        return prefix or body


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for idx in range(start, end):
            chars[idx] = " "
    return "".join(chars)


def extract_model_specs(text: str) -> list[ModelSpec]:
    """按完整型号 → 无前缀规格 → 系列简称的顺序提取机型，避免部分匹配串型。"""
    if not text:
        return []
    found: list[ModelSpec] = []
    seen: set[ModelSpec] = set()

    def _add(spec: ModelSpec) -> None:
        if spec not in seen:
            seen.add(spec)
            found.append(spec)

    # Level 1: 完整型号（如 RZCRT-2516EF、RZCRT6-2516EF、RZGIC-2516EF）
    l1_spans: list[tuple[int, int]] = []
    for m in _FULL_MODEL_RE.finditer(text):
        l1_spans.append(m.span())
        _add(ModelSpec(
            family=m.group(1).upper(),
            generation=m.group(2) or "",
            size_code=m.group(3),
            variant=(m.group(4) or "").upper(),
        ))

    masked_l1 = _mask_spans(text, l1_spans)

    # Level 2: 无前缀规格型号（如 2516E、2516C、1622SM）
    l2_spans: list[tuple[int, int]] = []
    for m in _SPEC_MODEL_RE.finditer(masked_l1):
        if _PART_NUMBER_SUFFIX_RE.match(masked_l1, m.end()):
            continue
        l2_spans.append(m.span())
        _add(ModelSpec(
            family="",
            generation="",
            size_code=m.group(1),
            variant=m.group(2).upper(),
        ))

    masked_l2 = _mask_spans(masked_l1, l2_spans)

    # Level 3: 系列简称（如 EF型机、E型机、F机型）
    for m in _SERIES_MODEL_RE.finditer(masked_l2):
        _add(ModelSpec(
            family="",
            generation="",
            size_code="",
            variant=m.group(1).upper(),
        ))

    return found


def _is_generic_marker(raw_items: Sequence[str]) -> bool:
    tokens = {item.strip().upper() for item in raw_items if item and item.strip()}
    return bool(tokens) and tokens.issubset(_GENERIC_TOKENS)


def extract_document_models(
    metadata: Mapping[str, Any],
    page_content: str = "",
) -> list[ModelSpec]:
    """双轨提取文档适用机型：优先 metadata['applicable_models']，回退 Wiki 首行与标题路径。"""
    # 1. 优先读取结构化 applicable_models
    raw_models = metadata.get("applicable_models")
    if isinstance(raw_models, str) and raw_models.strip():
        raw_list = [part.strip() for part in re.split(r"[,，、;；]", raw_models) if part.strip()]
    elif isinstance(raw_models, (list, tuple)):
        raw_list = [str(item).strip() for item in raw_models if str(item).strip()]
    else:
        raw_list = []

    if raw_list:
        if _is_generic_marker(raw_list):
            return []
        specs = extract_model_specs(" ".join(raw_list))
        if specs:
            return specs

    # 2. 回退 1：解析现有 Wiki 正文前部的“适用机型: ...”
    head = (page_content or "")[:300]
    wiki_match = _WIKI_MODELS_LINE_RE.search(head)
    if wiki_match:
        parts = [p.strip() for p in re.split(r"[,，、;；]", wiki_match.group(1)) if p.strip()]
        if _is_generic_marker(parts):
            return []
        specs = extract_model_specs(" ".join(parts))
        if specs:
            return specs

    # 3. 回退 2：解析标题、源文件名与章节路径
    header_text = " ".join(
        str(part)
        for part in (
            metadata.get("title") or "",
            metadata.get("source_pdf_name") or "",
            *(metadata.get("heading_path") or ()),
        )
        if part
    )
    return extract_model_specs(header_text)


def _pair_tier(query: ModelSpec, doc: ModelSpec) -> ModelMatchTier:
    if query == doc:
        return ModelMatchTier.T1_EXACT

    # 异前缀明确冲突
    if query.family and doc.family and query.family != doc.family:
        return ModelMatchTier.T5_DIFF_FAMILY

    # 同前缀但代数不同（如 RZCRT vs RZCRT6）
    if query.family and doc.family and query.generation != doc.generation:
        return ModelMatchTier.T4_DIFF_GEN_OR_SPEC

    # 规格尺寸冲突（双方都有 size_code 且不等）
    if query.size_code and doc.size_code and query.size_code != doc.size_code:
        return ModelMatchTier.T4_DIFF_GEN_OR_SPEC

    # 后缀系列冲突（双方都有 variant 且不等，如 EF vs E、E vs C）
    if query.variant and doc.variant and query.variant != doc.variant:
        return ModelMatchTier.T4_DIFF_GEN_OR_SPEC

    # 同系列无冲突前缀（如 Query=RZCRT-2516EF vs Doc=EF型机 或 2516EF）
    return ModelMatchTier.T2_SERIES_COMPAT


def classify_document_tier(
    target_model: ModelSpec,
    doc_models: Sequence[ModelSpec],
) -> ModelMatchTier:
    """判定文档相对目标机型的最高匹配档位。"""
    if not doc_models:
        return ModelMatchTier.T3_GENERIC
    return min(_pair_tier(target_model, doc) for doc in doc_models)


class _ScoredCandidate(Protocol):
    document: Any
    score: float

    def __init__(self, document: Any, score: float) -> None: ...


_T = TypeVar("_T", bound=_ScoredCandidate)


def filter_conflicting_model_candidates(
    question: str,
    candidates: list[_T],
) -> list[_T]:
    """当 Query 仅指定单一机型且存在 T1–T3 候选时，在 Rerank 前过滤 T5（异前缀冲突机型）。"""
    query_models = extract_model_specs(question)
    if len(query_models) != 1 or not candidates:
        return candidates
    target = query_models[0]
    tiered = [
        (
            candidate,
            classify_document_tier(
                target,
                extract_document_models(
                    candidate.document.metadata,
                    getattr(candidate.document, "page_content", ""),
                ),
            ),
        )
        for candidate in candidates
    ]
    has_preferred = any(tier <= ModelMatchTier.T3_GENERIC for _, tier in tiered)
    if not has_preferred:
        return candidates
    filtered = [candidate for candidate, tier in tiered if tier != ModelMatchTier.T5_DIFF_FAMILY]
    return filtered or candidates


def apply_model_score_weights(
    question: str,
    candidates: list[_T],
    *,
    score_cap: float = 1.0,
) -> list[_T]:
    """当 Query 仅指定单一机型时，按 5 档权重系数调整候选分数并重排。"""
    query_models = extract_model_specs(question)
    if len(query_models) != 1 or not candidates:
        return candidates
    target = query_models[0]
    weighted: list[_T] = []
    for candidate in candidates:
        doc_models = extract_document_models(
            candidate.document.metadata,
            getattr(candidate.document, "page_content", ""),
        )
        tier = classify_document_tier(target, doc_models)
        multiplier = TIER_MULTIPLIERS[tier]
        base_score = float(candidate.score)
        new_score = min(base_score * multiplier, score_cap) if base_score > 0 else base_score
        weighted.append(type(candidate)(candidate.document, new_score))
    weighted.sort(key=lambda item: item.score, reverse=True)
    return weighted


def ensure_multi_model_coverage(
    question: str,
    reranked: list[_T],
    selected: list[_T],
    *,
    limit: int,
    min_score: float = 0.0,
) -> list[_T]:
    """当 Query 包含多个目标机型时，确保每个在候选中存在 T1/T2 匹配的机型至少保留 1 条高分证据。"""
    query_models = extract_model_specs(question)
    if len(query_models) < 2 or not reranked or not selected or limit <= 0:
        return selected

    def _matches_model(candidate: _T, target: ModelSpec) -> bool:
        doc_models = extract_document_models(
            candidate.document.metadata,
            getattr(candidate.document, "page_content", ""),
        )
        return classify_document_tier(target, doc_models) <= ModelMatchTier.T2_SERIES_COMPAT

    result = list(selected)
    protected_ids: set[int] = set()
    for target in query_models:
        existing = next((c for c in result if _matches_model(c, target)), None)
        if existing is not None:
            protected_ids.add(id(existing))
            continue
        best = next(
            (c for c in reranked if c.score >= min_score and _matches_model(c, target)),
            None,
        )
        if best is None:
            continue
        if len(result) < limit:
            result.append(best)
            protected_ids.add(id(best))
        else:
            replace_idx = next(
                (idx for idx in range(len(result) - 1, -1, -1) if id(result[idx]) not in protected_ids),
                None,
            )
            if replace_idx is not None:
                result[replace_idx] = best
                protected_ids.add(id(best))
    return result
