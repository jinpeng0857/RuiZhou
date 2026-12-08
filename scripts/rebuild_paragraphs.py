"""从已有布局 JSON 重建段落、章节和分块视图。
更新前会备份，保持规则无法确认的边界为待复核。

原有技术备注（保留供进一步查阅）：
Reconstruct logical paragraphs/headings/text-parts from an existing *_layout.json, without re-parsing the PDF.

Run: python scripts/rebuild_paragraphs.py
Scans data/interim/*_layout.json (produced by scripts/parse_pdfs.py) and backs up each file before updating.
Deterministic rules only; ambiguous edges stay open for manual review.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from qy_rag.ingestion.context_parts import build_text_parts
from qy_rag.ingestion.paragraph_pipeline import rebuild_text_views
from qy_rag.parsing.table_assembly import rebuild_tables
from qy_rag.schemas.document import DocumentRecord
from qy_rag.storage.json_store import save_record


def main(argv: list[str] | None = None) -> int:
    """备份布局文件并重新计算段落及章节视图，支持批量处理。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--max-tokens", type=int, default=700,
                        help="conservative text-part size in characters")
    parser.add_argument("--dry-run", action="store_true", help="inspect without writing files")
    parser.add_argument("--no-cross-page-join", action="store_true")
    args = parser.parse_args(argv)
    if args.max_tokens < 10:
        parser.error("--max-tokens must be >= 10")
    paths = sorted((Path(args.data_dir) / "interim").glob("*_layout.json"))
    if not paths:
        print("No layouts found. Run python scripts/parse_pdfs.py first.")
        return 1
    failed = 0
    for path in paths:
        try:
            record = DocumentRecord.model_validate_json(path.read_text(encoding="utf-8"))
            if not record.layout_blocks:
                raise ValueError("layout has no blocks; re-parse with scripts/parse_pdfs.py")
            rebuild_tables(record)
            rebuild_text_views(record, join_cross_page=not args.no_cross_page_join)
            build_text_parts(record, max_tokens=args.max_tokens)
            pending = [b for b in record.paragraph_boundaries if b.decision == "review"]
            pending_table = [b for b in record.table_boundaries
                             if b.decision == "review" or
                             (b.decision == "join" and b.row_decision == "review")]
            print(f"{path.name}: {len(record.paragraphs)} paragraphs, "
                  f"{len(record.section_contents)} headings, "
                  f"{len(record.logical_tables)} logical tables, "
                  f"{len(record.text_parts)} parts, {len(pending)} paragraph reviews, "
                  f"{len(pending_table)} table/row reviews")
            if not args.dry_run:
                backup = Path(args.data_dir) / "interim" / "backups" / path.name
                backup.parent.mkdir(parents=True, exist_ok=True)
                if not backup.exists():
                    shutil.copy2(path, backup)
                save_record(record, path)
        except Exception as exc:
            failed += 1
            print(f"ERROR {path.name}: {type(exc).__name__}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
