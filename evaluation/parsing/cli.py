"""解析 PDF 评估输入、调用纯计算层并写出 JSON 报告。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from collections.abc import Mapping, Sequence

from pydantic import ValidationError

from qy_rag.cli_support import report_cli_error, write_json_report
from evaluation.gold_set import (
    active_gold_path, add_sample_id_argument, load_gold_sample, without_gold_metadata,
)
from evaluation.parsing.adapter import adapt_selected_prediction
from evaluation.parsing.evaluate import evaluate_parsing
from qy_rag.schemas.parsing_evaluation import (
    ParsingEvaluationInput,
    ParsingEvaluationReport,
    ParsingGold,
)


def main(
    argv: Sequence[str] | None = None,
    *,
    gold_set_path: Path | None = None,
) -> int:
    """从三个显式路径读取输入并写出单页 JSON 评估报告。"""
    arguments = _argument_parser().parse_args(argv)
    active_gold = gold_set_path or active_gold_path()
    try:
        _validate_distinct_paths(active_gold, arguments.prediction, arguments.out,
                                 arguments.candidate)
        gold_sample = load_gold_sample(
            active_gold, "parsing", arguments.sample_id,
        )
        gold = _parsing_gold(gold_sample, arguments.sample_id)
        prediction_payload = _read_json(arguments.prediction, "prediction")
        candidate_payload = (
            _read_json(arguments.candidate, "candidate")
            if arguments.candidate else None
        )
        prediction = adapt_selected_prediction(
            prediction_payload, candidate_payload, page_no=gold.page_no,
        )
        report = evaluate_parsing(
            ParsingEvaluationInput(gold=gold, prediction=prediction)
        )
        write_json_report(arguments.out, report.model_dump(mode="json"))
    except (OSError, ValidationError, ValueError) as exc:
        return report_cli_error(exc, exit_code=2)
    _print_score_summary(report)
    print(f"report saved: {arguments.out}")
    return 0


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="评估一页或一个区域的 PDF 解析结果")
    add_sample_id_argument(parser)
    parser.add_argument("--prediction", required=True, type=Path,
                        help="已保存的最终 data/interim/*_layout.json")
    parser.add_argument("--out", required=True, type=Path, help="JSON 报告输出路径")
    parser.add_argument("--candidate", type=Path,
                        help="可选 ODL JSON 或 MinerU MiddleJson 原始候选")
    return parser


def _print_score_summary(report: ParsingEvaluationReport) -> None:
    cer = report.cer.value
    cer_text = "N/A" if cer is None else f"{cer:.4f}"
    f1 = report.overall.f1.value
    f1_text = "N/A" if f1 is None else f"{f1:.4f}"
    counts = report.cer
    edit_counts = (
        f"S={counts.substitutions},D={counts.deletions},"
        f"I={counts.insertions},N={counts.reference_characters}"
    )
    print(
        f"PARSING score: CER={cer_text} ({edit_counts}); "
        f"overall element F1={f1_text}; errors={len(report.errors)}; "
        f"report_status={report.status}"
    )


def _parsing_gold(sample: Mapping[str, object], sample_id: str) -> ParsingGold:
    if "page_no" in sample:
        return ParsingGold.model_validate(_without_sample_id(sample))
    if sample.get("reference_scope") and sample.get("region_bbox") is not None:
        return ParsingGold(
            doc_id=sample["doc_id"], page_no=sample["page_number"],
            scope="region", exhaustive=False, reviewed=True,
            reference_text=sample["reference_text"], region_bbox=sample["region_bbox"],
        )
    if sample.get("reference_scope") is not None:
        raise ValueError(
            f"解析 Gold 样本 {sample_id!r} 是表格/区域标注，但没有区域 bbox，不能按整页评分"
        )
    if sample.get("annotation_method") != "visual transcription against the PDF page image":
        raise ValueError(f"解析 Gold 样本 {sample_id!r} 缺少可确认的人工标注方法")
    doc_id = sample.get("doc_id")
    page_no = sample.get("page_number")
    reference_text = sample.get("reference_text")
    if not isinstance(doc_id, str) or type(page_no) is not int:
        raise ValueError(f"解析 Gold 样本 {sample_id!r} 的 doc_id/page_number 类型无效")
    if not isinstance(reference_text, str) or not reference_text.strip():
        raise ValueError(f"解析 Gold 样本 {sample_id!r} 缺少 reference_text")
    return ParsingGold(
        doc_id=doc_id,
        page_no=page_no,
        scope="full_page",
        exhaustive=False,
        reviewed=True,
        reference_text=reference_text,
    )


def _without_sample_id(sample: Mapping[str, object]) -> dict[str, object]:
    return without_gold_metadata(sample)


def _read_json(path: Path, label: str) -> Mapping[str, object]:
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} JSON root must be an object: {path}")
    return payload


def _validate_distinct_paths(
    gold_set_path: Path,
    prediction_path: Path,
    output_path: Path,
    candidate_path: Path | None,
) -> None:
    input_paths = [gold_set_path.resolve(), prediction_path.resolve()]
    if candidate_path is not None:
        input_paths.append(candidate_path.resolve())
    if output_path.resolve() in input_paths:
        raise ValueError("--out must not overwrite active Gold, --prediction, or --candidate")
