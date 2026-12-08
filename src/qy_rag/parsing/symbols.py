"""特殊圈号的字体感知恢复。
先从原始 PDF 的字体跨度验证 Wingdings 映射，再替换已确认的私有区字符。
不会全局猜测所有 Unicode 私有区字符。

原有技术备注（保留供进一步查阅）：
Font-aware correction of verified PDF private-use glyphs.

Do not apply NFKC to numbered symbols: ① and ⑴ are distinct evidence.
The mapping below is deliberately narrow and only enabled for matching
Wingdings spans in the original PDF, never for arbitrary PUA text.
"""
from __future__ import annotations

from pathlib import Path

# 这里不是通用 OCR 字典；仅包含已在样例文档中核对过的 Wingdings 字符。
# 扩充映射前应核对原始字形与字体，不能仅凭 Unicode 私有区码位猜测。
# Verified against the Wingdings-Regular glyphs in the supplied service manual.
_WINGDINGS = {"\uf081": "①", "\uf082": "②"}


def pdf_page_symbol_maps(pdf_path: str | Path) -> dict[int, dict[str, str]]:
    """逐页读取 PDF 字体跨度，只对字体确认为 Wingdings 的私有区字符建立圈号映射。

    参数：pdf_path 为原始 PDF 路径。
    返回：{页码: {原始字符: 圈号字符}}；页码从 1 开始。
    """
    import pymupdf

    result: dict[int, dict[str, str]] = {}
    with pymupdf.open(pdf_path) as pdf:
        for number, page in enumerate(pdf, 1):
            fonts_by_char: dict[str, set[str]] = {}
            for block in page.get_text("dict").get("blocks", []):
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        font = str(span.get("font", "")).lower()
                        for char in span.get("text", ""):
                            if char in _WINGDINGS:
                                fonts_by_char.setdefault(char, set()).add(font)
            # 一个字符若同时出现在多种字体中，表示映射可能歧义；宁可保留原码也不误替换。
            # Ambiguous PUA usage by multiple fonts is left untouched.
            verified = {char: _WINGDINGS[char] for char, fonts in fonts_by_char.items()
                        if fonts and all("wingdings" in font for font in fonts)}
            if verified:
                result[number] = verified
    return result


def resolve_symbols(text: str, page_number: int,
                    symbols: dict[int, dict[str, str]]) -> str:
    """按当前页的验证映射替换字符，不修改其他页或未知字体的私有区字符。

    参数：text 是待修复文字；page_number 是 1 起始的页号；symbols 是已确认的映射。
    返回：经过安全替换的字符串。
    """
    for original, replacement in symbols.get(page_number, {}).items():
        text = text.replace(original, replacement)
    return text
