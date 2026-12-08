"""Detect physically identical PDF pages from saved page images."""
from __future__ import annotations

import hashlib
from pathlib import Path

from PIL import Image

from qy_rag.schemas.deduplication import PageEquivalenceGroup
from qy_rag.schemas.document import DocumentRecord


def detect_duplicate_page_groups(
    document: DocumentRecord,
    *,
    data_dir: str | Path,
) -> list[PageEquivalenceGroup]:
    """按保存页面图像的像素摘要识别同一文档内完全相同的物理页。"""
    pages_by_digest: dict[str, list[int]] = {}
    for page in document.pages:
        image_path = _resolve_image_path(page.page_image, Path(data_dir))
        if image_path is None:
            continue
        try:
            pixel_sha256 = _pixel_sha256(image_path)
        except OSError:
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


def _resolve_image_path(image_path: str, data_dir: Path) -> Path | None:
    path = Path(image_path).expanduser()
    if path.is_absolute():
        return path if path.is_file() else None

    candidates = [path, data_dir / path]
    if path.parts and path.parts[0].casefold() == data_dir.name.casefold():
        candidates.append(data_dir.joinpath(*path.parts[1:]))
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _pixel_sha256(image_path: Path) -> str:
    with Image.open(image_path) as image:
        pixels = image.convert("RGB")
        digest = hashlib.sha256(f"{pixels.width}x{pixels.height}:RGB:".encode("ascii"))
        digest.update(pixels.tobytes())
    return digest.hexdigest()
