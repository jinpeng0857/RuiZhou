"""运行冻结 Gold 的问答答案质量评分器。"""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from evaluation.answer_quality.cli import evaluate_answers_main


if __name__ == "__main__":
    raise SystemExit(evaluate_answers_main())
