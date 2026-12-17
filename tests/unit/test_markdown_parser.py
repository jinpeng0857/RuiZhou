"""Markdown Wiki 解析、核验过滤、文档发现与同步闭环测试。"""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from qy_rag.ingestion.layout_cleaning import clean_layout_record
from qy_rag.ingestion.pdf_discovery import discover_documents, discover_pdfs
from qy_rag.parsing.markdown_parser import is_verified_markdown, parse_frontmatter, parse_markdown
from qy_rag.schemas.document import DocumentRecord
from scripts.sync_active_documents import compute_active_doc_ids, sync_active_documents

SAMPLE_VERIFIED_MD = """\
---
wiki_id: RZ2516-HEAD-001
title: RZ-2516 刀头模块与常见故障
models: [RZ-2516, RZ-3020]
category: troubleshooting
status: verified
source_refs:
  - RZ-2516操作手册.pdf#P12
---

# RZ-2516 刀头模块

## 爆炸图标号对照表

| 标号 | 零件名称 | 零件型号 |
| --- | --- | --- |
| 1 | 压块 | M6-20-A |

## 现场常见故障

### 刀头异响

1. 检查压块是否松动。
2. 检查传动机构。

```text
ERR-102: 刀头异常振动
```

![刀头爆炸图](assets/rz2516_head.png)
"""


def test_parse_frontmatter_and_verified_status(tmp_path: Path) -> None:
    meta, body, offset = parse_frontmatter(SAMPLE_VERIFIED_MD)
    assert meta["wiki_id"] == "RZ2516-HEAD-001"
    assert meta["status"] == "verified"
    assert offset == 9
    assert body.lstrip().startswith("# RZ-2516 刀头模块")

    verified = tmp_path / "ok.md"
    verified.write_text(SAMPLE_VERIFIED_MD, encoding="utf-8")
    assert is_verified_markdown(verified) is True

    draft = tmp_path / "draft.md"
    draft.write_text("---\ntitle: 草稿\nstatus: draft\n---\n内容\n", encoding="utf-8")
    assert is_verified_markdown(draft) is False

    deprecated = tmp_path / "old.md"
    deprecated.write_text("---\ntitle: 废弃\nstatus: deprecated\n---\n内容\n", encoding="utf-8")
    assert is_verified_markdown(deprecated) is False

    no_status = tmp_path / "plain.md"
    no_status.write_text("# 无状态文档\n正文\n", encoding="utf-8")
    assert is_verified_markdown(no_status) is False


def test_parse_markdown_extracts_sections_tables_lists_code_and_images(tmp_path: Path) -> None:
    md_path = tmp_path / "source_documents" / "wiki" / "rz2516_head.md"
    md_path.parent.mkdir(parents=True)
    md_path.write_text(SAMPLE_VERIFIED_MD, encoding="utf-8")

    record, layout_path = parse_markdown(md_path, tmp_path)
    assert layout_path.is_file()
    assert record.parser == "markdown"
    assert record.title == "RZ-2516 刀头模块与常见故障"

    # 往返反序列化校验
    reloaded = DocumentRecord.model_validate_json(layout_path.read_text(encoding="utf-8"))
    assert reloaded.doc_id == record.doc_id

    # 标题层级与父子关系
    sec_by_title = {s.title: s for s in record.sections}
    assert sec_by_title["RZ-2516 刀头模块"].parent_section_id is None
    assert sec_by_title["爆炸图标号对照表"].parent_section_id == sec_by_title["RZ-2516 刀头模块"].section_id
    assert sec_by_title["刀头异响"].parent_section_id == sec_by_title["现场常见故障"].section_id

    # 表格与单元格契约
    assert len(record.tables) == 1
    table = record.tables[0]
    assert table.num_rows == 2
    assert table.num_cols == 3
    assert any(c.column_header and c.text == "零件型号" for c in table.cells)
    assert any((not c.column_header) and c.text == "M6-20-A" for c in table.cells)

    # 列表项、代码块与行号引用
    list_blocks = [b for b in record.layout_blocks if b.kind == "list_item"]
    assert len(list_blocks) == 2
    assert list_blocks[0].source_ref and list_blocks[0].source_ref.startswith("line:")
    code_blocks = [b for b in record.layout_blocks if b.kind == "code"]
    assert len(code_blocks) == 1
    assert "ERR-102" in code_blocks[0].text

    # 图片资产与不越界路径
    assert len(record.figures) == 1
    assert record.figures[0].image_path == "assets/rz2516_head.png"
    assert record.figures[0].caption == "刀头爆炸图"
    assert any(b.kind == "picture" and b.figure_id == record.figures[0].figure_id for b in record.layout_blocks)


def test_parse_markdown_rejects_escaped_image_path(tmp_path: Path) -> None:
    md_path = tmp_path / "escape.md"
    md_path.write_text("---\nstatus: verified\n---\n![bad](../../etc/passwd.png)\n", encoding="utf-8")
    record, _ = parse_markdown(md_path, tmp_path)
    assert record.figures == []
    assert any("越界" in w for w in record.warnings)


def test_discover_documents_and_sync_lifecycle_for_wiki(tmp_path: Path, monkeypatch) -> None:
    from contextlib import nullcontext
    from scripts import sync_active_documents as sync_mod

    monkeypatch.setattr(sync_mod, "index_access", lambda *_a, **_k: nullcontext())
    wiki_dir = tmp_path / "source_documents" / "wiki"
    wiki_dir.mkdir(parents=True)
    verified_md = wiki_dir / "head.md"
    verified_md.write_text(SAMPLE_VERIFIED_MD, encoding="utf-8")
    (wiki_dir / "draft.md").write_text("---\nstatus: draft\n---\n草稿\n", encoding="utf-8")
    (tmp_path / "source_documents" / "manual.pdf").write_bytes(b"%PDF-1.4\n")

    found = discover_documents(tmp_path)
    assert [p.name for p in found] == ["head.md", "manual.pdf"]
    # discover_pdfs 仍只返回 PDF
    assert [p.name for p in discover_pdfs(tmp_path)] == ["manual.pdf"]

    # 解析 -> 清洗闭环
    record, layout_path = parse_markdown(verified_md, tmp_path)
    cleaned, _ = clean_layout_record(record)
    assert cleaned.doc_id == record.doc_id
    assert len(cleaned.tables) == 1
    assert any("M6-20-A" in c.text for c in cleaned.tables[0].cells)

    # sync_active_documents 识别活跃与修改后的过期 doc_id
    active_before = compute_active_doc_ids(tmp_path)
    assert record.doc_id in active_before

    # 修改 Wiki 内容后，旧 doc_id 自动成为 stale_disk
    verified_md.write_text(SAMPLE_VERIFIED_MD + "\n补充核验记录。\n", encoding="utf-8")
    new_record, _ = parse_markdown(verified_md, tmp_path)
    assert new_record.doc_id != record.doc_id

    summary = sync_active_documents(tmp_path, apply=True, database_url=None)
    assert record.doc_id in summary["stale_disk_ids"]
    assert not layout_path.exists()


def test_select_current_layouts_accepts_cleaned_markdown_with_require_cleaned(tmp_path: Path) -> None:
    import json
    from qy_rag.ingestion.parser_provenance import file_sha256
    from qy_rag.ingestion.pipeline import _select_current_layouts
    from qy_rag.storage.json_store import save_record

    wiki_dir = tmp_path / "source_documents" / "wiki"
    wiki_dir.mkdir(parents=True)
    md_path = wiki_dir / "sample.md"
    md_path.write_text(SAMPLE_VERIFIED_MD, encoding="utf-8")

    record, layout_path = parse_markdown(md_path, tmp_path)
    cleaned, report = clean_layout_record(record, source_layout=str(layout_path))
    cleaned_dir = tmp_path / "cleaned"
    cleaned_dir.mkdir(parents=True)
    clean_path = cleaned_dir / layout_path.name
    save_record(cleaned, clean_path)
    report.source_layout_sha256 = file_sha256(layout_path)
    report.cleaned_layout_sha256 = file_sha256(clean_path)
    report.config_sha256 = "test-config-sha"
    report_path = cleaned_dir / f"{record.doc_id}_clean_report.json"
    report_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False), encoding="utf-8")

    selected = _select_current_layouts(tmp_path, doc_ids=None, require_cleaned=True)
    assert selected == [clean_path]
