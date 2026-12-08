"""图片资产评估命令行：读取清单和人工 GT，写独立 JSON 报告。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from pydantic import ValidationError

from qy_rag.cli_support import report_cli_error, write_json_report
from evaluation.assets.adapter import read_asset_manifest
from evaluation.assets.artifact_diagnostics import (
    AssetArtifactSummary,
    inspect_asset_artifacts,
)
from evaluation.assets.evaluate import evaluate_image_assets
from evaluation.assets.review_artifacts import generate_image_review_artifacts
from evaluation.gold_set import (
    active_gold_path, add_sample_id_argument, load_gold_sample, without_gold_metadata,
)
from evaluation.schemas.image_asset_evaluation import (
    ImageAssetEvaluationReport,
    ImageAssetGold,
)


def main(
    argv: list[str] | None = None,
    *,
    gold_set_path: Path | None = None,
) -> int:
    """读取人工 GT 与资产清单，计算指标并写出 JSON。"""
    arguments = _argument_parser().parse_args(argv)
    active_gold = gold_set_path or active_gold_path()
    try:
        _validate_paths(active_gold, arguments.assets, arguments.out)
        records = read_asset_manifest(arguments.assets)
    except (OSError, ValueError, ValidationError) as exc:
        return report_cli_error(exc, exit_code=2)
    _print_artifact_summary(inspect_asset_artifacts(records))
    try:
        sample = load_gold_sample(
            active_gold, "assets", arguments.sample_id,
        )
        gold = ImageAssetGold.model_validate(without_gold_metadata(sample))
        report = evaluate_image_assets(gold, arguments.assets, arguments.pdf_root)
        report_payload = report.model_dump(mode="json")
        if not arguments.score_only:
            review_dir = arguments.review_dir or arguments.out.with_suffix("").with_name(
                f"{arguments.out.stem}_review"
            )
            artifacts = generate_image_review_artifacts(
                gold, arguments.assets, review_dir, sample_id=arguments.sample_id, pdf_root=arguments.pdf_root,
            )
            report_payload["review_artifacts"] = {
                "index_path": str(artifacts.index_path),
                "template_path": str(artifacts.template_path),
                "comparison_count": artifacts.comparison_count,
            }
        write_json_report(arguments.out, report_payload)
    except (OSError, ValueError, ValidationError) as exc:
        print("Gold image F1=N/A", flush=True)
        return report_cli_error(exc, exit_code=2)
    _print_score_summary(report)
    print(f"report saved: {arguments.out}")
    return 0


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    add_sample_id_argument(parser)
    parser.add_argument("--assets", required=True, type=Path,
                        help="现有 assets.jsonl 或图片资产 manifest JSON")
    parser.add_argument("--pdf-root", type=Path, help="原始 PDF 所在目录，可选")
    parser.add_argument("--out", required=True, type=Path, help="评估报告 JSON 输出路径")
    review = parser.add_mutually_exclusive_group()
    review.add_argument("--score-only", action="store_true", help="Only write the score report")
    review.add_argument("--review-dir", type=Path,
                        help="左右对照 HTML、图片和人工裁决模板目录；默认与 --out 同目录")
    return parser


def _validate_paths(gold_set_path: Path, assets_path: Path, output_path: Path) -> None:
    missing = [path for path in (gold_set_path, assets_path) if not path.is_file()]
    if missing:
        raise FileNotFoundError("required input file not found: " + ", ".join(map(str, missing)))
    output_key = os.path.normcase(str(output_path.resolve()))
    input_keys = {
        os.path.normcase(str(path.resolve()))
        for path in (gold_set_path, assets_path)
    }
    if output_key in input_keys:
        raise ValueError("--out must not overwrite active Gold or --assets")


def _print_artifact_summary(summary: AssetArtifactSummary) -> None:
    record_count = summary.record_count
    display_count = _format_count(summary.display_declared_count)
    print(
        "ASSET self-check: "
        f"raw integrity={_format_count(summary.raw_integrity_count, record_count)}; "
        f"asset decodable={_format_count(summary.asset_decodable_count, record_count)}; "
        f"display decodable={_format_count(summary.display_decodable_count, summary.display_declared_count)}; "
        f"display declared={display_count}; issues={len(summary.issues)}"
    )
    for issue in summary.issues:
        print(f"ASSET issue: {issue}")


def _print_score_summary(report: ImageAssetEvaluationReport) -> None:
    print(
        "ASSET Gold score: "
        f"image F1={_format_ratio(report.image_metrics.f1.value)}; "
        f"TP/FP/FN={report.image_metrics.true_positive}/"
        f"{_format_count(report.image_metrics.false_positive)}/"
        f"{report.image_metrics.false_negative}; "
        f"AssetValidity={_format_ratio(report.asset_validity.value)}; "
        f"OriginalIntegrity={_format_ratio(report.original_integrity.value)}; "
        f"reviewed={report.reviewed}; report_status={report.status}"
    )


def _format_ratio(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.4f}"


def _format_count(numerator: int, denominator: int | None = None) -> str:
    if denominator is None:
        denominator = numerator
    return "N/A" if denominator == 0 else f"{numerator}/{denominator}"
