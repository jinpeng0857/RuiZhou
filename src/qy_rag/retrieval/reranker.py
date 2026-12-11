"""本地 CrossEncoder 重排器封装（支持本地常驻模型服务复用）。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence
from urllib.parse import urlparse

import httpx

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_RERANKER_MAX_LENGTH = 1024
DEFAULT_RERANKER_MAX_CHARS = 800


def _clip_rerank_text(text: str, max_chars: int) -> str:
    """仅在重排打分前截断超长文本，避免个别长表/长块拖慢整批 padding。"""
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars]
    return text


def load_reranker(model_path: str | Path, *, device: str | None,
                  model_server_url: str) -> CrossEncoderReranker | None:
    """按显式运行模式创建重排器，只有本地模式检查权重目录。"""
    if not str(model_path).strip():
        return None
    server_url = _normalize_server_url(model_server_url)
    path = Path(model_path).expanduser().resolve()
    if not server_url and not path.is_dir():
        return None
    return CrossEncoderReranker(path, device=device, model_server_url=server_url)


def _normalize_server_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme == "http" and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError("QY_RAG_MODEL_SERVER_URL 仅允许 HTTPS 或 localhost/127.0.0.1 HTTP")
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported model server URL scheme: {parsed.scheme}")
    return url


class CrossEncoderReranker:
    """本地 CrossEncoder（如 bge-reranker-v2-m3）或常驻模型服务重排客户端。"""

    def __init__(
        self,
        model_path: str | Path,
        *,
        device: str | None = None,
        model_server_url: str | None = None,
        timeout: float = 120.0,
        max_length: int = DEFAULT_RERANKER_MAX_LENGTH,
        max_chars: int = DEFAULT_RERANKER_MAX_CHARS,
    ):
        self.model_path = Path(model_path).expanduser().resolve()
        self.device = device
        self.max_length = max_length
        self.max_chars = max_chars
        raw_url = (
            os.getenv("QY_RAG_MODEL_SERVER_URL", "")
            if model_server_url is None
            else model_server_url
        )
        self._server_url = _normalize_server_url(raw_url)
        self._client = httpx.Client(timeout=timeout) if self._server_url else None
        self._model = None

    def _load(self):
        if self._model is None:
            from sentence_transformers import CrossEncoder

            kwargs: dict[str, object] = {
                "local_files_only": True,
                "trust_remote_code": False,
                "max_length": self.max_length,
            }
            if self.device:
                kwargs["device"] = self.device
                if str(self.device).lower().startswith("cuda"):
                    import torch

                    kwargs["automodel_args"] = {"torch_dtype": torch.float16}
            self._model = CrossEncoder(str(self.model_path), **kwargs)
        return self._model

    def warmup(self) -> None:
        """预热重排器：远程模式校验 /health，本地模式立即加载权重到目标设备。"""
        if self._server_url and self._client is not None:
            resp = self._client.get(f"{self._server_url}/health")
            resp.raise_for_status()
            if resp.json().get("reranker_loaded") is not True:
                raise RuntimeError("Model server reranker is not loaded")
            return
        self._load()

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        """返回与 texts 等长的相关性分数列表。"""
        if not texts:
            return []
        clipped = [_clip_rerank_text(text, self.max_chars) for text in texts]
        if self._server_url and self._client is not None:
            resp = self._client.post(
                f"{self._server_url}/rerank",
                json={"query": query, "texts": clipped},
            )
            resp.raise_for_status()
            return [float(value) for value in resp.json()["scores"]]
        raw_scores = self._load().predict([(query, text) for text in clipped])
        return [float(value) for value in raw_scores]
