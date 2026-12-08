"""本地 CrossEncoder 重排器封装。"""
from __future__ import annotations

from pathlib import Path
from typing import Sequence


class CrossEncoderReranker:
    """懒加载本地 CrossEncoder（如 bge-reranker-v2-m3）并计算 query-doc 相关性分数。"""

    def __init__(self, model_path: str | Path, *, device: str | None = None):
        self.model_path = Path(model_path).expanduser().resolve()
        self.device = device
        self._model = None

    def _load(self):
        if self._model is None:
            from sentence_transformers import CrossEncoder

            kwargs: dict[str, object] = {
                "local_files_only": True,
                "trust_remote_code": False,
            }
            if self.device:
                kwargs["device"] = self.device
            self._model = CrossEncoder(str(self.model_path), **kwargs)
        return self._model

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        """返回与 texts 等长的相关性分数列表。"""
        if not texts:
            return []
        raw_scores = self._load().predict([(query, text) for text in texts])
        return [float(value) for value in raw_scores]
