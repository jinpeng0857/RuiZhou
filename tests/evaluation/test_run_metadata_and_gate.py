"""评估层可复现元信息、官方基线防覆写门禁与断点续跑辅助测试。"""
from __future__ import annotations

import pytest

from evaluation.run_metadata import (
    append_checkpoint_row,
    collect_repro_metadata,
    guard_baseline_overwrite,
    load_completed_ids,
    rate_limit_sleep,
)


pytestmark = pytest.mark.evaluation


def test_collect_repro_metadata_includes_git_and_timestamp():
    meta = collect_repro_metadata(model_id="test-model")
    assert meta["model_id"] == "test-model"
    assert isinstance(meta["git_commit"], str) and len(meta["git_commit"]) > 0
    assert meta["recorded_at"].endswith("Z")


def test_guard_baseline_overwrite_blocks_existing_baseline_and_gold(tmp_path):
    baseline = tmp_path / "official_baseline.json"
    baseline.write_text("{}", encoding="utf-8")
    with pytest.raises(FileExistsError):
        guard_baseline_overwrite(baseline)

    # 显式允许或普通临时输出放行
    guard_baseline_overwrite(baseline, allow_overwrite=True)
    normal = tmp_path / "debug_run.json"
    normal.write_text("{}", encoding="utf-8")
    guard_baseline_overwrite(normal)


def test_checkpoint_resume_and_rate_limit(tmp_path):
    ckpt = tmp_path / "progress.jsonl"
    assert load_completed_ids(ckpt) == set()
    append_checkpoint_row(ckpt, {"question_id": "q001", "score": 1.0})
    append_checkpoint_row(ckpt, {"question_id": "q002", "score": 0.5})
    assert load_completed_ids(ckpt) == {"q001", "q002"}
    rate_limit_sleep(0.0)
