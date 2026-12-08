"""将人工图片裁决导入活动 Gold。"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from evaluation.assets.review_artifacts import apply_asset_review_to_gold_set
from evaluation.gold_set import active_gold_path


def main() -> None:
    """通过样本 ID、审阅人及模板导入人工裁决。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--sample-id", required=True)
    parser.add_argument("--reviewer", required=True)
    args = parser.parse_args()
    apply_asset_review_to_gold_set(
        active_gold_path(), args.assets, args.template,
        sample_id=args.sample_id, reviewer=args.reviewer,
    )


if __name__ == "__main__":
    main()
