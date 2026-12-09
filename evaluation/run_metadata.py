"""评估层统一可复现元信息、官方基线防覆写门禁与断点续跑/限流辅助工具。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time
from typing import Any


_PROTECTED_PATH_TOKENS = ("baseline", "gold")


def _git_output(args: list[str], cwd: Path | None = None) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except OSError:
        return None


def collect_repro_metadata(
    *,
    model_id: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """采集当前 Git 提交、脏状态与时间戳，写入评测报告以保证可复现。"""
    commit = _git_output(["rev-parse", "--short", "HEAD"], cwd=repo_root)
    status = _git_output(["status", "--porcelain"], cwd=repo_root)
    return {
        "git_commit": commit or "unknown",
        "git_dirty": bool(status) if status is not None else None,
        "model_id": model_id or "unset",
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def guard_baseline_overwrite(output_path: Path, *, allow_overwrite: bool = False) -> None:
    """禁止脚本在未显式允许的情况下自动覆写官方基线或 Gold 工件。"""
    if allow_overwrite:
        return
    name_lower = output_path.name.lower()
    if output_path.exists() and any(tok in name_lower for tok in _PROTECTED_PATH_TOKENS):
        raise FileExistsError(
            f"Refusing to overwrite protected baseline/gold artifact: {output_path}. "
            "Pass allow_overwrite=True explicitly if intentional."
        )


def load_completed_ids(checkpoint_jsonl: Path, *, id_field: str = "question_id") -> set[str]:
    """读取 JSONL 断点文件中已完成的样本 ID 集合。"""
    if not checkpoint_jsonl.is_file():
        return set()
    done: set[str] = set()
    for line in checkpoint_jsonl.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        val = row.get(id_field)
        if val is not None:
            done.add(str(val))
    return done


def append_checkpoint_row(checkpoint_jsonl: Path, row: dict[str, Any]) -> None:
    """增量追加单条评测结果到 JSONL 断点文件。"""
    checkpoint_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint_jsonl.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def rate_limit_sleep(interval_sec: float) -> None:
    """按配置间隔限流休眠，避免触发外部 LLM / API 速率限制。"""
    if interval_sec > 0:
        time.sleep(interval_sec)
