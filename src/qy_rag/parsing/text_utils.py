"""底层纯文本规范化与中英文断行拼接工具（供 parsing 与 ingestion 共同复用）。"""
from __future__ import annotations

import re
import unicodedata

_FULLWIDTH_ALNUM_TRANS = str.maketrans({
    **{chr(0xFF10 + i): chr(0x30 + i) for i in range(10)},
    **{chr(0xFF21 + i): chr(0x41 + i) for i in range(26)},
    **{chr(0xFF41 + i): chr(0x61 + i) for i in range(26)},
})
_CJK = re.compile(r"[\u3400-\u9fff]$")
_CJK_LEAD = re.compile(r"^[\u3400-\u9fff]")
_SOFT_HYPHEN = re.compile(r"[a-zA-Z]{2,}-$")


def normalize_fullwidth_alnum(text: str) -> str:
    """将全角 ASCII 字母与数字转为半角，保留中文全角标点与单位符号。"""
    return (text or "").translate(_FULLWIDTH_ALNUM_TRANS)


def clean_text(text: str) -> str:
    """去除或规范明显的控制/空白字符，返回适合后续检索的字符串。"""
    text = unicodedata.normalize("NFC", text or "")
    text = normalize_fullwidth_alnum(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = re.sub(r"[\t ]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def join_text(previous: str, following: str) -> str:
    """以适合中英文的方式连接断行文字，避免无意义空格或符号丢失。"""
    previous, following = previous.rstrip(), following.lstrip()
    if _SOFT_HYPHEN.search(previous) and following[:1].islower():
        return previous[:-1] + following
    if _CJK.search(previous) and _CJK_LEAD.match(following):
        return previous + following
    if previous.endswith(("，", "、")):
        return previous + following
    if following.startswith(("，", "。", "！", "？", ";", ".", ",", ")")):
        return previous + following
    return previous + " " + following
