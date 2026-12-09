"""导出待优先核验的 Top N 高频机型 draft Wiki 清单（只读）。"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

import yaml

from qy_rag.retrieval.model_matching import (
    ModelMatchTier,
    classify_document_tier,
    extract_model_specs,
)


_WORK_ORDER_COUNT_RE = re.compile(r"有效工单\s*(\d+)\s*条")
_FAULT_HEADING_RE = re.compile(r"^###\s+.+", re.MULTILINE)


@dataclass
class DraftWikiPriority:
    """单条 draft Wiki 的优先级评估结果。"""

    wiki_file: str
    wiki_id: str
    models: list[str]
    work_order_count: int
    fault_section_count: int
    matched_manual_count: int
    priority_score: int


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    meta = yaml.safe_load(parts[1]) or {}
    return (meta if isinstance(meta, dict) else {}), parts[2]


def _load_active_manual_titles(data_dir: Path) -> list[tuple[str, str]]:
    db_path = data_dir / "processed" / "ingestion_state.sqlite3"
    if not db_path.is_file():
        return []
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        rows = conn.execute(
            "SELECT DISTINCT doc_id, json_extract(metadata_json, '$.title') FROM chunks"
        ).fetchall()
    return [(str(doc_id), str(title or "")) for doc_id, title in rows]


def _count_matching_manuals(models: list[str], manuals: list[tuple[str, str]]) -> int:
    specs = extract_model_specs(" ".join(models))
    if not specs:
        return 0
    matched: set[str] = set()
    for doc_id, title in manuals:
        doc_specs = extract_model_specs(title)
        if not doc_specs:
            continue
        for spec in specs:
            if classify_document_tier(spec, doc_specs) <= ModelMatchTier.T2_SERIES_COMPAT:
                matched.add(doc_id)
                break
    return len(matched)


def export_top_draft_wikis(data_dir: Path, *, top_n: int = 20) -> list[DraftWikiPriority]:
    """按工单频次与活跃手册覆盖度导出 Top N 待核验 draft Wiki。"""
    wiki_dir = data_dir / "source_documents" / "wiki"
    if not wiki_dir.is_dir():
        return []
    manuals = _load_active_manual_titles(data_dir)
    results: list[DraftWikiPriority] = []
    for path in sorted(wiki_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        meta, body = _parse_frontmatter(text)
        if str(meta.get("status", "")).strip().lower() != "draft":
            continue
        raw_models = meta.get("models") or []
        models = [str(m).strip() for m in (raw_models if isinstance(raw_models, list) else [raw_models]) if str(m).strip()]
        wo_match = _WORK_ORDER_COUNT_RE.search(body)
        wo_count = int(wo_match.group(1)) if wo_match else 0
        fault_count = len(_FAULT_HEADING_RE.findall(body))
        manual_count = _count_matching_manuals(models, manuals)
        # 综合分：工单频次为主，叠加手册覆盖度与故障条目数
        score = wo_count * 10 + manual_count * 25 + fault_count * 2
        results.append(DraftWikiPriority(
            wiki_file=path.name,
            wiki_id=str(meta.get("wiki_id") or path.stem),
            models=models,
            work_order_count=wo_count,
            fault_section_count=fault_count,
            matched_manual_count=manual_count,
            priority_score=score,
        ))
    results.sort(key=lambda item: (item.priority_score, item.work_order_count, item.wiki_file), reverse=True)
    return results[:top_n]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出待优先核验的 Top N 高频机型 draft Wiki 清单")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--top", type=int, default=20, help="导出前 N 条（默认 20）")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    items = export_top_draft_wikis(args.data_dir, top_n=args.top)
    if args.as_json:
        print(json.dumps([asdict(i) for i in items], ensure_ascii=False, indent=2))
    else:
        print(f"待核验 draft Wiki Top {len(items)}（按工单频次 + 手册覆盖度排序）：")
        for idx, item in enumerate(items, 1):
            models_str = ", ".join(item.models) or "(未标注)"
            print(
                f"  {idx:2d}. {item.wiki_file} | 机型: {models_str} | "
                f"工单: {item.work_order_count} | 故障项: {item.fault_section_count} | "
                f"匹配手册: {item.matched_manual_count} | 优先分: {item.priority_score}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
