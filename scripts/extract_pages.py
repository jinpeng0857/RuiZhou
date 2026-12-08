"""从 PDF 导出逐页图像与基础文字。
主要用于快速检查图片、标注及解析前的页面资产准备。

原有技术备注（保留供进一步查阅）：
Automatically export text and page PNGs for PDFs in data/source_documents/.
"""
import argparse
from pathlib import Path
import sys

# Allow running from a source checkout without requiring `pip install -e .`.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qy_rag.ingestion.pdf_discovery import resolve_pdf_inputs
from qy_rag.parsing.pymupdf_pages import extract_pdf_pages
from qy_rag.storage.json_store import save_record


def main(argv: list[str] | None = None) -> int:
    """解析输入 PDF 路径，并依次导出页面素材与基础记录。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", nargs="?", default=None,
                        help="optional single PDF; omit to scan source_documents/ automatically")
    parser.add_argument("--data-dir", default="data", help="data root containing source_documents/ and outputs")
    args = parser.parse_args(argv)

    try:
        pdf_paths = resolve_pdf_inputs(args.pdf, args.data_dir)
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        parser.error(type(exc).__name__)
    if not pdf_paths:
        print(f"No PDFs found in {Path(args.data_dir) / 'source_documents'}/. Put PDF files there and rerun.")
        return 1

    failures = 0
    for number, pdf_path in enumerate(pdf_paths, 1):
        print(f"[{number}/{len(pdf_paths)}] Extracting: {pdf_path.name}", flush=True)
        try:
            doc = extract_pdf_pages(pdf_path, data_dir=args.data_dir)
            output = save_record(doc, Path(args.data_dir) / "processed" / f"{doc.doc_id}.json")
            print(f"Saved {len(doc.pages)} pages: {output.name}")
        except Exception as exc:
            failures += 1
            print(f"ERROR: {type(exc).__name__}", flush=True)
    print(f"Completed: {len(pdf_paths) - failures} succeeded, {failures} failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
