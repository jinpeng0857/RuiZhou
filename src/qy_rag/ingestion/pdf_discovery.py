"""输入 PDF 发现工具。
支持指定单个 PDF，也支持扫描 data/source_documents/ 中的 PDF。

原有技术备注（保留供进一步查阅）：
Find input PDFs in the data root's source_documents directory.

Only top-level files are considered so generated assets (data/assets/*) are
never mistaken for new source documents. Matching is case-insensitive.
"""

from pathlib import Path

from qy_rag.parsing.markdown_parser import MARKDOWN_SUFFIXES, is_verified_markdown


SUPPORTED_DOCUMENT_SUFFIXES = frozenset({
    ".pdf", ".xlsx", ".xls", ".docx", ".doc", ".md",
    ".png", ".jpg", ".jpeg", ".svg", ".bmp", ".webp", ".tif", ".tiff",
})


def discover_documents(
    data_dir: str | Path = "data",
    *,
    suffixes: frozenset[str] = SUPPORTED_DOCUMENT_SUFFIXES,
) -> list[Path]:
    """枚举 source_documents 当前层及 wiki/ 子目录支持的源文档并稳定排序（Markdown 仅允许 status: verified）。"""
    directory = Path(data_dir).expanduser()
    if not directory.exists():
        raise FileNotFoundError(f"Document input directory does not exist: {directory}")
    if not directory.is_dir():
        raise NotADirectoryError(f"Document input path is not a directory: {directory}")
    source_root = directory / "source_documents"
    candidates = [
        p for p in source_root.glob("*")
        if p.is_file()
        and p.suffix.lower() in suffixes
        and (p.suffix.lower() not in MARKDOWN_SUFFIXES or is_verified_markdown(p))
    ]
    wiki_dir = source_root / "wiki"
    if wiki_dir.is_dir() and (suffixes & MARKDOWN_SUFFIXES):
        candidates.extend(
            p for p in wiki_dir.glob("*")
            if p.is_file()
            and p.suffix.lower() in MARKDOWN_SUFFIXES
            and is_verified_markdown(p)
        )
    return sorted(candidates, key=lambda p: (p.name.casefold(), p.name))


def discover_pdfs(data_dir: str | Path = "data") -> list[Path]:
    """只枚举 source_documents 当前层的 PDF 并稳定排序，避免误扫描缓存。
    
    原有技术备注（保留供进一步查阅）：
    Return PDF files inside *data_dir*/source_documents, sorted by filename.
    
        Args:
            data_dir: The data root containing source_documents and generated artifacts.
    
        Raises:
            NotADirectoryError: The supplied path exists but is not a directory.
            FileNotFoundError: The input directory doesn't exist.
        
    """
    return discover_documents(data_dir, suffixes=frozenset({".pdf"}))


def resolve_pdf_inputs(pdf: str | Path | None, data_dir: str | Path) -> list[Path]:
    """有明确 PDF 路径时处理单文件；否则调用 discover_pdfs 批量发现。
    
    原有技术备注（保留供进一步查阅）：
    Use an explicitly provided PDF, or discover all PDFs in *data_dir*.
    """
    if pdf is None:
        return discover_pdfs(data_dir)
    path = Path(pdf).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path}")
    if path.suffix.lower() != ".pdf":
        raise ValueError(f"Expected a PDF file: {path}")
    return [path]
