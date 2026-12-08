"""查看结构化切块的中文检查工具；不启动模型、数据库或解析器。

用法：python scripts/inspect_chunks.py --data-dir data --type table --limit 3
功能：统计正文/表格/图片三类 chunk，打印标题路径、页码、图片引用和文本预览。
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path


def main(argv=None) -> int:
    """读取已输出的 JSONL 并检查结构，发现问题时只报告不改数据。"""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data-dir", default="data", help="项目 data 目录")
    cli.add_argument("--type", choices=["all", "text", "table", "image"], default="all",
                     help="只查看某一类元素")
    cli.add_argument("--limit", type=int, default=4, help="最多显示多少个 chunk")
    cli.add_argument("--preview-chars", type=int, default=450, help="每块最多预览多少字符")
    args = cli.parse_args(argv)
    files = sorted((Path(args.data_dir) / "processed").glob("*_chunks.jsonl"))
    if not files:
        print("未找到 *_chunks.jsonl。请先运行 python scripts/build_chunks.py")
        return 1
    counts = Counter()
    shown = 0
    for file in files:
        with file.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                item = json.loads(line)
                meta = item.get("metadata", {})
                kind = meta.get("element_type", "unknown")
                counts[kind] += 1
                if args.type not in {"all", kind} or shown >= max(0, args.limit):
                    continue
                shown += 1
                print(f"\n【{shown}】类型：{kind}｜文档：{meta.get('doc_id')}｜页码：{meta.get('page_numbers')}")
                print("标题路径：" + " > ".join(meta.get("heading_path", [])))
                print(f"原始来源：block={len(meta.get('block_ids', []))}，"
                      f"cell={len(meta.get('cell_ids', []))}，figure={len(meta.get('figure_ids', []))}")
                if meta.get("image_paths"):
                    print("图片引用：" + "；".join(meta["image_paths"]))
                if meta.get("oversized_atomic"):
                    print("注意：整表超过 chunk_size，已完整保留，但需要关注嵌入模型截断。")
                content = item.get("page_content", "")
                print("文本预览：\n" + content[:max(0, args.preview_chars)])
    print("\n所有 chunk 统计：" + "、".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
