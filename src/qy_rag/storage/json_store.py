"""把 Pydantic 文档记录持久化为 UTF-8 JSON；供后续评估、切块复用。

原有技术备注（保留供进一步查阅）：
Deterministic JSON artifact writing; raw source kept separate.
"""
from pathlib import Path
from pydantic import BaseModel


def save_record(record: BaseModel, path: str | Path) -> Path:
    """以 UTF-8 写出统一记录的 JSON，并在必要时创建父目录。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
    return path
