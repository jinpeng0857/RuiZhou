"""本地 BGE-M3 向量模型适配器。
输入：字符串或文本列表；输出：稠密向量。模型权重由本地目录加载。


"""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse

import httpx
from langchain_core.embeddings import Embeddings


_MMR_VECTOR_CACHE_SIZE = 512
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _normalize_model_server_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme == "http" and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError("QY_RAG_MODEL_SERVER_URL 仅允许 HTTPS 或 localhost/127.0.0.1 HTTP")
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported model server URL scheme: {parsed.scheme}")
    return url


class _RemoteModelServerEmbeddings(Embeddings):
    """通过本地常驻模型服务 /embed 接口获取向量。"""

    def __init__(self, base_url: str, *, timeout: float = 120.0):
        self._base_url = _normalize_model_server_url(base_url)
        self._client = httpx.Client(timeout=timeout)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        resp = self._client.post(f"{self._base_url}/embed", json={"texts": list(texts)})
        resp.raise_for_status()
        return resp.json()["vectors"]

    def embed_query(self, text: str) -> list[float]:
        vectors = self.embed_documents([text])
        return vectors[0]


class _LocalSentenceTransformerEmbeddings(Embeddings):
    """基于本地 SentenceTransformer 的轻量 Embeddings 适配器。"""

    def __init__(self, model_path: Path, *, device: str = "cpu"):
        from sentence_transformers import SentenceTransformer

        self._model = SentenceTransformer(
            str(model_path),
            device=device,
            local_files_only=True,
            trust_remote_code=False,
        )

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = self._model.encode(texts, normalize_embeddings=True)
        return [vector.tolist() for vector in vectors]

    def embed_query(self, text: str) -> list[float]:
        vector = self._model.encode(text, normalize_embeddings=True)
        return vector.tolist()


class BgeM3Embedder:
    """本地 BGE-M3 向量编码器。统一对外提供文档和查询的向量表示。
    """
    @staticmethod
    def config_version(model_path: str | Path) -> str:
        """Return a stable fingerprint of the local model configuration file."""
        config_path = Path(model_path).expanduser().resolve() / "config.json"
        if not config_path.is_file():
            return "not-recorded"
        return f"config-sha256:{hashlib.sha256(config_path.read_bytes()).hexdigest()[:12]}"

    def __init__(
        self,
        model_path: str | Path = "models/bge-m3",
        *,
        device: str = "cpu",
        model_server_url: str | None = None,
    ):
        """根据本地 model_path 或常驻模型服务加载编码模型。"""
        self.model_path = Path(model_path).expanduser().resolve()
        server_url = (
            os.getenv("QY_RAG_MODEL_SERVER_URL", "")
            if model_server_url is None
            else model_server_url
        )
        normalized_url = _normalize_model_server_url(server_url)
        if normalized_url:
            self.model_version = self.config_version(self.model_path)
            self.embeddings = _RemoteModelServerEmbeddings(normalized_url)
            return
        config_path = self.model_path / "config.json"
        if not config_path.is_file():
            raise FileNotFoundError(f"Download BGE-M3 weights locally first: {self.model_path}")
        self.model_version = self.config_version(self.model_path)
        self.embeddings = _LocalSentenceTransformerEmbeddings(self.model_path, device=device)


class RequestCachedEmbeddings(Embeddings):
    """复用单次检索的查询向量及同一模型实例的 MMR 文本向量。"""

    def __init__(self, backend):
        self.backend = backend
        self._request_vectors: ContextVar[dict[str, list[float]] | None] = ContextVar(
            f"qy_rag_query_vectors_{id(self)}", default=None)
        self._mmr_vectors: OrderedDict[str, tuple[float, ...]] = OrderedDict()
        self._mmr_vectors_lock = Lock()

    @contextmanager
    def request_scope(self):
        token = self._request_vectors.set({})
        try:
            yield
        finally:
            self._request_vectors.reset(token)

    def embed_query(self, text: str):
        vectors = self._request_vectors.get()
        if vectors is None:
            return self.backend.embed_query(text)
        if text not in vectors:
            vectors[text] = self.backend.embed_query(text)
        return vectors[text]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """按原始文本复用 MMR 向量，按输入顺序返回独立向量。"""
        unique_texts = list(dict.fromkeys(texts))
        with self._mmr_vectors_lock:
            vectors_by_text = {
                text: self._mmr_vectors[text]
                for text in unique_texts if text in self._mmr_vectors
            }
        missing = [text for text in unique_texts if text not in vectors_by_text]
        if missing:
            computed = {
                text: tuple(vector)
                for text, vector in zip(missing, self.backend.embed_documents(missing), strict=True)
            }
            vectors_by_text.update(computed)
        with self._mmr_vectors_lock:
            for text in unique_texts:
                cached = self._mmr_vectors.get(text)
                if cached is not None:
                    vectors_by_text[text] = cached
                else:
                    self._mmr_vectors[text] = vectors_by_text[text]
                self._mmr_vectors.move_to_end(text)
            while len(self._mmr_vectors) > _MMR_VECTOR_CACHE_SIZE:
                self._mmr_vectors.popitem(last=False)
        return [list(vectors_by_text[text]) for text in texts]
