"""共享图片资产评估过程中的内部状态与计数类型。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from evaluation.schemas.image_asset_evaluation import (
    AssetArtifactCheck,
    EnhancementMetrics,
    ExtractionMetrics,
    ImageAssetEvaluationReport,
    ImageAssetFinding,
    ImageAssetGold,
    ImageAssetRecord,
    ImageInstanceGold,
    RatioMetric,
    RelationMetrics,
)


@dataclass(frozen=True)
class _Matches:
    by_gold: dict[int, int]
    missing_gold: frozenset[int]
    unaligned_gold: frozenset[int]
    unaligned_assets: frozenset[int]
    false_positive_assets: frozenset[int]
    unknown_version_asset_count: int


@dataclass(frozen=True)
class _RelationCounts:
    true_positive: int
    false_positive: int | None
    false_negative: int
    unaligned: int


@dataclass
class _AuditCache:
    sha256_by_path: dict[str, str | None] = field(default_factory=dict)
    decode_by_path: dict[str, bool] = field(default_factory=dict)
    render_by_region: dict[tuple[str, int, tuple[float, ...]], bool] = field(default_factory=dict)
    pdf_paths_by_doc_id: dict[str, tuple[Path, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class _EvaluationContext:
    gold: ImageAssetGold
    pages: list[int]
    version: str | None
    version_basis: str
    assets: list[ImageAssetRecord]
    page_render_assets: list[ImageAssetRecord]
    unknown_version_assets: list[ImageAssetRecord]
    record_checks: list[AssetArtifactCheck]
    findings: list[ImageAssetFinding]
    pdf_root: Path | None


@dataclass(frozen=True)
class _EvaluationMetrics:
    extraction: ExtractionMetrics
    integrity: RatioMetric
    validity: RatioMetric
    title_hit_rate: RatioMetric
    title_pending_count: int
    relations: RelationMetrics
    enhancement: EnhancementMetrics


@dataclass
class _EnhancementTally:
    raw_correct: int = 0
    raw_checked: int = 0
    display_correct: int = 0
    display_checked: int = 0
    degraded_labels: list[str] = field(default_factory=list)
    structure_issues: list[str] = field(default_factory=list)
