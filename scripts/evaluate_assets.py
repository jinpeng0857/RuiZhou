"""图片资产质量评估命令行入口。"""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from evaluation.assets.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
