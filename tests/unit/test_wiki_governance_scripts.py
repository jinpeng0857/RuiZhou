"""Wiki 文件校验脚本的单元测试。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

from PIL import Image


def _load_script(name: str):
    path = Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_validate_verified_wiki_without_verifier_checks_references(tmp_path):
    mod = _load_script("validate_wiki")
    data_dir = tmp_path / "data"
    img_path = data_dir / "assets" / "doc001" / "exploded.png"
    img_path.parent.mkdir(parents=True)
    Image.new("RGB", (64, 48), color="white").save(img_path)

    wiki = tmp_path / "wiki_rzcrt.md"
    # 1. 引用了表中不存在的标号 [3.3.02.00215#9] -> 必须拦截
    wiki.write_text(
        "---\n"
        "wiki_id: W-001\n"
        "title: RZCRT-2516EF 故障排查\n"
        "models: [RZCRT-2516EF]\n"
        "category: troubleshooting\n"
        "status: verified\n"
        "linked_diagrams:\n"
        "  - diagram_code: '3.3.02.00215'\n"
        "    diagram_type: exploded_view\n"
        "    title: EF型机安全保护装置组爆炸图\n"
        "    doc_id: doc001\n"
        "    page_no: 1\n"
        "    asset_ref: assets/doc001/exploded.png\n"
        "---\n\n"
        "## 爆炸图标号对照表\n\n"
        "| 图号 | 图位标号 | 零件名称 | 物料编码/型号 |\n"
        "| --- | --- | --- | --- |\n"
        "| 3.3.02.00215 | 4 | 光电开关 | OMRON-EE |\n\n"
        "## 现场常见故障\n\n"
        "### 报错16\n检查 [3.3.02.00215#9] 开关。\n",
        encoding="utf-8",
    )
    errors = mod.validate_wiki_file(wiki, data_dir=data_dir)
    assert len(errors) == 1
    assert "[3.3.02.00215#9]" in errors[0]

    corrected = wiki.read_text(encoding="utf-8").replace("#9]", "#4]")
    wiki.write_text(corrected, encoding="utf-8")
    assert mod.main([str(wiki), "--data-dir", str(data_dir)]) == 0
    assert wiki.read_text(encoding="utf-8") == corrected


def test_validate_unverified_wiki_structure(tmp_path):
    mod = _load_script("validate_wiki")
    wiki = tmp_path / "wiki_rzcrt.md"
    wiki.write_text(
        "---\nwiki_id: W-001\ntitle: RZCRT-2516EF 故障排查\n"
        "models: [RZCRT-2516EF]\ncategory: troubleshooting\nstatus: unverified\n---\n"
        "# 故障排查\n",
        encoding="utf-8",
    )
    assert mod.validate_wiki_file(wiki, data_dir=tmp_path) == []
