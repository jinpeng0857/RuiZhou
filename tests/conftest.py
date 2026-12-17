"""仓库测试共用的文件系统夹具与离线依赖桩。"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

import pytest
from dotenv import load_dotenv
from qy_rag.storage import database_config


load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)


def _install_qdrant_models_stub_if_unavailable() -> None:
    """当运行环境缺少 grpc / qdrant_client 时，提供最小内存 Filter 模型桩以支持纯内存单元测试。"""
    try:
        import qdrant_client  # noqa: F401
        return
    except Exception:  # noqa: BLE001
        pass

    @dataclass
    class MatchValue:
        value: Any

    @dataclass
    class MatchAny:
        any: list[Any]

    @dataclass
    class Range:
        gte: Any = None
        lte: Any = None
        gt: Any = None
        lt: Any = None

    @dataclass
    class PayloadField:
        key: str

    @dataclass
    class IsEmptyCondition:
        is_empty: PayloadField

    @dataclass
    class HasVectorCondition:
        has_vector: str

    @dataclass
    class FieldCondition:
        key: str
        match: Any = None
        range: Any = None

    @dataclass
    class Filter:
        must: list[Any] | None = None
        should: list[Any] | None = None
        must_not: list[Any] | None = None

    @dataclass
    class SparseVector:
        indices: list[int] = field(default_factory=list)
        values: list[float] = field(default_factory=list)

    models_mod = types.ModuleType("qdrant_client.models")
    for cls in (
        MatchValue, MatchAny, Range, PayloadField,
        IsEmptyCondition, HasVectorCondition, FieldCondition, Filter, SparseVector,
    ):
        setattr(models_mod, cls.__name__, cls)

    pkg_mod = types.ModuleType("qdrant_client")
    pkg_mod.models = models_mod  # type: ignore[attr-defined]
    sys.modules["qdrant_client"] = pkg_mod
    sys.modules["qdrant_client.models"] = models_mod


_install_qdrant_models_stub_if_unavailable()


@pytest.fixture(autouse=True)
def disable_business_database_in_tests(monkeypatch):
    """Prevent tests from using the business database by default."""
    monkeypatch.setattr(database_config, "_database_disabled", True)


@pytest.fixture
def stub_postgres_state(monkeypatch):
    """为不依赖真实 PostgreSQL 的入库单测提供最小内存状态桩。"""
    from qy_rag.storage import postgres

    class _StubState:
        uses_postgres = True

        def __init__(self, _url: str, *, collection: str = "qy_rag_chunks_v1"):
            self.collection = collection

        def close(self) -> None:
            return None

        def acquire_document_locks(self, _doc_ids: set[str]) -> None:
            return None

        def release_document_lock(self, _doc_id: str) -> None:
            return None

        def list_active_index_scopes(self) -> list:
            return []

        def list_sync_doc_ids(self) -> set[str]:
            return set()

        def list_chunks(self, *, doc_id: str | None = None) -> list[dict]:
            return []

        def start_run(self, doc_id: str, *_args, **_kwargs):
            return f"run-{doc_id}"

        def record_artifact(self, *_args, **_kwargs) -> None:
            return None

        def save_parent(self, _parent) -> None:
            return None

        def save_assets(self, *_args, **_kwargs) -> None:
            return None

        def save_chunk(self, _document) -> None:
            return None

        def record_failure(self, *_args, **_kwargs) -> None:
            return None

        def mark_stage_succeeded(self, *_args, **_kwargs) -> None:
            return None

        def remove_stale_chunks(self, *_args, **_kwargs) -> None:
            return None

        def remove_stale_parents(self, *_args, **_kwargs) -> None:
            return None

        def finish_run(self, *_args, **_kwargs) -> None:
            return None

    monkeypatch.setattr(postgres, "PostgresIngestionStateStore", _StubState)
    return "postgresql://stub/qy_rag"


@pytest.fixture
def link_directory():
    """用当前系统允许的目录链接验证真实路径解析。"""
    def link(link_path: Path, target_dir: Path) -> None:
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link_path), str(target_dir)],
                           check=True, capture_output=True)
            return
        link_path.symlink_to(target_dir, target_is_directory=True)

    return link
