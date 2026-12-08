"""导出同一发布代次内的图证据、原件与图文关系。"""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qy_rag.ingestion.figure_export import FigureExportPaths, export_figure_manifest
from qy_rag.schemas.evidence import EvidenceRelease


def main(argv: list[str] | None = None) -> int:
    """解析发布身份及输入输出参数，调用离线导出服务。"""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--doc-key", required=True, help="业务文档标识")
    cli.add_argument("--release-id", required=True, help="发布代次")
    cli.add_argument("--layout", required=True, type=Path, help="原始解析布局 JSON")
    cli.add_argument("--source-pdf", required=True, type=Path, help="源 PDF")
    cli.add_argument("--output-dir", required=True, type=Path, help="整份发布目录")
    cli.add_argument("--version-id", type=int, help="锚点导出使用的已登记源版本 ID")
    cli.add_argument("--source-base", type=Path, help="相对图片路径的基准目录，默认为布局所在目录")
    cli.add_argument("--relations", type=Path, help="明确核验的图文关系决定 JSON 数组")
    args = cli.parse_args(argv)
    try:
        release = EvidenceRelease(doc_key=args.doc_key, release_id=args.release_id, version_id=args.version_id)
        paths = FigureExportPaths(args.layout, args.source_pdf, args.output_dir, args.source_base, args.relations)
        export_figure_manifest(paths, release)
    except (OSError, ValueError) as exc:
        cli.error(type(exc).__name__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
