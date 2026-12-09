"""针对指定机型，只读检索已入库的爆炸图/电路图资产与表格行，生成候选关联草稿（严禁编造图号/物料号）。"""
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


_DIAGRAM_CODE_RE = re.compile(r"(?<!\d)(\d+\.\d+\.\d+\.\d+)(?!\d)")
_DIAGRAM_HINT_RE = re.compile(r"(爆炸图|电路图|装配图|原理图|接线图|组件)")


@dataclass
class DiagramCandidate:
    """已入库资产中提取的真实图件候选（未提取到的字段留空，不编造）。"""

    diagram_code: str
    diagram_type: str
    title: str
    doc_id: str
    page_no: int
    asset_ref: str
    match_tier: str


@dataclass
class PartRowCandidate:
    """已入库手册表格中提取的原文候选行（供人工核对标号与物料号）。"""

    doc_id: str
    title: str
    page_no: int
    excerpt: str


def _infer_diagram_type(title: str) -> str:
    if "电路" in title or "接线" in title or "原理" in title:
        return "circuit"
    if "爆炸" in title:
        return "exploded_view"
    return "assembly"


def _load_matching_manuals(data_dir: Path, model_text: str) -> list[tuple[str, str, ModelMatchTier]]:
    specs = extract_model_specs(model_text)
    if not specs:
        return []
    db_path = data_dir / "processed" / "ingestion_state.sqlite3"
    if not db_path.is_file():
        return []
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        rows = conn.execute(
            "SELECT DISTINCT doc_id, json_extract(metadata_json, '$.title') FROM chunks"
        ).fetchall()
    matched: list[tuple[str, str, ModelMatchTier]] = []
    for doc_id, title in rows:
        title_str = str(title or "")
        doc_specs = extract_model_specs(title_str)
        if not doc_specs:
            continue
        best_tier = min(classify_document_tier(spec, doc_specs) for spec in specs)
        if best_tier <= ModelMatchTier.T2_SERIES_COMPAT:
            matched.append((str(doc_id), title_str, best_tier))
    matched.sort(key=lambda item: (item[2], item[1]))
    return matched


def _collect_diagram_candidates(
    data_dir: Path,
    manuals: list[tuple[str, str, ModelMatchTier]],
) -> list[DiagramCandidate]:
    candidates: list[DiagramCandidate] = []
    seen: set[tuple[str, int, str]] = set()
    for doc_id, title, tier in manuals:
        if not _DIAGRAM_HINT_RE.search(title):
            continue
        manifest = data_dir / "assets" / doc_id / "assets.jsonl"
        if not manifest.is_file():
            continue
        code_match = _DIAGRAM_CODE_RE.search(title)
        diagram_code = code_match.group(1) if code_match else ""
        diagram_type = _infer_diagram_type(title)
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            asset_ref = str(item.get("asset_ref") or "").strip()
            page_no = int(item.get("page_no") or 1)
            if not asset_ref or not (data_dir / asset_ref).is_file():
                continue
            key = (doc_id, page_no, asset_ref)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(DiagramCandidate(
                diagram_code=diagram_code,
                diagram_type=diagram_type,
                title=title,
                doc_id=doc_id,
                page_no=page_no,
                asset_ref=asset_ref,
                match_tier=tier.name,
            ))
    return candidates


def _collect_part_table_candidates(
    data_dir: Path,
    manuals: list[tuple[str, str, ModelMatchTier]],
    *,
    limit: int = 20,
) -> list[PartRowCandidate]:
    db_path = data_dir / "processed" / "ingestion_state.sqlite3"
    if not db_path.is_file() or not manuals:
        return []
    title_by_doc = {doc_id: title for doc_id, title, _ in manuals}
    placeholders = ",".join("?" for _ in manuals)
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        rows = conn.execute(
            f"SELECT doc_id, content, metadata_json FROM chunks "
            f"WHERE doc_id IN ({placeholders}) AND json_extract(metadata_json, '$.element_type') = 'table' "
            f"LIMIT ?",
            [*title_by_doc.keys(), limit],
        ).fetchall()
    out: list[PartRowCandidate] = []
    for doc_id, content, meta_json in rows:
        meta = json.loads(meta_json)
        pages = meta.get("page_numbers") or [1]
        excerpt = " ".join(str(content or "").split())[:160]
        out.append(PartRowCandidate(
            doc_id=str(doc_id),
            title=title_by_doc.get(str(doc_id), ""),
            page_no=int(pages[0]),
            excerpt=excerpt,
        ))
    return out


def suggest_wiki_links(data_dir: Path, model_text: str) -> dict[str, Any]:
    """生成指定机型的候选图件与表格行（纯只读）。"""
    manuals = _load_matching_manuals(data_dir, model_text)
    diagrams = _collect_diagram_candidates(data_dir, manuals)
    parts = _collect_part_table_candidates(data_dir, manuals)
    return {
        "target_model": model_text,
        "matched_manuals": [
            {"doc_id": d, "title": t, "match_tier": tier.name} for d, t, tier in manuals
        ],
        "candidate_linked_diagrams": [asdict(item) for item in diagrams],
        "candidate_part_rows": [asdict(item) for item in parts],
    }


def _format_markdown_draft(result: dict[str, Any]) -> str:
    lines = [
        f"# 候选图件与配件关联草稿（{result['target_model']}）",
        "",
        "> 仅包含从已入库资产与表格中真实提取的候选信息，请人工核对勾选后写入 Wiki。",
        "",
        "## 候选 `linked_diagrams`（可直接复制到 Frontmatter 并删去不需要项）",
        "",
        "```yaml",
        yaml.safe_dump(
            {"linked_diagrams": result["candidate_linked_diagrams"]},
            allow_unicode=True,
            sort_keys=False,
        ).rstrip(),
        "```",
        "",
        "## 候选表格原文摘录（供人工核对标号与物料编码，未做任何猜测）",
        "",
    ]
    if not result["candidate_part_rows"]:
        lines.append("- （当前匹配手册中无表格 chunk）")
    else:
        for row in result["candidate_part_rows"]:
            lines.append(f"- `{row['doc_id']}#P{row['page_no']}` ({row['title']}): {row['excerpt']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="为指定机型提取已入库爆炸图/电路图与零件表候选")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--model", required=True, help="目标机型，如 RZCRT-2516EF")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--output", type=Path, default=None, help="可选：写入独立候选草稿文件")
    args = parser.parse_args(argv)

    result = suggest_wiki_links(args.data_dir, args.model)
    rendered = (
        json.dumps(result, ensure_ascii=False, indent=2)
        if args.as_json
        else _format_markdown_draft(result)
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
        print(f"已写入候选草稿: {args.output}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
