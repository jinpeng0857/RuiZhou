"""启动本地常驻 Embedding + Reranker 模型服务。"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from dotenv import load_dotenv
import uvicorn

load_dotenv()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qy_rag.serving.model_server import create_model_server_app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--embedding-model", default="models/bge-m3")
    parser.add_argument("--reranker-model", default="models/bge-reranker-v2-m3")
    parser.add_argument("--device", default="cuda")
    args = parser.parse_args(argv)

    app = create_model_server_app(
        embedding_model=args.embedding_model,
        reranker_model=args.reranker_model,
        device=args.device,
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
