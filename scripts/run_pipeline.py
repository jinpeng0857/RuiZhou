"""总调度脚本：通过 --stage 选择解析、清洗、切块、索引或全部阶段。
各阶段仍分别调用已有入口，不暗中联网。

原有技术备注（保留供进一步查阅）：
Single entrypoint for selected local pipeline stages (no hidden model calls).

--stage clean: repeat headers/footers, mojibake, whitespace, parser reading order.
--stage parse: OpenDataLoader local triage -> optional full-PDF MinerU.
--stage chunks: LangChain Documents + source headings + recursive tail split.
--stage index: local BGE-M3 + Qdrant; requires both installed/started.
--stage all: parse -> clean -> chunks -> index.
"""
from __future__ import annotations
import argparse
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qy_rag.cli_support import add_pipeline_config_argument
from qy_rag.storage.database_config import get_database_url
from scripts.image_enhancement_cli import (
    add_image_enhancement_arguments, image_enhancement_cli_args,
    image_enhancement_settings_from_args,
)


def main(argv: list[str] | None = None) -> int:
    """按照 --stage 选择并调用相关阶段；all 时依次执行完整流水线。
    """
    args_parser = argparse.ArgumentParser(description=__doc__)
    args_parser.add_argument("--stage", choices=["parse", "clean", "chunks", "index", "all"], default="parse")
    args_parser.add_argument("--data-dir", default="data")
    add_pipeline_config_argument(args_parser)
    args_parser.add_argument("--embedding-model", default="models/bge-m3")
    args_parser.add_argument("--device", default="cpu")
    args_parser.add_argument("--qdrant-url", default="http://localhost:6333")
    args_parser.add_argument("--database-url", default=get_database_url())
    args_parser.add_argument("--collection", default="qy_rag_chunks_v1")
    args_parser.add_argument("--business-version", default=None)
    add_image_enhancement_arguments(args_parser)
    args = args_parser.parse_args(argv)
    try:
        enhancement_settings = image_enhancement_settings_from_args(args)
    except ValueError as exc:
        args_parser.error(type(exc).__name__)

    from scripts.parse_pdfs import main as parse_main
    from scripts.clean_layouts import main as clean_main
    from scripts.build_chunks import main as chunk_main
    from scripts.index_chunks import main as index_main
    def database_args(values: list[str]) -> list[str]:
        if args.database_url:
            values.extend(["--database-url", args.database_url])
        if args.business_version:
            values.extend(["--business-version", args.business_version])
        return values

    chunk_args = ["--data-dir", args.data_dir, "--embedding-model", args.embedding_model,
                  "--collection", args.collection]
    chunk_args.extend(image_enhancement_cli_args(enhancement_settings))
    layout_args = ["--data-dir", args.data_dir, "--config", str(args.config)]

    actions = {
        "clean": lambda: clean_main(database_args(layout_args.copy())),
        "parse": lambda: parse_main(database_args(layout_args.copy())),
        "chunks": lambda: chunk_main(database_args(chunk_args)),
        "index": lambda: index_main(database_args(["--data-dir", args.data_dir,
                                      "--embedding-model", args.embedding_model,
                                      "--device", args.device, "--qdrant-url", args.qdrant_url,
                                      "--collection", args.collection])),
    }
    stages = ["parse", "clean", "chunks", "index"] if args.stage == "all" else [args.stage]
    for stage in stages:
        print(f"\n=== {stage.upper()} ===", flush=True)
        rc = actions[stage]()
        if rc != 0:
            print(f"Stopped after failing stage: {stage}")
            return rc
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
