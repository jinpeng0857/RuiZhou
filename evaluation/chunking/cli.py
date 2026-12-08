"""分块评估器的 JSON/JSONL 输入与命令行入口。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TypeAlias

from pydantic import ValidationError

from qy_rag.cli_support import report_cli_error
from evaluation.chunking.artifact_diagnostics import (
    ChunkArtifactSummary,
    inspect_chunk_artifacts,
)
from evaluation.chunking.evaluate import evaluate_chunking
from evaluation.gold_set import (
    active_gold_path, add_sample_id_argument, load_gold_sample, without_gold_metadata,
)
from evaluation.schemas.chunk_evaluation import (
    ChunkEvaluationReport,
    ChunkGold,
    ChunkPrediction,
)


JsonRecord: TypeAlias = dict[str, object]



def _read_prediction_records(path: Path) -> list[JsonRecord]:
    text = path.read_text(encoding="utf-8-sig")
    return _parse_jsonl(text, path) if path.suffix.casefold() == ".jsonl" else _parse_json(text, path)


def _adapt_prediction_records(
    raw_records: list[JsonRecord], gold: ChunkGold,
) -> list[ChunkPrediction]:
    scoped_records = [record for record in raw_records if _matches_gold_scope(record, gold)]
    return [_prediction_from_record(record, index + 1) for index, record in enumerate(scoped_records)]


def _matches_gold_scope(record: JsonRecord, gold: ChunkGold) -> bool:
    metadata = record.get("metadata", {})
    if not isinstance(metadata, dict):
        return True
    if gold.doc_id and isinstance(metadata.get("doc_id"), str):
        if metadata["doc_id"] != gold.doc_id:
            return False
    page_numbers = metadata.get("page_numbers")
    if not gold.page_numbers or not isinstance(page_numbers, list) or not page_numbers:
        return True
    if any(not isinstance(page, int) or isinstance(page, bool) for page in page_numbers):
        return True
    return bool(set(gold.page_numbers).intersection(page_numbers))


def _parse_json(text: str, path: Path) -> list[JsonRecord]:
    payload = json.loads(text)
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict) and isinstance(payload.get("chunks"), list):
        records = payload["chunks"]
    else:
        raise ValueError(f"预测文件必须是 chunk 数组或包含 chunks 数组的对象：{path}")
    if any(not isinstance(record, dict) for record in records):
        raise ValueError(f"预测文件中的每条 chunk 记录必须是对象：{path}")
    return records


def _parse_jsonl(text: str, path: Path) -> list[JsonRecord]:
    records = []
    for line_number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        record = _parse_jsonl_record(line, line_number, path)
        records.append(record)
    return records


def _parse_jsonl_record(line: str, line_number: int, path: Path) -> JsonRecord:
    try:
        record = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ValueError(f"预测 JSONL 第 {line_number} 行格式错误：{path}") from exc
    if not isinstance(record, dict):
        raise ValueError(f"预测 JSONL 第 {line_number} 行必须是对象：{path}")
    return record


def _prediction_from_record(record: JsonRecord, line_number: int) -> ChunkPrediction:
    metadata = record.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError(f"预测第 {line_number} 条记录的 metadata 必须是对象")
    values = {
        "chunk_id": record.get("chunk_id") or metadata.get("chunk_id"),
        "source_unit_ids": _source_unit_ids(record, metadata),
        "source_spans": record.get("source_spans", metadata.get("source_spans", [])),
        "block_ids": record.get("block_ids", metadata.get("block_ids", [])),
    }
    try:
        return ChunkPrediction.model_validate(values)
    except ValidationError as exc:
        raise ValueError(f"预测第 {line_number} 条记录字段无效：{exc}") from exc


def _source_unit_ids(record: JsonRecord, metadata: dict[str, object]) -> object:
    explicit_ids = record.get("source_unit_ids") or metadata.get("source_unit_ids", [])
    if explicit_ids:
        return explicit_ids
    cell_ids = metadata.get("cell_ids", [])
    if not isinstance(cell_ids, list):
        return cell_ids
    if cell_ids:
        return _table_cell_source_ids(cell_ids, metadata)
    block_ids = record.get("block_ids", metadata.get("block_ids", []))
    if block_ids:
        return []
    return metadata.get("figure_ids", [])


def _table_cell_source_ids(
    cell_ids: list[object], metadata: dict[str, object],
) -> list[object]:
    part_index = metadata.get("table_part_index")
    header_rows = metadata.get("header_row_indices")
    provenance = metadata.get("cell_provenance")
    if (metadata.get("element_type") != "table"
            or not isinstance(part_index, int) or isinstance(part_index, bool)
            or part_index <= 1 or not isinstance(header_rows, list)
            or not isinstance(provenance, list)):
        return cell_ids
    repeated_header_ids = {
        source_id
        for cell in provenance
        if isinstance(cell, dict) and cell.get("row_index") in header_rows
        for source_id in _source_cell_ids(cell)
    }
    return [cell_id for cell_id in cell_ids if cell_id not in repeated_header_ids]


def _source_cell_ids(provenance: dict[str, object]) -> list[object]:
    source_ids = provenance.get("source_cell_ids", [])
    return source_ids if isinstance(source_ids, list) else []


def _load_gold_sample(path: Path, sample_id: str) -> ChunkGold:
    try:
        sample = load_gold_sample(path, "chunking", sample_id)
        if "units" not in sample or "boundaries" not in sample:
            raise ValueError(
                f"分块 Gold 样本 {sample_id!r} 只有 unit labels 和边界索引，"
                "缺少逐单元文本及 source element/source span 映射，无法可靠评分"
            )
        payload = without_gold_metadata(sample)
        return ChunkGold.model_validate(payload)
    except ValidationError as exc:
        raise ValueError(f"分块 Gold 样本 {sample_id!r} 格式或复核状态无效：{exc}") from exc


def main(
    argv: list[str] | None = None,
    *,
    gold_set_path: Path | None = None,
) -> int:
    """读取 GT 与 chunk 文件，写出 JSON 评估报告。"""
    parser = argparse.ArgumentParser(description=__doc__)
    add_sample_id_argument(parser)
    parser.add_argument("--prediction", required=True, type=Path, help="chunk JSON 或 JSONL")
    parser.add_argument("--out", required=True, type=Path, help="输出 JSON 报告路径")
    args = parser.parse_args(argv)
    active_gold = gold_set_path or active_gold_path()
    try:
        _validate_output_path(args.out, active_gold, args.prediction)
        raw_records = _read_prediction_records(args.prediction)
        _print_artifact_summary(inspect_chunk_artifacts(raw_records))
        try:
            gold = _load_gold_sample(active_gold, args.sample_id)
        except (OSError, ValueError) as exc:
            print("Gold boundary F1=N/A; content coverage=N/A", flush=True)
            return report_cli_error(exc, exit_code=2)
        predictions = _adapt_prediction_records(raw_records, gold)
        report = evaluate_chunking(gold, predictions)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        return report_cli_error(exc, exit_code=2)
    _print_score_summary(report)
    print(f"report saved: {args.out}")
    return 0 if report.status == "ok" else 2


def _print_artifact_summary(summary: ChunkArtifactSummary) -> None:
    print(
        "CHUNK self-check: "
        f"non-empty={_format_count(summary.nonempty_content_count, summary.chunk_count)}; "
        f"unique IDs={_format_count(summary.unique_chunk_id_count, summary.chunk_count)}; "
        f"source anchor fields={_format_count(summary.anchor_field_count, summary.chunk_count)}; "
        f"doc/page={_format_count(summary.document_page_count, summary.chunk_count)}; "
        f"duplicate IDs={len(summary.duplicate_chunk_ids)}; "
        f"missing anchors={summary.missing_anchor_count}",
        flush=True,
    )
    if summary.duplicate_chunk_ids:
        print(f"CHUNK duplicate IDs: {', '.join(summary.duplicate_chunk_ids)}")


def _print_score_summary(report: ChunkEvaluationReport) -> None:
    metrics = report.boundary_metrics
    boundary_f1 = "N/A" if metrics is None or metrics.f1 is None else f"{metrics.f1:.4f}"
    coverage = "N/A" if report.content_coverage is None else f"{report.content_coverage:.4f}"
    print(
        f"CHUNK Gold score: boundary F1={boundary_f1}; "
        f"content coverage={coverage}; report_status={report.status}"
    )


def _format_count(numerator: int, denominator: int) -> str:
    return "N/A" if denominator == 0 else f"{numerator}/{denominator}"


def _validate_output_path(
    output_path: Path,
    gold_set_path: Path,
    prediction_path: Path,
) -> None:
    input_paths = {gold_set_path.resolve(), prediction_path.resolve()}
    if output_path.resolve() in input_paths:
        raise ValueError("--out must not overwrite active Gold or --prediction")


if __name__ == "__main__":
    raise SystemExit(main())
