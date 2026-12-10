"""补齐零测试覆盖核心基础模块（parsing/symbols.py、parsing/text_utils.py）的单元测试。"""
from __future__ import annotations

from qy_rag.parsing.symbols import resolve_symbols
from qy_rag.parsing.text_utils import clean_text, join_text, normalize_fullwidth_alnum


def test_resolve_symbols_replaces_only_verified_page_entries():
    mapping = {1: {"\uf081": "①", "\uf082": "②"}}
    assert resolve_symbols("步骤 \uf081 与 \uf082", 1, mapping) == "步骤 ① 与 ②"
    # 其他页或未验证码位保持原样
    assert resolve_symbols("步骤 \uf081 与 \uf083", 2, mapping) == "步骤 \uf081 与 \uf083"
    assert resolve_symbols("步骤 \uf083", 1, mapping) == "步骤 \uf083"


def test_normalize_and_clean_text_preserves_chinese_punctuation():
    assert normalize_fullwidth_alnum("ＲＺＣＲＴ－２５１６ＥＦ，正常") == "RZCRT－2516EF，正常"
    assert clean_text("  第一行\u00a0\t  内容\r\n\r\n\r\n第二行  ") == "第一行 内容\n\n第二行"


def test_join_text_handles_cjk_hyphen_and_ascii_boundaries():
    assert join_text("伺服驱动", "器报警") == "伺服驱动器报警"
    assert join_text("inter-", "face") == "interface"
    assert join_text("检查", "，然后复位") == "检查，然后复位"
    assert join_text("RZCRT", "2516EF") == "RZCRT 2516EF"
