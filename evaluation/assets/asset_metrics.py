"""计算图片提取、标题与人工增强核对指标。"""
from __future__ import annotations

import unicodedata

from evaluation.assets.evaluation_state import _EnhancementTally, _Matches
from evaluation.schemas.image_asset_evaluation import (
    EnhancementMetrics,
    ExtractionMetrics,
    ImageAssetFinding,
    ImageInstanceGold,
    ImageAssetRecord,
    ManualLabelCheck,
    RatioMetric,
)


def _extraction_metrics(
    reviewed: bool, exhaustive: bool, matches: _Matches,
) -> ExtractionMetrics:
    true_positive = len(matches.by_gold)
    false_negative = len(matches.missing_gold)
    unaligned = (
        len(matches.unaligned_gold) + len(matches.unaligned_assets)
        + matches.unknown_version_asset_count
    )
    precision = _extraction_precision(
        reviewed, exhaustive, true_positive, matches, unaligned,
    )
    recall_status = _extraction_status(reviewed, exhaustive, bool(matches.unaligned_gold))
    recall = _ratio(true_positive, true_positive + false_negative, recall_status)
    if not exhaustive or not reviewed or unaligned:
        f1_status = "unreviewed_gold" if not reviewed else (
            "incomplete_gold" if not exhaustive else "unaligned"
        )
        f1 = _ratio(None, None, f1_status)
    else:
        f1_denominator = (2 * true_positive + len(matches.false_positive_assets)
                          + false_negative)
        f1 = _ratio(2 * true_positive, f1_denominator, "available")
    return ExtractionMetrics(
        true_positive=true_positive,
        false_positive=len(matches.false_positive_assets) if exhaustive else None,
        false_negative=false_negative, unaligned=unaligned,
        precision=precision, recall=recall, f1=f1,
    )


def _extraction_precision(
    reviewed: bool,
    exhaustive: bool,
    true_positive: int,
    matches: _Matches,
    unaligned: int,
) -> RatioMetric:
    status = "unreviewed_gold" if not reviewed else (
        "incomplete_gold" if not exhaustive else (
            "unaligned" if unaligned else "available"
        )
    )
    if status not in {"available", "reviewed_subset"}:
        return _ratio(None, None, status)
    return _ratio(
        true_positive, true_positive + len(matches.false_positive_assets), status,
    )


def _extraction_status(reviewed: bool, exhaustive: bool, unaligned: bool) -> str:
    if not reviewed:
        return "unreviewed_gold"
    if unaligned:
        return "unaligned"
    return "available" if exhaustive else "reviewed_subset"


def _ratio(
    numerator: int | None, denominator: int | None, status: str,
) -> RatioMetric:
    if denominator == 0 and status in {"available", "reviewed_subset", "no_denominator"}:
        return RatioMetric(status="no_denominator", numerator=0, denominator=0, value=None)
    if denominator == 0:
        return RatioMetric(status=status, numerator=numerator, denominator=0, value=None)
    is_scorable = status in {"available", "reviewed_subset"}
    value = numerator / denominator if is_scorable and numerator is not None else None
    return RatioMetric(status=status, numerator=numerator,
                       denominator=denominator, value=value)


def _title_rate(
    images: list[ImageInstanceGold],
    assets: list[ImageAssetRecord],
    matches: _Matches,
    exhaustive: bool,
) -> tuple[RatioMetric, int]:
    confirmed = [(index, image) for index, image in enumerate(images) if _confirmed_title(image)]
    title_hits = 0
    for gold_index, image in confirmed:
        asset_index = matches.by_gold.get(gold_index)
        if asset_index is None:
            continue
        asset = assets[asset_index]
        actual = asset.figure_title if image.figure_title else asset.section_title
        expected = image.figure_title or image.section_title or ""
        title_hits += int(_normalize_title(expected) == _normalize_title(actual or ""))
    unaligned = any(index in matches.unaligned_gold for index, _ in confirmed)
    status = "unaligned" if unaligned else (
        "available" if exhaustive else "reviewed_subset"
    )
    if not confirmed:
        status = "no_denominator"
    return _ratio(title_hits, len(confirmed), status), len(images) - len(confirmed)


def _confirmed_title(image: ImageInstanceGold) -> bool:
    return bool((image.figure_title and image.figure_title.strip())
                or (image.section_title and image.section_title.strip()))


def _normalize_title(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


def _enhancement_metrics(
    images: list[ImageInstanceGold], findings: list[ImageAssetFinding],
) -> EnhancementMetrics:
    tally = _EnhancementTally()
    for image in images:
        for check in image.manual_label_checks:
            _score_manual_label(image, check, tally, findings)
    return EnhancementMetrics(
        raw_readability=_ratio(tally.raw_correct, tally.raw_checked, "available"),
        display_readability=_ratio(tally.display_correct, tally.display_checked, "available"),
        degraded_labels=tally.degraded_labels, structure_issues=tally.structure_issues,
    )


def _score_manual_label(
    image: ImageInstanceGold,
    check: ManualLabelCheck,
    tally: _EnhancementTally,
    findings: list[ImageAssetFinding],
) -> None:
    expected = _normalize_title(check.expected)
    raw_correct = check.raw_observed is not None and _normalize_title(check.raw_observed) == expected
    display_correct = (check.display_observed is not None
                       and _normalize_title(check.display_observed) == expected)
    _increment_readability(tally, check.raw_observed is not None, raw_correct, raw=True)
    _increment_readability(
        tally, check.display_observed is not None, display_correct, raw=False,
    )
    _record_degradation(image, check, tally, findings)
    _record_structure_issues(image, check, tally, findings)


def _increment_readability(
    tally: _EnhancementTally, is_checked: bool, is_correct: bool, raw: bool,
) -> None:
    if not is_checked:
        return
    if raw:
        tally.raw_checked += 1
        tally.raw_correct += int(is_correct)
        return
    tally.display_checked += 1
    tally.display_correct += int(is_correct)


def _record_degradation(
    image: ImageInstanceGold,
    check: ManualLabelCheck,
    tally: _EnhancementTally,
    findings: list[ImageAssetFinding],
) -> None:
    expected = _normalize_title(check.expected)
    raw_correct = (check.raw_observed is not None
                   and _normalize_title(check.raw_observed) == expected)
    display_correct = (check.display_observed is not None
                       and _normalize_title(check.display_observed) == expected)
    if not raw_correct or check.display_observed is None or display_correct:
        return
    label_ref = f"{image.image_id}/{check.label_id}"
    tally.degraded_labels.append(label_ref)
    findings.append(ImageAssetFinding(
        image_id=image.image_id, code="ENHANCEMENT_LABEL_DEGRADED",
        message=f"展示图标签退化：{label_ref}",
    ))


def _record_structure_issues(
    image: ImageInstanceGold,
    check: ManualLabelCheck,
    tally: _EnhancementTally,
    findings: list[ImageAssetFinding],
) -> None:
    for issue in check.structure_issues:
        issue_ref = f"{image.image_id}/{check.label_id}: {issue}"
        tally.structure_issues.append(issue_ref)
        findings.append(ImageAssetFinding(
            image_id=image.image_id, code="ENHANCEMENT_STRUCTURE_ISSUE",
            message=issue_ref,
        ))
