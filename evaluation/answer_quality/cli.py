"""问答答案评分和真实 BGE-M3 检索基线的命令行编排。"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import sys
import traceback

from pydantic import ValidationError

from qy_rag.cli_support import report_cli_error, write_json_report
from evaluation.answer_quality.evaluate import evaluate_answers
from evaluation.run_metadata import collect_repro_metadata, guard_baseline_overwrite
from evaluation.schemas.answer_quality_evaluation import (
    AnswerPredictionSet,
    AnswerQualityGold,
    RetrievalBaselineReport,
    RetrievalRunSettings,
    RatioMetric,
)
from qy_rag.schemas.retrieval import DEFAULT_TOP_K, RetrievalParameters
from qy_rag.retrieval.active_releases import load_active_index_scopes
from qy_rag.storage.database_config import get_database_url

_DEFAULT_GOLD = Path("data/evaluation/answer_quality/answer_set.json")
_DEFAULT_FREEZE = Path("data/evaluation/answer_quality/FREEZE.md")


def evaluate_answers_main(argv: list[str] | None = None) -> int:
    """读取模型答案和裁判标签，写出答案质量评分 JSON。"""
    parser = _answer_parser()
    arguments = parser.parse_args(argv)
    try:
        _validate_paths([arguments.gold, arguments.predictions, arguments.freeze], arguments.out)
        gold = _load_frozen_gold(arguments.gold, arguments.freeze)
        predictions = AnswerPredictionSet.model_validate_json(
            arguments.predictions.read_text(encoding="utf-8"),
        )
        active_release_ids = None
        if arguments.data_dir and arguments.data_dir.is_dir():
            try:
                active_release_ids = load_active_index_scopes(
                    arguments.data_dir, database_url=arguments.database_url,
                    collection=arguments.collection,
                )
            except (OSError, ValueError):
                active_release_ids = None
        report = evaluate_answers(
            gold, predictions, arguments.gold,
            data_dir=arguments.data_dir,
            active_release_ids=active_release_ids,
        )
        guard_baseline_overwrite(arguments.out)
        payload = report.model_dump(mode="json")
        payload["repro"] = collect_repro_metadata()
        write_json_report(arguments.out, payload)
    except (OSError, ValueError, ValidationError) as exc:
        return report_cli_error(exc, exit_code=2)
    print(f"answer evaluation report saved: {arguments.out}")
    return 0


def retrieval_baseline_main(argv: list[str] | None = None, *, production_runner=None) -> int:
    """用本地 BGE-M3 查询 Qdrant，并写出 Gold 来源页评分。"""
    arguments = _retrieval_parser().parse_args(argv)
    try:
        report = _run_retrieval(arguments, production_runner=production_runner)
    except (OSError, ValueError, ValidationError, ImportError, RuntimeError) as exc:
        traceback.print_exception(exc, file=sys.stderr)
        return report_cli_error(exc, exit_code=2)
    _print_retrieval_result(arguments.out, report)
    return 0


def _run_retrieval(arguments: argparse.Namespace, *, production_runner=None) -> RetrievalBaselineReport:
    _validate_paths([arguments.gold, arguments.freeze], arguments.out)
    gold = _load_frozen_gold(arguments.gold, arguments.freeze)
    settings = RetrievalRunSettings(
        model_path=arguments.embedding_model,
        qdrant_url=arguments.qdrant_url,
        collection=arguments.collection,
        device=arguments.device,
        top_k=arguments.top_k,
        retrieval_mode=arguments.mode,
        data_dir=arguments.data_dir,
        database_url=arguments.database_url,
    )
    active_release_ids = load_active_index_scopes(
        arguments.data_dir, database_url=arguments.database_url,
        collection=arguments.collection,
    )
    if production_runner is None:
        raise ValueError("retrieval evaluation requires the unified retrieval runner")
    report = production_runner(
        gold, arguments.gold, settings, active_release_ids=active_release_ids)
    write_json_report(arguments.out, report.model_dump(mode="json"))
    return report


def _print_retrieval_result(arguments_out: Path, report: RetrievalBaselineReport) -> None:
    summary = report.summary
    print(f"retrieval report saved: {arguments_out}")
    print(f"benchmark: {report.benchmark_id} v{report.benchmark_version}")
    print(
        f"model: {report.metadata.model_name}; mode: {report.metadata.retrieval_mode}; "
        f"collection: {report.metadata.collection}; top-k={report.metadata.top_k}; "
        f"images=all-bound; device={report.metadata.device}"
    )
    print(
        f"active index: points={report.metadata.active_point_count}; "
        f"PDF releases={report.metadata.active_release_count}; "
        f"release-set sha256={report.metadata.active_release_sha256}"
    )
    print(
        f"counts: questions={summary.evaluated_questions}; "
        f"Gold anchors={summary.gold_anchor_count}; "
        f"matched={summary.matched_anchor_count}; "
        f"retrieved={summary.retrieved_anchor_count}"
    )
    metrics = (
        (f"Gold page Hit@{report.metadata.top_k}", summary.citation_anchor_hit_rate_at_k),
        ("Anchor precision (micro)", summary.anchor_precision_micro),
        ("Anchor recall (micro)", summary.anchor_recall_micro),
        ("Anchor F1 (micro)", summary.anchor_f1_micro),
        ("Anchor precision (macro)", summary.anchor_precision_macro),
        ("Anchor recall (macro)", summary.anchor_recall_macro),
        (f"MRR@{report.metadata.top_k}", summary.mean_reciprocal_rank_at_k),
        ("Expected image asset hit rate", summary.image_asset_hit_rate),
        *(
            [("Whole-page image hit rate", summary.whole_page_image_hit_rate)]
            if summary.whole_page_image_hit_rate is not None else []
        ),
        *(
            [("Image asset precision", summary.image_asset_precision)]
            if summary.image_asset_precision is not None else []
        ),
    )
    print("summary metrics:")
    for name, metric in metrics:
        print(f"  {name}: {_format_metric(metric)}")
    print("per-question metrics (matched/Gold, retrieved, Hit, precision, recall, RR):")
    for question in report.questions:
        print(
            f"  {question.question_id}: {question.matched_anchor_count}/"
            f"{question.gold_anchor_count}, {question.retrieved_anchor_count}, "
            f"{int(question.hit_at_k)}, {_format_metric(question.anchor_precision)}, "
            f"{_format_metric(question.anchor_recall)}, {question.reciprocal_rank:.4f}"
        )
    _print_anchor_differences(report)


def _print_anchor_differences(report: RetrievalBaselineReport) -> None:
    print(f"false negatives: {len(report.false_negatives)}")
    for issue in report.false_negatives:
        print(f"  FN {issue.question_id}: Gold {issue.doc_id}:{issue.page_no}")
    print(f"false positives: {len(report.false_positives)}")
    for issue in report.false_positives:
        print(f"  FP {issue.question_id}: retrieved {issue.doc_id}:{issue.page_no}")


def _format_metric(metric: RatioMetric) -> str:
    numerator = _format_count(metric.numerator)
    denominator = _format_count(metric.denominator)
    if metric.value is None:
        return f"{metric.status} ({numerator}/{denominator})"
    return f"{metric.value:.4f} ({numerator}/{denominator})"


def _format_count(value: float | None) -> str:
    if value is None:
        return "n/a"
    if value.is_integer():
        return str(int(value))
    return f"{value:.4f}"


def _answer_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", type=Path, default=_DEFAULT_GOLD)
    parser.add_argument("--freeze", type=Path, default=_DEFAULT_FREEZE)
    parser.add_argument("--predictions", type=Path, required=True,
                        help="模型答案及逐事实/逐主张裁判标签 JSON")
    parser.add_argument("--out", type=Path, required=True, help="评分报告 JSON")
    parser.add_argument("--data-dir", type=Path, default=Path("data"),
                        help="read assets.jsonl for pymupdf_page whole-page equivalence")
    parser.add_argument("--database-url", default=get_database_url(),
                        help="read active PDF releases from PostgreSQL")
    parser.add_argument("--collection", default="qy_rag_chunks_v1")
    return parser


def _retrieval_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", type=Path, default=_DEFAULT_GOLD)
    parser.add_argument("--freeze", type=Path, default=_DEFAULT_FREEZE)
    parser.add_argument("--embedding-model", type=Path, default=Path("models/bge-m3"))
    parser.add_argument("--qdrant-url", default="http://localhost:6333")
    parser.add_argument("--collection", default="qy_rag_chunks_v1")
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--top-k", type=_parse_top_k_argument, default=DEFAULT_TOP_K)
    parser.add_argument("--data-dir", type=Path, default=Path("data"),
                        help="read interim page images to identify pixel-identical source pages")
    parser.add_argument("--database-url", default=get_database_url(),
                        help="read active PDF releases from PostgreSQL")
    parser.add_argument("--mode", choices=("dense", "hybrid"), default="hybrid")
    parser.add_argument("--out", type=Path, required=True, help="检索评分报告 JSON")
    return parser


def _parse_top_k_argument(value: str) -> int:
    try:
        return RetrievalParameters(top_k=int(value)).top_k
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid top_k: {exc}") from exc


def _load_frozen_gold(gold_path: Path, freeze_path: Path) -> AnswerQualityGold:
    gold = AnswerQualityGold.model_validate_json(gold_path.read_text(encoding="utf-8"))
    digest = hashlib.sha256(gold_path.read_bytes()).hexdigest()
    freeze_text = freeze_path.read_text(encoding="utf-8")
    file_pattern = re.escape(gold_path.name)
    match = re.search(
        rf"\|\s*`{file_pattern}`\s*\|\s*`([0-9a-f]{{64}})`",
        freeze_text,
    )
    if not match or match.group(1) != digest:
        raise ValueError(f"Gold SHA-256 does not match freeze record: {gold_path}")
    return gold


def _validate_paths(input_paths: list[Path], output_path: Path) -> None:
    missing = [path for path in input_paths if not path.is_file()]
    if missing:
        raise FileNotFoundError("required input file not found: " + ", ".join(map(str, missing)))
    output_key = os.path.normcase(str(output_path.resolve()))
    input_keys = {os.path.normcase(str(path.resolve())) for path in input_paths}
    if output_key in input_keys:
        raise ValueError("--out must not overwrite an input file")
