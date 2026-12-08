"""逻辑文本的长度控制模块。
把长段落或章节分为可控大小的文本片段，但不修改原始来源记录。

原有技术备注（保留供进一步查阅）：
Lossless token-budget subdivision of logical paragraphs and full sections.
"""
from __future__ import annotations

import re
from typing import Callable

from qy_rag.schemas.document import DocumentRecord, TextPartRecord

# Inject the actual local model tokenizer in production. This fallback counts
# every non-ASCII character and every ASCII character as a token: deliberately
# conservative, but not an exact HuggingFace token count.
def conservative_token_count(text: str) -> int:
    """计算保守的文本长度估算值，用于限制上下文大小；不是精确 tokenizer。
    """
    return len(text)


def _split_once(text: str, budget: int, count: Callable[[str], int]) -> list[str]:
    """在预算范围内尽量沿自然边界切下一段，返回拆分位置。
    """
    if not text:
        return []
    if count(text) <= budget:
        return [text]
    parts = []
    rest = text
    while rest:
        if count(rest) <= budget:
            parts.append(rest)
            break
        # Binary search the longest prefix within the token budget.
        lo, hi = 1, len(rest)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if count(rest[:mid]) <= budget:
                lo = mid
            else:
                hi = mid - 1
        cut = lo
        if not cut or count(rest[:cut]) > budget:
            raise ValueError("Token budget too small for even one character")
        # Prefer punctuation, a space or newline, but don't force poor tiny chunks.
        boundary = [m.end() for m in re.finditer(r"[。！？.!?；;，,\n ]", rest[:cut])]
        if boundary and boundary[-1] >= int(cut * .55):
            cut = boundary[-1]
        parts.append(rest[:cut])
        rest = rest[cut:]
    assert "".join(parts) == text, "Text loss during subdivision"
    return parts


def split_text_exact(text: str, *, max_tokens: int,
                     token_count: Callable[[str], int] = conservative_token_count) -> list[str]:
    """按长度预算拆分文本片段；输出按顺序拼回后仍能定位原始内容。
    """
    if max_tokens < 10:
        raise ValueError("max_tokens must be >=10")
    return _split_once(text, max_tokens, token_count)


def build_text_parts(record: DocumentRecord, *, max_tokens: int = 700,
                     token_count: Callable[[str], int] = conservative_token_count,
                     include_sections: bool = True) -> list[TextPartRecord]:
    """读取段落、章节记录并建立可追溯的 TextPartRecord 列表。
    """
    output = []
    objects = [("paragraph", p.paragraph_id, p.text, p.page_numbers, p.source_block_ids)
               for p in record.paragraphs]
    if include_sections:
        objects += [("section", s.section_id, s.full_text, s.page_numbers, s.block_ids)
                    for s in record.section_contents]
    for kind, owner, content, pages, block_ids in objects:
        parts = split_text_exact(content, max_tokens=max_tokens, token_count=token_count)
        for n, text in enumerate(parts, 1):
            output.append(TextPartRecord(
                part_id=f"{owner}_part_{n:03d}", owner_type=kind, owner_id=owner,
                part_index=n, part_count=len(parts), text=text,
                token_count=token_count(text), page_numbers=list(pages),
                source_block_ids=list(block_ids),
            ))
    record.text_parts = output
    return output
