"""命令行检索入口：使用 LangGraph + Qdrant 返回已索引的证据窗口。
运行前须完成切块、向量化与索引。"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from qy_rag.schemas.retrieval import DEFAULT_TOP_K, RetrievalParameters
from qy_rag.storage.database_config import get_database_url
from qy_rag.storage.index_access import index_access


def main(argv=None) -> int:
    """解析提问命令行参数，连接向量库和 LangGraph 并输出有来源的检索结果。
    """
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("question", nargs="+", help="query, e.g. '板层怎么设置'")
    cli.add_argument("--data-dir", default="data")
    cli.add_argument("--embedding-model", default="models/bge-m3")
    cli.add_argument("--qdrant-url", default=os.getenv("QDRANT_URL", "http://localhost:6333"))
    cli.add_argument("--collection", default="qy_rag_chunks_v1")
    cli.add_argument("--database-url", default=get_database_url(),
                     help="load active PDF releases from PostgreSQL")
    cli.add_argument("--device", default="cpu")
    cli.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    args = cli.parse_args(argv)
    try:
        retrieval_parameters = RetrievalParameters(top_k=args.top_k)
    except ValueError as exc:
        cli.error(f"Invalid retrieval parameters: {exc}")
    try:
        from qy_rag.retrieval.qdrant_store import QdrantChunkStore
        from qy_rag.retrieval.retriever import make_retriever
        from qy_rag.agent.graph import build_retrieval_graph, citations_for_windows
        store = QdrantChunkStore(embedding_path=args.embedding_model, collection=args.collection,
                                 url=args.qdrant_url, device=args.device, hybrid=True,
                                 api_key=os.getenv("QDRANT_API_KEY") or None)
        with index_access(args.data_dir, args.collection, args.database_url):
            retriever = make_retriever(store.connect(), parent_store_path=None,
                                       k=retrieval_parameters.top_k, data_dir=args.data_dir,
                                       database_url=args.database_url)
            result = build_retrieval_graph(retriever).invoke({"question": " ".join(args.question)})
        windows = result["evidence_windows"]
        print("检索到的证据窗口（此命令只检索，不生成答案）：")
        for rank, window in enumerate(windows, start=1):
            print(f"\n[{rank}] {window.page_content}")
            if window.metadata.get("images"):
                print("关联图片：" + json.dumps(window.metadata["images"], ensure_ascii=False, indent=2))
        print("\n来源：" + json.dumps(citations_for_windows(windows), ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"ASK ERROR: {type(exc).__name__}")
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
