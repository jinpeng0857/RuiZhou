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
    cli.add_argument("--gold", required=True, help="Gold 评测集 JSONL 路径")
    cli.add_argument("--predictions", required=True, help="RAG 预测输出 JSONL 路径")
    cli.add_argument("--output-dir", default="data/evaluation/judge", help="评审报告输出目录")
    cli.add_argument("--pass-threshold", type=float, default=DEFAULT_PASS_THRESHOLD)
    args = cli.parse_args(argv)
    try:
        _, summary = run_judge_evaluation(
            load_gold_cases(args.gold), load_predictions(args.predictions),
            OpenAIJudgeClient(JudgeConfig.from_env()),
            output_dir=args.output_dir, pass_threshold=args.pass_threshold,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"评审完成：total={summary.total_cases} scored={summary.scored_cases} na={summary.na_cases} critical_errors={summary.critical_error_cases} mean_S={summary.mean_weighted_score_s}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
