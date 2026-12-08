"""生成图片资产人工复核对照材料并将裁决安全写回 Gold。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re

import pymupdf
from PIL import Image, ImageDraw, ImageFont

from evaluation.assets.adapter import read_asset_manifest
from evaluation.assets.evaluate import _resolve_gold_pdf, evaluate_image_assets
from evaluation.gold_set import load_gold_sample, without_gold_metadata
from evaluation.schemas.image_asset_evaluation import ImageAssetGold, ImageAssetRecord


_IMAGE_REVIEW_STATUSES = {
    "pending", "correct_complete", "incomplete", "abnormal", "uncertain",
}
_ASSET_REVIEW_STATUSES = {
    "pending", "matched", "false_positive", "fragment", "page_render", "uncertain",
}
_CANVAS_SIZE = (1600, 850)
_PANEL_WIDTH = 790
_HEADER_HEIGHT = 76
_PANEL_HEIGHT = 748


@dataclass(frozen=True)
class ImageReviewArtifacts:
    """本次人工复核所需的 HTML、裁剪对照图和 JSON 模板。"""

    index_path: Path
    template_path: Path
    image_paths: tuple[Path, ...]
    comparison_count: int


def generate_image_review_artifacts(
    gold: ImageAssetGold,
    assets_path: Path | None,
    output_dir: Path,
    *,
    sample_id: str | None = None,
    pdf_root: Path | None = None,
) -> ImageReviewArtifacts:
    """按 Gold 与当前清单生成 PDF 区域和提取资产的左右对照。"""
    records = [] if assets_path is None else [
        record for record in read_asset_manifest(assets_path)
        if record.doc_id == gold.doc_id
    ]
    report = None if assets_path is None else evaluate_image_assets(
        gold, assets_path, pdf_root,
    )
    source_pdf = _resolve_gold_pdf(gold, records, pdf_root)
    output_dir.mkdir(parents=True, exist_ok=True)
    comparisons_dir = output_dir / "comparisons"
    comparisons_dir.mkdir(parents=True, exist_ok=True)
    assets_by_id = {record.asset_id: record for record in records}
    page_render_ids = set(report.page_render_asset_ids) if report else set()
    rows = _comparison_rows(gold, report, records, page_render_ids) if report else (
        _empty_scope_rows(gold)
    )
    image_paths = []
    for number, row in enumerate(rows, start=1):
        image_path = comparisons_dir / f"comparison_{number:03d}.png"
        _write_comparison_image(row, source_pdf, image_path)
        image_paths.append(image_path)
        row["image_path"] = image_path.relative_to(output_dir).as_posix()
    template = _review_template(
        gold, sample_id, assets_path, rows, records, page_render_ids,
    )
    template_path = output_dir / "review_template.json"
    _write_or_preserve_review_template(template_path, template)
    index_path = output_dir / "index.html"
    index_path.write_text(
        _render_index(gold, report, rows, template_path.name), encoding="utf-8",
    )
    return ImageReviewArtifacts(index_path, template_path, tuple(image_paths), len(rows))


def apply_asset_review_to_gold_set(
    gold_set_path: Path,
    assets_path: Path | None,
    template_path: Path,
    *,
    sample_id: str,
    reviewer: str,
    reviewed_at: str | None = None,
) -> None:
    """校验复核模板身份和覆盖后，将人工裁决原位写入 Gold。"""
    if not reviewer.strip():
        raise ValueError("reviewer must be a non-empty string")
    gold_set = _read_json_object(gold_set_path)
    template = _read_json_object(template_path)
    if template.get("sample_id") != sample_id:
        raise ValueError("review template sample_id does not match the requested Gold sample")
    actual_manifest_hash = _sha256_file(assets_path) if assets_path else None
    if template.get("assets_manifest_sha256") != actual_manifest_hash:
        raise ValueError("assets manifest changed after the review template was generated")
    module = _asset_gold_module(gold_set)
    sample = _find_gold_sample(module, sample_id)
    gold_sample = load_gold_sample(gold_set_path, "assets", sample_id)
    gold = ImageAssetGold.model_validate(without_gold_metadata(gold_sample))
    if template.get("source_pdf_sha256") != gold.source_pdf_sha256:
        raise ValueError("review template source PDF does not match the Gold sample")
    if template.get("gold_sample_sha256") != _gold_sample_sha256(gold):
        raise ValueError("review template Gold labels changed after the template was generated")
    records = [] if assets_path is None else read_asset_manifest(assets_path)
    scoped_records = _scoped_asset_records(records, sample)
    known_assets = {record.asset_id for record in scoped_records}
    record_by_id = {record.asset_id: record for record in scoped_records}
    _validate_asset_file_snapshots(template.get("asset_reviews"), record_by_id)
    image_reviews = _validated_reviews(
        template.get("image_reviews"),
        {image["image_id"] for image in sample.get("images", [])},
        _IMAGE_REVIEW_STATUSES, "image_id",
    )
    _validate_image_review_assets(image_reviews, gold, record_by_id)
    asset_reviews = _validated_reviews(
        template.get("asset_reviews"), known_assets,
        _ASSET_REVIEW_STATUSES, "asset_id",
    )
    timestamp = reviewed_at or datetime.now(timezone.utc).isoformat()
    _apply_image_reviews(sample, image_reviews, reviewer, timestamp)
    sample["asset_reviews"] = [
        {
            "asset_id": review["asset_id"], "status": review["status"],
            "image_category": review.get("image_category", "unknown"),
            "in_table": review.get("in_table"),
            "asset_file_sha256": review.get("asset_file_sha256"),
            "reviewer": reviewer, "reviewed_at": timestamp,
            "notes": review.get("notes"),
        }
        for review in asset_reviews
    ]
    scope_reviewed = template.get("scope_reviewed") is True
    has_pending = any(
        item["status"] in {"pending", "uncertain"} for item in image_reviews + asset_reviews
    )
    sample["scope_reviewed"] = scope_reviewed
    sample["reviewer"] = reviewer if scope_reviewed else None
    sample["reviewed_at"] = timestamp if scope_reviewed else None
    sample["reviewed"] = scope_reviewed and not has_pending
    if sample["reviewed"] and sample.get("annotation_status") == "candidate":
        sample["annotation_status"] = "active"
    validated_payload = dict(gold_sample)
    validated_payload.update(sample)
    validated_sample = ImageAssetGold.model_validate(
        without_gold_metadata(validated_payload)
    )
    annotation_status = sample.get("annotation_status", "active")
    sample.clear()
    sample.update(validated_sample.model_dump(mode="json"))
    sample.pop("source_pdf_path", None)
    sample.pop("source_pdf_sha256", None)
    sample["sample_id"] = sample_id
    sample["annotation_status"] = annotation_status
    _write_json_atomically(gold_set_path, gold_set)


def _comparison_rows(gold, report, records, page_render_ids):
    pairs = {match.image_id: match.asset_id for match in report.matches}
    findings_by_image = {
        finding.image_id: finding.code for finding in report.findings if finding.image_id
    }
    findings_by_asset: dict[str, str] = {}
    for finding in report.findings:
        if finding.asset_id:
            findings_by_asset[finding.asset_id] = finding.code
    rows = []
    used_assets: set[str] = set()
    for image in gold.images:
        asset_id = pairs.get(image.image_id)
        asset = next((record for record in records if record.asset_id == asset_id), None)
        if asset_id:
            used_assets.add(asset_id)
        rows.append({
            "kind": "matched" if asset_id else _unmatched_gold_kind(
                findings_by_image.get(image.image_id),
            ),
            "image_id": image.image_id, "asset_id": asset_id,
            "page_no": image.page_no, "bbox": image.bbox,
            "bbox_normalized": image.bbox_normalized,
            "image_category": image.image_category, "in_table": image.in_table,
            "review_status": image.content_review.status,
            "record": asset,
        })
    for asset in records:
        if asset.asset_id in used_assets:
            continue
        if asset.page_no is not None and gold.scope_pages and asset.page_no not in gold.scope_pages:
            continue
        kind = "page_render" if asset.asset_id in page_render_ids else (
            "unaligned_asset" if findings_by_asset.get(asset.asset_id) in {
                "ASSET_UNALIGNED", "ASSET_VERSION_UNALIGNED",
            } else "extra_asset"
        )
        rows.append({
            "kind": kind, "image_id": None, "asset_id": asset.asset_id,
            "page_no": asset.page_no, "bbox": asset.bbox,
            "bbox_normalized": None, "image_category": asset.image_category,
            "in_table": asset.in_table, "review_status": "pending", "record": asset,
        })
    return rows


def _empty_scope_rows(gold):
    rows = [{
        "kind": "missing", "image_id": image.image_id, "asset_id": None,
        "page_no": image.page_no, "bbox": image.bbox,
        "bbox_normalized": image.bbox_normalized,
        "image_category": image.image_category, "in_table": image.in_table,
        "review_status": image.content_review.status, "record": None,
    } for image in gold.images]
    if rows:
        return rows
    return [{
        "kind": "empty_scope_page", "image_id": None, "asset_id": None,
        "page_no": page_no, "bbox": None, "bbox_normalized": None,
        "image_category": None, "in_table": None, "review_status": "pending",
        "record": None,
    } for page_no in gold.scope_pages or []]


def _unmatched_gold_kind(finding_code: str | None) -> str:
    if finding_code in {"IMAGE_UNALIGNED", "IMAGE_VERSION_UNALIGNED"}:
        return "unaligned_gold"
    return "missing"


def _write_comparison_image(row, source_pdf: Path | None, output_path: Path) -> None:
    canvas = Image.new("RGB", _CANVAS_SIZE, "white")
    draw = ImageDraw.Draw(canvas)
    font = _font(24)
    small_font = _font(18)
    draw.text((18, 18), "Original PDF region", fill="black", font=font)
    draw.text((_PANEL_WIDTH + 18, 18), "Extracted asset", fill="black", font=font)
    _draw_panel_border(draw, 12, _HEADER_HEIGHT, _PANEL_WIDTH - 8, _PANEL_HEIGHT)
    _draw_panel_border(draw, _PANEL_WIDTH + 8, _HEADER_HEIGHT, 2 * _PANEL_WIDTH - 4, _PANEL_HEIGHT)
    page_no = row.get("page_no")
    source_image = _source_crop(source_pdf, page_no, row.get("bbox"), row.get("bbox_normalized"))
    asset = row.get("record")
    extracted_image = _asset_image(asset)
    _paste_fit(canvas, source_image, (24, _HEADER_HEIGHT + 12, _PANEL_WIDTH - 20, _PANEL_HEIGHT - 12))
    _paste_fit(canvas, extracted_image, (_PANEL_WIDTH + 20, _HEADER_HEIGHT + 12,
                                         2 * _PANEL_WIDTH - 16, _PANEL_HEIGHT - 12))
    draw.text((20, _CANVAS_SIZE[1] - 56), _row_label(row), fill="black", font=small_font)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, format="PNG")


def _source_crop(source_pdf, page_no, bbox, bbox_normalized):
    if source_pdf is None or page_no is None:
        return _placeholder("Source PDF unavailable")
    try:
        with pymupdf.open(source_pdf) as document:
            if page_no < 1 or page_no > document.page_count:
                return _placeholder("Page outside source PDF")
            page = document[page_no - 1]
            rect = _visible_bbox(page, bbox, bbox_normalized)
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(1.4, 1.4), clip=rect, alpha=False)
            return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    except (OSError, ValueError, RuntimeError):
        return _placeholder("Source PDF crop failed")


def _visible_bbox(page, bbox, bbox_normalized):
    if bbox_normalized is not None:
        x0, y0, x1, y1 = bbox_normalized
        rect = page.rect
        return pymupdf.Rect(
            rect.x0 + x0 * rect.width, rect.y0 + y0 * rect.height,
            rect.x0 + x1 * rect.width, rect.y0 + y1 * rect.height,
        )
    if bbox is not None:
        return pymupdf.Rect(bbox)
    return page.rect


def _asset_image(record):
    if record is None or record.asset_path is None:
        return _placeholder("No matched extracted asset")
    try:
        with Image.open(record.asset_path) as source:
            return source.convert("RGB")
    except (OSError, ValueError):
        return _placeholder("Extracted asset missing or unreadable")


def _placeholder(label):
    image = Image.new("RGB", (640, 420), (242, 244, 247))
    draw = ImageDraw.Draw(image)
    draw.text((24, 24), label, font=_font(24), fill=(110, 20, 20))
    return image


def _paste_fit(canvas, image, bounds):
    left, top, right, bottom = bounds
    image.thumbnail((right - left, bottom - top))
    x = left + (right - left - image.width) // 2
    y = top + (bottom - top - image.height) // 2
    canvas.paste(image, (x, y))


def _draw_panel_border(draw, left, top, right, bottom):
    draw.rectangle((left, top, right, bottom), outline=(120, 120, 120), width=2)


def _font(size):
    try:
        return ImageFont.truetype("arial.ttf", size)
    except OSError:
        return ImageFont.load_default()


def _row_label(row):
    table = "table" if row.get("in_table") else "not-table/unknown"
    return (f"{row.get('kind')} | page {row.get('page_no')} | image={row.get('image_id')} | "
            f"asset={row.get('asset_id')} | category={row.get('image_category')} | {table}")


def _review_template(gold, sample_id, assets_path, rows, records, page_render_ids):
    matched_asset_ids = {row["asset_id"] for row in rows
                         if row["image_id"] and row["asset_id"]}
    assets_by_id = {record.asset_id: record for record in records}
    scope_records = [record for record in records if (
        not gold.scope_pages or record.page_no is None or record.page_no in gold.scope_pages
    )]
    return {
        "schema_version": "1.0", "sample_id": sample_id,
        "doc_id": gold.doc_id, "source_pdf_sha256": gold.source_pdf_sha256,
        "gold_sample_sha256": _gold_sample_sha256(gold),
        "assets_manifest_sha256": _sha256_file(assets_path) if assets_path else None,
        "scope_pages": gold.scope_pages, "scope_reviewed": False,
        "image_reviews": [
            {
                "image_id": image.image_id,
                "asset_id": next((row["asset_id"] for row in rows
                                  if row["image_id"] == image.image_id), None),
                "asset_file_sha256": _record_file_sha256(assets_by_id.get(
                    next((row["asset_id"] for row in rows
                          if row["image_id"] == image.image_id), None),
                )),
                "status": "pending", "notes": None,
            } for image in gold.images
        ],
        "asset_reviews": [
            {
                "asset_id": asset.asset_id, "suggested_status": (
                    "page_render" if asset.asset_id in page_render_ids else
                    "matched" if asset.asset_id in matched_asset_ids else "unmatched_candidate"
                ),
                "image_category": asset.image_category or "unknown",
                "in_table": asset.in_table,
                "asset_file_sha256": _record_file_sha256(asset),
                "status": "pending", "notes": None,
            } for asset in scope_records
        ],
    }


def _render_index(gold, report, rows, template_name):
    cards = []
    for row in rows:
        image_path = html.escape(row["image_path"], quote=True)
        label = html.escape(_row_label(row))
        cards.append(
            f'<section><h2>{label}</h2><p>Content review: '
            f'{html.escape(row["review_status"])}</p>'
            f'<img src="{image_path}" alt="{label}"></section>'
        )
    summary = (
        f"Gold images: {len(gold.images)}; no asset manifest; scope pages: "
        f"{len(gold.scope_pages or [])}; formal metrics unavailable"
        if report is None else
        f"Gold images: {report.gold_image_count}; assets: {report.asset_instance_count}; "
        f"TP/FP/FN: {report.image_metrics.true_positive}/"
        f"{report.image_metrics.false_positive}/{report.image_metrics.false_negative}; "
        f"reviewed: {report.reviewed}; F1: {report.image_metrics.f1.value}"
    )
    return "<!doctype html>\n<html lang=\"en\"><meta charset=\"utf-8\"><title>Image review</title>" \
        "<style>body{font-family:Arial,sans-serif;max-width:1100px;margin:2rem auto}" \
        "section{border-top:1px solid #bbb;padding:1rem 0}img{width:100%;height:auto}" \
        "code{overflow-wrap:anywhere}</style><body>" \
        f"<h1>Image asset review: {html.escape(gold.doc_id)}</h1>" \
        f"<p>{html.escape(summary)}</p><p>Review template: <code>{html.escape(template_name)}</code></p>" \
        "<p>Candidate metrics remain provisional until the Gold scope and labels are reviewed.</p>" \
        + "\n".join(cards) + "</body></html>\n"


def _read_json_object(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON root must be an object: {path}")
    return value


def _asset_gold_module(gold_set: dict[str, object]) -> dict[str, object]:
    module_gold = gold_set.get("module_gold")
    if not isinstance(module_gold, dict):
        raise ValueError("Gold set must contain a module_gold object")
    module = module_gold.get("assets")
    if not isinstance(module, dict):
        raise ValueError("Gold set must contain module_gold.assets")
    return module


def _find_gold_sample(module: dict[str, object], sample_id: str) -> dict[str, object]:
    samples = module.get("samples", [])
    if not isinstance(samples, list):
        raise ValueError("module_gold.assets.samples must be an array")
    found = [sample for sample in samples
             if isinstance(sample, dict) and sample.get("sample_id") == sample_id
             and sample.get("annotation_status") != "superseded"]
    if len(found) != 1:
        raise ValueError(f"Gold sample {sample_id!r} matched {len(found)} records")
    return found[0]


def _scoped_asset_records(records, sample: dict[str, object]):
    doc_id = sample.get("doc_id")
    pages = set(sample.get("scope_pages") or [])
    return [record for record in records if (
        record.doc_id == doc_id
        and (not pages or record.page_no is None or record.page_no in pages)
    )]


def _validated_reviews(records, expected_ids, allowed_statuses, key):
    if not isinstance(records, list):
        raise ValueError(f"review template {key} entries must be an array")
    by_id = {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError(f"review template {key} entry must be an object")
        item_id = record.get(key)
        status = record.get("status")
        if not isinstance(item_id, str) or item_id not in expected_ids:
            raise ValueError(f"review template contains unknown {key}: {item_id!r}")
        if item_id in by_id:
            raise ValueError(f"review template repeats {key}: {item_id}")
        if status not in allowed_statuses:
            raise ValueError(f"review template has invalid status for {item_id}: {status!r}")
        notes = record.get("notes")
        if status in {"incomplete", "abnormal", "uncertain", "false_positive", "fragment"} \
                and not (isinstance(notes, str) and notes.strip()):
            raise ValueError(f"review notes are required for {item_id} with status {status}")
        by_id[item_id] = record
    if set(by_id) != expected_ids:
        missing = sorted(expected_ids - set(by_id))
        raise ValueError(f"review template is missing {key} entries: {missing}")
    return [by_id[item_id] for item_id in sorted(by_id)]


def _apply_image_reviews(sample, reviews, reviewer, timestamp):
    review_by_id = {review["image_id"]: review for review in reviews}
    for image in sample.get("images", []):
        review = review_by_id[image["image_id"]]
        image["content_review"] = {
            "status": review["status"], "asset_id": review.get("asset_id"),
            "asset_file_sha256": review.get("asset_file_sha256"),
            "reviewer": reviewer, "reviewed_at": timestamp,
            "notes": review.get("notes"),
        }


def _validate_asset_file_snapshots(template_records, records_by_id):
    if not isinstance(template_records, list):
        raise ValueError("review template asset_reviews entries must be an array")
    snapshots = {}
    for entry in template_records:
        if not isinstance(entry, dict) or not isinstance(entry.get("asset_id"), str):
            raise ValueError("review template asset snapshot entry is invalid")
        asset_id = entry["asset_id"]
        if asset_id in snapshots:
            raise ValueError(f"review template repeats asset snapshot: {asset_id}")
        snapshots[asset_id] = entry.get("asset_file_sha256")
    if set(snapshots) != set(records_by_id):
        raise ValueError("review template does not cover the current scoped asset records")
    for asset_id, record in records_by_id.items():
        if snapshots[asset_id] != _record_file_sha256(record):
            raise ValueError(f"asset file changed after review template generation: {asset_id}")


def _validate_image_review_assets(reviews, gold, records_by_id):
    images = {image.image_id: image for image in gold.images}
    for review in reviews:
        asset_id = review.get("asset_id")
        if asset_id is None:
            if review["status"] == "correct_complete":
                raise ValueError("correct_complete image review requires an asset_id")
            continue
        record = records_by_id.get(asset_id)
        if record is None:
            raise ValueError(f"image review references an asset outside the Gold scope: {asset_id}")
        image = images[review["image_id"]]
        if review.get("asset_file_sha256") != _record_file_sha256(record):
            raise ValueError(f"image review asset digest differs: {asset_id}")
        if record.page_no != image.page_no:
            raise ValueError(f"image review asset is on another page: {asset_id}")


def _record_file_sha256(record):
    if record is None or record.asset_path is None:
        return None
    try:
        return _sha256_file(Path(record.asset_path))
    except OSError:
        return None


def _gold_sample_sha256(gold: ImageAssetGold) -> str:
    serialized = json.dumps(
        gold.model_dump(mode="json"), ensure_ascii=False, sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _write_or_preserve_review_template(path: Path, expected: dict[str, object]) -> None:
    if path.is_file():
        existing = _read_json_object(path)
        has_edits = _template_has_edits(existing, expected)
        identity_fields = (
            "sample_id", "doc_id", "source_pdf_sha256", "gold_sample_sha256",
            "assets_manifest_sha256", "scope_pages",
        )
        same_identity = all(existing.get(field) == expected.get(field)
                            for field in identity_fields)
        if (has_edits and same_identity
                and _template_static(existing) == _template_static(expected)):
            return
    _write_json_atomically(path, expected)


def _template_has_edits(existing, expected) -> bool:
    if existing.get("scope_reviewed") is True:
        return True
    for field in ("image_reviews", "asset_reviews"):
        prior = existing.get(field, [])
        fresh = expected.get(field, [])
        if not isinstance(prior, list) or not isinstance(fresh, list):
            return True
        expected_by_id = {item.get("image_id", item.get("asset_id")): item
                          for item in fresh if isinstance(item, dict)}
        for item in prior:
            if not isinstance(item, dict):
                return True
            key = item.get("image_id", item.get("asset_id"))
            baseline = expected_by_id.get(key)
            if baseline is None:
                return True
            if (item.get("status", "pending") != "pending" or item.get("notes")
                    or item.get("asset_id") != baseline.get("asset_id")
                    or item.get("image_category", "unknown") != baseline.get("image_category", "unknown")
                    or item.get("in_table") != baseline.get("in_table")):
                return True
        if {item.get("image_id", item.get("asset_id")) for item in prior
                if isinstance(item, dict)} != set(expected_by_id):
            return True
    return False


def _template_static(template):
    static = dict(template)
    static["scope_reviewed"] = False
    for field in ("image_reviews", "asset_reviews"):
        rows = []
        for item in template.get(field, []):
            if not isinstance(item, dict):
                rows.append(item)
                continue
            row = dict(item)
            for key in ("status", "notes", "image_category", "in_table"):
                row.pop(key, None)
            if field == "image_reviews":
                row.pop("asset_id", None)
                row.pop("asset_file_sha256", None)
            rows.append(row)
        static[field] = rows
    return static


def _write_json_atomically(path: Path, value: dict[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    os.replace(temporary, path)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
