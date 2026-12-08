"""运行基于人工 GT 的 PDF 解析评估。"""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from evaluation.parsing.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
