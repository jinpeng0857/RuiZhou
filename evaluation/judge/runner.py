"""评审执行器：加载 Gold 与预测结果，调用评审 AI，输出逐题明细与汇总报告。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from time import perf_counter
from typing import Protocol

from evaluation.judge.scorer import DEFAULT_PASS_THRESHOLD, score_case, summarize_results
from evaluation.schemas.judge_evaluation import (
    CaseEvaluationResult, EvaluationSummary, GoldCase, JudgeVerification, PredictionRecord,
)


class JudgeVerifier(Protocol):
    def verify(self, gold: GoldCase, prediction: PredictionRecord) -> JudgeVerification: ...


def _load_json_items(path: str | Path, container_keys: tuple[str, ...]) -> list[dict]:
    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON at {source}: {exc}") from exc
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = next((payload[k] for k in container_keys if isinstance(payload.get(k), list)), None)
        if items is None:
            raise ValueError(f"Expected JSON list or object containing one of {container_keys} at {source}")
    else:
        raise ValueError(f"Expected JSON list or object at {source}")
    if not all(isinstance(item, dict) for item in items):
        raise ValueError(f"Expected all items to be JSON objects at {source}")
    return items


def load_gold_cases(path: str | Path) -> list[GoldCase]:
    source = Path(path)
    items: list[GoldCase] = []
    for idx, raw in enumerate(_load_json_items(source, ("cases", "gold_cases", "items")), 1):
        try:
            items.append(GoldCase.model_validate(raw))
        except Exception as exc:
            raise ValueError(f"Invalid GoldCase at {source}[{idx - 1}]") from exc
    return items


def load_predictions(path: str | Path) -> dict[str, PredictionRecord]:
    source = Path(path)
    records: dict[str, PredictionRecord] = {}
    for idx, raw in enumerate(_load_json_items(source, ("results", "predictions", "items")), 1):
        raw_status = raw.get("status")
        if raw_status is None:
            status = "answered"
        elif raw_status in ("answered", "insufficient_evidence"):
            status = raw_status
        else:
            raise ValueError(
                f"Invalid prediction status {raw_status!r} at {source}[{idx - 1}]"
            )
        normalized = {
            "case_id": raw.get("case_id") or raw.get("question_id"),
            "answer": raw.get("answer") or "",
            "status": status,
            "retrieved_contexts": raw.get("retrieved_contexts") or [],
            "citations": raw.get("citations") or [],
        }
        try:
            rec = PredictionRecord.model_validate(normalized)
        except Exception as exc:
            raise ValueError(f"Invalid PredictionRecord at {source}[{idx - 1}]") from exc
        records[rec.case_id] = rec
    return records


def _load_existing_results(output_dir: Path) -> dict[str, CaseEvaluationResult]:
    results_path = output_dir / "results.json"
    if not results_path.is_file():
        return {}
    raw_items = _load_json_items(results_path, ("results", "items"))
    existing: dict[str, CaseEvaluationResult] = {}
    for raw in raw_items:
        res = CaseEvaluationResult.model_validate(raw)
        existing[res.case_id] = res
    return existing


def _write_results_json(output_dir: Path, gold_cases: list[GoldCase], results_by_id: dict[str, CaseEvaluationResult]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    ordered = [results_by_id[g.case_id].model_dump(mode="json") for g in gold_cases if g.case_id in results_by_id]
    (output_dir / "results.json").write_text(json.dumps(ordered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _evaluate_one(
    gold: GoldCase, pred: PredictionRecord, verifier: JudgeVerifier, pass_threshold: float,
) -> tuple[CaseEvaluationResult, int]:
    t0 = perf_counter()
    is_na = gold.answerability == "insufficient_gold" or (gold.answerability == "answerable" and not (gold.gold_answer or "").strip())
    res = score_case(gold, pred, None if is_na else verifier.verify(gold, pred), pass_threshold=pass_threshold)
    return res, round((perf_counter() - t0) * 1000)


def run_judge_evaluation(
    gold_cases: list[GoldCase], predictions_by_id: dict[str, PredictionRecord], verifier: JudgeVerifier,
    *, output_dir: str | Path | None = None, pass_threshold: float = DEFAULT_PASS_THRESHOLD,
    max_workers: int = 4, resume: bool = False, show_progress: bool = True,
) -> tuple[list[CaseEvaluationResult], EvaluationSummary]:
    """执行整批评审（支持并发、逐题进度与断点续跑）并可选落盘 results.json / summary.json / report.md。"""
    if max_workers < 1:
        raise ValueError("max_workers must be >= 1")
    out = Path(output_dir) if output_dir is not None else None
    results_by_id: dict[str, CaseEvaluationResult] = _load_existing_results(out) if (resume and out is not None) else {}
    total = len(gold_cases)
    pending: list[GoldCase] = []
    for gold in gold_cases:
        if gold.case_id in results_by_id:
            if show_progress:
                print(f"[跳过] {gold.case_id} 已存在于历史结果", flush=True)
        else:
            pending.append(gold)

    done_count = total - len(pending)
    if pending:
        workers = min(max_workers, len(pending))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    _evaluate_one,
                    gold,
                    predictions_by_id.get(gold.case_id) or PredictionRecord(case_id=gold.case_id),
                    verifier,
                    pass_threshold,
                ): gold
                for gold in pending
            }
            for fut in as_completed(futures):
                gold = futures[fut]
                res, elapsed_ms = fut.result()
                results_by_id[gold.case_id] = res
                done_count += 1
                if out is not None:
                    _write_results_json(out, gold_cases, results_by_id)
                if show_progress:
                    score_info = f"S={res.scores.weighted_score_s:.2f}" if res.scores else res.status
                    print(f"[{done_count:02d}/{total:02d}] {gold.case_id} {res.status} ({score_info}, {elapsed_ms}ms)", flush=True)

    results = [results_by_id[g.case_id] for g in gold_cases]
    summary = summarize_results(results)
    if out is not None:
        _write_results_json(out, gold_cases, results_by_id)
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
