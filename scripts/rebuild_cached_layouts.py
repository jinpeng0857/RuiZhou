"""复用已保存的原始解析缓存，重新执行标准化、选页与逻辑表格构建。
适合修改符号映射、单元格提取和跨页合并规则后快速验证；不会再次启动 Java / MinerU。


"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qy_rag.ingestion.pdf_discovery import discover_pdfs
from qy_rag.parsing.engines import EngineRun
from qy_rag.parsing.normalize import ParserError, _digest
from qy_rag.parsing.router import PageRouter


class CachedEngine:
    """只读取 parser_runs 中已有的原始解析缓存，模拟引擎的 run 接口。
    """
    def __init__(self, kind: str, data_dir: str | Path):
        """设置当前模拟引擎类型和数据目录，不启动任何解析进程。
        """
        self.kind = kind
        self.data_dir = Path(data_dir)

    def run(self, pdf: str | Path, workspace: str | Path) -> EngineRun:
        """按 PDF 摘要寻找对应缓存并返回 EngineRun；缺少或重复文件时明确报错。
        """
        root = self.data_dir / "parser_runs" / _digest(Path(pdf))
        if self.kind == "opendataloader":
            paths = sorted((root / "opendataloader").glob("*.json"))
            if len(paths) != 1:
                raise ParserError(f"Expected exactly one cached OpenDataLoader JSON in {root}")
            raw = paths[0]
            archive = None
        else:
            paths = []
            for path in sorted((root / "mineru" / "unpacked").rglob("*.json")):
                try:
                    if json.loads(path.read_text(encoding="utf-8")).get("schema") == "docvortex.middle":
                        paths.append(path)
                except (OSError, ValueError, UnicodeError):
                    continue
            if len(paths) != 1:
                raise ParserError(f"Expected exactly one cached MinerU MiddleJson in {root}")
            raw = paths[0]
            archive = next(iter(sorted((root / "mineru").glob("*.zip"))), None)
        payload = json.loads(raw.read_text(encoding="utf-8"))
        return EngineRun(self.kind, ["cached", self.kind, str(raw)], payload, raw, archive)


def main(argv: list[str] | None = None) -> int:
    """枚举已有原始缓存的 PDF，重新标准化结果并写回布局/运行日志。
    """
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data-dir", default="data")
    cli.add_argument("--allow-odl-only", action="store_true",
                     help="allow degradation if selected pages have no cached MinerU output")
    cli.add_argument("--no-geometry-check", action="store_true")
    cli.add_argument("--no-cross-page-join", action="store_true")
    args = cli.parse_args(argv)
    router = PageRouter(
        data_dir=args.data_dir,
        check_pdf_geometry=not args.no_geometry_check,
        join_cross_page_tables=not args.no_cross_page_join,
        allow_mineru_failure=args.allow_odl_only,
        odl_engine=CachedEngine("opendataloader", args.data_dir),
        mineru_engine=CachedEngine("mineru", args.data_dir),
    )
    failures = 0
    for pdf in discover_pdfs(args.data_dir):
        try:
            result = router.parse(pdf)
            print(f"{pdf.name}: {result.parser}; upgraded pages={result.escalated_pages}; "
                  f"layout={result.layout_path}")
        except Exception as exc:  # noqa: BLE001 - isolate each PDF and continue the batch
            failures += 1
            print(f"ERROR {pdf.name}: {type(exc).__name__}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
