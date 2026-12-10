"""评审执行器：加载 Gold 与预测结果，调用评审 AI，输出逐题明细与汇总报告。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol, TypeVar
from pydantic import BaseModel

from evaluation.judge.scorer import DEFAULT_PASS_THRESHOLD, score_case, summarize_results
from evaluation.schemas.judge_evaluation import (
    CaseEvaluationResult, EvaluationSummary, GoldCase, JudgeVerification, PredictionRecord,
)

_T = TypeVar("_T", bound=BaseModel)


class JudgeVerifier(Protocol):
    def verify(self, gold: GoldCase, prediction: PredictionRecord) -> JudgeVerification: ...


def _load_jsonl(path: str | Path, model: type[_T]) -> list[_T]:
    source, items = Path(path), []
    for line_no, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                items.append(model.model_validate_json(line))
            except Exception as exc:
                raise ValueError(f"Invalid {model.__name__} at {source}:{line_no}") from exc
    return items


def load_gold_cases(path: str | Path) -> list[GoldCase]:
    return _load_jsonl(path, GoldCase)


def load_predictions(path: str | Path) -> dict[str, PredictionRecord]:
    return {rec.case_id: rec for rec in _load_jsonl(path, PredictionRecord)}


def run_judge_evaluation(
    gold_cases: list[GoldCase], predictions_by_id: dict[str, PredictionRecord], verifier: JudgeVerifier,
    *, output_dir: str | Path | None = None, pass_threshold: float = DEFAULT_PASS_THRESHOLD,
) -> tuple[list[CaseEvaluationResult], EvaluationSummary]:
    """执行整批评审并可选落盘 results.jsonl / summary.json / report.md。"""
    results = []
    for gold in gold_cases:
        pred = predictions_by_id.get(gold.case_id) or PredictionRecord(case_id=gold.case_id)
        is_na = gold.answerability == "insufficient_gold" or (gold.answerability == "answerable" and not (gold.gold_answer or "").strip())
        results.append(score_case(gold, pred, None if is_na else verifier.verify(gold, pred), pass_threshold=pass_threshold))
    summary = summarize_results(results)
    if output_dir is not None:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.jsonl").write_text("".join(r.model_dump_json() + "\n" for r in results), encoding="utf-8")
        (out / "summary.json").write_text(json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out / "report.md").write_text(_render_markdown(summary, results), encoding="utf-8")
    return results, summary


def _render_markdown(summary: EvaluationSummary, results: list[CaseEvaluationResult]) -> str:
    fmt = lambda v: "N/A" if v is None else f"{v:.2f}"
    rows = [
        ("总题数", summary.total_cases), ("计分题数", summary.scored_cases),
        ("无答案拒答题数", summary.unanswerable_cases), ("N/A 待复核题数", summary.na_cases),
        ("通过率 (%)", fmt(summary.pass_rate)), ("加权总分 S", fmt(summary.mean_weighted_score_s)),
        ("答案准确性 C (35%)", fmt(summary.mean_accuracy_c)), ("答案完整性 M (25%)", fmt(summary.mean_completeness_m)),
        ("证据忠实度 F (20%)", fmt(summary.mean_faithfulness_f)), ("引用准确性 A (10%)", fmt(summary.mean_citation_accuracy_a)),
        ("问题相关性 R (10%)", fmt(summary.mean_relevance_r)), ("严重错误题数", summary.critical_error_cases),
        ("漏必选步骤题数", summary.missing_required_step_cases), ("拒答准确率 (%)", fmt(summary.abstention_accuracy)),
    ]
    lines = ["# RAG 评审汇总报告", "", "| 指标 | 数值 |", "| :--- | ---: |", *[f"| {k} | {v} |" for k, v in rows], ""]
    failed = [r for r in results if r.passed is False or r.status == "N/A"]
    if failed:
        lines.extend(["## 需关注题目（不通过 / N/A）", ""])
        for r in failed:
            detail = r.review_reason or ("严重错误: " + "; ".join(r.critical_errors) if r.has_critical_error else (f"总分={r.scores.weighted_score_s}" if r.scores else r.status))
            lines.append(f"- `{r.case_id}` [{r.status}]：{detail}")
    return "\n".join(lines) + "\n"
