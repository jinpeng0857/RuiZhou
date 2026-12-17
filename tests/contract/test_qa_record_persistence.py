"""后端自动保存问答记录及与反馈关联的契约测试。"""
from __future__ import annotations

import json
import sqlite3

from fastapi.testclient import TestClient

import qy_rag.api.main as api_main
from qy_rag.schemas.api import (
    AnswerCitation,
    AnswerResponse,
    EvidenceBundle,
    EvidenceCitation,
    EvidenceWindow,
)


def _sample_evidence() -> EvidenceBundle:
    return EvidenceBundle(
        question="驱动器报 E05 怎么处理？",
        evidence_windows=[
            EvidenceWindow(
                rank=1,
                content="报警 E05 表示电源欠压，请检查 24V 接线并重启。",
                parent_id="p1",
                matched_chunk_id="c1",
            )
        ],
        citations=[
            EvidenceCitation(
                n=1,
                doc_id="doc-1",
                source_pdf_name="manual.pdf",
                page_numbers=[12],
                section_path=["故障排查"],
            )
        ],
        images=[],
    )


def test_answer_persists_qa_record_and_links_feedback(tmp_path, monkeypatch):
    db_path = tmp_path / "qa_feedback.sqlite3"
    monkeypatch.setenv("QY_RAG_FEEDBACK_DB_PATH", str(db_path))

    evidence = _sample_evidence()
    stats = api_main._RetrievalStats(retrieve_ms=15, window_assemble_ms=5, scores_by_rank={1: 0.91})

    monkeypatch.setattr(api_main, "_require_answer_graph", lambda: None)
    monkeypatch.setattr(api_main, "_retrieve_answer_evidence", lambda req, q: (evidence, stats))
    monkeypatch.setattr(api_main, "_short_circuit_draft", lambda q, ev, st: None)
    monkeypatch.setattr(
        api_main,
        "_complete_answer",
        lambda *args, **kwargs: AnswerResponse(
            status="answered",
            answer="报警 E05 表示电源欠压，请检查 24V 接线并重启 [1]。",
            citations=[
                AnswerCitation(n=1, source_pdf_name="manual.pdf", page_numbers=[12], section_path=["故障排查"])
            ],
        ),
    )

    with TestClient(api_main.app) as client:
        answer_resp = client.post("/answer", json={"question": "驱动器报 E05 怎么处理？"})
        assert answer_resp.status_code == 200
        answer_body = answer_resp.json()
        record_id = answer_body.get("record_id")
        assert record_id

        fb_resp = client.post(
            "/feedback",
            json={
                "record_id": record_id,
                "question": "驱动器报 E05 怎么处理？",
                "answer": answer_body["answer"],
                "rating": "down",
                "comment": "缺少复位按钮位置",
                "status": answer_body["status"],
                "citations": answer_body["citations"],
            },
        )
        assert fb_resp.status_code == 200

    with sqlite3.connect(db_path) as conn:
        qa_row = conn.execute(
            "SELECT question, answer, status, stream, chunk_ids_json, rerank_max_score, retrieved_contexts_json "
            "FROM qa_records WHERE record_id = ?",
            (record_id,),
        ).fetchone()
        fb_row = conn.execute(
            "SELECT record_id, rating, comment FROM qa_feedback WHERE record_id = ?",
            (record_id,),
        ).fetchone()

    assert qa_row is not None
    assert qa_row[0] == "驱动器报 E05 怎么处理？"
    assert "电源欠压" in qa_row[1]
    assert qa_row[2] == "answered"
    assert qa_row[3] == 0
    assert json.loads(qa_row[4]) == ["c1"]
    assert qa_row[5] == 0.91
    assert len(json.loads(qa_row[6])) >= 1
    assert fb_row == (record_id, "down", "缺少复位按钮位置")


def test_answer_succeeds_even_when_qa_record_persistence_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("QY_RAG_FEEDBACK_DB_PATH", str(tmp_path / "qa_feedback.sqlite3"))

    evidence = _sample_evidence()
    stats = api_main._RetrievalStats(retrieve_ms=10, window_assemble_ms=2, scores_by_rank={1: 0.85})

    monkeypatch.setattr(api_main, "_require_answer_graph", lambda: None)
    monkeypatch.setattr(api_main, "_retrieve_answer_evidence", lambda req, q: (evidence, stats))
    monkeypatch.setattr(api_main, "_short_circuit_draft", lambda q, ev, st: None)
    monkeypatch.setattr(
        api_main,
        "save_qa_record",
        lambda **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    monkeypatch.setattr(
        api_main,
        "_complete_answer",
        lambda *args, **kwargs: AnswerResponse(
            status="answered",
            answer="请检查 24V 接线 [1]。",
            citations=[AnswerCitation(n=1, source_pdf_name="manual.pdf", page_numbers=[12])],
        ),
    )

    with TestClient(api_main.app) as client:
        resp = client.post("/answer", json={"question": "驱动器报 E05 怎么处理？"})

    assert resp.status_code == 200
    assert "record_id" not in resp.json()
