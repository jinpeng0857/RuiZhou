"""生成全库图片资产报告与人工复核包。"""
import argparse
from collections import Counter
import html
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from evaluation.assets.evaluate import evaluate_image_assets
from evaluation.assets.review_artifacts import generate_image_review_artifacts
from evaluation.gold_set import active_gold_path, list_gold_samples, without_gold_metadata
from evaluation.schemas.image_asset_evaluation import ImageAssetGold


def main() -> None:
    """读取活动候选 Gold，生成逐文档评估和全库汇总。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--out-dir", type=Path, help="复核包输出目录")
    args = parser.parse_args()
    project_root = args.data_dir.resolve().parent
    evaluation_dir = args.data_dir / "evaluation"
    gold_path = active_gold_path(project_root)
    samples = list_gold_samples(gold_path, "assets")
    output_dir = args.out_dir or evaluation_dir / "image_assets_full_library_review"
    documents = []
    for sample in samples:
        gold = ImageAssetGold.model_validate(without_gold_metadata(sample))
        manifest = args.data_dir / "assets" / gold.doc_id / "assets.jsonl"
        if not manifest.is_file():
            manifest = None
        artifacts = generate_image_review_artifacts(
            gold, manifest, output_dir / gold.doc_id,
            sample_id=sample["sample_id"], pdf_root=args.data_dir,
        )
        report = evaluate_image_assets(gold, manifest, args.data_dir) if manifest else None
        documents.append({
            "doc_id": gold.doc_id, "sample_id": sample["sample_id"],
            "source_pdf_path": gold.source_pdf_path, "scope_pages": gold.scope_pages,
            "gold_image_count": len(gold.images), "has_asset_manifest": manifest is not None,
            "comparison_count": artifacts.comparison_count,
            "review_index": artifacts.index_path.relative_to(output_dir).as_posix(),
            "report": report.model_dump(mode="json") if report else None,
        })
    reports = [doc["report"] for doc in documents if doc["report"] is not None]
    checks = [check for report in reports for check in report["record_checks"]]
    summary = {
        "documents": len(documents),
        "physical_pages": sum(len(doc["scope_pages"] or []) for doc in documents),
        "gold_images": sum(doc["gold_image_count"] for doc in documents),
        "asset_records": len(checks),
        "integrity_issues": dict(Counter(code for check in checks for code in check["issue_codes"])),
    }
    summary.update(_summarize_image_metrics(reports))
    for field in ("true_positive", "false_positive", "false_negative", "unaligned"):
        counts = [report["image_metrics"][field] for report in reports]
        summary[field] = None if any(count is None for count in counts) else sum(counts)
    for group in ("table_image_passes", "exploded_view_passes"):
        totals = Counter()
        for report in reports:
            totals.update({key: value for key, value in report[group].items() if key != "group"})
        summary[group] = dict(totals)
    (output_dir / "report.json").write_text(
        json.dumps({"summary": summary, "documents": documents}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    links = "\n".join(
        f'<li><a href="{html.escape(doc["review_index"], quote=True)}">'
        f'{html.escape(doc["source_pdf_path"] or doc["doc_id"])}</a></li>'
        for doc in documents
    )
    (output_dir / "index.html").write_text(
        f'<!doctype html><meta charset="utf-8"><title>图片资产复核</title>'
        f'<h1>图片资产复核</h1><p><a href="report.json">全库报告</a></p><ul>{links}</ul>',
        encoding="utf-8",
    )


def _summarize_image_metrics(reports: list[dict]) -> dict:
    """按完整活动 Gold 样本汇总微平均图片提取指标。"""
    counts = {field: [report["image_metrics"].get(field) for report in reports]
              for field in ("true_positive", "false_positive", "false_negative")}
    statuses = [report["image_metrics"]["f1"].get("status") for report in reports]
    if not reports:
        status = "no_denominator"
    elif any(not report.get("reviewed") for report in reports):
        status = "unreviewed_gold"
    elif any(not report.get("exhaustive") for report in reports):
        status = "incomplete_gold"
    elif any(value not in {"available", "no_denominator"} for value in statuses):
        status = next(value for value in statuses if value not in {"available", "no_denominator"})
    elif any(value is None for values in counts.values() for value in values):
        status = "incomplete_metrics"
    else:
        status = "available"

    true_positive = sum(counts["true_positive"]) if reports else 0
    false_positive = sum(counts["false_positive"]) if reports else 0
    false_negative = sum(counts["false_negative"]) if reports else 0
    precision = _ratio(true_positive, true_positive + false_positive, status)
    recall = _ratio(true_positive, true_positive + false_negative, status)
    f1 = _ratio(2 * true_positive, 2 * true_positive + false_positive + false_negative,
                status)
    return {
        "formal_metrics_available": f1["status"] in {"available", "no_denominator"}
        and f1["denominator"] > 0,
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }


def _ratio(numerator: int, denominator: int, status: str) -> dict:
    if status != "available":
        return {"status": status, "numerator": None, "denominator": None, "value": None}
    if denominator == 0:
        return {"status": "no_denominator", "numerator": 0, "denominator": 0, "value": None}
    return {"status": "available", "numerator": numerator,
            "denominator": denominator, "value": numerator / denominator}


if __name__ == "__main__":
    main()
