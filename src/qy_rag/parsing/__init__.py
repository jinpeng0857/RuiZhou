"""PDF 双引擎解析包：引擎执行、输出标准化、质量探测、路由与符号修复。

原有技术备注（保留供进一步查阅）：
Parsing layer: page-level OpenDataLoader + MinerU routing and quality gates.
"""
from qy_rag.parsing.engines import EngineRun, MineruEngine, OpenDataLoaderEngine
from qy_rag.parsing.profiles import PageProfile, TableGeometry, profile_pdf
from qy_rag.parsing.router import PageDecision, PageRouter, ParseResult

__all__ = [
    "EngineRun", "MineruEngine", "OpenDataLoaderEngine", "PageProfile",
    "TableGeometry", "profile_pdf", "PageDecision", "PageRouter", "ParseResult",
]
