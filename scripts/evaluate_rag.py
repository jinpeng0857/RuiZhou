"""统一 RAG 评审 CLI：按 C/M/F/A/R 规则与工业特殊判定对预测结果打分。"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from dotenv import load_dotenv

load_dotenv()
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from evaluation.judge.judge_client import JudgeConfig, OpenAIJudgeClient
from evaluation.judge.runner import load_gold_cases, load_predictions, run_judge_evaluation
from evaluation.judge.scorer import DEFAULT_PASS_THRESHOLD


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gold", required=True, help="Gold 评测集 JSON 路径")
    cli.add_argument("--predictions", required=True, help="RAG 预测输出 JSON 路径")
    cli.add_argument("--output-dir", default="data/evaluation/judge", help="评审报告输出目录")
    cli.add_argument("--pass-threshold", type=float, default=DEFAULT_PASS_THRESHOLD)
    cli.add_argument("--workers", type=int, default=4, help="并发评审线程数（默认 4）")
    cli.add_argument("--resume", action="store_true", help="断点续跑：跳过 output-dir/results.json 中已完成题目")
    args = cli.parse_args(argv)
    try:
        gold_cases = load_gold_cases(args.gold)
        predictions = load_predictions(args.predictions)
        missing_ctx = sum(1 for p in predictions.values() if p.status == "answered" and not p.retrieved_contexts)
        if missing_ctx:
            print(
                f"WARNING: {missing_ctx}/{len(predictions)} 条已回答预测缺少 retrieved_contexts，"
                "证据忠实度(F)与引用准确性(A)将无法准确核验；请使用 scripts/run_web_qa_batch.py 重新采集。",
                file=sys.stderr,
            )
        _, summary = run_judge_evaluation(
            gold_cases, predictions,
            OpenAIJudgeClient(JudgeConfig.from_env()),
            output_dir=args.output_dir, pass_threshold=args.pass_threshold,
            max_workers=args.workers, resume=args.resume,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"评审完成：total={summary.total_cases} scored={summary.scored_cases} na={summary.na_cases} critical_errors={summary.critical_error_cases} mean_S={summary.mean_weighted_score_s}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
