"""确定性计分器：严格按 C/M/F/A/R 规则与工业特殊判定计算单题与汇总得分。"""
from __future__ import annotations

import re

from evaluation.schemas.judge_evaluation import (
    CaseEvaluationResult, CitationCheck, DimensionScores, EvaluationSummary,
    GoldCase, JudgeVerification, PredictionRecord,
)

DEFAULT_PASS_THRESHOLD = 75.0
_ANSWER_CITATION_RE = re.compile(r"\[([1-9][0-9]*)\]")
_CONTEXT_HEADER_RANK_RE = re.compile(r"^\s*\[([1-9][0-9]*)\]")


def _pct(num: float, den: int) -> float:
    return round((num / den) * 100.0, 2) if den else 0.0


def _extract_context_ranks(retrieved_contexts: list[str]) -> set[int]:
    """从检索上下文列表中提取真实存在的 [n] 编号；若未带 [n] 头则按 1..N 编号。"""
    ranks: set[int] = set()
    for idx, ctx in enumerate(retrieved_contexts, 1):
        match = _CONTEXT_HEADER_RANK_RE.match(ctx or "")
        ranks.add(int(match.group(1)) if match else idx)
    return ranks


def _programmatic_citation_checks(
    prediction: PredictionRecord,
    verification: JudgeVerification,
) -> list[CitationCheck]:
    """程序化校验回答中的所有 [n] 引用是否真实存在于 retrieved_contexts 中。"""
    if not prediction.retrieved_contexts:
        return list(verification.citation_checks)
    available_ranks = _extract_context_ranks(prediction.retrieved_contexts)
    checks: list[CitationCheck] = []
    seen_refs: set[str] = set()
    for chk in verification.citation_checks:
        ref = chk.citation_ref.strip()
        m = _ANSWER_CITATION_RE.fullmatch(ref) or _ANSWER_CITATION_RE.search(ref)
        if m:
            num = int(m.group(1))
            seen_refs.add(f"[{num}]")
            if num not in available_ranks:
                checks.append(CitationCheck(
                    citation_ref=f"[{num}]",
                    valid=False,
                    reason=f"程序校验失败：引用 [{num}] 不存在于本次检索证据快照（可用编号：{sorted(available_ranks)}）",
                ))
                continue
        checks.append(chk)
    for raw_num in dict.fromkeys(_ANSWER_CITATION_RE.findall(prediction.answer or "")):
        num = int(raw_num)
        ref = f"[{num}]"
        if num not in available_ranks and ref not in seen_refs:
            seen_refs.add(ref)
            checks.append(CitationCheck(
                citation_ref=ref,
                valid=False,
                reason=f"程序校验失败：回答引用了不存在的编号 {ref}（可用编号：{sorted(available_ranks)}）",
            ))
    return checks


def _completeness(gold: GoldCase, v: JudgeVerification) -> tuple[float, list[str]]:
    if not gold.key_points:
        checks = v.key_point_checks
        return _pct(sum(c.covered for c in checks), len(checks)), [c.point_id for c in checks if c.is_required and not c.covered]
    by_id = {c.point_id: c.covered for c in v.key_point_checks}
    return _pct(sum(bool(by_id.get(kp.point_id)) for kp in gold.key_points), len(gold.key_points)), [
        kp.point_id for kp in gold.key_points if kp.is_required and not by_id.get(kp.point_id)
    ]


def score_case(
    gold: GoldCase,
    prediction: PredictionRecord,
    verification: JudgeVerification | None,
    *,
    pass_threshold: float = DEFAULT_PASS_THRESHOLD,
) -> CaseEvaluationResult:
    """根据 Gold 样本与评审 AI 核验清单计算单题得分与通过状态。"""
    if gold.answerability == "insufficient_gold" or (gold.answerability == "answerable" and not (gold.gold_answer or "").strip()):
        return CaseEvaluationResult(case_id=gold.case_id, question=gold.question, status="N/A",
                                    review_reason=gold.review_reason or "缺少标准答案或 Gold 证据不充分，需人工复核")
    if verification is None:
        raise ValueError(f"Missing JudgeVerification for case {gold.case_id}")
    if gold.answerability == "unanswerable":
        ok = bool(verification.abstention_correct)
        return CaseEvaluationResult(case_id=gold.case_id, question=gold.question, passed=ok,
                                    status="abstention_passed" if ok else "abstention_failed",
                                    abstention_correct=ok, verification=verification)

    c = _pct(sum(float(x.score) for x in verification.claim_checks), len(verification.claim_checks))
    m, missing_req = _completeness(gold, verification)
    f = _pct(sum(x.supported for x in verification.faithfulness_checks), len(verification.faithfulness_checks))
    effective_citation_checks = _programmatic_citation_checks(prediction, verification)
    a = (_pct(sum(x.valid for x in effective_citation_checks), len(effective_citation_checks))
         if effective_citation_checks else (0.0 if gold.require_citations else 100.0))
    r = float(verification.relevance_score)
    s = round(0.35 * c + 0.25 * m + 0.20 * f + 0.10 * a + 0.10 * r, 2)
    critical = [x.critical_reason or x.claim for x in verification.claim_checks if x.is_critical_error]
    effective_verification = (
        verification.model_copy(update={"citation_checks": effective_citation_checks})
        if effective_citation_checks != verification.citation_checks
        else verification
    )
    return CaseEvaluationResult(
        case_id=gold.case_id, question=gold.question, status="scored",
        passed=(not critical) and (s >= pass_threshold),
        scores=DimensionScores(accuracy_c=c, completeness_m=m, faithfulness_f=f,
                               citation_accuracy_a=a, relevance_r=r, weighted_score_s=s),
        has_critical_error=bool(critical), critical_errors=critical,
        missing_required_points=missing_req, verification=effective_verification,
    )


def summarize_results(results: list[CaseEvaluationResult]) -> EvaluationSummary:
    """聚合整批单题评审结果，输出各维度均值、严重错误数、拒答准确率与 N/A 数量。"""
    scored = [r for r in results if r.status == "scored" and r.scores is not None]
    unans = [r for r in results if r.status in {"abstention_passed", "abstention_failed"}]
    evals = [r for r in results if r.passed is not None]
    mean = lambda vals: round(sum(vals) / len(vals), 2) if vals else None
    return EvaluationSummary(
        total_cases=len(results), scored_cases=len(scored),
        na_cases=sum(r.status == "N/A" for r in results), unanswerable_cases=len(unans),
        abstention_accuracy=_pct(sum(bool(r.abstention_correct) for r in unans), len(unans)) if unans else None,
        critical_error_cases=sum(r.has_critical_error for r in scored),
        missing_required_step_cases=sum(bool(r.missing_required_points) for r in scored),
        pass_rate=_pct(sum(bool(r.passed) for r in evals), len(evals)) if evals else None,
        mean_accuracy_c=mean([r.scores.accuracy_c for r in scored]),
        mean_completeness_m=mean([r.scores.completeness_m for r in scored]),
        mean_faithfulness_f=mean([r.scores.faithfulness_f for r in scored]),
        mean_citation_accuracy_a=mean([r.scores.citation_accuracy_a for r in scored]),
        mean_relevance_r=mean([r.scores.relevance_r for r in scored]),
        mean_weighted_score_s=mean([r.scores.weighted_score_s for r in scored]),
    )
