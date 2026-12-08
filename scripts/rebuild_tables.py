"""从已有布局 JSON 重建逻辑表格和单元格，不重新解析 PDF。
可先使用 --dry-run 核对影响；不会凭猜测强制合并不确定边界。

原有技术备注（保留供进一步查阅）：
Reconstruct logical cross-page tables/cells from an existing *_layout.json.

No PDF re-parse or GPU required. Rule-based uncertain boundaries
remain unmerged until explicitly resolved by a human.

Run: python scripts/rebuild_tables.py [--dry-run] [--data-dir data]
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qy_rag.parsing.table_assembly import rebuild_tables
from qy_rag.ingestion.paragraph_pipeline import rebuild_text_views
from qy_rag.ingestion.context_parts import build_text_parts
from qy_rag.schemas.document import DocumentRecord
from qy_rag.storage.json_store import save_record


def main(argv: list[str] | None = None) -> int:
    """遍历已解析布局并重建跨页表格；dry-run 时只报告，不写入修改。
    """
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data-dir", default="data")
    cli.add_argument("--dry-run", action="store_true")
    args = cli.parse_args(argv)
    root = Path(args.data_dir) / "interim"
    files = sorted(root.glob("*_layout.json"))
    if not files:
        print("No layouts found. First run: python scripts/parse_pdfs.py")
        return 1
    failures = 0
    for path in files:
        try:
            doc = DocumentRecord.model_validate_json(path.read_text(encoding="utf-8"))
            if not doc.layout_blocks:
                raise ValueError("layout has no blocks; re-parse with scripts/parse_pdfs.py")
            rebuild_tables(doc)
            rebuild_text_views(doc)
            build_text_parts(doc, max_tokens=700)
            to_review = [b for b in doc.table_boundaries if b.decision == "review" or
                         b.decision == "join" and b.row_decision == "review"]
            print(f"{path.name}: {len(doc.tables)} physical tables -> "
                  f"{len(doc.logical_tables)} logical tables; {len(to_review)} uncertain edges")
            if not args.dry_run:
                backup = root / "backups" / path.name
                backup.parent.mkdir(parents=True, exist_ok=True)
                if not backup.is_file():
                    shutil.copy2(path, backup)
                save_record(doc, path)
        except Exception as exc:
            failures += 1
            print(f"ERROR {path.name}: {type(exc).__name__}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
