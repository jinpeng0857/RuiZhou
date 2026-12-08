"""核对图片与正文元素之间的人工确认关系。"""
from __future__ import annotations

from evaluation.assets.asset_metrics import _ratio
from evaluation.assets.evaluation_state import _Matches, _RelationCounts
from evaluation.schemas.image_asset_evaluation import (
    ImageAssetFinding,
    ImageAssetGold,
    ImageAssetRecord,
    ImageInstanceGold,
    RelationMetrics,
    RatioMetric,
)


def _relation_findings(
    gold: ImageAssetGold, assets: list[ImageAssetRecord], matches: _Matches,
) -> list[ImageAssetFinding]:
    findings: list[ImageAssetFinding] = []
    for gold_index, image in enumerate(gold.images):
        asset_index = matches.by_gold.get(gold_index)
        if asset_index is None:
            continue
        findings.extend(_aligned_relation_findings(
            image, assets[asset_index], gold.relations_exhaustive,
        ))
    findings.extend(_extra_asset_relation_findings(gold, assets, matches))
    findings.extend(_unaligned_relation_findings(gold.images, matches.unaligned_gold))
    return findings


def _aligned_relation_findings(
    image: ImageInstanceGold, asset: ImageAssetRecord, exhaustive: bool,
) -> list[ImageAssetFinding]:
    if asset.related_chunk_ids or asset.relation_anchor_ids:
        return [ImageAssetFinding(
            image_id=image.image_id, asset_id=asset.asset_id,
            code="RELATION_UNALIGNED",
            message="清单只提供 chunk/anchor ID，当前没有到 GT text_element_id 的来源映射",
        )]
    expected, predicted = set(image.related_element_ids), set(asset.related_element_ids)
    missing = [_relation_finding(image, asset, "RELATION_MISSING", edge)
               for edge in sorted(expected - predicted)]
    unexpected = [_relation_finding(image, asset, "RELATION_UNEXPECTED", edge)
                  for edge in sorted(predicted - expected)] if exhaustive else []
    return missing + unexpected


def _relation_finding(
    image: ImageInstanceGold, asset: ImageAssetRecord, code: str, element_id: str,
) -> ImageAssetFinding:
    verb = "缺少人工确认的图文关系" if code == "RELATION_MISSING" else "存在未标注的图文关系"
    return ImageAssetFinding(
        image_id=image.image_id, asset_id=asset.asset_id,
        code=code, message=f"{verb}：{element_id}",
    )


def _unaligned_relation_findings(
    images: list[ImageInstanceGold], unaligned: frozenset[int],
) -> list[ImageAssetFinding]:
    return [ImageAssetFinding(
        image_id=images[index].image_id, code="RELATION_IMAGE_UNALIGNED",
        message="图片实例未能唯一对齐，无法评估其图文关系",
    ) for index in sorted(unaligned) if images[index].related_element_ids]


def _extra_asset_relation_findings(
    gold: ImageAssetGold,
    assets: list[ImageAssetRecord],
    matches: _Matches,
) -> list[ImageAssetFinding]:
    if not gold.relations_exhaustive:
        return []
    findings = []
    for asset_index in sorted(matches.false_positive_assets):
        asset = assets[asset_index]
        if asset.related_chunk_ids or asset.relation_anchor_ids:
            findings.append(ImageAssetFinding(
                asset_id=asset.asset_id, code="RELATION_UNALIGNED",
                message="多余图片资产的图文关系缺少可映射到 GT 的文本元素 ID",
            ))
        findings.extend(ImageAssetFinding(
            asset_id=asset.asset_id, code="RELATION_UNEXPECTED_IMAGE_EDGE",
            message=f"多余图片资产关联到文本元素：{element_id}",
        ) for element_id in asset.related_element_ids)
    return findings


def _relation_metrics(
    gold: ImageAssetGold, assets: list[ImageAssetRecord], matches: _Matches,
) -> RelationMetrics:
    expected = {(image.image_id, element_id)
                for image in gold.images for element_id in image.related_element_ids}
    if not expected and not gold.relations_exhaustive:
        missing = _ratio(None, None, "not_applicable")
        return RelationMetrics(
            true_positive=0, false_positive=None, false_negative=0, unaligned=0,
            precision=missing, recall=missing, f1=missing,
        )
    counts = _relation_counts(gold, assets, matches, expected)
    return _build_relation_metrics(gold.relations_exhaustive, counts)


def _build_relation_metrics(exhaustive: bool, counts: _RelationCounts) -> RelationMetrics:
    precision = _relation_precision(exhaustive, counts)
    recall_status = _relation_recall_status(exhaustive, counts)
    recall = _ratio(counts.true_positive,
                    counts.true_positive + counts.false_negative, recall_status)
    f1 = _relation_f1(exhaustive, counts)
    return RelationMetrics(
        true_positive=counts.true_positive, false_positive=counts.false_positive,
        false_negative=counts.false_negative, unaligned=counts.unaligned,
        precision=precision, recall=recall, f1=f1,
    )


def _relation_recall_status(exhaustive: bool, counts: _RelationCounts) -> str:
    if counts.unaligned:
        return "unaligned"
    return "available" if exhaustive else "reviewed_subset"


def _relation_counts(
    gold: ImageAssetGold,
    assets: list[ImageAssetRecord],
    matches: _Matches,
    expected: set[tuple[str, str]],
) -> _RelationCounts:
    predicted, unaligned_gold = _predicted_relation_edges(gold, assets, matches)
    extra_edges, extra_unaligned = _extra_relation_edges(assets, matches)
    predicted.update(extra_edges)
    image_index = {image.image_id: index for index, image in enumerate(gold.images)}
    aligned = {edge for edge in expected if image_index[edge[0]] not in unaligned_gold}
    true_positive = len(aligned & predicted)
    false_negative = len(aligned - predicted)
    false_positive = len(predicted - aligned) if gold.relations_exhaustive else None
    unaligned = (
        len(unaligned_gold) + len(matches.unaligned_assets)
        + matches.unknown_version_asset_count + extra_unaligned
    )
    return _RelationCounts(true_positive, false_positive, false_negative, unaligned)


def _extra_relation_edges(
    assets: list[ImageAssetRecord], matches: _Matches,
) -> tuple[set[tuple[str, str]], int]:
    edges: set[tuple[str, str]] = set()
    unaligned = 0
    for index in matches.false_positive_assets:
        asset = assets[index]
        edges.update((f"extra:{index}", element_id)
                     for element_id in set(asset.related_element_ids))
        unaligned += int(bool(asset.related_chunk_ids or asset.relation_anchor_ids))
    return edges, unaligned


def _relation_precision(exhaustive: bool, counts: _RelationCounts) -> RatioMetric:
    if not exhaustive:
        return _ratio(None, None, "incomplete_gold")
    if counts.unaligned or counts.false_positive is None:
        return _ratio(None, None, "unaligned")
    denominator = counts.true_positive + counts.false_positive
    return _ratio(counts.true_positive, denominator, "available")


def _relation_f1(exhaustive: bool, counts: _RelationCounts) -> RatioMetric:
    if not exhaustive:
        return _ratio(None, None, "incomplete_gold")
    if counts.unaligned or counts.false_positive is None:
        return _ratio(None, None, "unaligned")
    denominator = 2 * counts.true_positive + counts.false_positive + counts.false_negative
    return _ratio(2 * counts.true_positive, denominator, "available")


def _predicted_relation_edges(
    gold: ImageAssetGold,
    assets: list[ImageAssetRecord],
    matches: _Matches,
) -> tuple[set[tuple[str, str]], set[int]]:
    predicted: set[tuple[str, str]] = set()
    unaligned_gold = set(matches.unaligned_gold)
    for gold_index, asset_index in matches.by_gold.items():
        asset = assets[asset_index]
        if asset.related_chunk_ids or asset.relation_anchor_ids:
            unaligned_gold.add(gold_index)
            continue
        predicted.update((gold.images[gold_index].image_id, element_id)
                         for element_id in asset.related_element_ids)
    return predicted, unaligned_gold
