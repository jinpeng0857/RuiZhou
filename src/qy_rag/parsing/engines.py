"""本地解析引擎启动器。
OpenDataLoader 先解析整篇 PDF（不启用 hybrid）；当路由判断需要时再执行 MinerU。
这里负责进程与输出文件，不负责推断文档语义。

原有技术备注（保留供进一步查阅）：
Local parser engine adapters: OpenDataLoader (primary) and MinerU (targeted).

Adapters only execute a local CLI and hand the raw payload to the existing
normalizers.  They never call a cloud service.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
from typing import Any, Callable
import zipfile
import zlib

from qy_rag.parsing.normalize import (
    ParserError, _load_json, _run, safe_extract,
)


@dataclass(frozen=True)
class EngineRun:
    """一次解析执行的结果：包含原始 JSON、文件路径、运行环境与来源。
    """
    engine: str
    command: list[str]
    payload: dict[str, Any]
    raw_path: Path
    archive_path: Path | None = None


class OpenDataLoaderEngine:
    """调用本地 OpenDataLoader（基于 Java 的 PDF 引擎），负责全篇快速初筛。
    
    原有技术备注（保留供进一步查阅）：
    Whole-document structural parse; hybrid mode stays off (local only).
    """

    def __init__(self, *, binary: str = "opendataloader-pdf", hybrid: str = "off",
                 table_method: str = "cluster", formats: str = "json,markdown",
                 timeout: int = 3600, runner: Callable[..., None] | None = None):
        """保存可执行命令和超时等参数；允许注入 runner 以便无 Java 单测。
        """
        self.binary = binary
        self.hybrid = hybrid
        self.table_method = table_method
        self.formats = formats
        self.timeout = timeout
        self.runner = runner or _run

    def run(self, pdf: str | Path, workspace: str | Path) -> EngineRun:
        """执行解析命令并查找原始输出文件；本函数不做跨页逻辑合并。
        """
        pdf = Path(pdf)
        folder = Path(workspace) / "opendataloader"
        if folder.is_dir():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)
        command = [self.binary, "--hybrid", self.hybrid,
                   "--table-method", self.table_method,
                   "-f", self.formats, "-o", str(folder), str(pdf)]
        self.runner(command, timeout=self.timeout)
        found = sorted(folder.rglob("*.json"))
        if not found:
            raise ParserError("OpenDataLoader did not produce JSON")
        raw = next((path for path in found if path.stem == pdf.stem), found[0])
        return EngineRun("opendataloader", command, _load_json(raw), raw)


class MineruEngine:
    """当路由发现疑难页面时，负责把完整 PDF 交给本地 MinerU 深度解析。
    
    原有技术备注（保留供进一步查阅）：
    Local MinerU MiddleJson parse used only for pages ODL cannot structure.
    """

    def __init__(self, *, executable: str = "mineru-kit", tier: str = "basic",
                 timeout: int = 3600, runner: Callable[..., None] | None = None):
        """保存可执行命令和超时等参数；允许注入 runner 以便无 Java 单测。
        """
        if tier not in {"basic", "standard", "advanced"}:
            raise ValueError("MinerU tier must be basic, standard, or advanced")
        self.executable = executable
        self.tier = tier
        self.timeout = timeout
        self.runner = runner or _run

    def run(self, pdf: str | Path, workspace: str | Path) -> EngineRun:
        """执行解析命令并查找原始输出文件；本函数不做跨页逻辑合并。
        """
        pdf = Path(pdf)
        folder = Path(workspace) / "mineru"
        if folder.is_dir():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)
        archive = folder / f"{pdf.stem}.zip"
        env = os.environ.copy()
        env["MINERU_MODEL_SOURCE"] = "local"  # offline only; fail instead of downloading
        env["MINERU_TELEMETRY_DISABLED"] = "1"
        command = [self.executable, "parse", str(pdf), "-o", str(archive),
                   "--format", "zip", "--tier", self.tier]
        self.runner(command, env=env, timeout=self.timeout)
        if not archive.is_file():
            raise ParserError("MinerU command succeeded but ZIP is missing")
        unpack = folder / "unpacked"
        unpack.mkdir(parents=True, exist_ok=True)
        try:
            safe_extract(archive, unpack)
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError,
                NotImplementedError, zlib.error) as exc:
            raise ParserError(
                f"Cannot extract MinerU ZIP ({type(exc).__name__})") from exc
        middle: Path | None = None
        for candidate in sorted(unpack.rglob("*.json")):
            try:
                if _load_json(candidate).get("schema") == "docvortex.middle":
                    middle = candidate
                    break
            except (ValueError, UnicodeError, ParserError):
                continue
        if middle is None:
            raise ParserError("MinerU ZIP missing MiddleJson (Markdown is not a cell grid)")
        return EngineRun("mineru", command, _load_json(middle), middle, archive)
