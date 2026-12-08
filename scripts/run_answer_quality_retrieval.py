"""运行 BGE-M3 与 Qdrant 的冻结 Gold 检索评估。"""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from evaluation.retrieval_evaluation import run_production_retrieval
from evaluation.answer_quality.cli import retrieval_baseline_main


if __name__ == "__main__":
    raise SystemExit(retrieval_baseline_main(production_runner=run_production_retrieval))
