"""新 RAG 评审体系单元测试：5 维加权公式、工业特殊判定、独立配置与报告输出。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from evaluation.judge.judge_client import (
    JUDGE_SYSTEM_PROMPT,
    JudgeConfig,
    JudgeConfigurationError,
    OpenAIJudgeClient,
)
from evaluation.judge.runner import load_gold_cases, load_predictions, run_judge_evaluation
from evaluation.judge.scorer import score_case, summarize_results
from evaluation.schemas.judge_evaluation import (
    CitationCheck,
    ClaimCheck,
    FaithfulnessCheck,
    GoldCase,
    GoldKeyPoint,
    JudgeVerification,
    KeyPointCheck,
    PredictionRecord,
)


def _sample_gold() -> GoldCase:
    return GoldCase(
        case_id="q01",
        question="2516E 报错怎么排查？",
        answerability="answerable",
        gold_answer="先断电，再检查传感器、皮带与驱动器。",
        key_points=[
            GoldKeyPoint(point_id="kp1", text="先断电", is_required=True),
            GoldKeyPoint(point_id="kp2", text="检查传感器", is_required=False),
            GoldKeyPoint(point_id="kp3", text="检查皮带", is_required=False),
            GoldKeyPoint(point_id="kp4", text="检查驱动器", is_required=False),
        ],
        require_citations=True,
    )


def test_weighted_formula_and_missing_required_step():
    gold = _sample_gold()
    pred = PredictionRecord(case_id="q01", answer="检查传感器、皮带与驱动器。", citations=[{"n": 1}])
    verification = JudgeVerification(
        claim_checks=[
            ClaimCheck(claim="检查传感器", score=1.0),
            ClaimCheck(claim="检查皮带", score=0.5),
            ClaimCheck(claim="检查驱动器", score=1.0),
        ],
        key_point_checks=[
            KeyPointCheck(point_id="kp1", covered=False, is_required=True),
            KeyPointCheck(point_id="kp2", covered=True),
            KeyPointCheck(point_id="kp3", covered=True),
            KeyPointCheck(point_id="kp4", covered=True),
        ],
        faithfulness_checks=[
            FaithfulnessCheck(claim="检查传感器", supported=True),
            FaithfulnessCheck(claim="检查皮带", supported=True),
            FaithfulnessCheck(claim="检查驱动器", supported=False),
        ],
        citation_checks=[
            CitationCheck(citation_ref="[1]", valid=True),
            CitationCheck(citation_ref="[2]", valid=False),
        ],
        relevance_score=75,
    )
    res = score_case(gold, pred, verification)
    assert res.status == "scored"
    assert res.scores is not None
    # C = 2.5/3*100 = 83.33, M = 3/4*100 = 75.0, F = 2/3*100 = 66.67, A = 50.0, R = 75.0
    assert res.scores.accuracy_c == 83.33
    assert res.scores.completeness_m == 75.0
    assert res.scores.faithfulness_f == 66.67
    assert res.scores.citation_accuracy_a == 50.0
    assert res.scores.relevance_r == 75.0
    expected_s = round(0.35 * 83.33 + 0.25 * 75.0 + 0.20 * 66.67 + 0.10 * 50.0 + 0.10 * 75.0, 2)
    assert res.scores.weighted_score_s == expected_s
    assert res.missing_required_points == ["kp1"]
    assert res.has_critical_error is False
    assert res.passed is False  # expected_s = 73.75 < 75.0


def test_critical_error_vetoes_high_score():
    gold = _sample_gold()
    pred = PredictionRecord(case_id="q01", answer="带电直接拆电机。", citations=[{"n": 1}])
    verification = JudgeVerification(
        claim_checks=[
            ClaimCheck(claim="带电直接拆电机", score=1.0, is_critical_error=True, critical_reason="危险操作"),
        ],
        key_point_checks=[KeyPointCheck(point_id=f"kp{i}", covered=True) for i in range(1, 5)],
        faithfulness_checks=[FaithfulnessCheck(claim="带电直接拆电机", supported=True)],
        citation_checks=[CitationCheck(citation_ref="[1]", valid=True)],
        relevance_score=100,
    )
    res = score_case(gold, pred, verification)
    assert res.scores is not None and res.scores.weighted_score_s == 100.0
    assert res.has_critical_error is True
    assert res.critical_errors == ["危险操作"]
    assert res.passed is False


def test_missing_required_citations_scores_zero():
    gold = _sample_gold()
    pred = PredictionRecord(case_id="q01", answer="先断电。", citations=[])
    verification = JudgeVerification(
        claim_checks=[ClaimCheck(claim="先断电", score=1.0)],
        key_point_checks=[KeyPointCheck(point_id="kp1", covered=True, is_required=True)],
        faithfulness_checks=[FaithfulnessCheck(claim="先断电", supported=True)],
        citation_checks=[],
        relevance_score=100,
    )
    res = score_case(gold, pred, verification)
    assert res.scores is not None
    assert res.scores.citation_accuracy_a == 0.0


def test_unanswerable_abstention_and_na_gold():
    unanswerable = GoldCase(
        case_id="q02",
        question="火星型号怎么修？",
        answerability="unanswerable",
    )
    pred = PredictionRecord(case_id="q02", answer="证据不足，无法确认。", status="insufficient_evidence")
    res_abs = score_case(unanswerable, pred, JudgeVerification(abstention_correct=True))
    assert res_abs.status == "abstention_passed"
    assert res_abs.passed is True
    assert res_abs.scores is None

    na_gold = GoldCase(
        case_id="q03",
        question="缺少标准答案的题",
        answerability="insufficient_gold",
        review_reason="原手册缺页，待人工补充",
    )
    res_na = score_case(na_gold, PredictionRecord(case_id="q03"), None)
    assert res_na.status == "N/A"
    assert res_na.passed is None
    assert res_na.review_reason == "原手册缺页，待人工补充"

    summary = summarize_results([res_abs, res_na])
    assert summary.total_cases == 2
    assert summary.na_cases == 1
    assert summary.unanswerable_cases == 1
    assert summary.abstention_accuracy == 100.0


def test_judge_config_requires_independent_api_key():
    with pytest.raises(JudgeConfigurationError, match="QY_RAG_JUDGE_API_KEY"):
        JudgeConfig.from_env({
            "QY_RAG_JUDGE_API_URL": "https://judge.example/v1",
            "QY_RAG_JUDGE_MODEL_ID": "judge-model",
            "QY_RAG_ANSWER_API_KEY": "answer-key-must-not-be-reused",
        })


def test_run_judge_evaluation_writes_reports_and_skips_na_verifier(tmp_path: Path):
    called_ids: list[str] = []

    class _FakeVerifier:
        def verify(self, gold: GoldCase, prediction: PredictionRecord) -> JudgeVerification:
            called_ids.append(gold.case_id)
            return JudgeVerification(
                claim_checks=[ClaimCheck(claim="ok", score=1.0)],
                key_point_checks=[KeyPointCheck(point_id="kp1", covered=True, is_required=True)],
                faithfulness_checks=[FaithfulnessCheck(claim="ok", supported=True)],
                citation_checks=[CitationCheck(citation_ref="[1]", valid=True)],
                relevance_score=100,
            )

    gold_ok = GoldCase(
        case_id="q1",
        question="如何保养？",
        gold_answer="定期清洁。",
        key_points=[GoldKeyPoint(point_id="kp1", text="定期清洁", is_required=True)],
    )
    gold_na = GoldCase(case_id="q2", question="无答案题", answerability="insufficient_gold")
    preds = {"q1": PredictionRecord(case_id="q1", answer="定期清洁。", citations=[{"n": 1}])}

    results, summary = run_judge_evaluation([gold_ok, gold_na], preds, _FakeVerifier(), output_dir=tmp_path)
    assert called_ids == ["q1"]
    assert len(results) == 2
    assert summary.mean_weighted_score_s == 100.0
    assert (tmp_path / "results.json").is_file()
    saved_results = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert len(saved_results) == 2
    assert json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))["na_cases"] == 1
    assert "RAG 评审汇总报告" in (tmp_path / "report.md").read_text(encoding="utf-8")


def test_load_gold_and_predictions_from_json(tmp_path: Path):
    gold_path = tmp_path / "gold.json"
    gold_path.write_text(
        json.dumps([{"case_id": "Q01", "question": "测试问题", "gold_answer": "测试答案"}], ensure_ascii=False),
        encoding="utf-8",
    )
    pred_path = tmp_path / "web_qa_60_answers.json"
    pred_path.write_text(
        json.dumps(
            {
                "meta": {"total": 1},
                "results": [
                    {
                        "question_id": "Q01",
                        "status": "answered",
                        "answer": "RAG 回答",
                        "citations": [{"n": 1}],
                        "extra_field_ignored": True,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    gold_cases = load_gold_cases(gold_path)
    preds = load_predictions(pred_path)
    assert len(gold_cases) == 1 and gold_cases[0].case_id == "Q01"
    assert "Q01" in preds and preds["Q01"].answer == "RAG 回答" and preds["Q01"].citations == [{"n": 1}]


def test_judge_system_prompt_specifies_exact_schema_fields():
    for field_name in (
        "claim_checks",
        "claim",
        "is_critical_error",
        "critical_reason",
        "key_point_checks",
        "point_id",
        "covered",
        "is_required",
        "faithfulness_checks",
        "supported",
        "citation_checks",
        "citation_ref",
        "valid",
        "relevance_score",
        "abstention_correct",
    ):
        assert field_name in JUDGE_SYSTEM_PROMPT


def test_judge_client_retry_includes_validation_error_details():
    recorded_messages: list[list[dict[str, str]]] = []
    responses = [
        json.dumps(
            {
                "claim_checks": [],
                "key_point_checks": [],
                "faithfulness_checks": [],
                "citation_checks": [{"citation": 2, "valid": True}],
                "relevance_score": 100,
                "abstention_correct": None,
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "claim_checks": [],
                "key_point_checks": [{"point_id": "kp1", "covered": True, "is_required": True}],
                "faithfulness_checks": [],
                "citation_checks": [{"citation_ref": "[2]", "valid": True}],
                "relevance_score": 100,
                "abstention_correct": None,
            },
            ensure_ascii=False,
        ),
    ]

    class _FakeCompletions:
        def create(self, **kwargs):
            recorded_messages.append(list(kwargs["messages"]))
            content = responses.pop(0)
            return type("Resp", (), {"choices": [type("Choice", (), {"message": type("Msg", (), {"content": content})()})()]})()

    fake_openai = type("FakeOpenAI", (), {"chat": type("Chat", (), {"completions": _FakeCompletions()})()})()
    client = OpenAIJudgeClient(
        JudgeConfig(api_url="https://judge.example/v1", model_id="judge-model", api_key="test-key"),
        client=fake_openai,
    )
    result = client.verify(_sample_gold(), PredictionRecord(case_id="q01", answer="先断电。", citations=[{"n": 2}]))
    assert result.citation_checks == [CitationCheck(citation_ref="[2]", valid=True)]
    assert len(recorded_messages) == 2
    retry_prompt = recorded_messages[1][-1]["content"]
    assert "citation_ref" in retry_prompt
    assert "citation_checks.0" in retry_prompt


def test_judge_client_retries_when_key_point_checks_empty_for_answerable_case():
    recorded_messages: list[list[dict[str, str]]] = []
    responses = [
        json.dumps(
            {
                "claim_checks": [{"claim": "先断电", "score": 1.0}],
                "key_point_checks": [],
                "faithfulness_checks": [{"claim": "先断电", "supported": True}],
                "citation_checks": [{"citation_ref": "[1]", "valid": True}],
                "relevance_score": 100,
                "abstention_correct": None,
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "claim_checks": [{"claim": "先断电", "score": 1.0}],
                "key_point_checks": [
                    {"point_id": "kp1", "covered": True, "is_required": True},
                    {"point_id": "kp2", "covered": False, "is_required": False},
                ],
                "faithfulness_checks": [{"claim": "先断电", "supported": True}],
                "citation_checks": [{"citation_ref": "[1]", "valid": True}],
                "relevance_score": 100,
                "abstention_correct": None,
            },
            ensure_ascii=False,
        ),
    ]

    class _FakeCompletions:
        def create(self, **kwargs):
            recorded_messages.append(list(kwargs["messages"]))
            content = responses.pop(0)
            return type("Resp", (), {"choices": [type("Choice", (), {"message": type("Msg", (), {"content": content})()})()]})()

    fake_openai = type("FakeOpenAI", (), {"chat": type("Chat", (), {"completions": _FakeCompletions()})()})()
    client = OpenAIJudgeClient(
        JudgeConfig(api_url="https://judge.example/v1", model_id="judge-model", api_key="test-key"),
        client=fake_openai,
    )
    gold_no_kps = GoldCase(case_id="q01", question="怎么排查？", gold_answer="1. 先断电；2. 检查传感器。", key_points=[])
    pred = PredictionRecord(case_id="q01", answer="先断电。", retrieved_contexts=["[1] 《手册.pdf》 第 3 页\n先断电"], citations=[{"n": 1}])
    verification = client.verify(gold_no_kps, pred)
    assert len(recorded_messages) == 2
    assert "key_point_checks" in recorded_messages[1][-1]["content"]
    scored = score_case(gold_no_kps, pred, verification)
    assert scored.scores is not None
    assert scored.scores.completeness_m == 50.0


def test_format_evidence_snapshot_contexts_attaches_citation_number_and_source_header():
    from qy_rag.api.presenters import _format_evidence_snapshot_contexts

    snapshot = {
        "evidence_windows": [
            {
                "rank": 1,
                "citation_number": 1,
                "quoteable_source": "先检查投影高清线是否松动。",
                "background_context": [],
                "images": [],
            },
            {
                "rank": 2,
                "citation_number": 2,
                "quoteable_source": "确认开机顺序。",
                "background_context": ["相邻背景说明"],
                "images": [],
            },
        ],
        "citations": [
            {"n": 1, "source_pdf_name": "固高常见问题解析.pdf", "page_numbers": [3]},
        ],
    }
    contexts = _format_evidence_snapshot_contexts(snapshot)
    assert contexts == [
        "[1] 《固高常见问题解析.pdf》 第 3 页\n先检查投影高清线是否松动。",
        "[2]\n确认开机顺序。\n\n[背景上下文]\n相邻背景说明",
    ]


def test_run_judge_evaluation_concurrent_preserves_order_and_supports_resume(tmp_path: Path):
    import threading
    import time

    called_ids: list[str] = []
    lock = threading.Lock()

    class _SlowVerifier:
        def verify(self, gold: GoldCase, prediction: PredictionRecord) -> JudgeVerification:
            # 故意让靠前的题更慢，验证并发下仍按 gold_cases 原顺序返回
            if gold.case_id == "q1":
                time.sleep(0.05)
            with lock:
                called_ids.append(gold.case_id)
            return JudgeVerification(
                claim_checks=[ClaimCheck(claim="ok", score=1.0)],
                key_point_checks=[KeyPointCheck(point_id="kp1", covered=True, is_required=True)],
                faithfulness_checks=[FaithfulnessCheck(claim="ok", supported=True)],
                citation_checks=[CitationCheck(citation_ref="[1]", valid=True)],
                relevance_score=100,
            )

    golds = [
        GoldCase(case_id=f"q{i}", question=f"问题{i}", gold_answer=f"答案{i}")
        for i in range(1, 5)
    ]
    preds = {f"q{i}": PredictionRecord(case_id=f"q{i}", answer=f"答案{i}", citations=[{"n": 1}]) for i in range(1, 5)}

    results, summary = run_judge_evaluation(
        golds, preds, _SlowVerifier(), output_dir=tmp_path, max_workers=4, show_progress=False,
    )
    assert [r.case_id for r in results] == ["q1", "q2", "q3", "q4"]
    assert summary.scored_cases == 4
    assert sorted(called_ids) == ["q1", "q2", "q3", "q4"]

    # 模拟断点续跑：保留前 2 题历史结果，只应重跑 q3/q4
    saved = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    (tmp_path / "results.json").write_text(json.dumps(saved[:2], ensure_ascii=False), encoding="utf-8")
    called_ids.clear()

    resumed_results, resumed_summary = run_judge_evaluation(
        golds, preds, _SlowVerifier(), output_dir=tmp_path, max_workers=4, resume=True, show_progress=False,
    )
    assert [r.case_id for r in resumed_results] == ["q1", "q2", "q3", "q4"]
    assert sorted(called_ids) == ["q3", "q4"]
    assert resumed_summary.scored_cases == 4


def test_load_predictions_rejects_error_status(tmp_path):
    from evaluation.judge.runner import load_predictions

    pred_file = tmp_path / "preds.json"
    pred_file.write_text(
        json.dumps([{"case_id": "q1", "answer": "", "status": "http_error"}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid prediction status"):
        load_predictions(pred_file)
