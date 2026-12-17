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
from typing import Any, Literal, Self

from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from pydantic import BaseModel, ConfigDict, Field, model_validator
import pymupdf

from qy_rag.ingestion.image_binding import enrich_asset_sources
from qy_rag.schemas.document import CellImageRecord, DocumentRecord, FigureRecord
from qy_rag.schemas.evidence import NonblankText, PositiveInt, RawBoundingBox, Sha256
from qy_rag.schemas.image_enhancement import ImageEnhancementSettings
from qy_rag.storage.asset_manifest import source_pdf_name
from qy_rag.storage.stage_cache import file_sha256 as _file_sha256

_VECTOR_RENDER_DPI = 300
_ENHANCEMENT_ALGORITHM_VERSION = "3"
_NATIVE_IMAGE_MIN_IOU = 0.65
_NATIVE_IMAGE_AMBIGUITY_MARGIN = 0.02
_FIGURE_EDGE_TOLERANCE = 0.5


class VectorPageAssetSource(BaseModel):
    """描述由原 PDF 页面渲染出的无损来源派生图片。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    doc_id: NonblankText
    element_id: NonblankText
    figure_id: NonblankText
    source_pdf_name: NonblankText
    source_pdf_path: NonblankText
    source_pdf_sha256: Sha256
    source_path: NonblankText
    page_no: PositiveInt
    bbox: RawBoundingBox
    caption: None = None
    figure_title: NonblankText | None = None
    caption_refs: list[str] = Field(default_factory=list)
    parser_name: Literal["pymupdf"] = "pymupdf"
    parser_version: NonblankText
    asset_kind: Literal["figure"] = "figure"
    render_method: Literal["pymupdf_page"] = "pymupdf_page"
    render_dpi: PositiveInt

    @model_validator(mode="after")
    def validate_figure_identity(self) -> Self:
        if self.element_id != self.figure_id:
            raise ValueError("Vector page element_id must match figure_id")
        return self


class VectorPageRenderFailure(BaseModel):
    """保留矢量图页不可渲染的原因，不伪装成无图页面。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    doc_id: NonblankText
    source_pdf_name: NonblankText
    source_pdf_path: NonblankText
    page_no: PositiveInt | None = None
    error_type: NonblankText
    failure_reason: NonblankText


def _path_key(path: str | Path) -> str:
    return str(Path(path).resolve(strict=False)).casefold()


def _coordinate(value: float) -> str:
    text = format(Decimal(str(value)).quantize(Decimal("0.001")).normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace("-", "m").replace(".", "p") or "0"


def _bbox_name(bbox: list[float] | None) -> str:
    if bbox is None:
        return "xna_yna_xna_yna"
    return f"x{_coordinate(bbox[0])}_y{_coordinate(bbox[1])}_x{_coordinate(bbox[2])}_y{_coordinate(bbox[3])}"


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
        refs: list[str] = []
        for fid in figure_ids or []:
            refs.extend(self.figure_refs.get(fid, []))
        for eid in element_ids or []:
            refs.extend(self.cell_refs.get(eid, []))
            if ref := self.element_refs.get(eid):
                refs.append(ref)
        for sp in source_paths or []:
            if ref := self.source_refs.get(_path_key(sp)):
                refs.append(ref)
        return list(dict.fromkeys(refs))


def _source_path(value: str, data_dir: Path, source_base: Path | None) -> Path:
    source = Path(value).expanduser()
    if source.is_absolute():
        return source
    cands = ([source_base / source] if source_base else []) + [data_dir / source]
    if source_base is None and source.parts and source.parts[0] == data_dir.name:
        cands.append(data_dir.parent / source)
    return next((c for c in cands if c.is_file()), cands[0])


def _atomic_write(destination: Path, writer, tmp_name: str | None = None) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(tmp_name or f".{destination.name}.tmp")
    try:
        writer(tmp)
        os.replace(tmp, destination)
    finally:
        tmp.unlink(missing_ok=True)


def _enhancement_fingerprint(settings: ImageEnhancementSettings,
                             pdf_region: tuple[Path, int, list[float]] | None = None) -> str:
    profile: dict[str, Any] = {"algorithm_version": _ENHANCEMENT_ALGORITHM_VERSION,
                               "settings": settings.model_dump(mode="json")}
    if pdf_region:
        profile["pdf_region"] = {"source_sha256": _file_sha256(pdf_region[0]),
                                 "page_no": pdf_region[1], "bbox": pdf_region[2]}
    encoded = json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _enhance_pixels(original: Image.Image, settings: ImageEnhancementSettings) -> Image.Image:
    image = ImageOps.exif_transpose(original)
    has_alpha = "A" in image.getbands() or "transparency" in image.info
    image = image.convert("RGBA" if has_alpha else "RGB")
    alpha = image.getchannel("A") if has_alpha else None
    rgb = image.convert("RGB")
    if max(rgb.size) < settings.upscale_threshold and settings.upscale_factor > 1:
        rgb = rgb.resize((round(rgb.width * settings.upscale_factor), round(rgb.height * settings.upscale_factor)),
                         Image.Resampling.LANCZOS)
        if alpha is not None:
            alpha = alpha.resize(rgb.size, Image.Resampling.LANCZOS)
    lum, cb, cr = rgb.convert("YCbCr").split()
    lum = ImageEnhance.Brightness(ImageEnhance.Contrast(lum).enhance(settings.contrast)).enhance(settings.brightness)
    if settings.sharpen_radius > 0 and settings.sharpen_percent > 0:
        lum = lum.filter(ImageFilter.UnsharpMask(
            radius=settings.sharpen_radius, percent=settings.sharpen_percent, threshold=settings.sharpen_threshold))
    enhanced = Image.merge("YCbCr", (lum, cb, cr)).convert("RGB")
    if alpha is not None:
        enhanced.putalpha(alpha)
    return enhanced


def _render_pdf_region(pdf_path: Path, page_no: int, bbox: list[float]) -> Image.Image:
    if pdf_path.suffix.lower() != ".pdf":
        raise ValueError("Composite image source must be a PDF")
    with pymupdf.open(pdf_path) as doc:
        if not 1 <= page_no <= doc.page_count:
            raise ValueError("Composite image page is outside the source PDF")
        page = doc[page_no - 1]
        clip = pymupdf.Rect(bbox) & page.rect
        if clip.is_empty or clip.is_infinite:
            raise ValueError("Composite image region does not intersect the source page")
        pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=clip, alpha=False)
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def _enhance_image(source: Path, destination: Path, settings: ImageEnhancementSettings,
                   pdf_region: tuple[Path, int, list[float]] | None = None) -> bool:
    if pdf_region is None and destination.is_file():
        try:
            with Image.open(destination) as existing:
                existing.verify()
            return False
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    if pdf_region is None:
        with Image.open(source) as img:
            if getattr(img, "n_frames", 1) > 1:
                raise ValueError("Animated images retain the original display; no static enhancement")
            img.load()
            original = img.copy()
    else:
        original = _render_pdf_region(*pdf_region)
    enhanced = _enhance_pixels(original, settings)
    _atomic_write(destination, lambda tmp: enhanced.save(tmp, format="PNG", optimize=True))
    return pdf_region is not None


def _native_figure_title(record: DocumentRecord, figure: FigureRecord) -> str | None:
    if title := (figure.caption or "").strip():
        return title
    titles = {
        b.text.strip() for b in record.layout_blocks
        if b.kind == "caption" and b.page_number == figure.page_number and b.text.strip()
        and (b.figure_id == figure.figure_id or (b.source_ref and b.source_ref in figure.caption_refs))
    }
    return next(iter(titles)) if len(titles) == 1 else None


def persist_document_assets(record: DocumentRecord, *, data_dir: str | Path,
                            source_base: str | Path | None = None,
                            parser_version: str | dict[str, str] = "not-recorded",
                            enhancement_settings: ImageEnhancementSettings | None = None) -> AssetBundle:
    """持久化解析提取的图片资产及矢量图整页渲染图。"""
    data_root = Path(data_dir)
    base = Path(source_base) if source_base else None
    settings = enhancement_settings or ImageEnhancementSettings()
    bundle = AssetBundle()
    parser_sources = _figure_asset_sources(record, parser_version) + _cell_asset_sources(record, parser_version)
    normalized_count = len(parser_sources)
    sources = _merge_adjacent_figure_sources(record, parser_sources, data_root, base)
    bundle.failures.extend(_extract_native_images(record, sources, data_root, base))
    vector_sources, vector_failures = _render_vector_page_sources(record, data_root, base)
    sources.extend(s.model_dump(mode="json") for s in vector_sources)
    enrich_asset_sources(record, sources)
    extract_native_image_text(_source_path(record.source_path, data_root, base), sources)
    bundle.failures.extend(f.model_dump(mode="json") for f in vector_failures)
    manifest_records, suppressed = _persist_asset_sources(sources, record, data_root, base, bundle, settings)
    written = _write_asset_manifest(record, data_root, manifest_records, bundle)
    expected, persisted = len(sources) - suppressed, (len(manifest_records) if written else 0)
    raw_count = sum(record.parser_image_counts.values()) if record.parser_image_counts else None
    if (raw_count is not None and raw_count != normalized_count) or expected != persisted:
        logging.getLogger(__name__).warning(
            "Image count mismatch for %s: parser=%s, normalized=%d, persisted=%d",
            record.doc_id, raw_count, normalized_count, persisted)
    return bundle


def extract_native_image_text(pdf_path: Path, sources: list[dict[str, Any]]) -> None:
    """从已有 PDF 文本层提取图内标注，缺失和失败均保留明确状态。"""
    if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
        for s in sources:
            s["image_text_status"] = "source_pdf_unavailable"
        return
    try:
        with pymupdf.open(pdf_path) as doc:
            for s in sources:
                bbox, pno = s.get("bbox"), s.get("page_no")
                if not bbox:
                    s["image_text_status"] = "bbox_unavailable"
                elif type(pno) is not int or not 1 <= pno <= doc.page_count:
                    s["image_text_status"] = "invalid_page"
                else:
                    page = doc[pno - 1]
                    clip = pymupdf.Rect(bbox)
                    if clip.is_empty or clip.is_infinite or not (page.rect * page.derotation_matrix).contains(clip):
                        s["image_text_status"] = "invalid_bbox"
                    else:
                        text = page.get_text("text", clip=clip).strip()
                        s["image_text"] = text
                        s["image_text_status"] = "extracted" if text else "no_native_text"
    except (OSError, ValueError, RuntimeError) as exc:
        for s in sources:
            if "image_text_status" not in s:
                s["image_text_status"] = "extraction_failed"
                s["image_text_error_type"] = type(exc).__name__


def _parser_version(engine: str, parser_version: str | dict[str, str]) -> str:
    if not isinstance(parser_version, dict):
        return parser_version
    if "+" in engine:
        return ";".join(f"{n}={parser_version.get(n, 'not-recorded')}" for n in engine.split("+"))
    return parser_version.get(engine, "not-recorded")


def _figure_asset_sources(record: DocumentRecord, parser_version: str | dict[str, str]) -> list[dict[str, Any]]:
    return [{
        "element_id": f.figure_id, "figure_id": f.figure_id,
        "source_pdf_name": source_pdf_name(record.source_path), "source_path": f.image_path,
        "page_no": f.page_number, "bbox": f.bbox, "caption": None,
        "figure_title": _native_figure_title(record, f), "caption_refs": list(f.caption_refs),
        "related_element_ids": [b.block_id for b in record.layout_blocks
                                if b.figure_id == f.figure_id and b.kind != "picture" and b.text.strip()],
        "parser_name": f.engine or record.parser,
        "parser_version": _parser_version(f.engine or record.parser, parser_version),
        "source_ref": f.source_ref, "asset_kind": "figure",
    } for f in record.figures]


def _bbox_area(bbox: list[float] | tuple[float, ...]) -> float:
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _union_boxes(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _overlay_primary_index(images: list[CellImageRecord]) -> int | None:
    cands = [(i, img.bbox) for i, img in enumerate(images) if img.bbox is not None]
    if len(cands) < 2:
        return None
    p_idx, p_bbox = max(cands, key=lambda x: _bbox_area(x[1]))
    return None if any(_bbox_area(b) >= _bbox_area(p_bbox) * 0.25 for i, b in cands if i != p_idx) else p_idx


def _cell_asset_sources(record: DocumentRecord, parser_version: str | dict[str, str]) -> list[dict[str, Any]]:
    sources = []
    for table in record.tables:
        engine = table.engine or record.parser
        for cell in table.cells:
            images = cell.images or ([CellImageRecord(source_ref=cell.content_ref or cell.cell_image_path,
                                                      image_path=cell.cell_image_path, bbox=cell.bbox)]
                                     if cell.cell_image_path else [])
            overlay_primary = _overlay_primary_index(images)
            for idx, img in enumerate(images, 1):
                src: dict[str, Any] = {
                    "element_id": f"{cell.cell_id}_image_{idx:04d}", "cell_id": cell.cell_id,
                    "source_path": img.image_path, "page_no": cell.page_number, "bbox": img.bbox,
                    "caption": None, "parser_name": engine, "parser_version": _parser_version(engine, parser_version),
                    "source_ref": img.source_ref, "asset_kind": "table_cell_image",
                }
                if overlay_primary == idx - 1:
                    bbox = _union_boxes([i.bbox for i in images if i.bbox])
                    src.update(bbox=bbox, enhancement_pdf_path=record.source_path, enhancement_pdf_bbox=bbox,
                               _publish_pdf_region=True,
                               related_element_ids=[f"{cell.cell_id}_image_{ci:04d}" for ci in range(1, len(images) + 1)
                                                    if ci - 1 != overlay_primary])
                elif overlay_primary is not None:
                    src["_overlay_parent_element_id"] = f"{cell.cell_id}_image_{overlay_primary + 1:04d}"
                sources.append(src)
    return sources


def _figure_boxes_share_edge(a: list[float], b: list[float]) -> bool:
    t = _FIGURE_EDGE_TOLERANCE
    return (
        ((abs(a[2] - b[0]) <= t or abs(b[2] - a[0]) <= t) and abs(a[1] - b[1]) <= t and abs(a[3] - b[3]) <= t)
        or ((abs(a[3] - b[1]) <= t or abs(b[3] - a[1]) <= t) and abs(a[0] - b[0]) <= t and abs(a[2] - b[2]) <= t)
    )


def _merge_adjacent_figure_sources(record: DocumentRecord, sources: list[dict[str, Any]],
                                   data_root: Path, source_base: Path | None) -> list[dict[str, Any]]:
    source_pdf = _source_path(record.source_path, data_root, source_base)
    if not source_pdf.is_file():
        return sources
    by_id = {s["figure_id"]: s for s in sources if s.get("asset_kind") == "figure"}
    ordered = sorted(record.figures, key=lambda f: (f.reading_order, f.figure_id))
    paired: set[str] = set()
    pairs: list[tuple[FigureRecord, FigureRecord]] = []
    for i, f1 in enumerate(ordered):
        if f1.figure_id in paired or f1.bbox is None:
            continue
        for f2 in ordered[i + 1:]:
            if f2.figure_id not in paired and f2.bbox is not None and f1.page_number == f2.page_number and _figure_boxes_share_edge(f1.bbox, f2.bbox):
                pairs.append((f1, f2))
                paired.update((f1.figure_id, f2.figure_id))
                break
    merged_by_id, skipped_ids = {}, set()
    for f1, f2 in pairs:
        s1, s2 = by_id[f1.figure_id], by_id[f2.figure_id]
        bbox = _union_boxes([f1.bbox, f2.bbox])
        try:
            image = _render_pdf_region(source_pdf, f1.page_number, bbox)
        except (OSError, ValueError, RuntimeError) as exc:
            s1["enhancement_error"] = s2["enhancement_error"] = type(exc).__name__
            continue
        pdf_sha = _file_sha256(source_pdf)
        sig = hashlib.sha256(f"{pdf_sha}:{f1.page_number}:{bbox}".encode("utf-8")).hexdigest()[:12]
        dest = data_root / "assets" / record.doc_id / "derived" / f"{record.doc_id}_p{f1.page_number:04d}_composite_{sig}.png"
        _atomic_write(dest, lambda tmp: image.save(tmp, format="PNG"))
        titles = [s.get("figure_title") for s in (s1, s2) if s.get("figure_title")]
        rel = [eid for eid in dict.fromkeys(s1.get("related_element_ids", []) + [f1.figure_id, f2.figure_id]
                                            + s2.get("related_element_ids", [])) if eid != f1.figure_id]
        merged_by_id[f1.figure_id] = dict(
            s1, source_path=str(dest.resolve()), bbox=bbox, figure_title="；".join(titles) or None,
            related_element_ids=rel, related_figure_ids=[f2.figure_id], source_pdf_path=str(source_pdf.resolve()),
            source_pdf_sha256=pdf_sha, source_kind="pdf_vector", render_method="pymupdf_region",
            enhancement_pdf_path=str(source_pdf.resolve()), enhancement_pdf_bbox=bbox, raw_source_status="rendered_pdf_region",
        )
        skipped_ids.add(f2.figure_id)
    return [merged_by_id.get(s.get("figure_id"), s) for s in sources if s.get("figure_id") not in skipped_ids]


def _bbox_iou(a: list[float] | tuple[float, ...], b: list[float] | tuple[float, ...]) -> float:
    inter = _bbox_area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))
    union = _bbox_area(a) + _bbox_area(b) - inter
    return inter / union if union else 0.0


def _extract_native_images(record: DocumentRecord, sources: list[dict[str, Any]],
                           data_root: Path, source_base: Path | None) -> list[dict[str, Any]]:
    pdf_path = _source_path(record.source_path, data_root, source_base)
    if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
        return []
    failures: list[dict[str, Any]] = []
    used_by_page: dict[int, set[int]] = {}
    infos_by_page: dict[int, list[dict[str, Any]]] = {}
    try:
        pdf_sha = _file_sha256(pdf_path)
        with pymupdf.open(pdf_path) as doc:
            for meta in sources:
                if meta.get("asset_kind") not in {"figure", "table_cell_image"} or meta.get("render_method"):
                    continue
                meta.setdefault("raw_source_status", "no_embedded_object_match")
                meta.setdefault("source_pdf_name", source_pdf_name(record.source_path))
                meta.setdefault("source_pdf_path", str(pdf_path.resolve()))
                meta.setdefault("source_pdf_sha256", pdf_sha)
                pno, bbox = meta.get("page_no"), meta.get("bbox")
                if not isinstance(pno, int) or not isinstance(bbox, (list, tuple)) or len(bbox) != 4 or not 1 <= pno <= len(doc):
                    continue
                try:
                    if pno not in infos_by_page:
                        infos_by_page[pno] = doc[pno - 1].get_image_info(xrefs=True)
                    used = used_by_page.setdefault(pno, set())
                    cands = sorted(
                        ((i, info, _bbox_iou(bbox, info["bbox"])) for i, info in enumerate(infos_by_page[pno])
                         if i not in used and info.get("xref", 0) > 0 and len(info.get("bbox", ())) == 4),
                        key=lambda x: x[2], reverse=True,
                    )
                    if not cands or cands[0][2] < _NATIVE_IMAGE_MIN_IOU:
                        continue
                    if len(cands) > 1 and cands[0][2] - cands[1][2] < _NATIVE_IMAGE_AMBIGUITY_MARGIN:
                        meta["raw_source_status"] = "ambiguous_bbox_match"
                        continue
                    img_idx, img_info = cands[0][0], cands[0][1]
                    extracted = doc.extract_image(img_info["xref"])
                    img_bytes = extracted.get("image")
                    if not img_bytes:
                        meta["raw_source_status"] = "embedded_bytes_unavailable"
                    else:
                        chash = hashlib.sha256(img_bytes).hexdigest()
                        ext = re.sub(r"[^a-z0-9]", "", str(extracted.get("ext") or "").lower()) or "bin"
                        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", meta["element_id"])
                        rel = Path("assets") / record.doc_id / f"{safe_id}_pdf_xref{img_info['xref']}_{chash[:12]}.{ext}"
                        dest = data_root / rel
                        if not (dest.is_file() and _file_sha256(dest) == chash):
                            _atomic_write(dest, lambda tmp: tmp.write_bytes(img_bytes), f".{dest.name}.{chash[:12]}.tmp")
                        meta.update(raw_asset_ref=rel.as_posix(), raw_sha256=chash, pdf_image_xref=img_info["xref"],
                                    source_pdf_sha256=pdf_sha, raw_source_status="matched_pdf_image_object")
                    used.add(img_idx)
                except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                    failures.append(dict(meta, doc_id=record.doc_id, error_type=type(exc).__name__,
                                         failure_reason=f"Unable to preserve embedded PDF image ({type(exc).__name__})"))
    except (OSError, RuntimeError, ValueError) as exc:
        failures.append({
            "doc_id": record.doc_id, "source_pdf_name": source_pdf_name(record.source_path),
            "source_pdf_path": str(pdf_path.resolve()), "page_no": None, "error_type": type(exc).__name__,
            "failure_reason": f"Unable to inspect embedded PDF images ({type(exc).__name__})",
        })
    return failures


def _is_valid_page_render(path: Path, expected_size: tuple[int, int]) -> bool:
    if not path.is_file():
        return False
    try:
        with Image.open(path) as img:
            valid = img.format == "PNG" and abs(img.width - expected_size[0]) <= 1 and abs(img.height - expected_size[1]) <= 1
            img.verify()
        return valid
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def _render_page_image(page, destination: Path) -> None:
    exp = (round(page.rect.width * _VECTOR_RENDER_DPI / 72), round(page.rect.height * _VECTOR_RENDER_DPI / 72))
    if not _is_valid_page_render(destination, exp):
        _atomic_write(destination, lambda tmp: page.get_pixmap(dpi=_VECTOR_RENDER_DPI, alpha=False).save(tmp),
                      f".{destination.stem}.tmp.png")


def _vector_render_failure(record: DocumentRecord, pdf_name: str, pdf_path: Path,
                           page_no: int | None, error: Exception) -> VectorPageRenderFailure:
    return VectorPageRenderFailure(
        doc_id=record.doc_id, source_pdf_name=pdf_name, source_pdf_path=str(pdf_path.resolve()),
        page_no=page_no, error_type=type(error).__name__, failure_reason=type(error).__name__,
    )


def _render_vector_page_sources(record: DocumentRecord, data_root: Path, source_base: Path | None
                                ) -> tuple[list[VectorPageAssetSource], list[VectorPageRenderFailure]]:
    pdf_name = source_pdf_name(record.source_path)
    if not pdf_name:
        return [], []
    pdf_path = _source_path(record.source_path, data_root, source_base)
    if pdf_path.suffix.lower() != ".pdf":
        return [], []
    if not pdf_path.is_file():
        return [], [_vector_render_failure(record, pdf_name, pdf_path, None, FileNotFoundError("Source PDF is missing"))]
    rendered, failures = [], []
    try:
        pdf_sha = _file_sha256(pdf_path)
        with pymupdf.open(pdf_path) as doc:
            for pno, page in enumerate(doc, 1):
                try:
                    fid = f"{record.doc_id}_vector_page_{pno:04d}"
                    dest = data_root / "assets" / record.doc_id / f"{record.doc_id}_p{pno:04d}_vector_{pdf_sha[:12]}_{_VECTOR_RENDER_DPI}dpi.png"
                    _render_page_image(page, dest)
                    rendered.append(VectorPageAssetSource(
                        doc_id=record.doc_id, element_id=fid, figure_id=fid, source_pdf_name=pdf_name,
                        source_pdf_path=str(pdf_path.resolve()), source_pdf_sha256=pdf_sha,
                        source_path=str(dest.resolve()), page_no=pno,
                        bbox=(page.rect.x0, page.rect.y0, page.rect.x1, page.rect.y1),
                        figure_title=Path(pdf_name).stem, parser_version=pymupdf.VersionBind,
                        render_dpi=_VECTOR_RENDER_DPI,
                    ))
                except (OSError, RuntimeError, ValueError) as exc:
                    failures.append(_vector_render_failure(record, pdf_name, pdf_path, pno, exc))
    except (OSError, RuntimeError, ValueError) as exc:
        failures.append(_vector_render_failure(record, pdf_name, pdf_path, None, exc))
    return rendered, failures


def _copy_asset_source(source: Path, data_root: Path, doc_id: str,
                       metadata: dict[str, Any], content_hash: str) -> tuple[Path, str, str]:
    ext = source.suffix.lower() or ".bin"
    stem = f"{doc_id}_p{metadata['page_no'] or 0:04d}_{_bbox_name(metadata['bbox'])}"
    if metadata.get("cell_id"):
        stem += f"_{metadata['element_id']}"
    rel_dir = Path("assets") / doc_id
    dest = data_root / rel_dir / f"{stem}{ext}"
    if dest.exists() and _file_sha256(dest) != content_hash:
        dest = dest.with_name(f"{stem}_{content_hash[:12]}{ext}")
    if not (dest.is_file() and _file_sha256(dest) == content_hash):
        _atomic_write(dest, lambda tmp: shutil.copyfile(source, tmp), f".{dest.name}.{content_hash[:12]}.tmp")
    return dest, (rel_dir / dest.name).as_posix(), stem


def _enhance_asset(destination: Path, data_root: Path, doc_id: str, stem: str, content_hash: str,
                   saved: dict[str, Any], settings: ImageEnhancementSettings,
                   pdf_region: tuple[Path, int, list[float]] | None = None) -> None:
    try:
        fp = _enhancement_fingerprint(settings, pdf_region)
        ref = (Path("assets") / doc_id / "enhanced" / f"{stem}_{content_hash[:12]}_v{_ENHANCEMENT_ALGORITHM_VERSION}_{fp}.png").as_posix()
        saved.update(enhancement_algorithm_version=_ENHANCEMENT_ALGORITHM_VERSION, enhancement_fingerprint=fp,
                     enhancement_settings=settings.model_dump(mode="json"))
        region_used = _enhance_image(destination, data_root / ref, settings, pdf_region)
        saved["enhanced_ref"] = ref
        if region_used:
            saved["enhancement_source"] = "pdf_region"
    except (OSError, ValueError, RuntimeError, Image.DecompressionBombError) as exc:
        saved["enhancement_error"] = type(exc).__name__


def _persist_asset_source(metadata: dict[str, Any], record: DocumentRecord, data_root: Path,
                          source_base: Path | None, settings: ImageEnhancementSettings) -> tuple[dict[str, Any], Path, str]:
    original = metadata.get("source_path") or ""
    source = _source_path(original, data_root, source_base) if original else data_root
    if not source.is_file():
        raw_ref = metadata.get("raw_asset_ref")
        raw_src = _source_path(raw_ref, data_root, None) if raw_ref else data_root
        if not raw_src.is_file():
            raise FileNotFoundError("Parser did not provide an image path" if not original else f"Extracted image is missing: {source}")
        source, original = raw_src, raw_ref
    ep, pno, eb = metadata.get("enhancement_pdf_path"), metadata.get("page_no"), metadata.get("enhancement_pdf_bbox")
    if ep is None and eb is None and not metadata.get("_publish_pdf_region"):
        pdf_region = None
    elif not isinstance(ep, str) or not ep or not isinstance(pno, int) or not isinstance(eb, list):
        raise ValueError("Composite image requires a source PDF, page and region")
    else:
        pdf_region = (_source_path(ep, data_root, source_base), pno, eb)
    if metadata.get("_publish_pdf_region") and pdf_region is not None:
        image = _render_pdf_region(*pdf_region)
        raw_ref = metadata.get("raw_asset_ref")
        raw_src = _source_path(raw_ref, data_root, None) if raw_ref else None
        if raw_src is not None and raw_src.is_file():
            raw_hash = _file_sha256(raw_src)
        else:
            raw_dest, raw_ref, _ = _copy_asset_source(source, data_root, record.doc_id, metadata, _file_sha256(source))
            raw_hash = _file_sha256(raw_dest)
        dest_dir = data_root / "assets" / record.doc_id / "derived"
        dest_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", metadata["element_id"])
        sig = hashlib.sha256(f"{pdf_region[1]}:{pdf_region[2]}:{_file_sha256(pdf_region[0])}".encode("utf-8")).hexdigest()[:12]
        dest = dest_dir / f"{safe_id}_composite_{sig}.png"
        _atomic_write(dest, lambda tmp: image.save(tmp, format="PNG"))
        chash = _file_sha256(dest)
        saved = dict(metadata, doc_id=record.doc_id, asset_ref=dest.resolve().relative_to(data_root.resolve()).as_posix(),
                     raw_asset_ref=raw_ref, raw_sha256=raw_hash, source_kind="embedded_raster", content_sha256=chash)
        for k in ("_publish_pdf_region", "_overlay_parent_element_id"):
            saved.pop(k, None)
        _enhance_asset(dest, data_root, record.doc_id, dest.stem, chash, saved, settings, pdf_region)
        return saved, source, original
    chash = _file_sha256(source)
    if metadata.get("render_method"):
        dest = source.resolve()
        if not dest.is_relative_to((data_root / "assets" / record.doc_id).resolve()):
            raise ValueError("Rendered vector asset escaped its document asset directory")
        asset_ref, stem = dest.relative_to(data_root.resolve()).as_posix(), dest.stem
    else:
        dest, asset_ref, stem = _copy_asset_source(source, data_root, record.doc_id, metadata, chash)
    saved = dict(metadata, doc_id=record.doc_id, asset_ref=asset_ref, content_sha256=chash)
    if "enhancement_error" not in saved:
        _enhance_asset(dest, data_root, record.doc_id, stem, chash, saved, settings, pdf_region)
    return saved, source, original


def _persist_asset_sources(sources: list[dict[str, Any]], record: DocumentRecord, data_root: Path,
                           source_base: Path | None, bundle: AssetBundle,
                           settings: ImageEnhancementSettings) -> tuple[list[dict[str, Any]], int]:
    manifest_records, overlay_refs, suppressed = [], {}, 0
    for meta in sorted(sources, key=lambda x: (x["page_no"] or 0, 0 if x.get("related_element_ids") else 1, x["element_id"])):
        parent = meta.get("_overlay_parent_element_id")
        if parent in overlay_refs:
            ref = overlay_refs[parent]
            if sp := meta.get("source_path"):
                bundle.source_refs[_path_key(sp)] = ref
            bundle.element_refs[meta["element_id"]] = ref
            suppressed += 1
            continue
        try:
            saved, src, orig = _persist_asset_source(meta, record, data_root, source_base, settings)
        except (OSError, ValueError, RuntimeError) as exc:
            bundle.failures.append(dict(meta, doc_id=record.doc_id, error_type=type(exc).__name__, failure_reason=type(exc).__name__))
            continue
        bundle.records.append(saved)
        manifest_records.append(saved)
        ref = saved["asset_ref"]
        bundle.source_refs[_path_key(orig)] = bundle.source_refs[_path_key(src)] = ref
        bundle.element_refs[meta["element_id"]] = ref
        if cid := meta.get("cell_id"):
            bundle.cell_refs.setdefault(cid, []).append(ref)
        if fid := meta.get("figure_id"):
            bundle.figure_refs.setdefault(fid, []).append(ref)
        for rfid in meta.get("related_figure_ids", []):
            bundle.figure_refs.setdefault(rfid, []).append(ref)
        if meta.get("related_element_ids") and saved.get("enhancement_source") == "pdf_region":
            overlay_refs[meta["element_id"]] = ref
    return manifest_records, suppressed


def _write_asset_manifest(record: DocumentRecord, data_root: Path,
                          manifest_records: list[dict[str, Any]], bundle: AssetBundle) -> bool:
    manifest_path = data_root / "assets" / record.doc_id / "assets.jsonl"
    try:
        content = "".join(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n"
                          for item in sorted(manifest_records, key=lambda x: x["element_id"]))
        _atomic_write(manifest_path, lambda tmp: tmp.write_text(content, encoding="utf-8"))
        return True
    except (OSError, UnicodeError) as exc:
        bundle.failures.extend(dict(item, error_type=type(exc).__name__, failure_reason=type(exc).__name__)
                               for item in manifest_records)
        return False
