"""用户反馈接口 POST /feedback 的契约与持久化测试。"""
from __future__ import annotations

import json
import sqlite3

from fastapi.testclient import TestClient

from qy_rag.api.main import app


def test_post_feedback_records_downvote_with_comment_and_citations(tmp_path, monkeypatch):
    db_path = tmp_path / "feedback.sqlite3"
    monkeypatch.setenv("QY_RAG_FEEDBACK_DB_PATH", str(db_path))

    with TestClient(app) as client:
        resp = client.post(
            "/feedback",
            json={
                "question": "  驱动器报 E05 怎么处理？ ",
                "answer": "请检查电源接线并复位 [1]。",
                "rating": "down",
                "comment": "  缺少具体电压参数  ",
                "status": "answered",
                "citations": [{"n": 1, "source_pdf_name": "manual.pdf", "page_numbers": [12]}],
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "recorded"
    assert body["feedback_id"]
    assert body["created_at"]

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT question, answer, status, rating, comment, citations_json "
            "FROM qa_feedback WHERE feedback_id = ?",
            (body["feedback_id"],),
        ).fetchone()

    assert row is not None
    assert row[0] == "驱动器报 E05 怎么处理？"
    assert row[1] == "请检查电源接线并复位 [1]。"
    assert row[2] == "answered"
    assert row[3] == "down"
    assert row[4] == "缺少具体电压参数"
    assert json.loads(row[5]) == [{"n": 1, "source_pdf_name": "manual.pdf", "page_numbers": [12]}]


def test_post_feedback_rejects_invalid_rating_and_blank_question(tmp_path, monkeypatch):
    monkeypatch.setenv("QY_RAG_FEEDBACK_DB_PATH", str(tmp_path / "feedback.sqlite3"))

    with TestClient(app) as client:
        bad_rating = client.post(
            "/feedback",
            json={"question": "q", "answer": "a", "rating": "neutral"},
        )
        blank_question = client.post(
            "/feedback",
            json={"question": "   ", "answer": "a", "rating": "up"},
        )

    assert bad_rating.status_code == 422
    assert blank_question.status_code == 422
