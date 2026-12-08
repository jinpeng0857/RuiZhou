"""PyMuPDF 页面资源提取。
产出页面图片及基本元数据，供解析质量核验、定位来源和视觉关联使用。

原有技术备注（保留供进一步查阅）：
Working baseline: raw page text + full-page PNG, not a semantic parser.
"""
import hashlib
from pathlib import Path
from qy_rag.schemas.document import DocumentRecord, PageRecord
from qy_rag.parsing.text_utils import clean_text


def extract_pdf_pages(pdf_path: str | Path, data_dir: str | Path = "data", scale: float = 2.0) -> DocumentRecord:
    """逐页渲染 PDF，并保存页面图片路径与页数；scale 控制输出分辨率。
    """
    try:
        import pymupdf
    except ImportError as exc:
        raise RuntimeError("Install PDF dependencies: pip install -e '.[pdf]'") from exc
    pdf_path = Path(pdf_path).expanduser().resolve()
    if not pdf_path.is_file():
        raise FileNotFoundError(pdf_path)
    digest = hashlib.sha256()
    with pdf_path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    doc_id = digest.hexdigest()[:16]
    assets_dir = Path(data_dir) / "assets" / "pages" / doc_id
    assets_dir.mkdir(parents=True, exist_ok=True)
    pages = []
    with pymupdf.open(pdf_path) as pdf:
        for index, page in enumerate(pdf):
            image_path = assets_dir / f"page_{index + 1:04d}.png"
            page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).save(image_path)
            raw = page.get_text("text", sort=True)
            pages.append(PageRecord(page_number=index + 1, raw_text=raw, clean_text=clean_text(raw), page_image=str(image_path)))
    return DocumentRecord(doc_id=doc_id, source_path=str(pdf_path), pages=pages)
