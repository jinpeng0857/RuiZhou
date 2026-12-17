"""基于 5 维规则与工业特殊判定的 RAG 评审体系。"""
from evaluation.judge.scorer import score_case, summarize_results

__all__ = ["score_case", "summarize_results"]
