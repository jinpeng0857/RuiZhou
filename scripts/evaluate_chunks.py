"""独立运行文本分块质量评估。"""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from evaluation.chunking.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
