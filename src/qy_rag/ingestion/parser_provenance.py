"""解析器来源保护：只允许当前支持的解析器生成的布局进入清洗与分块流程。

本模块只检查 JSON 中的 provenance 字段，不导入或运行任何解析模型。
清洗阶段与 LangChain 分块阶段使用同一套规则，避免前者放行后者报错。
"""
from __future__ import annotations
from pathlib import Path
from typing import Mapping

from qy_rag.ingestion.pdf_discovery import SUPPORTED_DOCUMENT_SUFFIXES
from qy_rag.storage.stage_cache import file_sha256

SUPPORTED_LAYOUT_PARSERS = frozenset({
    "opendataloader",
    "mineru",
    "opendataloader+mineru",
    "vlm",
    "opendataloader+vlm",
    "mineru+vlm",
    "opendataloader+mineru+vlm",
    "excel",
    "markdown",
})
SUPPORTED_SOURCE_SUFFIXES = SUPPORTED_DOCUMENT_SUFFIXES


def ensure_supported_parser(parser: str | None, *, source: str | Path = "") -> None:
    """拒绝不受支持的历史来源，并给出能够直接执行的修复命令。

    """
    if parser in SUPPORTED_LAYOUT_PARSERS:
        return
    name = str(source or "(未提供文件名)")
    got = repr(parser)
    raise ValueError(
        f"不支持的解析来源 parser={got}，文件：{name}。"
        "当前流程只接受 OpenDataLoader/MinerU 生成的布局。"
        "\n请从原 PDF 重新生成布局：python scripts/parse_pdfs.py"
        "\n然后运行：python scripts/clean_layouts.py"
        "\n最后运行：python scripts/build_chunks.py --require-cleaned"
        "\n不要只修改 JSON 的 parser 字段；这不会改变布局的真实来源。"
    )


def source_pdf_path(
    metadata: Mapping[str, object], data_dir: str | Path | None,
) -> Path | None:
    """从原始路径或数据根目录定位源 PDF。"""
    raw_path = metadata.get("source_pdf_path") or metadata.get("source_path") or metadata.get("source")
    if not isinstance(raw_path, str) or not raw_path:
        return None
    path = Path(raw_path).expanduser()
    candidates = [path]
    if data_dir is not None and not path.is_absolute():
        root = Path(data_dir)
        candidates = [root / path, root.parent / path]
    resolved_paths = {candidate.resolve() for candidate in candidates
                      if candidate.suffix.lower() in SUPPORTED_SOURCE_SUFFIXES and candidate.is_file()}
    if len(resolved_paths) > 1:
        raise ValueError(f"Ambiguous source PDF path: {raw_path!r}")
    return next(iter(resolved_paths), None)
