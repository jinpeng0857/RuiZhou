"""从清洗布局生成结构化检索块：标题层级、完整逻辑行分组和图文引用。
不重复解析 PDF；使用 LangChain Document 表示检索文档，按来源区间切分正文，表格子块按完整数据行分组。

原有技术备注（保留供进一步查阅）：
Create LangChain parent/child documents from selected OpenDataLoader/MinerU JSON (no PDF rerun).
"""
from __future__ import annotations
import argparse
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qy_rag.cli_support import report_cli_error
from scripts.image_enhancement_cli import (
    add_image_enhancement_arguments, image_enhancement_settings_from_args,
)
from qy_rag.ingestion.pipeline import run_ingestion
from qy_rag.storage.database_config import get_database_url


def main(argv: list[str] | None = None) -> int:
    """从解析 JSON 构建父子文档，保存为后续索引可读取的 JSONL。
    """
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data-dir", default="data")
    cli.add_argument("--embedding-model", default="models/bge-m3")
    cli.add_argument("--chunk-size", type=int, default=500)
    cli.add_argument("--overlap", type=int, default=0)
    cli.add_argument("--database-url", default=get_database_url(),
                     help="track document versions, chunk runs, and index tasks in PostgreSQL")
    cli.add_argument("--doc-id", action="append", default=None,
                     help="limit chunk generation and stale cleanup to this doc_id; may repeat")
    cli.add_argument("--collection", default="qy_rag_chunks_v1",
                     help="Qdrant collection queued for subsequent indexing")
    cli.add_argument("--business-version", default=None,
                     help="business-facing version label for this source document")
    cli.add_argument("--require-cleaned", action="store_true",
                     help="禁止对未清洗或过期的 interim 结果直接构建索引")
    add_image_enhancement_arguments(cli)
    args = cli.parse_args(argv)
    try:
        enhancement_settings = image_enhancement_settings_from_args(args)
        result = run_ingestion(data_dir=args.data_dir, model_path=args.embedding_model,
                               chunk_size=args.chunk_size, chunk_overlap=args.overlap,
                               require_cleaned=args.require_cleaned,
                               doc_ids=set(args.doc_id) if args.doc_id else None,
                               enhancement_settings=enhancement_settings,
                               database_url=args.database_url, collection=args.collection,
                               business_version=args.business_version)
    except (ImportError, FileNotFoundError, ValueError, RuntimeError) as exc:
        print("状态：failed", file=sys.stderr)
        return report_cli_error(exc, exit_code=1)
    print(f"状态：{result['status']}；完成：{result['documents']} 份布局 → "
          f"{result['parents']} 个父块，{result['chunks']} 个子块")
    print(f"分块后清洗：移除完全重复块 {result['duplicate_chunks_removed']} 个，"
          f"识别重复物理页组 {result.get('duplicate_page_groups', 0)} 组，"
          f"绑定图文关系 {result['linked_image_text']} 组，"
          f"JSON 校验 {result['json_validated']} 个对象")
    if result.get("asset_failures") or result.get("binding_failures"):
        print(f"资产失败：落盘 {result['asset_failures']}，引用绑定 {result['binding_failures']}；"
              "可运行 python scripts/index_chunks.py --retry-failed 重试。")
    for failure in result["document_asset_failures"]:
        page_no = failure.get("page_no")
        scope = f"第 {page_no} 页" if page_no is not None else "文档级"
        print(f"资产失败：doc_id={failure['doc_id']}，{scope}，{failure['failure_reason']}")
    if result.get("oversized_tables", 0):
        print(f"提醒：{result['oversized_tables']} 个表格检索块仍超过指定 chunk_size，"
              "按完整数据行分组保留，并标记 oversized_atomic。"
              "向量模型仍可能存在上下文窗口限制。")
    return 0 if result["status"] == "succeeded" else 1

if __name__ == "__main__":
    raise SystemExit(main())
