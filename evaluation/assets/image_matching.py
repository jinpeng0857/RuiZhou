"""按文档版本、页码和 bbox 唯一匹配图片实例。"""
from __future__ import annotations

from evaluation.assets.evaluation_state import _Matches
from evaluation.schemas.image_asset_evaluation import (
    ImageAssetFinding,
    ImageAssetRecord,
    ImageInstanceGold,
)


_BBOX_IOU_THRESHOLD = 0.5


def _match_instances(
    gold_images: list[ImageInstanceGold],
    assets: list[ImageAssetRecord],
    exhaustive: bool,
    unknown_version_assets: list[ImageAssetRecord],
) -> _Matches:
    candidate_assets, candidate_gold = _candidate_graph(gold_images, assets)
    matches, unaligned_gold, unaligned_assets = _unique_matches(
        gold_images, assets, candidate_assets, candidate_gold, unknown_version_assets,
    )
    missing = _missing_gold(candidate_assets, unaligned_gold)
    false_positives = _false_positive_assets(assets, matches, unaligned_assets, exhaustive)
    return _Matches(matches, frozenset(missing), frozenset(unaligned_gold),
                    frozenset(unaligned_assets), frozenset(false_positives),
                    len(unknown_version_assets))


def _candidate_graph(
    gold_images: list[ImageInstanceGold], assets: list[ImageAssetRecord],
) -> tuple[dict[int, list[int]], dict[int, list[int]]]:
    candidate_assets = {
        index: [asset_index for asset_index, asset in enumerate(assets)
                if _same_page_and_iou(image, asset)]
        for index, image in enumerate(gold_images)
    }
    candidate_gold: dict[int, list[int]] = {}
    for gold_index, asset_indices in candidate_assets.items():
        for asset_index in asset_indices:
            candidate_gold.setdefault(asset_index, []).append(gold_index)
    return candidate_assets, candidate_gold


def _unique_matches(
    gold_images: list[ImageInstanceGold],
    assets: list[ImageAssetRecord],
    candidate_assets: dict[int, list[int]],
    candidate_gold: dict[int, list[int]],
    unknown_version_assets: list[ImageAssetRecord],
) -> tuple[dict[int, int], set[int], set[int]]:
    unaligned_gold, unaligned_assets = _unlocatable_instances(
        gold_images, assets, unknown_version_assets,
    )
    matches: dict[int, int] = {}
    for gold_index, asset_indices in candidate_assets.items():
        if (gold_index in unaligned_gold or len(asset_indices) != 1
                or (asset_indices and asset_indices[0] in unaligned_assets)):
            unaligned_gold.update({gold_index} if asset_indices else set())
            unaligned_assets.update(asset_indices)
            continue
        asset_index = asset_indices[0]
        if len(candidate_gold[asset_index]) == 1:
            matches[gold_index] = asset_index
            continue
        unaligned_gold.add(gold_index)
        unaligned_assets.add(asset_index)
    return matches, unaligned_gold, unaligned_assets


def _unlocatable_instances(
    gold_images: list[ImageInstanceGold],
    assets: list[ImageAssetRecord],
    unknown_version_assets: list[ImageAssetRecord],
) -> tuple[set[int], set[int]]:
    unaligned_gold = set()
    unaligned_assets = {
        index for index, asset in enumerate(assets)
        if asset.bbox is None or asset.page_no is None
    }
    unknown_page_exists = any(asset.page_no is None for asset in unknown_version_assets)
    for gold_index, image in enumerate(gold_images):
        same_page = {index for index, asset in enumerate(assets)
                     if asset.page_no in {None, image.page_no}}
        unknown_page_assets = {index for index in same_page
                               if assets[index].bbox is None or assets[index].page_no is None}
        has_unknown_version = unknown_page_exists or any(
            asset.page_no == image.page_no
            and (asset.bbox is None or _same_page_and_iou(image, asset))
            for asset in unknown_version_assets
        )
        if image.bbox is None or unknown_page_assets or has_unknown_version:
            unaligned_gold.add(gold_index)
            unaligned_assets.update(unknown_page_assets)
            if image.bbox is None:
                unaligned_assets.update(same_page)
    return unaligned_gold, unaligned_assets


def _missing_gold(
    candidate_assets: dict[int, list[int]], unaligned_gold: set[int],
) -> set[int]:
    return {index for index, candidates in candidate_assets.items()
            if not candidates and index not in unaligned_gold}


def _false_positive_assets(
    assets: list[ImageAssetRecord],
    matches: dict[int, int],
    unaligned_assets: set[int],
    exhaustive: bool,
) -> set[int]:
    if not exhaustive:
        return set()
    matched_assets = set(matches.values())
    return set(range(len(assets))) - matched_assets - unaligned_assets


def _same_page_and_iou(image: ImageInstanceGold, asset: ImageAssetRecord) -> bool:
    if image.page_no != asset.page_no or image.bbox is None or asset.bbox is None:
        return False
    return _bbox_iou(image.bbox, asset.bbox) >= _BBOX_IOU_THRESHOLD


def _bbox_iou(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    intersection_width = max(0.0, min(left[2], right[2]) - max(left[0], right[0]))
    intersection_height = max(0.0, min(left[3], right[3]) - max(left[1], right[1]))
    intersection = intersection_width * intersection_height
    left_area = max(0.0, left[2] - left[0]) * max(0.0, left[3] - left[1])
    right_area = max(0.0, right[2] - right[0]) * max(0.0, right[3] - right[1])
    union = left_area + right_area - intersection
    return intersection / union if union > 0 else 0.0


def _match_findings(
    images: list[ImageInstanceGold], assets: list[ImageAssetRecord], matches: _Matches,
) -> list[ImageAssetFinding]:
    findings = [ImageAssetFinding(
        image_id=images[index].image_id, code="IMAGE_NOT_FOUND",
        message="人工 GT 图片在对应 PDF 版本、页码和 bbox 中没有匹配资产",
    ) for index in sorted(matches.missing_gold)]
    findings.extend(ImageAssetFinding(
        image_id=images[index].image_id, code="IMAGE_UNALIGNED",
        message="bbox 缺失或候选匹配不唯一，未强行判定命中",
    ) for index in sorted(matches.unaligned_gold))
    findings.extend(ImageAssetFinding(
        asset_id=assets[index].asset_id, code="ASSET_UNALIGNED",
        message="资产页码/bbox 缺失或与多个 GT 候选相连，未强行计为命中或多余资产",
    ) for index in sorted(matches.unaligned_assets))
    findings.extend(ImageAssetFinding(
        asset_id=assets[index].asset_id, code="UNEXPECTED_IMAGE",
        message="穷尽标注范围中存在未与任何 GT 图片匹配的资产",
    ) for index in sorted(matches.false_positive_assets))
    return findings
