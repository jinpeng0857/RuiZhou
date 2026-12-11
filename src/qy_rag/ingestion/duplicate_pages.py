"""Detect physically identical PDF pages from saved page images."""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from PIL import Image

from qy_rag.schemas.deduplication import PageEquivalenceGroup
from qy_rag.schemas.document import DocumentRecord

logger = logging.getLogger(__name__)


def detect_duplicate_page_groups(
    document: DocumentRecord,
    *,
    data_dir: str | Path,
) -> list[PageEquivalenceGroup]:
    """按保存页面图像的像素摘要识别同一文档内完全相同的物理页。"""
    data_root = Path(data_dir).expanduser().resolve()
    pages_by_digest: dict[str, list[int]] = {}
    for page in document.pages:
        if not page.page_image:
            continue
        image_path = _resolve_image_path(page.page_image, data_root)
        try:
            pixel_sha256 = _pixel_sha256(image_path)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            logger.warning("Page image unreadable doc_id=%s page_no=%d error_type=%s",
                           document.doc_id, page.page_number, type(exc).__name__)
            continue
        pages_by_digest.setdefault(pixel_sha256, []).append(page.page_number)

    groups = []
    for pixel_sha256, page_numbers in pages_by_digest.items():
        if len(page_numbers) < 2:
            continue
        ordered_pages = sorted(page_numbers)
        group_hash = hashlib.sha256(
            f"{document.doc_id}:{pixel_sha256}".encode("utf-8")
        ).hexdigest()[:20]
        groups.append(PageEquivalenceGroup(
            group_id=f"duplicate_pages_{group_hash}",
            doc_id=document.doc_id,
            canonical_page_no=ordered_pages[0],
            page_numbers=ordered_pages,
            pixel_sha256=pixel_sha256,
        ))
    return groups


def _resolve_image_path(image_path: str, data_dir: Path) -> Path:
    """按布局记录的绝对路径或数据目录基准定位页图。"""
    path = Path(image_path.replace("\\", "/")).expanduser()
    if path.is_absolute():
        return path
    # 页图生成器可能把相对 data_dir 前缀写入 assets/pages/<doc_id>/<file>。
    if path.parts[-4:-2] == ("assets", "pages"):
        prefix = path.parts[:-4]
        if prefix and Path(*prefix) == Path(*data_dir.parts[-len(prefix):]):
            path = Path(*path.parts[-4:])
    return data_dir / path


def _pixel_sha256(image_path: Path) -> str:
    with Image.open(image_path) as image:
        pixels = image.convert("RGB")
        digest = hashlib.sha256(f"{pixels.width}x{pixels.height}:RGB:".encode("ascii"))
        digest.update(pixels.tobytes())
    return digest.hexdigest()
