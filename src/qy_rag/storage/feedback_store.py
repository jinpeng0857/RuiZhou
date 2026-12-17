"""基于本地 SQLite 的用户反馈持久化存储。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

from qy_rag.schemas.feedback import FeedbackRequest, FeedbackResponse

DEFAULT_FEEDBACK_DB_RELATIVE = Path("feedback") / "qa_feedback.sqlite3"

_INIT_QA_RECORDS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS qa_records (
    record_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    stream INTEGER NOT NULL,
    question TEXT NOT NULL,
    rewritten_question TEXT,
    history_json TEXT NOT NULL,
    answer TEXT NOT NULL,
    status TEXT NOT NULL,
    citations_json TEXT NOT NULL,
    retrieved_contexts_json TEXT NOT NULL,
    chunk_ids_json TEXT NOT NULL,
    rerank_max_score REAL,
    rerank_min_score REAL,
    model_id TEXT,
    latency_ms INTEGER NOT NULL,
    token_usage_json TEXT
)
"""

_INIT_FEEDBACK_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS qa_feedback (
    feedback_id TEXT PRIMARY KEY,
    record_id TEXT,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    status TEXT NOT NULL,
    rating TEXT NOT NULL,
    comment TEXT,
    citations_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    category TEXT,
    bad_case_status TEXT NOT NULL DEFAULT 'open',
    expected_answer TEXT,
    updated_at TEXT
)
"""

_FEEDBACK_MIGRATION_COLUMNS = (
    ("category", "TEXT"),
    ("bad_case_status", "TEXT NOT NULL DEFAULT 'open'"),
    ("expected_answer", "TEXT"),
    ("updated_at", "TEXT"),
)


def _ensure_feedback_schema(conn: sqlite3.Connection) -> None:
    """初始化表结构并对已有旧库幂等补齐归因字段。"""
    conn.execute(_INIT_QA_RECORDS_TABLE_SQL)
    conn.execute(_INIT_FEEDBACK_TABLE_SQL)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(qa_feedback)").fetchall()}
    for col_name, col_def in _FEEDBACK_MIGRATION_COLUMNS:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE qa_feedback ADD COLUMN {col_name} {col_def}")


def resolve_feedback_db_path(db_path: Path | None = None) -> Path:
    """解析反馈数据库路径，优先使用显式参数，其次环境变量与 DATA_DIR。"""
    if db_path is not None:
        return Path(db_path).expanduser().resolve()
    env_path = os.getenv("QY_RAG_FEEDBACK_DB_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    data_dir = Path(os.getenv("DATA_DIR", "data")).expanduser().resolve()
    return data_dir / DEFAULT_FEEDBACK_DB_RELATIVE


def save_feedback(
    request: FeedbackRequest,
    *,
    db_path: Path | None = None,
) -> FeedbackResponse:
    """将单条用户反馈写入本地 SQLite 数据库并返回记录标识。"""
    target_path = resolve_feedback_db_path(db_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    feedback_id = uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat()
    citations_json = json.dumps(request.citations, ensure_ascii=False)

    with sqlite3.connect(target_path) as conn:
        _ensure_feedback_schema(conn)
        conn.execute(
            """
            INSERT INTO qa_feedback (
                feedback_id, record_id, question, answer, status,
                rating, comment, citations_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                feedback_id,
                request.record_id,
                request.question,
                request.answer,
                request.status,
                request.rating,
                request.comment,
                citations_json,
                created_at,
            ),
        )
        conn.commit()

    return FeedbackResponse(
        feedback_id=feedback_id,
        status="recorded",
        created_at=created_at,
    )


def save_qa_record(
    *,
    question: str,
    answer: str,
    status: str,
    stream: bool,
    rewritten_question: str | None = None,
    history: list[dict[str, Any]] | None = None,
    citations: list[dict[str, Any]] | None = None,
    retrieved_contexts: list[str] | None = None,
    chunk_ids: list[str] | None = None,
    rerank_max_score: float | None = None,
    rerank_min_score: float | None = None,
    model_id: str | None = None,
    latency_ms: int = 0,
    token_usage: dict[str, Any] | None = None,
    db_path: Path | None = None,
) -> str:
    """将单轮问答完整记录写入本地 SQLite 数据库并返回 record_id。"""
    target_path = resolve_feedback_db_path(db_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    record_id = uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat()

    with sqlite3.connect(target_path) as conn:
        _ensure_feedback_schema(conn)
        conn.execute(
            """
            INSERT INTO qa_records (
                record_id, created_at, stream, question, rewritten_question,
                history_json, answer, status, citations_json, retrieved_contexts_json,
                chunk_ids_json, rerank_max_score, rerank_min_score, model_id,
                latency_ms, token_usage_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                created_at,
                int(stream),
                question,
                rewritten_question,
                json.dumps(history or [], ensure_ascii=False),
                answer,
                status,
                json.dumps(citations or [], ensure_ascii=False),
                json.dumps(retrieved_contexts or [], ensure_ascii=False),
                json.dumps(chunk_ids or [], ensure_ascii=False),
                rerank_max_score,
                rerank_min_score,
                model_id,
                max(0, int(latency_ms)),
                json.dumps(token_usage, ensure_ascii=False) if token_usage is not None else None,
            ),
        )
        conn.commit()

    return record_id


def count_qa_records(*, db_path: Path | None = None) -> int:
    """返回已保存的问答总条数。"""
    target_path = resolve_feedback_db_path(db_path)
    if not target_path.is_file():
        return 0
    with sqlite3.connect(target_path) as conn:
        _ensure_feedback_schema(conn)
        row = conn.execute("SELECT COUNT(*) FROM qa_records").fetchone()
    return int(row[0]) if row else 0


def list_feedback_with_records(*, db_path: Path | None = None) -> list[dict[str, Any]]:
    """联表读取所有用户反馈及其关联的问答检索上下文。"""
    target_path = resolve_feedback_db_path(db_path)
    if not target_path.is_file():
        return []
    with sqlite3.connect(target_path) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_feedback_schema(conn)
        rows = conn.execute(
            """
            SELECT
                f.feedback_id, f.record_id, f.question, f.answer, f.status,
                f.rating, f.comment, f.citations_json, f.created_at,
                f.category, f.bad_case_status, f.expected_answer, f.updated_at,
                r.rewritten_question, r.retrieved_contexts_json,
                r.chunk_ids_json, r.rerank_max_score, r.rerank_min_score,
                r.model_id, r.latency_ms
            FROM qa_feedback f
            LEFT JOIN qa_records r ON r.record_id = f.record_id
            ORDER BY f.created_at ASC
            """
        ).fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["citations"] = json.loads(item.pop("citations_json") or "[]")
        item["retrieved_contexts"] = json.loads(item.pop("retrieved_contexts_json") or "[]")
        item["chunk_ids"] = json.loads(item.pop("chunk_ids_json") or "[]")
        results.append(item)
    return results


def update_bad_case_triage(
    feedback_id: str,
    *,
    category: str | None = None,
    bad_case_status: str | None = None,
    expected_answer: str | None = None,
    db_path: Path | None = None,
) -> bool:
    """更新单条反馈的人工归因类别、修复状态或参考答案。"""
    target_path = resolve_feedback_db_path(db_path)
    if not target_path.is_file():
        return False
    updates: list[str] = []
    params: list[Any] = []
    if category is not None:
        updates.append("category = ?")
        params.append(category)
    if bad_case_status is not None:
        updates.append("bad_case_status = ?")
        params.append(bad_case_status)
    if expected_answer is not None:
        updates.append("expected_answer = ?")
        params.append(expected_answer.strip() or None)
    if not updates:
        return False
    updates.append("updated_at = ?")
    params.append(datetime.now(timezone.utc).isoformat())
    params.append(feedback_id)

    with sqlite3.connect(target_path) as conn:
        _ensure_feedback_schema(conn)
        cursor = conn.execute(
            f"UPDATE qa_feedback SET {', '.join(updates)} WHERE feedback_id = ?",
            params,
        )
        conn.commit()
    return cursor.rowcount > 0
