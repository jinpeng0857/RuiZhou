"""自动回归测试：PDF 自动扫描与路径选择。
只检查函数输出和边界条件；注释不改变任何断言或测试数据。

原有技术备注（保留供进一步查阅）：
Input discovery must be case-insensitive and never include generated assets.
"""
import pymupdf

from qy_rag.ingestion.pdf_discovery import discover_pdfs, resolve_pdf_inputs
from scripts import extract_pages


def test_discover_only_pdfs_in_source_documents(tmp_path):
    """只读取原始资料目录，不摄取根目录文件或生成产物。"""
    sources = tmp_path / "source_documents"
    sources.mkdir()
    (sources / "Z.PDF").write_bytes(b"x")
    (sources / "A.pdf").write_bytes(b"y")
    (sources / "notes.txt").write_text("not a pdf", encoding="utf-8")
    (tmp_path / "old_location.pdf").write_bytes(b"old location")
    nested = tmp_path / "assets" / "pages"
    nested.mkdir(parents=True)
    (nested / "not_input.pdf").write_bytes(b"nested")
    assert [path.name for path in discover_pdfs(tmp_path)] == ["A.pdf", "Z.PDF"]


def test_discover_empty_directory(tmp_path):
    """回归测试：检查“discover 空 directory”这一情形，确保PDF 自动扫描与路径选择的处理结果符合断言。
    """
    assert discover_pdfs(tmp_path) == []


def test_explicit_pdf_still_supported(tmp_path):
    """回归测试：检查“explicit PDF still supported”这一情形，确保PDF 自动扫描与路径选择的处理结果符合断言。
    """
    path = tmp_path / "guide.pdf"
    path.write_bytes(b"fake")
    assert resolve_pdf_inputs(path, tmp_path) == [path]


def test_extract_script_without_filename_processes_all(tmp_path):
    """回归测试：检查“extract script 不包含 filename processes all”这一情形，确保PDF 自动扫描与路径选择的处理结果符合断言。
    """
    sources = tmp_path / "source_documents"
    sources.mkdir()
    for name in ["guide_a.pdf", "guide_b.PDF"]:
        with pymupdf.open() as document:
            document.new_page().insert_text((72, 72), name)
            document.save(sources / name)

    status = extract_pages.main(["--data-dir", str(tmp_path)])
    assert status == 0
    assert len(list((tmp_path / "processed").glob("*.json"))) == 2
    assert len(list((tmp_path / "assets" / "pages").glob("*/page_0001.png"))) == 2
