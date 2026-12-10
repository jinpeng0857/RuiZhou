"""评测模块测试共用的数据包装。"""
from __future__ import annotations

import json
from pathlib import Path
from collections.abc import Callable, Mapping

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """为 tests/evaluation/ 下的全部测试自动标记 evaluation。"""
    eval_root = Path(__file__).resolve().parent
    for item in items:
        if Path(item.fspath).resolve().is_relative_to(eval_root):
            item.add_marker(pytest.mark.evaluation)


@pytest.fixture
def write_gold_set() -> Callable[[Path, str, str, Mapping[str, object]], None]:
    """将单模块测试 Gold 样本包装为合并 Gold set 格式。"""
    def write(
        path: Path,
        module_name: str,
        sample_id: str,
        sample: Mapping[str, object],
    ) -> None:
        selected_sample = {"sample_id": sample_id, **sample}
        payload = {
            "schema_version": "test",
            "benchmark_version": "test",
            "module_gold": {module_name: {"samples": [selected_sample]}},
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    return write
