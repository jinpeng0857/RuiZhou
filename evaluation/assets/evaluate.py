"""编排图片资产评估并构造最终报告。"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pymupdf

from evaluation.assets.adapter import read_asset_manifest
from evaluation.assets.artifact_diagnostics import inspect_asset_artifacts
from evaluation.assets.asset_audit import (
    _audit_assets,
    _display_findings,
    _enrich_source_metadata,
    _title_findings,
    _unknown_version_findings,
    _version_findings,
)
from evaluation.assets.asset_metrics import (
    _confirmed_title,
    _enhancement_metrics,
    _extraction_metrics,
    _ratio,
    _title_rate,
)
from evaluation.assets.evaluation_state import (
    _AuditCache,
    _EvaluationContext,
    _EvaluationMetrics,
    _Matches,
)
from evaluation.assets.image_matching import (
    _BBOX_IOU_THRESHOLD,
    _bbox_iou,
    _match_findings,
    _match_instances,
)
from evaluation.assets.relation_audit import _relation_findings, _relation_metrics
from evaluation.schemas.image_asset_evaluation import (
    AssetArtifactCheck,
    EnhancementMetrics,
    ExtractionMetrics,
    ImageAssetEvaluationReport,
    ImageAssetFinding,
    ImageAssetGold,
    ImageAssetGroupPassMetrics,
    ImageAssetMatch,
    ImageAssetRecord,
    ImageInstanceGold,
    RatioMetric,
    RelationMetrics,
)


def evaluate_image_assets(
    gold: ImageAssetGold,
    assets_path: Path,
    pdf_root: Path | None = None,
) -> ImageAssetEvaluationReport:
    """只读现有资产清单与文件，按人工 Gold 计算图片资产指标。"""
    manifest_records = read_asset_manifest(assets_path)
    record_checks = list(inspect_asset_artifacts([
        record for record in manifest_records if record.doc_id == gold.doc_id
    ]).record_checks)
    records = _enrich_source_metadata(manifest_records, pdf_root, gold.source_pdf_sha256)
    doc_records = [record for record in records if record.doc_id == gold.doc_id]
    version, version_basis = _select_version(gold, doc_records)
    if (version_basis == "gold" and doc_records
            and not any(record.source_pdf_sha256
                        and record.source_pdf_sha256.lower() == version for record in doc_records)):
        version_basis = "unaligned"
    pages = gold.scope_pages or sorted({image.page_no for image in gold.images})
    scoped_assets, unknown_version_assets = _scope_assets(doc_records, pages, version)
    source_pdf = _resolve_gold_pdf(gold, doc_records, pdf_root)
    page_render_ids = _page_render_ids(scoped_assets, source_pdf)
    page_render_assets = [asset for asset in scoped_assets if asset.asset_id in page_render_ids]
    scoped_assets = [asset for asset in scoped_assets if asset.asset_id not in page_render_ids]
    normalized_gold, bbox_findings = _normalize_gold_boxes(gold, doc_records, pdf_root)
    findings = _version_findings(gold, version, version_basis, doc_records)
    findings.extend(_unknown_version_findings(unknown_version_assets))
    findings.extend(bbox_findings)
    findings.extend(_artifact_findings(record_checks))
    findings.extend(_page_render_findings(page_render_assets))
    if version_basis == "unaligned":
        return _unaligned_report(
            normalized_gold, pages, len(scoped_assets) + len(page_render_assets)
            + len(unknown_version_assets), findings, version, record_checks,
            len(page_render_assets),
        )
    return _evaluate_aligned(_EvaluationContext(
        gold=normalized_gold, pages=pages, version=version, version_basis=version_basis,
        assets=scoped_assets, page_render_assets=page_render_assets,
        unknown_version_assets=unknown_version_assets, record_checks=record_checks,
        findings=findings, pdf_root=pdf_root,
    ))


def _evaluate_aligned(context: _EvaluationContext) -> ImageAssetEvaluationReport:
    gold, assets = context.gold, context.assets
    matches = _match_instances(
        gold.images, assets, gold.exhaustive, context.unknown_version_assets,
    )
    findings = context.findings
    findings.extend(_match_findings(gold.images, assets, matches))
    findings.extend(_title_findings(gold.images, assets, matches))
    findings.extend(_relation_findings(gold, assets, matches))
    metrics = _collect_metrics(gold, assets, matches, findings, context.pdf_root)
    match_rows = _match_rows(gold.images, assets, matches, findings, context.record_checks)
    table_passes = _group_pass_metrics(
        gold, assets, matches, "table_image", context.record_checks,
    )
    exploded_passes = _group_pass_metrics(
        gold, assets, matches, "exploded_view", context.record_checks,
    )
    content_passes = sum(
        row.content_review_status == "correct_complete" for row in match_rows
    )
    content_status = "unreviewed_gold" if not gold.reviewed else (
        "available" if gold.exhaustive else "reviewed_subset"
    )
    status = _report_status(gold, matches, findings, context.version_basis)
    return ImageAssetEvaluationReport(
        doc_id=gold.doc_id, status=status, reviewed=gold.reviewed,
        source_pdf_sha256=context.version,
        version_basis=context.version_basis, bbox_iou_threshold=_BBOX_IOU_THRESHOLD,
        scope_pages=context.pages,
        exhaustive=gold.exhaustive,
        gold_image_count=len(gold.images),
        asset_instance_count=len(assets) + len(context.unknown_version_assets),
        image_metrics=metrics.extraction, original_integrity=metrics.integrity,
        asset_validity=metrics.validity, title_hit_rate=metrics.title_hit_rate,
        title_pending_count=metrics.title_pending_count,
        relation_metrics=metrics.relations, enhancement=metrics.enhancement,
        findings=findings, record_checks=context.record_checks,
        matches=match_rows, page_render_count=len(context.page_render_assets),
        page_render_asset_ids=[asset.asset_id for asset in context.page_render_assets],
        content_pass_rate=_ratio(content_passes, len(gold.images), content_status),
        table_image_passes=table_passes,
        exploded_view_passes=exploded_passes,
    )


def _collect_metrics(
    gold: ImageAssetGold,
    assets: list[ImageAssetRecord],
    matches: _Matches,
    findings: list[ImageAssetFinding],
    pdf_root: Path | None,
) -> _EvaluationMetrics:
    cache = _AuditCache()
    findings.extend(_display_findings(gold.images, assets, matches, cache))
    extraction = _extraction_metrics(gold.reviewed, gold.exhaustive, matches)
    integrity, validity, asset_findings = _audit_assets(gold, assets, matches, pdf_root, cache)
    findings.extend(asset_findings)
    title_rate, title_pending = _title_rate(gold.images, assets, matches, gold.exhaustive)
    relations = _relation_metrics(gold, assets, matches)
    enhancement = _enhancement_metrics(gold.images, findings)
    return _EvaluationMetrics(
        extraction=extraction, integrity=integrity, validity=validity,
        title_hit_rate=title_rate, title_pending_count=title_pending,
        relations=relations, enhancement=enhancement,
    )


def _select_version(
    gold: ImageAssetGold, records: list[ImageAssetRecord],
) -> tuple[str | None, str]:
    versions = {record.source_pdf_sha256.lower() for record in records
                if record.source_pdf_sha256}
    if gold.source_pdf_sha256:
        requested = gold.source_pdf_sha256.lower()
        return requested, "gold"
    if len(versions) == 1:
        return next(iter(versions)), "single_manifest_version"
    return None, "unaligned"


def _scope_assets(
    records: list[ImageAssetRecord], pages: list[int], version: str | None,
) -> tuple[list[ImageAssetRecord], list[ImageAssetRecord]]:
    in_pages = [record for record in records
                if record.page_no is None or record.page_no in pages]
    selected = [record for record in in_pages if record.source_pdf_sha256
                and record.source_pdf_sha256.lower() == version]
    unknown = [record for record in in_pages if record.source_pdf_sha256 is None]
    return selected, unknown


def _unaligned_report(
    gold: ImageAssetGold, pages: list[int], asset_count: int,
    findings: list[ImageAssetFinding], version: str | None,
    record_checks: list[AssetArtifactCheck] | None = None, page_render_count: int = 0,
) -> ImageAssetEvaluationReport:
    findings.extend(ImageAssetFinding(
        image_id=image.image_id, code="IMAGE_VERSION_UNALIGNED",
        message="图片所属 PDF 版本无法确认，未计为命中或漏图",
    ) for image in gold.images)
    unavailable = _ratio(None, None, "unaligned")
    return ImageAssetEvaluationReport(
        doc_id=gold.doc_id, status="unaligned", reviewed=gold.reviewed,
        source_pdf_sha256=version,
        version_basis="unaligned", bbox_iou_threshold=_BBOX_IOU_THRESHOLD,
        scope_pages=pages, exhaustive=gold.exhaustive,
        gold_image_count=len(gold.images), asset_instance_count=asset_count,
        image_metrics=ExtractionMetrics(
            true_positive=0, false_positive=None, false_negative=0,
            unaligned=len(gold.images),
            precision=unavailable, recall=unavailable, f1=unavailable,
        ),
        original_integrity=unavailable, asset_validity=unavailable,
        title_hit_rate=unavailable, title_pending_count=sum(
            not _confirmed_title(image) for image in gold.images
        ),
        relation_metrics=RelationMetrics(
            true_positive=0, false_positive=None, false_negative=0,
            unaligned=sum(bool(image.related_element_ids) for image in gold.images),
            precision=unavailable, recall=unavailable, f1=unavailable,
        ),
        enhancement=_enhancement_metrics(gold.images, findings), findings=findings,
        record_checks=record_checks or [], page_render_count=page_render_count,
        page_render_asset_ids=[finding.asset_id for finding in findings
                               if finding.code == "PAGE_RENDER_EXCLUDED" and finding.asset_id],
        content_pass_rate=unavailable,
        table_image_passes=_group_pass_metrics(
            gold, [], _empty_matches(len(gold.images)), "table_image", [],
        ),
        exploded_view_passes=_group_pass_metrics(
            gold, [], _empty_matches(len(gold.images)), "exploded_view", [],
        ),
    )


def _normalize_gold_boxes(
    gold: ImageAssetGold,
    records: list[ImageAssetRecord],
    pdf_root: Path | None,
) -> tuple[ImageAssetGold, list[ImageAssetFinding]]:
    normalized_images = list(gold.images)
    needs_pdf = any(image.bbox_normalized is not None for image in gold.images)
    pdf_path = _resolve_gold_pdf(gold, records, pdf_root) if needs_pdf else None
    findings: list[ImageAssetFinding] = []
    if pdf_path is None:
        for image in gold.images:
            if image.bbox is None and image.bbox_normalized is not None:
                findings.append(ImageAssetFinding(
                    image_id=image.image_id, code="NORMALIZED_BBOX_UNALIGNED",
                    message="无法读取对应 PDF 页面尺寸，归一化框未能换算为可见页坐标",
                ))
        return gold, findings
    try:
        with pymupdf.open(pdf_path) as source:
            for index, image in enumerate(gold.images):
                if image.bbox_normalized is None:
                    continue
                if image.page_no > source.page_count:
                    findings.append(ImageAssetFinding(
                        image_id=image.image_id, code="GOLD_PAGE_OUT_OF_RANGE",
                        message="Gold 页码超过源 PDF 物理页数，无法换算归一化框",
                    ))
                    continue
                rect = source[image.page_no - 1].rect
                x0, y0, x1, y1 = image.bbox_normalized
                bbox = (
                    rect.x0 + x0 * rect.width, rect.y0 + y0 * rect.height,
                    rect.x0 + x1 * rect.width, rect.y0 + y1 * rect.height,
                )
                normalized_images[index] = image.model_copy(update={"bbox": bbox})
    except (OSError, ValueError, RuntimeError) as exc:
        for image in gold.images:
            if image.bbox is None and image.bbox_normalized is not None:
                findings.append(ImageAssetFinding(
                    image_id=image.image_id, code="NORMALIZED_BBOX_UNALIGNED",
                    message=f"无法打开源 PDF 计算归一化框：{exc}",
                ))
        return gold, findings
    return gold.model_copy(update={"images": normalized_images}), findings


def _resolve_gold_pdf(
    gold: ImageAssetGold,
    records: list[ImageAssetRecord],
    pdf_root: Path | None,
) -> Path | None:
    candidates: list[Path] = []
    if gold.source_pdf_path:
        source_path = Path(gold.source_pdf_path)
        candidates.append(source_path)
        if not source_path.is_absolute():
            candidates.append(Path.cwd() / source_path)
            if pdf_root:
                candidates.append(pdf_root / source_path)
    for record in records:
        for value in (record.source_pdf_path,):
            if value:
                candidates.append(Path(value))
    if pdf_root and gold.source_pdf_path:
        source_name = Path(gold.source_pdf_path).name
        if pdf_root.is_file() and pdf_root.name == source_name:
            candidates.append(pdf_root)
        elif pdf_root.is_dir():
            candidates.extend(pdf_root.rglob(source_name))
    expected_hash = gold.source_pdf_sha256.lower() if gold.source_pdf_sha256 else None
    for candidate in dict.fromkeys(candidates):
        if not candidate.is_file():
            continue
        if expected_hash:
            actual_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
            if actual_hash.lower() != expected_hash:
                continue
        return candidate.resolve()
    return None


def _artifact_findings(checks: list[AssetArtifactCheck]) -> list[ImageAssetFinding]:
    messages = {
        "RAW_SHA256_MISMATCH": "原始来源文件缺失或原件 SHA-256 不匹配",
        "ASSET_FILE_INVALID": "提取资产文件缺失或无法解码",
        "ASSET_SHA256_MISMATCH": "提取资产 SHA-256 与清单不匹配",
        "DISPLAY_FILE_INVALID": "展示图缺失或无法解码",
    }
    return [ImageAssetFinding(
        asset_id=check.asset_id, code=code,
        message=messages.get(code, code),
    ) for check in checks for code in check.issue_codes]


def _page_render_findings(assets: list[ImageAssetRecord]) -> list[ImageAssetFinding]:
    return [ImageAssetFinding(
        asset_id=asset.asset_id, code="PAGE_RENDER_EXCLUDED",
        message="整页渲染保留作预览与文件核验，不计为独立图片实例",
    ) for asset in assets]


def _page_render_ids(
    assets: list[ImageAssetRecord], source_pdf: Path | None,
) -> set[str]:
    render_candidates = [asset for asset in assets if (
        asset.asset_kind == "vector_page" or asset.render_method == "pymupdf_page"
    )]
    if source_pdf is None:
        return {asset.asset_id for asset in render_candidates}
    try:
        with pymupdf.open(source_pdf) as document:
            page_render_ids = set()
            for asset in render_candidates:
                if asset.asset_kind == "vector_page" or asset.bbox is None \
                        or asset.page_no is None or asset.page_no > document.page_count:
                    page_render_ids.add(asset.asset_id)
                    continue
                rect = document[asset.page_no - 1].rect
                bbox = asset.bbox
                tolerance = 1.5
                is_full_page = (
                    abs(bbox[0] - rect.x0) <= tolerance
                    and abs(bbox[1] - rect.y0) <= tolerance
                    and abs(bbox[2] - rect.x1) <= tolerance
                    and abs(bbox[3] - rect.y1) <= tolerance
                )
                if is_full_page:
                    page_render_ids.add(asset.asset_id)
            return page_render_ids
    except (OSError, ValueError, RuntimeError):
        return {asset.asset_id for asset in render_candidates}


def _match_rows(
    gold_images: list[ImageInstanceGold],
    assets: list[ImageAssetRecord],
    matches: _Matches,
    findings: list[ImageAssetFinding],
    record_checks: list[AssetArtifactCheck],
) -> list[ImageAssetMatch]:
    rows: list[ImageAssetMatch] = []
    checks_by_asset = {check.asset_id: check for check in record_checks}
    for gold_index, asset_index in matches.by_gold.items():
        image, asset = gold_images[gold_index], assets[asset_index]
        review = image.content_review
        status = review.status
        check = checks_by_asset.get(asset.asset_id)
        if status != "pending" and (
            review.asset_id != asset.asset_id or check is None
            or review.asset_file_sha256 != check.asset_file_sha256
        ):
            status = "pending"
            findings.append(ImageAssetFinding(
                image_id=image.image_id, asset_id=asset.asset_id,
                code="CONTENT_REVIEW_STALE",
                message="人工裁决绑定的资产身份或文件摘要已变化，当前匹配仍待复核",
            ))
        rows.append(ImageAssetMatch(
            image_id=image.image_id, asset_id=asset.asset_id, page_no=image.page_no,
            bbox_iou=_bbox_iou(image.bbox, asset.bbox),
            image_category=image.image_category, in_table=image.in_table,
            content_review_status=status,
        ))
    return rows


def _group_pass_metrics(
    gold: ImageAssetGold,
    assets: list[ImageAssetRecord],
    matches: _Matches,
    group: str,
    record_checks: list[AssetArtifactCheck],
) -> ImageAssetGroupPassMetrics:
    image_indices = [
        index for index, image in enumerate(gold.images)
        if (image.in_table is True if group == "table_image"
            else image.image_category == "exploded_view")
    ]
    statuses = []
    checks_by_asset = {check.asset_id: check for check in record_checks}
    for index in image_indices:
        asset_index = matches.by_gold.get(index)
        asset_id = assets[asset_index].asset_id if asset_index is not None else None
        review = gold.images[index].content_review
        current_check = checks_by_asset.get(asset_id) if asset_id else None
        is_current = (
            asset_id is not None and review.asset_id == asset_id
            and current_check is not None
            and review.asset_file_sha256 == current_check.asset_file_sha256
        )
        status = review.status if review.status == "pending" or is_current else "pending"
        statuses.append(status)
    matched = sum(index in matches.by_gold for index in image_indices)
    unaligned = sum(index in matches.unaligned_gold for index in image_indices)
    asset_by_id = {asset.asset_id: asset for asset in assets}
    confirmed_false_positives = sum(
        review.status == "false_positive" and (
            review.in_table is True if group == "table_image"
            else review.image_category == "exploded_view"
        ) for review in gold.asset_reviews
    )
    pending_asset_reviews = sum(
        review.status == "pending" and (
            (record := asset_by_id.get(review.asset_id)) is not None
            and (record.in_table is True if group == "table_image"
                 else record.image_category == "exploded_view")
        ) for review in gold.asset_reviews
    )
    return ImageAssetGroupPassMetrics(
        group=group, expected_count=len(image_indices),
        position_matched_count=matched,
        missing_count=len(image_indices) - matched - unaligned,
        unaligned_count=unaligned,
        false_positive_count=confirmed_false_positives,
        pending_asset_review_count=pending_asset_reviews,
        content_passed_count=sum(status == "correct_complete" for status in statuses),
        incomplete_count=sum(status == "incomplete" for status in statuses),
        abnormal_count=sum(status == "abnormal" for status in statuses),
        uncertain_count=sum(status == "uncertain" for status in statuses),
        pending_count=sum(status == "pending" for status in statuses),
    )


def _empty_matches(image_count: int = 0) -> _Matches:
    return _Matches(
        by_gold={}, missing_gold=frozenset(), unaligned_gold=frozenset(range(image_count)),
        unaligned_assets=frozenset(), false_positive_assets=frozenset(),
        unknown_version_asset_count=0,
    )


def _report_status(
    gold: ImageAssetGold,
    matches: _Matches,
    findings: list[ImageAssetFinding],
    version_basis: str,
) -> str:
    if (version_basis == "unaligned" or matches.unaligned_gold
            or matches.unaligned_assets or matches.unknown_version_asset_count):
        return "unaligned"
    if not gold.exhaustive or not gold.reviewed or findings:
        return "partial"
    return "ok"
