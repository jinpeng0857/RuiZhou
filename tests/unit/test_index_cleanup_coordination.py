"""历史代次清理与跨进程读写入口的回归契约。"""
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from qy_rag.storage.index_access import index_access


def test_collection_cleanup_waits_for_other_process_reader(tmp_path):
    script = """
import sys
sys.path.insert(0, str(__import__('pathlib').Path.cwd() / 'src'))
from qy_rag.storage.index_access import index_access
with index_access(sys.argv[1], 'collection'):
    print('reading', flush=True)
    input()
"""
    process = subprocess.Popen([sys.executable, "-B", "-c", script, str(tmp_path)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    acquired = Event()

    def cleanup():
        with index_access(tmp_path, "collection", exclusive=True):
            acquired.set()

    try:
        assert process.stdout.readline().strip() == "reading"
        with ThreadPoolExecutor() as executor:
            future = executor.submit(cleanup)
            try:
                assert not acquired.wait(0.2)
            finally:
                process.stdin.write("release\n")
                process.stdin.flush()
            assert acquired.wait(5)
            future.result(timeout=5)
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


def test_collection_readers_and_indexers_can_overlap(tmp_path):
    acquired = Event()

    def indexer():
        with index_access(tmp_path, "collection"):
            acquired.set()

    with ThreadPoolExecutor() as executor:
        with index_access(tmp_path, "collection"):
            future = executor.submit(indexer)
            overlapped = acquired.wait(3)
        future.result(timeout=3)
    assert overlapped


def test_collection_access_releases_after_exception(tmp_path):
    with pytest.raises(RuntimeError, match="interrupted"):
        with index_access(tmp_path, "collection"):
            raise RuntimeError("interrupted")
    with index_access(tmp_path, "collection", exclusive=True):
        pass


def test_cleanup_requires_completed_delete(monkeypatch, tmp_path):
    from scripts import cleanup_stale_qdrant_points as cleanup

    monkeypatch.setattr(cleanup, "load_active_index_scopes", lambda *_a, **_kw: {"doc1": ("a" * 64, "new")})
    point = SimpleNamespace(id="old", payload={"metadata": {
        "doc_id": "doc1", "release_id": "a" * 64, "index_generation": "old"}})
    client = SimpleNamespace(scroll=lambda **_kw: ([point], None),
                             delete=lambda **_kw: SimpleNamespace(status="acknowledged"))
    with pytest.raises(RuntimeError, match="did not confirm"):
        cleanup.cleanup_stale_points(data_dir=tmp_path, qdrant_url="http://localhost:6333",
                                      collection="collection", apply=True, client=client)


def test_cleanup_reads_scope_only_after_exclusive_gate(monkeypatch, tmp_path):
    from scripts import cleanup_stale_qdrant_points as cleanup

    loaded = Event()
    def loader(*_a, **_kw):
        loaded.set()
        return {"doc1": ("a" * 64, "new")}
    monkeypatch.setattr(cleanup, "load_active_index_scopes", loader)
    client = SimpleNamespace(scroll=lambda **_kw: ([], None))
    with ThreadPoolExecutor() as executor:
        with index_access(tmp_path, "collection"):
            future = executor.submit(cleanup.cleanup_stale_points, data_dir=tmp_path,
                                     qdrant_url="http://localhost:6333", collection="collection", client=client)
            assert not loaded.wait(0.2)
        assert future.result(timeout=5)["stale_points"] == 0
    assert loaded.is_set()


def test_api_holds_read_gate_until_evidence_assembly_finishes(monkeypatch, tmp_path):
    from qy_rag.api import main
    from qy_rag.retrieval import active_releases
    from qy_rag.schemas.api import EvidenceRequest
    from scripts import cleanup_stale_qdrant_points as cleanup

    reading, release, cleaning = Event(), Event(), Event()
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("QDRANT_COLLECTION", "collection")
    monkeypatch.setattr(main, "get_database_url", lambda: None)
    loader = lambda *_a, **_kw: {"doc1": ("a" * 64, "current")}
    monkeypatch.setattr(active_releases, "load_active_index_scopes", loader)
    def cleanup_loader(*_a, **_kw):
        cleaning.set()
        return loader()
    monkeypatch.setattr(cleanup, "load_active_index_scopes", cleanup_loader)
    main._clear_retrieval_caches()

    def invoke(_state):
        reading.set()
        assert release.wait(5)
        return {"evidence_windows": []}
    monkeypatch.setattr(main, "_retrieval_graph", lambda _k: SimpleNamespace(invoke=invoke))
    def scroll(**_kw):
        cleaning.set()
        return [], None
    with ThreadPoolExecutor() as executor:
        reader = executor.submit(main._retrieve_evidence, EvidenceRequest(question="question"))
        assert reading.wait(5)
        cleaner = executor.submit(cleanup.cleanup_stale_points, data_dir=tmp_path,
                                  qdrant_url="http://localhost:6333", collection="collection",
                                  client=SimpleNamespace(scroll=scroll))
        try:
            assert not cleaning.wait(0.2)
        finally:
            release.set()
        assert reader.result(timeout=5).evidence_windows == []
        assert cleaner.result(timeout=5)["stale_points"] == 0
    assert cleaning.is_set()
