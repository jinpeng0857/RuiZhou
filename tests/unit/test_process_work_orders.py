"""售后工单筛选、故障豁免与基础型号归一化单元测试。"""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from qy_rag.ingestion.pdf_discovery import discover_documents
from scripts.process_work_orders import (
    _classify_row,
    _normalize_base_model,
    process_work_orders,
)

_COL_IDX = {
    "客户描述及要求": 0,
    "设备型号": 1,
    "现场检查": 2,
    "处理方式": 3,
}


@pytest.mark.parametrize(
    ("desc", "check", "action", "expected_reason_part"),
    [
        ("软件培训", "算料软件培训", "软件培训", "培训"),
        ("二次培训机器使用", "培训", "培训操作方法", "培训"),
        ("", "安装新机", "拆卸机器，重新安装，采集平面", "安装新机"),
        ("协助业务看场地", "测量场地", "协助业务测量场地", "看场地"),
        ("更换垫板", "更换垫板", "拆除垫板，清洁台面，安装垫板", "更换垫板"),
        ("换垫板", "旧垫板磨损", "换垫板并采集平面", "换垫板"),
    ],
)
def test_non_fault_work_orders_are_filtered(
    desc: str, check: str, action: str, expected_reason_part: str
) -> None:
    category, reason = _classify_row(_COL_IDX, [desc, "1209", check, action])
    assert category == "filtered"
    assert expected_reason_part in reason


@pytest.mark.parametrize(
    ("desc", "check", "action"),
    [
        ("回访和问题处理", "驱动器报错16，真空板烧了", "更换动力线和真空板"),
        ("切割过程T报错26", "T伺服报警26", "升级主板程序并更新软件测试正常"),
        ("新机安装", "安装新机，维修旧机排线短路", "更换201排线后测试正常"),
        ("更换垫板", "垫板变形导致不吸风", "重新捅孔并调整平面后吸风正常"),
    ],
)
def test_fault_exemption_keeps_real_faults_even_with_non_fault_keyword(
    desc: str, check: str, action: str
) -> None:
    category, reason = _classify_row(_COL_IDX, [desc, "RZCRT-2516EF", check, action])
    assert category == "fault"
    assert reason == ""


@pytest.mark.parametrize(
    ("raw_model", "expected_base"),
    [
        ("RZCRT-2516EF（新传动，新横梁）", "RZCRT-2516EF"),
        ("rzcrt-2516ef (常用款", "RZCRT-2516EF"),
        ("RZCUT-1607-2H（铝型材横梁款/滚筒改小款）", "RZCUT-1607-2H"),
        ("RZCUT-3616E-2H（用完库存停止使用）（新传动.新横梁）组合机头", "RZCUT-3616E-2H"),
        ("1209（东莞至美）", "1209"),
        ("0906机型", "0906"),
        ("", "未标注机型"),
    ],
)
def test_normalize_base_model(raw_model: str, expected_base: str) -> None:
    assert _normalize_base_model(raw_model) == expected_base


def test_process_work_orders_merges_same_base_model_into_single_wiki(tmp_path: Path) -> None:
    src = tmp_path / "orders.csv"
    with src.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["客户描述及要求", "设备型号", "现场检查", "处理方式"])
        writer.writerow(["开机卡响", "RZCRT-2516EF", "201排线烧坏", "更换201排线"])
        writer.writerow(["开机不复位", "RZCRT-2516EF（新传动，新横梁）", "102排线断路", "更换102排线"])
        writer.writerow(["软件培训", "RZCRT-2516EF", "来厂培训", "软件培训"])
        writer.writerow(["回访排查", "rzcrt-2516ef (常用款", "驱动器报错16", "更换驱动器后正常"])

    wiki_dir = tmp_path / "source_documents" / "wiki"
    result = process_work_orders(src, split_by_model_dir=wiki_dir, top_models=5)

    assert result["fault_count"] == 3
    assert result["filtered_count"] == 1
    assert result["model_ranking"] == [("RZCRT-2516EF", 3)]
    split_files = result["split_files"]
    assert len(split_files) == 1
    wiki_path = split_files[0]
    assert wiki_path.name == "wiki_RZCRT-2516EF.md"
    content = wiki_path.read_text(encoding="utf-8")
    assert "status: unverified" in content
    assert "草稿" not in content
    assert "draft" not in content.lower()
    assert discover_documents(tmp_path) == []
    wiki_path.write_text(content.replace("status: unverified", "status: verified"), encoding="utf-8")
    assert discover_documents(tmp_path) == [wiki_path]

    with pytest.raises(FileExistsError, match=wiki_path.name):
        process_work_orders(src, split_by_model_dir=wiki_dir, top_models=5)
    assert wiki_path.read_text(encoding="utf-8") == content.replace(
        "status: unverified", "status: verified"
    )
    assert "## 现场常见故障" in content
    assert "**故障现象：**" in content
    assert "**可能原因：**" in content
    assert "**处理方法：**" in content
    assert "更换201排线" in content
    assert "更换102排线" in content
    assert "更换驱动器后正常" in content
