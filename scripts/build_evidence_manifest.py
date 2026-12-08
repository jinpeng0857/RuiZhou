"""从原始布局和源 PDF 导出离线证据锚点。"""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qy_rag.ingestion.evidence_manifest import write_evidence_manifest
from qy_rag.schemas.evidence import EvidenceRelease


def main(argv: list[str] | None = None) -> int:
    """校验登记参数并运行证据导出，遇到无效输入时返回非零退出码。"""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--doc-key", required=True, help="资料清单登记的文档标识")
    cli.add_argument("--release-id", required=True, help="本次发布代次")
    cli.add_argument("--layout", required=True, type=Path, help="原始解析布局 JSON")
    cli.add_argument("--source-pdf", required=True, type=Path, help="相应的原始 PDF")
    cli.add_argument("--output-dir", required=True, type=Path, help="旁路文件的输出目录")
    cli.add_argument("--business-version", help="业务版本标签")
    cli.add_argument("--version-id", type=int, help="已登记的源版本 ID")
    cli.add_argument("--applicable-model", action="append", default=[], help="适用型号，可重复传入")
    args = cli.parse_args(argv)

    try:
        release = EvidenceRelease(
            doc_key=args.doc_key, release_id=args.release_id, version_id=args.version_id,
            business_version=args.business_version, applicable_models=args.applicable_model,
        )
        write_evidence_manifest(args.layout, args.source_pdf, args.output_dir, release)
    except (OSError, ValueError) as exc:
        cli.error(type(exc).__name__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
