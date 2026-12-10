"""数据清洗入口：已解析布局 → 去重/去噪 + 字段归一 → cleaned JSON。

示例：
    python scripts/clean_layouts.py

不会重新调用 Java / MinerU，不会覆盖 data/interim 的原始结构。
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from contextlib import nullcontext
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qy_rag.cli_support import (
    add_pipeline_config_argument, config_mapping, load_pipeline_config, report_cli_error,
)
from qy_rag.ingestion.layout_cleaning import (
    CleaningOptions, ReviewedTableCellCorrection, clean_layout_record,
)
from qy_rag.schemas.document import DocumentRecord
from qy_rag.storage.json_store import save_record
from qy_rag.storage.database_config import get_database_url
from qy_rag.ingestion.parser_provenance import ensure_supported_parser, file_sha256
from qy_rag.storage.stage_cache import stage_fingerprint


def _clean_one_layout(layout: Path, *, data_dir: str, out_dir: Path,
                      options: CleaningOptions, business_version: str | None,
                      state) -> None:
    original = DocumentRecord.model_validate_json(layout.read_text(encoding="utf-8"))
    source = Path(original.source_path).expanduser()
    if not source.is_file():
        source = (Path(data_dir).parent / source).resolve()
    if not source.is_file():
        source = layout
    source_pdf = source if source.suffix.lower() == ".pdf" and source.is_file() else None
    inputs = [layout] + ([source_pdf] if source_pdf else [])
    fingerprint = stage_fingerprint(inputs, {"options": asdict(options)})
    out = out_dir / layout.name
    report_path = out_dir / f"{original.doc_id}_clean_report.json"
    run_context = (state.stage_run(
        original.doc_id, "clean", source_path=str(source.resolve()),
        source_sha256=file_sha256(source), business_version=business_version,
        config={"header_ratio": options.header_ratio,
                "footer_ratio": options.footer_ratio,
                "repeat_fraction": options.repeat_fraction,
                "min_repeat_pages": options.min_repeat_pages,
                "join_cross_page_paragraphs": options.join_cross_page_paragraphs})
        if state else nullcontext(None))
    with run_context as run_id:
        cleaned, report = clean_layout_record(
            original, options=options, source_layout=str(layout), source_pdf=source_pdf)
        report.source_layout_sha256 = file_sha256(layout)
        report.config_sha256 = fingerprint
        save_record(cleaned, out)
        report.cleaned_layout_sha256 = file_sha256(out)
        report_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        if state:
            state.record_artifact(run_id, original.doc_id, "clean", "cleaned_layout",
                                  out, data_dir=data_dir, source_paths=[layout])
            state.record_artifact(run_id, original.doc_id, "clean", "clean_report",
                                  report_path, data_dir=data_dir, source_paths=[out])
        print(f"{layout.name}: 删除页边块 {len(report.removed_blocks)} 个；"
          f"重复正文待复核 {len(report.review_candidates)} 个；"
              f"异常待复核 {len(report.anomalies)} 处；"
              f"阅读顺序保留解析器原序\n"
              f"  clean={out}\n  audit={report_path}")


def main(argv: list[str] | None = None) -> int:
    """批量处理 data/interim/*.json，清洗与报告逐份独立保存。"""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data-dir", default="data")
    add_pipeline_config_argument(cli)
    cli.add_argument("--no-cross-page-join", action="store_true",
                     help="仅关闭本阶段段落跨页接续，不影响之前的表格逻辑视图")
    cli.add_argument("--database-url", default=get_database_url(),
                     help="record document version and cleaning artifacts in PostgreSQL")
    cli.add_argument("--business-version", default=None,
                     help="business-facing version label for source documents")
    cli.add_argument("--fail-on-review-required", action="store_true",
                     help="解析清单标记为 REVIEW_REQUIRED 时阻断清洗并返回非零退出码")
    args = cli.parse_args(argv)
    try:
        config = load_pipeline_config(args.config)
    except ValueError as exc:
        return report_cli_error(exc, exit_code=1)
    try:
        options = _cleaning_options(
            config, join_paragraphs=not args.no_cross_page_join, config_path=args.config,
        )
    except (TypeError, ValueError) as exc:
        return report_cli_error(exc, exit_code=1)
    return _clean_layouts(args, options)


def _load_corrections_file(raw_path: object, config_path: Path | None) -> list[dict]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("manual_table_cell_corrections_file must be a non-empty relative path")
    candidate = Path(raw_path)
    if candidate.is_absolute():
        raise ValueError("manual_table_cell_corrections_file must be relative to the config directory")
    base_dir = (config_path.resolve().parent if config_path else Path("config").resolve())
    target = (base_dir / candidate).resolve()
    if not target.is_relative_to(base_dir) or not target.is_file():
        raise ValueError(f"Reviewed table cell corrections file is invalid or missing: {raw_path}")
    loaded = load_pipeline_config(target)
    entries = loaded.get("manual_table_cell_corrections", [])
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ValueError("manual_table_cell_corrections must be a list")
    return entries


def _cleaning_options(
    config: dict, *, join_paragraphs: bool, config_path: Path | None = None,
) -> CleaningOptions:
    choices = config_mapping(config.get("cleaning"), "cleaning")
    raw_corrections: list[dict] = []
    if "manual_table_cell_corrections_file" in choices and choices["manual_table_cell_corrections_file"] is not None:
        raw_corrections.extend(
            _load_corrections_file(choices["manual_table_cell_corrections_file"], config_path)
        )
    inline = choices.get("manual_table_cell_corrections", [])
    if inline is not None:
        if not isinstance(inline, list):
            raise ValueError("manual_table_cell_corrections must be a list")
        raw_corrections.extend(inline)
    table_cell_corrections = [
        ReviewedTableCellCorrection(**correction) for correction in raw_corrections
    ]
    return CleaningOptions(
        header_ratio=float(choices.get("header_ratio", 0.13)),
        footer_ratio=float(choices.get("footer_ratio", 0.13)),
        repeat_fraction=float(choices.get("repeat_fraction", 0.60)),
        min_repeat_pages=int(choices.get("min_repeat_pages", 2)),
        max_furniture_chars=int(choices.get("max_furniture_chars", 100)),
        max_repeat_x_drift=float(choices.get("max_repeat_x_drift", 0.10)),
        max_repeat_y_drift=float(choices.get("max_repeat_y_drift", 0.04)),
        join_cross_page_paragraphs=join_paragraphs,
        manual_table_cell_corrections=table_cell_corrections,
    )


def _clean_layouts(args: argparse.Namespace, options: CleaningOptions) -> int:
    source_dir = Path(args.data_dir) / "interim"
    layouts = sorted(source_dir.glob("*_layout.json"))
    if not layouts:
        print("ERROR: 未找到布局文件", file=sys.stderr)
        return 1
    # 先检查所有 interim 的解析来源，避免来源错误时只写出部分清洗结果。
    invalid = []
    review_required_docs = []
    for layout in layouts:
        try:
            raw = json.loads(layout.read_text(encoding="utf-8"))
            ensure_supported_parser(raw.get("parser"), source=layout)
            doc_id = raw.get("doc_id")
            if isinstance(doc_id, str) and doc_id:
                manifest_path = Path(args.data_dir) / "parser_runs" / doc_id / "manifest.json"
                if manifest_path.is_file():
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if manifest.get("status") == "REVIEW_REQUIRED":
                        review_required_docs.append(doc_id)
        except (OSError, ValueError, TypeError) as exc:
            invalid.append(type(exc).__name__)
    if invalid:
        for problem in invalid:
            print(f"ERROR: {problem}", file=sys.stderr)
        return 1
    if review_required_docs:
        print(
            f"WARNING: {len(review_required_docs)} 份文档的解析清单标记为 REVIEW_REQUIRED："
            f"{', '.join(review_required_docs)}",
            file=sys.stderr,
        )
        if getattr(args, "fail_on_review_required", False):
            print("ERROR: 已启用 --fail-on-review-required，阻断清洗。", file=sys.stderr)
            return 1
    out_dir = Path(args.data_dir) / "cleaned"
    out_dir.mkdir(parents=True, exist_ok=True)
    state = None
    if args.database_url:
        try:
            from qy_rag.storage.postgres import PostgresIngestionStateStore
            state = PostgresIngestionStateStore(args.database_url)
        except (ImportError, RuntimeError) as exc:
            print(f"ERROR: {type(exc).__name__}", file=sys.stderr)
            return 1
    failures = 0
    try:
        for layout in layouts:
            try:
                _clean_one_layout(layout, data_dir=args.data_dir, out_dir=out_dir,
                                  options=options, business_version=args.business_version,
                                  state=state)
            except Exception as exc:  # noqa: BLE001 - isolate each source document and record failure
                if not state and not isinstance(exc, (OSError, ValueError, RuntimeError, ImportError)):
                    raise
                failures += 1
                print(f"ERROR: {type(exc).__name__}", file=sys.stderr)
    finally:
        if state:
            state.close()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
