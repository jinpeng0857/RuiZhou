"""清洗评估命令行：只读取输入文件并写独立 JSON 报告。"""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
import os
from pathlib import Path
import sys

from pydantic import ValidationError

from qy_rag.cli_support import report_cli_error, write_json_report
from evaluation.cleaning.adapter import adapt_document_elements
from evaluation.cleaning.evaluate import evaluate_cleaning
from evaluation.gold_set import (
    active_gold_path, add_sample_id_argument, load_gold_sample, without_gold_metadata,
)
from qy_rag.schemas.cleaning_evaluation import (
    CleaningEvaluationReport,
    CleaningGold,
    CleaningGoldItem,
)
from qy_rag.schemas.document import DocumentRecord


def main(
    argv: list[str] | None = None,
    *,
    gold_set_path: Path | None = None,
) -> int:
    """读取清洗前后布局和 Gold，计算并写出清洗评估报告。"""
    cli = _argument_parser()
    args = cli.parse_args(argv)
    active_gold = gold_set_path or active_gold_path()
    named_paths = {
        "active Gold": active_gold,
        "--input": args.input,
        "--output": args.output,
    }
    if not _inputs_exist(named_paths):
        return 2
    if _overwrites_input(args.out, named_paths.values()):
        print("ERROR: --out must not overwrite active Gold, --input, or --output", file=sys.stderr)
        return 2
    try:
        gold_sample = load_gold_sample(active_gold, "cleaning", args.sample_id)
        input_record = _read_document(args.input)
        report = evaluate_cleaning(
            _cleaning_gold(gold_sample, args.sample_id, input_record),
            input_record,
            _read_document(args.output),
        )
        write_json_report(args.out, report.model_dump(mode="json"))
    except (OSError, ValueError, ValidationError) as exc:
        return report_cli_error(exc, exit_code=2)
    _print_score_summary(report)
    return 0


def _argument_parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    add_sample_id_argument(cli)
    cli.add_argument("--input", required=True, type=Path, help="清洗前 DocumentRecord JSON")
    cli.add_argument("--output", required=True, type=Path, help="清洗后 DocumentRecord JSON")
    cli.add_argument("--out", required=True, type=Path, help="评估报告 JSON 输出路径")
    return cli


def _print_score_summary(report: CleaningEvaluationReport) -> None:
    deletion = report.deletion_metrics
    content = report.valid_content
    print(
        "CLEANING score: "
        f"deletion F1={_format_ratio(deletion.f1.value)}; "
        f"precision={_format_ratio(deletion.precision.value)}; "
        f"recall={_format_ratio(deletion.recall.value)}; "
        f"valid content preserved="
        f"{content.fully_preserved_count}/{content.denominator} "
        f"({_format_ratio(content.fully_preserved_rate.value)}); "
        f"report_status={report.status}"
    )


def _format_ratio(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.4f}"


def _inputs_exist(named_paths: dict[str, Path]) -> bool:
    missing_paths = [f"{option}: {path}" for option, path in named_paths.items() if not path.is_file()]
    for missing_path in missing_paths:
        print(f"ERROR: required input file not found: {missing_path}", file=sys.stderr)
    return not missing_paths


def _overwrites_input(output_path: Path, input_paths: Iterable[Path]) -> bool:
    output_key = os.path.normcase(str(output_path.resolve()))
    input_keys = {os.path.normcase(str(path.resolve())) for path in input_paths}
    return output_key in input_keys


def _cleaning_gold(
    sample: Mapping[str, object],
    sample_id: str,
    input_record: DocumentRecord,
) -> CleaningGold:
    if "items" in sample:
        payload = without_gold_metadata(sample)
        doc_id = payload.pop("doc_id", None)
        if doc_id is not None and doc_id != input_record.doc_id:
            raise ValueError(f"Cleaning Gold {sample_id!r} does not match input doc_id")
        return CleaningGold.model_validate(payload)
    if sample.get("coverage") != "complete over all listed layout blocks on this page":
        raise ValueError(f"清洗 Gold 样本 {sample_id!r} 没有支持的完整块范围标注")
    if sample.get("doc_id") != input_record.doc_id:
        raise ValueError(f"清洗 Gold 样本 {sample_id!r} 与输入布局 doc_id 不一致")
    items = _complete_scope_items(sample, sample_id, input_record)
    return CleaningGold(
        case_id=sample_id, reviewed=True, exhaustive=True, items=items,
    )


def _complete_scope_items(
    sample: Mapping[str, object],
    sample_id: str,
    input_record: DocumentRecord,
) -> list[CleaningGoldItem]:
    scope_ids, noise_ids, page_numbers = _complete_scope(sample, sample_id)
    sources = {element.source_id: element for element in adapt_document_elements(input_record)}
    missing_ids = [source_id for source_id in scope_ids if source_id not in sources]
    if missing_ids:
        raise ValueError(f"清洗 Gold 样本 {sample_id!r} 的来源块不在输入布局中: {missing_ids}")
    items = []
    for source_id in scope_ids:
        source = sources[source_id]
        if source.page_no not in page_numbers or not source.text.strip():
            raise ValueError(f"清洗 Gold 样本 {sample_id!r} 的来源块 {source_id!r} 页码或文本无效")
        action = "remove" if source_id in noise_ids else "keep"
        items.append(CleaningGoldItem(source_id=source_id, text=source.text, action=action))
    return items


def _complete_scope(
    sample: Mapping[str, object], sample_id: str,
) -> tuple[list[str], set[str], list[int]]:
    scope_ids = sample.get("scope_block_ids")
    noise_ids = sample.get("gold_noise_ids")
    page_numbers = sample.get("page_numbers")
    if not _is_string_list(scope_ids) or not scope_ids:
        raise ValueError(f"清洗 Gold 样本 {sample_id!r} 缺少 scope_block_ids")
    if not _is_string_list(noise_ids) or not set(noise_ids).issubset(scope_ids):
        raise ValueError(f"清洗 Gold 样本 {sample_id!r} 的 gold_noise_ids 无效")
    if not isinstance(page_numbers, list) or any(type(page) is not int or page < 1 for page in page_numbers):
        raise ValueError(f"清洗 Gold 样本 {sample_id!r} 的 page_numbers 无效")
    if not page_numbers or len(page_numbers) != len(set(page_numbers)):
        raise ValueError(f"清洗 Gold 样本 {sample_id!r} 的 page_numbers 必须唯一且非空")
    if len(scope_ids) != len(set(scope_ids)):
        raise ValueError(f"清洗 Gold 样本 {sample_id!r} 的 scope_block_ids 重复")
    return scope_ids, set(noise_ids), page_numbers


def _is_string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _read_document(path: Path) -> DocumentRecord:
    return DocumentRecord.model_validate_json(path.read_text(encoding="utf-8"))
