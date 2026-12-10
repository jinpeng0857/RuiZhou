"""新 RAG 评审体系单元测试：5 维加权公式、工业特殊判定、独立配置与报告输出。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from evaluation.judge.judge_client import JudgeConfig, JudgeConfigurationError
from evaluation.judge.runner import run_judge_evaluation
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
    assert (tmp_path / "results.jsonl").is_file()
    assert json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))["na_cases"] == 1
    assert "RAG 评审汇总报告" in (tmp_path / "report.md").read_text(encoding="utf-8")
