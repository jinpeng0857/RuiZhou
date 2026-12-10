"""跨进程协调索引读写与历史代次清理；集合锁始终先于文档锁。"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from typing import Iterator


@contextmanager
def index_access(data_dir: str | Path, collection: str, database_url: str | None = None,
                 *, exclusive: bool = False) -> Iterator[None]:
    """读请求和索引持共享锁，清理持排他锁，作用域退出时释放。"""
    if not collection.strip():
        raise ValueError("Collection identity is required")
    if database_url:
        with _postgres_access(database_url, collection, exclusive):
            yield
        return
    root = Path(data_dir).expanduser().resolve() / "processed" / "index_locks"
    root.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(collection.encode("utf-8")).hexdigest()
    with (root / f"{key}.lock").open("a+b") as handle:
        if os.name == "nt":
            with _windows_access(handle, exclusive):
                yield
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def _postgres_access(database_url: str, collection: str, exclusive: bool) -> Iterator[None]:
    from qy_rag.storage.postgres import PostgresIngestionStateStore

    state = PostgresIngestionStateStore(database_url, collection=collection, apply_migrations=False)
    suffix = "" if exclusive else "_shared"
    key = f"qy_rag:index_access:{collection}"
    try:
        state.connection.execute(f"SELECT pg_advisory_lock{suffix}(hashtextextended(%s, 0))", (key,))
        state.connection.commit()
        try:
            yield
        finally:
            state.connection.rollback()
            state.connection.execute(f"SELECT pg_advisory_unlock{suffix}(hashtextextended(%s, 0))", (key,))
            state.connection.commit()
    finally:
        state.close()


@contextmanager
def _windows_access(handle, exclusive: bool) -> Iterator[None]:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped)]
    kernel.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.DWORD, ctypes.POINTER(Overlapped)]
    kernel.LockFileEx.restype = kernel.UnlockFileEx.restype = wintypes.BOOL
    overlapped = Overlapped()
    native_handle = msvcrt.get_osfhandle(handle.fileno())
    if not kernel.LockFileEx(native_handle, 2 if exclusive else 0, 0, 1, 0, ctypes.byref(overlapped)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        if not kernel.UnlockFileEx(native_handle, 0, 1, 0, ctypes.byref(overlapped)):
            raise ctypes.WinError(ctypes.get_last_error())
