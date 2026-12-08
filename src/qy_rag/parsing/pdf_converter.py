"""多格式文档转 PDF 转换器：统一将 Word（.docx/.doc）与图片（.png/.jpg/.svg 等）转为 PDF 后复用主解析管线。"""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import pymupdf
from PIL import Image

from qy_rag.parsing.router import PageRouter, ParseResult
from qy_rag.storage.stage_cache import file_sha256

WORD_SUFFIXES = frozenset({".docx", ".doc"})
VECTOR_IMAGE_SUFFIXES = frozenset({".svg"})
RASTER_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"})
IMAGE_SUFFIXES = VECTOR_IMAGE_SUFFIXES | RASTER_IMAGE_SUFFIXES
CONVERTIBLE_TO_PDF_SUFFIXES = WORD_SUFFIXES | IMAGE_SUFFIXES


def _convert_word_with_soffice(source: Path, target: Path, *, soffice: str, timeout: int) -> Path:
    with tempfile.TemporaryDirectory() as tmp_dir:
        proc = subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", tmp_dir, str(source)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        converted = Path(tmp_dir) / f"{source.stem}.pdf"
        if proc.returncode != 0 or not converted.is_file():
            raise RuntimeError(f"LibreOffice 转换 Word 失败（returncode={proc.returncode}）：{source.name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(converted), str(target))
    return target


def _convert_word_with_com(source: Path, target: Path) -> Path:
    import win32com.client  # type: ignore[import-untyped]

    target.parent.mkdir(parents=True, exist_ok=True)
    word = win32com.client.DispatchEx("Word.Application")
    word.Visible = False
    word.DisplayAlerts = 0
    doc = None
    try:
        doc = word.Documents.Open(str(source), ReadOnly=True)
        doc.ExportAsFixedFormat(str(target), 17)
    finally:
        if doc is not None:
            try:
                doc.Close(False)
            except Exception:  # noqa: BLE001 - WPS COM may auto-exit during teardown
                pass
        try:
            word.Quit()
        except Exception:  # noqa: BLE001 - WPS COM auto-exits after closing last document
            pass
    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError(f"Microsoft Word COM 未生成目标 PDF：{source.name}")
    return target


def convert_word_to_pdf(word_path: str | Path, output_pdf: str | Path, *, timeout: int = 300) -> Path:
    """将 Word（.docx/.doc）转换为 PDF，优先使用 LibreOffice，Windows 回退到 Word COM。"""
    source = Path(word_path).expanduser().resolve()
    target = Path(output_pdf).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Word file not found: {source}")
    if source.suffix.lower() not in WORD_SUFFIXES:
        raise ValueError(f"Unsupported Word format: {source.suffix}")

    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        return _convert_word_with_soffice(source, target, soffice=soffice, timeout=timeout)
    if sys.platform == "win32":
        try:
            return _convert_word_with_com(source, target)
        except ImportError as exc:
            raise RuntimeError("Word 转 PDF 失败：未安装 LibreOffice 且缺少 pywin32 (win32com)。") from exc
    raise RuntimeError("Word 转 PDF 失败：未检测到 LibreOffice (soffice) 或 Microsoft Word。")


def convert_image_to_pdf(image_path: str | Path, output_pdf: str | Path) -> Path:
    """将 SVG（矢量转 PDF）或光栅图片（.png/.jpg/.jpeg 等）转换为单页 PDF。"""
    source = Path(image_path).expanduser().resolve()
    target = Path(output_pdf).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Image file not found: {source}")
    suffix = source.suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        raise ValueError(f"Unsupported image format: {source.suffix}")

    target.parent.mkdir(parents=True, exist_ok=True)
    if suffix in VECTOR_IMAGE_SUFFIXES:
        with pymupdf.open(str(source)) as svg_doc:
            pdf_bytes = svg_doc.convert_to_pdf()
        target.write_bytes(pdf_bytes)
        return target

    with Image.open(source) as img:
        width, height = img.size
    pdf = pymupdf.open()
    try:
        page = pdf.new_page(width=float(width), height=float(height))
        page.insert_image(pymupdf.Rect(0, 0, float(width), float(height)), filename=str(source))
        pdf.save(str(target))
    finally:
        pdf.close()
    return target


def convert_to_pdf(source_path: str | Path, output_pdf: str | Path, *, timeout: int = 300) -> Path:
    """按文件后缀将 Word 或图片统一转换为 PDF；原件未变化时复用已有转换结果以保持摘要稳定。"""
    source = Path(source_path).expanduser().resolve()
    target = Path(output_pdf).expanduser().resolve()
    suffix = source.suffix.lower()
    if suffix not in CONVERTIBLE_TO_PDF_SUFFIXES:
        raise ValueError(f"Unsupported format for PDF conversion: {source.suffix}")

    stamp = target.with_suffix(".source.sha256")
    src_hash = file_sha256(source)
    if target.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == src_hash:
        return target

    if suffix in WORD_SUFFIXES:
        result = convert_word_to_pdf(source, target, timeout=timeout)
    else:
        result = convert_image_to_pdf(source, target)
    stamp.write_text(src_hash, encoding="utf-8")
    return result


def converted_pdf_path(source_path: str | Path, data_dir: str | Path) -> Path:
    """生成防冲突的转换后 PDF 路径：<data_dir>/converted_pdfs/<stem>_<ext>.pdf。"""
    source = Path(source_path)
    ext = source.suffix.lower().lstrip(".")
    return Path(data_dir) / "converted_pdfs" / f"{source.stem}_{ext}.pdf"


def parse_via_pdf(
    source_path: str | Path,
    router: PageRouter,
    *,
    known_complex: bool = False,
    force_mineru: bool = False,
    timeout: int = 300,
) -> ParseResult:
    """将 Word 或图片转为 <data_dir>/converted_pdfs/<stem>_<ext>.pdf 后，完全按标准 PDF 路径交由 PageRouter 解析。"""
    source = Path(source_path).expanduser().resolve()
    converted_pdf = converted_pdf_path(source, router.data_dir)
    convert_to_pdf(source, converted_pdf, timeout=timeout)

    is_image = source.suffix.lower() in IMAGE_SUFFIXES
    return router.parse(
        converted_pdf,
        known_complex=known_complex,
        force_mineru=True if is_image else force_mineru,
    )
