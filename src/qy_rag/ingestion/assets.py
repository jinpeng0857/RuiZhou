"""Copy parser-extracted images to deterministic local asset paths."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
from typing import Any

import pymupdf
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

from qy_rag.schemas.document import CellImageRecord, DocumentRecord, FigureRecord
from qy_rag.schemas.image_enhancement import ImageEnhancementSettings
from qy_rag.storage.asset_manifest import source_pdf_name
from qy_rag.storage.stage_cache import file_sha256 as _file_sha256
from qy_rag.schemas.vector_asset import VectorPageAssetSource, VectorPageRenderFailure
from qy_rag.ingestion.image_binding import enrich_asset_sources


_VECTOR_RENDER_DPI = 300
_ENHANCEMENT_ALGORITHM_VERSION = "3"
_NATIVE_IMAGE_MIN_IOU = 0.65
_NATIVE_IMAGE_AMBIGUITY_MARGIN = 0.02
_FIGURE_EDGE_TOLERANCE = 0.5


def _path_key(path: str | Path) -> str:
    return str(Path(path).resolve(strict=False)).casefold()


def _coordinate(value: float) -> str:
    number = Decimal(str(value)).quantize(Decimal("0.001")).normalize()
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace("-", "m").replace(".", "p") or "0"


def _bbox_name(bbox: list[float] | None) -> str:
    if bbox is None:
        return "xna_yna_xna_yna"
    x0, y0, x1, y1 = bbox
    return f"x{_coordinate(x0)}_y{_coordinate(y0)}_x{_coordinate(x1)}_y{_coordinate(y1)}"


@dataclass
class AssetBundle:
    """Persisted asset references keyed by parser figure or source image path."""

    figure_refs: dict[str, list[str]] = field(default_factory=dict)
    cell_refs: dict[str, list[str]] = field(default_factory=dict)
    element_refs: dict[str, str] = field(default_factory=dict)
    source_refs: dict[str, str] = field(default_factory=dict)
    records: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)

    def resolve(self, *, figure_ids: list[str] | None = None,
                element_ids: list[str] | None = None,
                source_paths: list[str] | None = None) -> list[str]:
        refs = []
        for figure_id in figure_ids or []:
            refs.extend(self.figure_refs.get(figure_id, []))
        for element_id in element_ids or []:
            refs.extend(self.cell_refs.get(element_id, []))
            ref = self.element_refs.get(element_id)
            if ref:
                refs.append(ref)
        for source_path in source_paths or []:
            ref = self.source_refs.get(_path_key(source_path))
            if ref:
                refs.append(ref)
        return list(dict.fromkeys(refs))


def _source_path(value: str, data_dir: Path, source_base: Path | None) -> Path:
    source = Path(value).expanduser()
    if source.is_absolute():
        return source
    candidates = ([source_base / source] if source_base else []) + [data_dir / source]
    if source_base is None and source.parts and source.parts[0] == data_dir.name:
        candidates.append(data_dir.parent / source)
    return next((candidate for candidate in candidates if candidate.is_file()), candidates[0])


def _atomic_copy(source: Path, destination: Path, content_hash: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and hashlib.sha256(destination.read_bytes()).hexdigest() == content_hash:
        return
    temporary = destination.with_name(f".{destination.name}.{content_hash[:12]}.tmp")
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _enhancement_fingerprint(
    settings: ImageEnhancementSettings,
    pdf_region: tuple[Path, int, list[float]] | None = None,
) -> str:
    # Pixel transformation changes must increment this version to invalidate all old profiles.
    profile = {"algorithm_version": _ENHANCEMENT_ALGORITHM_VERSION,
               "settings": settings.model_dump(mode="json")}
    if pdf_region:
        pdf_path, page_no, bbox = pdf_region
        profile["pdf_region"] = {
            "source_sha256": _file_sha256(pdf_path), "page_no": page_no, "bbox": bbox,
        }
    encoded = json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _enhance_pixels(original: Image.Image,
                    settings: ImageEnhancementSettings) -> Image.Image:
    """只调整展示副本的像素，不触及读取到的原图对象与磁盘文件。"""
    image = ImageOps.exif_transpose(original)
    has_alpha = "A" in image.getbands() or "transparency" in image.info
    image = image.convert("RGBA" if has_alpha else "RGB")
    alpha = image.getchannel("A") if has_alpha else None
    rgb = image.convert("RGB")
    if max(rgb.size) < settings.upscale_threshold and settings.upscale_factor > 1:
        resized = (round(rgb.width * settings.upscale_factor),
                   round(rgb.height * settings.upscale_factor))
        rgb = rgb.resize(resized, Image.Resampling.LANCZOS)
        if alpha is not None:
            alpha = alpha.resize(rgb.size, Image.Resampling.LANCZOS)
    ycbcr = rgb.convert("YCbCr")
    luminance, chroma_blue, chroma_red = ycbcr.split()
    luminance = ImageEnhance.Contrast(luminance).enhance(settings.contrast)
    luminance = ImageEnhance.Brightness(luminance).enhance(settings.brightness)
    if settings.sharpen_radius > 0 and settings.sharpen_percent > 0:
        luminance = luminance.filter(ImageFilter.UnsharpMask(
            radius=settings.sharpen_radius, percent=settings.sharpen_percent,
            threshold=settings.sharpen_threshold))
    enhanced = Image.merge("YCbCr", (luminance, chroma_blue, chroma_red)).convert("RGB")
    if alpha is not None:
        enhanced.putalpha(alpha)
    return enhanced


def _enhance_image(source: Path, destination: Path,
                   settings: ImageEnhancementSettings,
                   pdf_region: tuple[Path, int, list[float]] | None = None) -> bool:
    """保存配置指纹对应的 PNG 展示副本；有效缓存可复用。"""
    pdf_image = _render_pdf_region(*pdf_region) if pdf_region else None
    used_pdf_region = pdf_image is not None
    if destination.is_file() and not used_pdf_region:
        try:
            with Image.open(destination) as existing:
                existing.verify()
            return False
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    destination.parent.mkdir(parents=True, exist_ok=True)
    if pdf_image is None:
        with Image.open(source) as asset_image:
            if getattr(asset_image, "n_frames", 1) > 1:
                raise ValueError("Animated images retain the original display; no static enhancement")
            asset_image.load()
            original = asset_image.copy()
    else:
        original = pdf_image
    enhanced = _enhance_pixels(original, settings)
    temporary = destination.with_name(f".{destination.name}.tmp")
    try:
        enhanced.save(temporary, format="PNG", optimize=True)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return used_pdf_region


def _render_pdf_region(pdf_path: Path, page_no: int, bbox: list[float]) -> Image.Image | None:
    """将重叠图像元素的原 PDF 区域合成到同一张展示图。"""
    if pdf_path.suffix.lower() != ".pdf":
        return None
    try:
        with pymupdf.open(pdf_path) as document:
            if page_no < 1 or page_no > document.page_count:
                return None
            page = document[page_no - 1]
            clip = pymupdf.Rect(bbox) & page.rect
            if clip.is_empty or clip.is_infinite:
                return None
            pixmap = page.get_pixmap(
                matrix=pymupdf.Matrix(2, 2), clip=clip, alpha=False,
            )
            return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    except (OSError, ValueError, RuntimeError):
        return None


def _native_figure_title(record: DocumentRecord, figure: FigureRecord) -> str | None:
    """只用解析器原题注或唯一明确引用的题注文本作为图片标题。"""
    title = (figure.caption or "").strip()
    if title:
        return title
    titles = {block.text.strip() for block in record.layout_blocks
              if block.kind == "caption" and block.page_number == figure.page_number
              and (block.figure_id == figure.figure_id or
                   (block.source_ref and block.source_ref in figure.caption_refs))
              and block.text.strip()}
    return next(iter(titles)) if len(titles) == 1 else None


def persist_document_assets(record: DocumentRecord, *, data_dir: str | Path,
                            source_base: str | Path | None = None,
                            parser_version: str | dict[str, str] = "not-recorded",
                            enhancement_settings: ImageEnhancementSettings | None = None
                            ) -> AssetBundle:
    """Persist parser assets and high-resolution pages from uncovered vector diagrams."""
    data_root = Path(data_dir)
    base = Path(source_base) if source_base else None
    selected_enhancement_settings = enhancement_settings or ImageEnhancementSettings()
    bundle = AssetBundle()
    parser_sources = _parser_asset_sources(record, parser_version)
    normalized_count = len(parser_sources)
    sources = _merge_adjacent_figure_sources(record, parser_sources, data_root, base)
    bundle.failures.extend(_extract_native_images(record, sources, data_root, base))
    vector_sources, vector_failures = _render_vector_page_sources(
        record, data_root, base)
    sources.extend(source.model_dump(mode="json") for source in vector_sources)
    enrich_asset_sources(record, sources)
    extract_native_image_text(_source_path(record.source_path, data_root, base), sources)
    bundle.failures.extend(failure.model_dump(mode="json") for failure in vector_failures)
    manifest_records, suppressed_overlays = _persist_asset_sources(
        sources, record, data_root, base, bundle, selected_enhancement_settings)
    manifest_written = _write_asset_manifest(record, data_root, manifest_records, bundle)
    expected_count = len(sources) - suppressed_overlays
    persisted_count = len(manifest_records) if manifest_written else 0
    raw_count = sum(record.parser_image_counts.values()) if record.parser_image_counts else None
    if ((raw_count is not None and raw_count != normalized_count)
            or expected_count != persisted_count):
        logging.getLogger(__name__).warning(
            "Image count mismatch for %s: parser=%s, normalized=%d, persisted=%d",
            record.doc_id, raw_count, normalized_count, persisted_count)
    return bundle


def extract_native_image_text(pdf_path: Path, sources: list[dict[str, Any]]) -> None:
    """从已有 PDF 文本层提取图内标注，缺失和失败均保留明确状态。"""
    if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
        for source in sources:
            source["image_text_status"] = "source_pdf_unavailable"
        return
    try:
        with pymupdf.open(pdf_path) as document:
            for source in sources:
                bbox, page_no = source.get("bbox"), source.get("page_no")
                if not bbox:
                    source["image_text_status"] = "bbox_unavailable"
                    continue
                if type(page_no) is not int or not 1 <= page_no <= document.page_count:
                    source["image_text_status"] = "invalid_page"
                    continue
                page = document[page_no - 1]
                clip = pymupdf.Rect(bbox)
                bounds = page.rect * page.derotation_matrix
                if clip.is_empty or clip.is_infinite or not bounds.contains(clip):
                    source["image_text_status"] = "invalid_bbox"
                    continue
                text = page.get_text("text", clip=clip).strip()
                source["image_text"] = text
                source["image_text_status"] = "extracted" if text else "no_native_text"
    except (OSError, ValueError, RuntimeError) as exc:
        for source in sources:
            if "image_text_status" not in source:
                source["image_text_status"] = "extraction_failed"
                source["image_text_error_type"] = type(exc).__name__



def _parser_version(engine: str, parser_version: str | dict[str, str]) -> str:
    if not isinstance(parser_version, dict):
        return parser_version
    if "+" in engine:
        return ";".join(f"{name}={parser_version.get(name, 'not-recorded')}"
                        for name in engine.split("+"))
    return parser_version.get(engine, "not-recorded")


def _figure_asset_sources(record: DocumentRecord,
                          parser_version: str | dict[str, str]) -> list[dict[str, Any]]:
    return [{
        "element_id": figure.figure_id, "figure_id": figure.figure_id,
        "source_pdf_name": source_pdf_name(record.source_path),
        "source_path": figure.image_path, "page_no": figure.page_number,
        "bbox": figure.bbox, "caption": None,
        "figure_title": _native_figure_title(record, figure),
        "caption_refs": list(figure.caption_refs),
        "related_element_ids": [
            block.block_id for block in record.layout_blocks
            if block.figure_id == figure.figure_id and block.kind != "picture" and block.text.strip()
        ],
        "parser_name": figure.engine or record.parser,
        "parser_version": _parser_version(figure.engine or record.parser, parser_version),
        "source_ref": figure.source_ref, "asset_kind": "figure",
    } for figure in record.figures]


def _cell_asset_sources(record: DocumentRecord,
                        parser_version: str | dict[str, str]) -> list[dict[str, Any]]:
    sources = []
    for table in record.tables:
        engine = table.engine or record.parser
        for cell in table.cells:
            images = cell.images
            if not images and cell.cell_image_path:
                images = [CellImageRecord(source_ref=cell.content_ref or cell.cell_image_path,
                                          image_path=cell.cell_image_path, bbox=cell.bbox)]
            overlay_primary = _overlay_primary_index(images)
            for index, image in enumerate(images, start=1):
                bbox = image.bbox
                source = {
                    "element_id": f"{cell.cell_id}_image_{index:04d}",
                    "cell_id": cell.cell_id, "source_path": image.image_path,
                    "page_no": cell.page_number, "bbox": image.bbox,
                    "caption": None, "parser_name": engine,
                    "parser_version": _parser_version(engine, parser_version),
                    "source_ref": image.source_ref, "asset_kind": "table_cell_image",
                }
                if overlay_primary == index - 1:
                    bbox = _overlay_group_bbox(images)
                    source["bbox"] = bbox
                    source["enhancement_pdf_path"] = record.source_path
                    source["enhancement_pdf_bbox"] = bbox
                    source["_publish_pdf_region"] = True
                    source["related_element_ids"] = [
                        f"{cell.cell_id}_image_{child_index:04d}"
                        for child_index in range(1, len(images) + 1)
                        if child_index - 1 != overlay_primary
                    ]
                elif overlay_primary is not None:
                    source["_overlay_parent_element_id"] = (
                        f"{cell.cell_id}_image_{overlay_primary + 1:04d}"
                    )
                sources.append(source)
    return sources


def _overlay_primary_index(images: list[CellImageRecord]) -> int | None:
    """选择一个主图及其小型拆分图元，供 PDF 区域合成使用。"""
    candidates = [(index, image.bbox) for index, image in enumerate(images)
                  if image.bbox is not None]
    if len(candidates) < 2:
        return None
    primary_index, primary_bbox = max(candidates, key=lambda item: _bbox_area(item[1]))
    children = [bbox for index, bbox in candidates if index != primary_index]
    if any(_bbox_area(bbox) >= _bbox_area(primary_bbox) * 0.25 for bbox in children):
        return None
    return primary_index


def _overlay_group_bbox(images: list[CellImageRecord]) -> list[float]:
    boxes = [image.bbox for image in images if image.bbox]
    return [min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes)]


def _bbox_area(bbox: list[float]) -> float:
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _parser_asset_sources(record: DocumentRecord,
                          parser_version: str | dict[str, str]) -> list[dict[str, Any]]:
    return _figure_asset_sources(record, parser_version) + _cell_asset_sources(record, parser_version)


def _merge_adjacent_figure_sources(
    record: DocumentRecord,
    sources: list[dict[str, Any]],
    data_root: Path,
    source_base: Path | None,
) -> list[dict[str, Any]]:
    source_by_id = {source["figure_id"]: source for source in sources
                    if source.get("asset_kind") == "figure"}
    source_pdf = _source_path(record.source_path, data_root, source_base)
    if not source_pdf.is_file():
        return sources
    merged_by_id: dict[str, dict[str, Any]] = {}
    skipped_ids: set[str] = set()
    for first, second in _adjacent_figure_pairs(record.figures):
        first_source = source_by_id[first.figure_id]
        second_source = source_by_id[second.figure_id]
        bbox = _union_bbox(first.bbox, second.bbox)
        image = _render_pdf_region(source_pdf, first.page_number, bbox)
        if image is None:
            continue
        pdf_sha256 = _file_sha256(source_pdf)
        signature = hashlib.sha256(
            f"{pdf_sha256}:{first.page_number}:{bbox}".encode("utf-8")
        ).hexdigest()[:12]
        relative_dir = Path("assets") / record.doc_id / "derived"
        destination = data_root / relative_dir / (
            f"{record.doc_id}_p{first.page_number:04d}_composite_{signature}.png"
        )
        _save_region_image(image, destination)
        titles = [source.get("figure_title") for source in (first_source, second_source)
                  if source.get("figure_title")]
        related_elements = [element_id for element_id in dict.fromkeys(
            first_source.get("related_element_ids", [])
            + [first.figure_id, second.figure_id]
            + second_source.get("related_element_ids", [])
        ) if element_id != first.figure_id]
        merged_by_id[first.figure_id] = dict(
            first_source,
            source_path=str(destination.resolve()),
            bbox=bbox,
            figure_title="；".join(titles) or None,
            related_element_ids=related_elements,
            related_figure_ids=[second.figure_id],
            source_pdf_path=str(source_pdf.resolve()),
            source_pdf_sha256=pdf_sha256,
            source_kind="pdf_vector",
            render_method="pymupdf_region",
            enhancement_pdf_path=str(source_pdf.resolve()),
            enhancement_pdf_bbox=bbox,
            raw_source_status="rendered_pdf_region",
        )
        skipped_ids.add(second.figure_id)
    return [
        merged_by_id.get(source.get("figure_id"), source)
        for source in sources
        if source.get("figure_id") not in skipped_ids
    ]


def _adjacent_figure_pairs(
    figures: list[FigureRecord],
) -> list[tuple[FigureRecord, FigureRecord]]:
    ordered = sorted(figures, key=lambda figure: (figure.reading_order, figure.figure_id))
    paired: set[str] = set()
    pairs = []
    for index, first in enumerate(ordered):
        if first.figure_id in paired or first.bbox is None:
            continue
        for second in ordered[index + 1:]:
            if second.figure_id in paired or second.bbox is None:
                continue
            if first.page_number != second.page_number:
                continue
            if _figure_boxes_share_edge(first.bbox, second.bbox):
                pairs.append((first, second))
                paired.update((first.figure_id, second.figure_id))
                break
    return pairs


def _figure_boxes_share_edge(first: list[float], second: list[float]) -> bool:
    tolerance = _FIGURE_EDGE_TOLERANCE
    horizontal_join = (
        abs(first[2] - second[0]) <= tolerance
        or abs(second[2] - first[0]) <= tolerance
    ) and abs(first[1] - second[1]) <= tolerance and abs(first[3] - second[3]) <= tolerance
    vertical_join = (
        abs(first[3] - second[1]) <= tolerance
        or abs(second[3] - first[1]) <= tolerance
    ) and abs(first[0] - second[0]) <= tolerance and abs(first[2] - second[2]) <= tolerance
    return horizontal_join or vertical_join


def _union_bbox(first: list[float], second: list[float]) -> list[float]:
    return [min(first[0], second[0]), min(first[1], second[1]),
            max(first[2], second[2]), max(first[3], second[3])]


def _save_region_image(image: Image.Image, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    try:
        image.save(temporary, format="PNG")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)



def _bbox_iou(first: list[float] | tuple[float, ...],
              second: list[float] | tuple[float, ...]) -> float:
    left = max(first[0], second[0])
    top = max(first[1], second[1])
    right = min(first[2], second[2])
    bottom = min(first[3], second[3])
    intersection = max(0.0, right - left) * max(0.0, bottom - top)
    first_area = max(0.0, first[2] - first[0]) * max(0.0, first[3] - first[1])
    second_area = max(0.0, second[2] - second[0]) * max(0.0, second[3] - second[1])
    union = first_area + second_area - intersection
    return intersection / union if union else 0.0


def _extract_native_images(record: DocumentRecord, sources: list[dict[str, Any]],
                           data_root: Path, source_base: Path | None) -> list[dict[str, Any]]:
    pdf_path = _source_path(record.source_path, data_root, source_base)
    if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
        return []
    import pymupdf

    failures = []
    used_image_entries: dict[int, set[int]] = {}
    pages_by_number = {}
    image_infos_by_page: dict[int, list[dict[str, Any]]] = {}
    try:
        pdf_sha256 = _file_sha256(pdf_path)
        with pymupdf.open(pdf_path) as document:
            for metadata in sources:
                if metadata.get("asset_kind") not in {"figure", "table_cell_image"}:
                    continue
                if metadata.get("render_method"):
                    continue
                metadata.setdefault("raw_source_status", "no_embedded_object_match")
                metadata.setdefault("source_pdf_name", source_pdf_name(record.source_path))
                metadata.setdefault("source_pdf_path", str(pdf_path.resolve()))
                metadata.setdefault("source_pdf_sha256", pdf_sha256)
                page_no, bbox = metadata.get("page_no"), metadata.get("bbox")
                if not isinstance(page_no, int) or not isinstance(bbox, (list, tuple)):
                    continue
                if len(bbox) != 4 or not 1 <= page_no <= len(document):
                    continue
                try:
                    if page_no not in pages_by_number:
                        pages_by_number[page_no] = document[page_no - 1]
                    page = pages_by_number[page_no]
                    if page_no not in image_infos_by_page:
                        image_infos_by_page[page_no] = page.get_image_info(xrefs=True)
                    used = used_image_entries.setdefault(page_no, set())
                    match = _best_native_image_match(
                        bbox, used, metadata, image_infos_by_page[page_no])
                    if match is None:
                        continue
                    image_index, image_info = match
                    _persist_native_image(document, record, metadata, image_info,
                                          data_root, pdf_sha256)
                    used.add(image_index)
                except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                    failures.append(dict(
                        metadata, doc_id=record.doc_id, error_type=type(exc).__name__,
                        failure_reason=f"Unable to preserve embedded PDF image ({type(exc).__name__})",
                    ))
    except (OSError, RuntimeError, ValueError) as exc:
        failures.append({
            "doc_id": record.doc_id, "source_pdf_name": source_pdf_name(record.source_path),
            "source_pdf_path": str(pdf_path.resolve()), "page_no": None,
            "error_type": type(exc).__name__,
            "failure_reason": f"Unable to inspect embedded PDF images ({type(exc).__name__})",
        })
    return failures


def _best_native_image_match(bbox: list[float] | tuple[float, ...],
                             used: set[int], metadata: dict[str, Any],
                             image_infos: list[dict[str, Any]]
                             ) -> tuple[int, dict[str, Any]] | None:
    candidates = [
        (index, info, _bbox_iou(bbox, info["bbox"]))
        for index, info in enumerate(image_infos)
        if index not in used and info.get("xref", 0) > 0
        and len(info.get("bbox", ())) == 4
    ]
    candidates.sort(key=lambda item: item[2], reverse=True)
    if not candidates or candidates[0][2] < _NATIVE_IMAGE_MIN_IOU:
        return None
    if (len(candidates) > 1
            and candidates[0][2] - candidates[1][2] < _NATIVE_IMAGE_AMBIGUITY_MARGIN):
        metadata["raw_source_status"] = "ambiguous_bbox_match"
        return None
    return candidates[0][0], candidates[0][1]


def _persist_native_image(document, record: DocumentRecord, metadata: dict[str, Any],
                          image_info: dict[str, Any], data_root: Path,
                          pdf_sha256: str) -> None:
    extracted = document.extract_image(image_info["xref"])
    image_bytes = extracted.get("image")
    if not image_bytes:
        metadata["raw_source_status"] = "embedded_bytes_unavailable"
        return
    content_hash = hashlib.sha256(image_bytes).hexdigest()
    extension = re.sub(r"[^a-z0-9]", "", str(extracted.get("ext") or "").lower()) or "bin"
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", metadata["element_id"])
    relative_path = (Path("assets") / record.doc_id /
                     f"{safe_id}_pdf_xref{image_info['xref']}_{content_hash[:12]}.{extension}")
    _atomic_write_bytes(data_root / relative_path, image_bytes, content_hash)
    metadata.update({
        "raw_asset_ref": relative_path.as_posix(),
        "raw_sha256": content_hash,
        "pdf_image_xref": image_info["xref"],
        "source_pdf_sha256": pdf_sha256,
        "raw_source_status": "matched_pdf_image_object",
    })


def _atomic_write_bytes(destination: Path, content: bytes, content_hash: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and _file_sha256(destination) == content_hash:
        return
    temporary = destination.with_name(f".{destination.name}.{content_hash[:12]}.tmp")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _render_page_image(page, destination: Path) -> None:
    expected_size = (round(page.rect.width * _VECTOR_RENDER_DPI / 72),
                     round(page.rect.height * _VECTOR_RENDER_DPI / 72))
    if _is_valid_page_render(destination, expected_size):
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.stem}.tmp.png")
    try:
        page.get_pixmap(dpi=_VECTOR_RENDER_DPI, alpha=False).save(temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _is_valid_page_render(path: Path, expected_size: tuple[int, int]) -> bool:
    if not path.is_file():
        return False
    try:
        with Image.open(path) as image:
            # MuPDF rounds transformed page bounds to integer device pixels.
            is_valid = (image.format == "PNG"
                        and abs(image.width - expected_size[0]) <= 1
                        and abs(image.height - expected_size[1]) <= 1)
            image.verify()
        return is_valid
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def _vector_page_source(record: DocumentRecord, pdf_path: Path, pdf_name: str,
                        pdf_sha256: str, page, page_no: int,
                        pymupdf_version: str, data_root: Path) -> VectorPageAssetSource:
    figure_id = f"{record.doc_id}_vector_page_{page_no:04d}"
    stem = f"{record.doc_id}_p{page_no:04d}_vector_{pdf_sha256[:12]}_{_VECTOR_RENDER_DPI}dpi"
    destination = data_root / "assets" / record.doc_id / f"{stem}.png"
    _render_page_image(page, destination)
    return VectorPageAssetSource(
        doc_id=record.doc_id, element_id=figure_id, figure_id=figure_id,
        source_pdf_name=pdf_name, source_pdf_path=str(pdf_path.resolve()),
        source_pdf_sha256=pdf_sha256, source_path=str(destination.resolve()),
        page_no=page_no, bbox=(page.rect.x0, page.rect.y0, page.rect.x1, page.rect.y1),
        figure_title=Path(pdf_name).stem, parser_version=pymupdf_version,
        render_dpi=_VECTOR_RENDER_DPI,
    )


def _render_vector_page_sources(record: DocumentRecord, data_root: Path,
                                source_base: Path | None
                                ) -> tuple[list[VectorPageAssetSource], list[VectorPageRenderFailure]]:
    pdf_name = source_pdf_name(record.source_path)
    if not pdf_name:
        return [], []
    pdf_path = _source_path(record.source_path, data_root, source_base)
    if pdf_path.suffix.lower() != ".pdf":
        return [], []
    if not pdf_path.is_file():
        return [], [_vector_render_failure(record, pdf_name, pdf_path, None,
                                           FileNotFoundError("Source PDF is missing"))]
    try:
        return _render_pages_from_pdf(record, pdf_path, pdf_name, data_root)
    except (OSError, RuntimeError, ValueError) as exc:
        return [], [_vector_render_failure(record, pdf_name, pdf_path, None, exc)]


def _render_pages_from_pdf(record: DocumentRecord, pdf_path: Path, pdf_name: str,
                           data_root: Path
                           ) -> tuple[list[VectorPageAssetSource], list[VectorPageRenderFailure]]:
    import pymupdf

    rendered_sources, failures = [], []
    pdf_sha256 = _file_sha256(pdf_path)
    try:
        with pymupdf.open(pdf_path) as document:
            for page_no, page in enumerate(document, start=1):
                try:
                    rendered_sources.append(_vector_page_source(
                        record, pdf_path, pdf_name, pdf_sha256, page, page_no,
                        pymupdf.VersionBind, data_root))
                except (OSError, RuntimeError, ValueError) as exc:
                    failures.append(_vector_render_failure(record, pdf_name, pdf_path, page_no, exc))
    except (OSError, RuntimeError, ValueError) as exc:
        failures.append(_vector_render_failure(record, pdf_name, pdf_path, None, exc))
    return rendered_sources, failures


def _vector_render_failure(record: DocumentRecord, pdf_name: str, pdf_path: Path,
                           page_no: int | None, error: Exception) -> VectorPageRenderFailure:
    return VectorPageRenderFailure(
        doc_id=record.doc_id, source_pdf_name=pdf_name,
        source_pdf_path=str(pdf_path.resolve()), page_no=page_no,
        error_type=type(error).__name__, failure_reason=type(error).__name__,
    )


def _persist_asset_source(metadata: dict[str, Any], record: DocumentRecord,
                          data_root: Path, source_base: Path | None,
                          enhancement_settings: ImageEnhancementSettings
                          ) -> tuple[dict[str, Any], Path, str]:
    original = metadata.get("source_path") or ""
    source = _source_path(original, data_root, source_base) if original else data_root
    if not source.is_file():
        raw_ref = metadata.get("raw_asset_ref")
        raw_source = _source_path(raw_ref, data_root, None) if raw_ref else data_root
        if not raw_source.is_file():
            if not original:
                raise FileNotFoundError("Parser did not provide an image path")
            raise FileNotFoundError(f"Extracted image is missing: {source}")
        source = raw_source
        original = raw_ref
    pdf_region = _enhancement_pdf_region(metadata, data_root, source_base)
    if metadata.get("_publish_pdf_region") and pdf_region:
        composite = _persist_composite_asset_source(
            metadata, record, data_root, source, original, pdf_region,
            enhancement_settings,
        )
        if composite:
            return composite
    content_hash = _file_sha256(source)
    if metadata.get("render_method"):
        destination = source.resolve()
        asset_dir = (data_root / "assets" / record.doc_id).resolve()
        if not destination.is_relative_to(asset_dir):
            raise ValueError("Rendered vector asset escaped its document asset directory")
        asset_ref = destination.relative_to(data_root.resolve()).as_posix()
        stem = destination.stem
    else:
        destination, asset_ref, stem = _copy_asset_source(
            source, data_root, record.doc_id, metadata, content_hash)
    saved = dict(metadata, doc_id=record.doc_id, asset_ref=asset_ref,
                 content_sha256=content_hash)
    _enhance_asset(destination, data_root, record.doc_id, stem, content_hash,
                   saved, enhancement_settings, pdf_region)
    return saved, source, original


def _persist_composite_asset_source(
    metadata: dict[str, Any],
    record: DocumentRecord,
    data_root: Path,
    source: Path,
    original: str,
    pdf_region: tuple[Path, int, list[float]],
    enhancement_settings: ImageEnhancementSettings,
) -> tuple[dict[str, Any], Path, str] | None:
    image = _render_pdf_region(*pdf_region)
    if image is None:
        return None
    raw_ref = metadata.get("raw_asset_ref")
    raw_source = _source_path(raw_ref, data_root, None) if raw_ref else None
    if raw_source is not None and raw_source.is_file():
        raw_hash = _file_sha256(raw_source)
    else:
        raw_destination, raw_ref, _ = _copy_asset_source(
            source, data_root, record.doc_id, metadata, _file_sha256(source),
        )
        raw_hash = _file_sha256(raw_destination)
    destination_dir = data_root / "assets" / record.doc_id / "derived"
    destination_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", metadata["element_id"])
    signature = hashlib.sha256(
        f"{pdf_region[1]}:{pdf_region[2]}:{_file_sha256(pdf_region[0])}".encode("utf-8")
    ).hexdigest()[:12]
    destination = destination_dir / f"{safe_id}_composite_{signature}.png"
    _save_region_image(image, destination)
    content_hash = _file_sha256(destination)
    asset_ref = destination.resolve().relative_to(data_root.resolve()).as_posix()
    stem = destination.stem
    saved = dict(metadata, doc_id=record.doc_id, asset_ref=asset_ref,
                 raw_asset_ref=raw_ref, raw_sha256=raw_hash,
                 source_kind="embedded_raster", content_sha256=content_hash)
    for key in ("_publish_pdf_region", "_overlay_parent_element_id"):
        saved.pop(key, None)
    _enhance_asset(destination, data_root, record.doc_id, stem, content_hash,
                   saved, enhancement_settings, pdf_region)
    return saved, source, original


def _copy_asset_source(source: Path, data_root: Path, doc_id: str,
                       metadata: dict[str, Any], content_hash: str) -> tuple[Path, str, str]:
    extension = source.suffix.lower() or ".bin"
    stem = f"{doc_id}_p{metadata['page_no'] or 0:04d}_{_bbox_name(metadata['bbox'])}"
    if metadata.get("cell_id"):
        stem += f"_{metadata['element_id']}"
    relative_dir = Path("assets") / doc_id
    destination = data_root / relative_dir / f"{stem}{extension}"
    if destination.exists() and _file_sha256(destination) != content_hash:
        destination = destination.with_name(f"{stem}_{content_hash[:12]}{extension}")
    _atomic_copy(source, destination, content_hash)
    return destination, (relative_dir / destination.name).as_posix(), stem


def _enhance_asset(destination: Path, data_root: Path, doc_id: str, stem: str,
                   content_hash: str, saved: dict[str, Any],
                   settings: ImageEnhancementSettings,
                   pdf_region: tuple[Path, int, list[float]] | None = None) -> None:
    relative_dir = Path("assets") / doc_id
    fingerprint = _enhancement_fingerprint(settings, pdf_region)
    enhanced_name = (f"{stem}_{content_hash[:12]}_v{_ENHANCEMENT_ALGORITHM_VERSION}_"
                     f"{fingerprint}.png")
    enhanced_ref = (relative_dir / "enhanced" / enhanced_name).as_posix()
    saved.update(enhancement_algorithm_version=_ENHANCEMENT_ALGORITHM_VERSION,
                 enhancement_fingerprint=fingerprint,
                 enhancement_settings=settings.model_dump(mode="json"))
    try:
        region_used = _enhance_image(
            destination, data_root / enhanced_ref, settings, pdf_region,
        )
        saved["enhanced_ref"] = enhanced_ref
        if region_used:
            saved["enhancement_source"] = "pdf_region"
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        saved["enhancement_error"] = type(exc).__name__


def _enhancement_pdf_region(
    metadata: dict[str, Any], data_root: Path, source_base: Path | None,
) -> tuple[Path, int, list[float]] | None:
    path = metadata.get("enhancement_pdf_path")
    page_no = metadata.get("page_no")
    bbox = metadata.get("enhancement_pdf_bbox")
    if not isinstance(path, str) or not isinstance(page_no, int) or not isinstance(bbox, list):
        return None
    resolved = _source_path(path, data_root, source_base)
    if not resolved.is_file():
        return None
    return resolved, page_no, bbox


def _persist_asset_sources(sources: list[dict[str, Any]], record: DocumentRecord,
                           data_root: Path, source_base: Path | None,
                           bundle: AssetBundle,
                           enhancement_settings: ImageEnhancementSettings
                           ) -> tuple[list[dict[str, Any]], int]:
    manifest_records = []
    ordered_sources = sorted(
        sources,
        key=lambda item: (item["page_no"] or 0,
                          0 if item.get("related_element_ids") else 1,
                          item["element_id"]),
    )
    overlay_parent_refs: dict[str, str] = {}
    suppressed_overlays = 0
    for metadata in ordered_sources:
        overlay_parent = metadata.get("_overlay_parent_element_id")
        if overlay_parent in overlay_parent_refs:
            asset_ref = overlay_parent_refs[overlay_parent]
            source_path = metadata.get("source_path")
            if source_path:
                bundle.source_refs[_path_key(source_path)] = asset_ref
            bundle.element_refs[metadata["element_id"]] = asset_ref
            suppressed_overlays += 1
            continue
        try:
            saved, source, original = _persist_asset_source(
                metadata, record, data_root, source_base, enhancement_settings)
        except (OSError, ValueError) as exc:
            bundle.failures.append(dict(metadata, doc_id=record.doc_id,
                                        error_type=type(exc).__name__,
                                        failure_reason=type(exc).__name__))
            continue
        bundle.records.append(saved)
        manifest_records.append(saved)
        _register_asset(bundle, metadata, saved, source, original)
        if (metadata.get("related_element_ids")
                and saved.get("enhancement_source") == "pdf_region"):
            overlay_parent_refs[metadata["element_id"]] = saved["asset_ref"]
    return manifest_records, suppressed_overlays


def _register_asset(bundle: AssetBundle, metadata: dict[str, Any], saved: dict[str, Any],
                    source: Path, original: str) -> None:
    asset_ref = saved["asset_ref"]
    bundle.source_refs[_path_key(original)] = asset_ref
    bundle.source_refs[_path_key(source)] = asset_ref
    bundle.element_refs[metadata["element_id"]] = asset_ref
    if metadata.get("cell_id"):
        bundle.cell_refs.setdefault(metadata["cell_id"], []).append(asset_ref)
    if metadata.get("figure_id"):
        bundle.figure_refs.setdefault(metadata["figure_id"], []).append(asset_ref)
    for figure_id in metadata.get("related_figure_ids", []):
        bundle.figure_refs.setdefault(figure_id, []).append(asset_ref)


def _write_asset_manifest(record: DocumentRecord, data_root: Path,
                          manifest_records: list[dict[str, Any]],
                          bundle: AssetBundle) -> bool:
    manifest_path = data_root / "assets" / record.doc_id / "assets.jsonl"
    temporary = manifest_path.with_name(f".{manifest_path.name}.tmp")
    try:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        content = "".join(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n"
                          for item in sorted(manifest_records, key=lambda item: item["element_id"]))
        temporary.write_text(content, encoding="utf-8")
        os.replace(temporary, manifest_path)
        return True
    except (OSError, UnicodeError) as exc:
        bundle.failures.extend(
            dict(item, error_type=type(exc).__name__, failure_reason=type(exc).__name__)
            for item in manifest_records)
        return False
    finally:
        temporary.unlink(missing_ok=True)
