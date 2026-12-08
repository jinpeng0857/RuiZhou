"""单份 CAD 爆炸图云端 VLM 提取实测脚本（不修改数据库或现有解析缓存）。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qy_rag.parsing.vlm_cad_extractor import (
    extract_cad_page_with_vlm,
    format_extraction_markdown,
)


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("pdf_path", type=Path, help="目标 CAD 爆炸图 PDF 路径")
    cli.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    cli.add_argument("--max-side-px", type=int, default=2400, help="渲染最大边长像素（默认 2400）")
    cli.add_argument("--no-bom-crop", action="store_true", help="禁用右下角 BOM 区域放大裁剪")
    cli.add_argument("--output-json", type=Path, default=None, help="可选：保存结构化 JSON 结果路径")
    args = cli.parse_args(argv)

    result = extract_cad_page_with_vlm(
        args.pdf_path,
        page_no=args.page,
        max_side_px=args.max_side_px,
        include_bom_crops=not args.no_bom_crop,
    )
    print(f"Model: {result.model_id}")
    print(
        f"Tokens: prompt={result.prompt_tokens}, "
        f"completion={result.completion_tokens}, total={result.total_tokens}"
    )
    print(f"BOM rows: {len(result.extraction.bom_rows)}, notes: {len(result.extraction.notes)}, callouts: {len(result.extraction.callouts)}")
    print("\n" + format_extraction_markdown(result.extraction))

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(
            json.dumps(result.extraction.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\nSaved JSON to: {args.output_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
