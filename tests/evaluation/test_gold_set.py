"""合并 Gold set 的模块样本选择边界测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from evaluation.gold_set import MissingGoldModuleError, load_gold_sample


def _write_gold_set(path: Path, samples: object) -> None:
    path.write_text(json.dumps({
        "module_gold": {"parsing": {"samples": samples}},
    }), encoding="utf-8")


def test_load_gold_sample_returns_the_requested_module_sample(tmp_path: Path):
    gold_set_path = tmp_path / "gold_set.json"
    _write_gold_set(gold_set_path, [
        {"sample_id": "PAR-1", "reference_text": "expected"},
        {"sample_id": "PAR-2", "reference_text": "other"},
    ])

    sample = load_gold_sample(gold_set_path, "parsing", "PAR-1")

    assert sample["sample_id"] == "PAR-1"
    assert sample["reference_text"] == "expected"


def test_load_gold_sample_rejects_duplicate_sample_ids(tmp_path: Path):
    gold_set_path = tmp_path / "gold_set.json"
    _write_gold_set(gold_set_path, [
        {"sample_id": "PAR-1"},
        {"sample_id": "PAR-1"},
    ])

    with pytest.raises(ValueError, match="sample_id 'PAR-1' 重复"):
        load_gold_sample(gold_set_path, "parsing", "PAR-1")


def test_load_gold_sample_rejects_non_object_rows(tmp_path: Path):
    gold_set_path = tmp_path / "gold_set.json"
    _write_gold_set(gold_set_path, [{"sample_id": "PAR-1"}, "invalid row"])

    with pytest.raises(ValueError, match="每条记录必须是对象"):
        load_gold_sample(gold_set_path, "parsing", "PAR-1")


def test_load_gold_sample_rejects_rows_without_string_sample_id(tmp_path: Path):
    gold_set_path = tmp_path / "gold_set.json"
    _write_gold_set(gold_set_path, [{"reference_text": "missing id"}])

    with pytest.raises(ValueError, match="sample_id 必须是非空字符串"):
        load_gold_sample(gold_set_path, "parsing", "PAR-1")


def test_load_gold_sample_reports_missing_module_and_requested_id(tmp_path: Path):
    gold_set_path = tmp_path / "gold_set.json"
    gold_set_path.write_text(json.dumps({"module_gold": {}}), encoding="utf-8")

    with pytest.raises(MissingGoldModuleError, match="module_gold.assets.*IMG-1"):
        load_gold_sample(gold_set_path, "assets", "IMG-1")


def test_list_gold_samples_uses_document_identity_and_skips_superseded(tmp_path: Path):
    from evaluation.gold_set import list_gold_samples

    gold_set_path = tmp_path / "gold_set.json"
    gold_set_path.write_text(json.dumps({
        "documents": [{
            "doc_id": "doc-1",
            "source_pdf": {"path": "data/source.pdf", "sha256": "a" * 64,
                           "page_count": 1},
        }],
        "module_gold": {"assets": {"samples": [
            {"sample_id": "IMG-1", "doc_id": "doc-1", "annotation_status": "active"},
            {"sample_id": "IMG-DRAFT", "doc_id": "doc-1", "annotation_status": "candidate"},
            {"sample_id": "IMG-OLD", "doc_id": "doc-1", "annotation_status": "superseded"},
            {"sample_id": "IMG-2", "doc_id": "doc-2", "annotation_status": "active"},
        ]}},
    }), encoding="utf-8")

    samples = list_gold_samples(gold_set_path, "assets", "doc-1")

    assert [sample["sample_id"] for sample in samples] == ["IMG-1", "IMG-DRAFT"]
    assert samples[0]["source_pdf_path"] == "data/source.pdf"
    assert samples[0]["source_pdf_sha256"] == "a" * 64
