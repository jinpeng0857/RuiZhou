"""机型提取、Wiki 双轨兼容与 5 档隔离/加权单元测试。"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

from qy_rag.retrieval.model_matching import (
    ModelMatchTier,
    apply_model_score_weights,
    classify_document_tier,
    ensure_multi_model_coverage,
    extract_document_models,
    extract_model_specs,
    filter_conflicting_model_candidates,
)


@dataclass(frozen=True)
class _FakeCandidate:
    document: SimpleNamespace
    score: float


def _make_cand(
    doc_id: str,
    score: float,
    *,
    title: str = "",
    applicable_models: list[str] | None = None,
    page_content: str = "",
) -> _FakeCandidate:
    meta: dict[str, object] = {"doc_id": doc_id, "title": title, "heading_path": [title] if title else []}
    if applicable_models is not None:
        meta["applicable_models"] = applicable_models
    return _FakeCandidate(SimpleNamespace(page_content=page_content or title, metadata=meta), score)


def test_extract_model_specs_avoids_partial_prefix_leak():
    specs = extract_model_specs("RZCRT-2516EF 无法回零怎么处理？")
    assert len(specs) == 1
    assert specs[0].family == "RZCRT"
    assert specs[0].generation == ""
    assert specs[0].size_code == "2516"
    assert specs[0].variant == "EF"

    gen6 = extract_model_specs("RZCRT6-2516EF 与 RZGIC-2516EF 区别")
    assert [s.canonical for s in gen6] == ["RZCRT6-2516EF", "RZGIC-2516EF"]


def test_five_tier_ranking_order_strictly_holds():
    query = "RZCRT-2516EF 切割偏移如何调整？"
    t5 = _make_cand("t5_rzgic", 0.90, applicable_models=["RZGIC-2516EF"])
    t4 = _make_cand("t4_gen6", 0.88, applicable_models=["RZCRT6-2516EF"])
    t3 = _make_cand("t3_generic", 0.80, title="固高常见问题解析")
    t2 = _make_cand("t2_ef_series", 0.80, title="EF型机安全保护装置组爆炸图")
    t1 = _make_cand("t1_exact", 0.80, applicable_models=["RZCRT-2516EF"])

    filtered = filter_conflicting_model_candidates(query, [t5, t4, t3, t2, t1])
    assert [c.document.metadata["doc_id"] for c in filtered] == [
        "t4_gen6", "t3_generic", "t2_ef_series", "t1_exact",
    ]

    ranked = apply_model_score_weights(query, filtered)
    assert [c.document.metadata["doc_id"] for c in ranked] == [
        "t1_exact", "t2_ef_series", "t3_generic", "t4_gen6",
    ]


def test_wiki_dual_track_fallback_from_body_and_generic_marker():
    wiki_body = "Wiki ID: w1 | 适用机型: RZCRT-2516EF | 分类: 故障排查\n详细内容"
    models = extract_document_models({"title": "未命名"}, wiki_body)
    assert [m.canonical for m in models] == ["RZCRT-2516EF"]

    generic_body = "Wiki ID: w2 | 适用机型: 通用 | 分类: 保养"
    assert extract_document_models({"title": "RZCRT-2516EF 误入标题"}, generic_body) == []
    assert extract_document_models({"applicable_models": ["通用"]}, "正文") == []


def test_no_model_query_preserves_original_ranking():
    c1 = _make_cand("d1", 0.91, applicable_models=["RZGIC-2516EF"])
    c2 = _make_cand("d2", 0.85, title="固高常见问题解析")
    c3 = _make_cand("d3", 0.72, applicable_models=["RZCRT-2516EF"])
    cands = [c1, c2, c3]

    out = apply_model_score_weights(
        "伺服启动灯不亮怎么检查线路？",
        filter_conflicting_model_candidates("伺服启动灯不亮怎么检查线路？", cands),
    )
    assert [(c.document.metadata["doc_id"], c.score) for c in out] == [
        ("d1", 0.91), ("d2", 0.85), ("d3", 0.72),
    ]


def test_diff_generation_retained_as_fallback_when_no_preferred_docs():
    query = "RZCRT-2516EF 某罕见故障"
    t4 = _make_cand("t4_gen6", 0.80, applicable_models=["RZCRT6-2516EF"])
    t5 = _make_cand("t5_rzgic", 0.85, applicable_models=["RZGIC-2516EF"])

    filtered = filter_conflicting_model_candidates(query, [t5, t4])
    assert len(filtered) == 2
    ranked = apply_model_score_weights(query, filtered)
    assert ranked[0].document.metadata["doc_id"] == "t4_gen6"
    assert ranked[1].document.metadata["doc_id"] == "t5_rzgic"
    assert classify_document_tier(extract_model_specs(query)[0], extract_model_specs("RZCRT6-2516EF")) == ModelMatchTier.T4_DIFF_GEN_OR_SPEC


def test_ensure_multi_model_coverage_keeps_second_model_for_comparison_query():
    from dataclasses import dataclass
    from types import SimpleNamespace
    from qy_rag.retrieval.model_matching import ensure_multi_model_coverage

    @dataclass
    class _Cand:
        document: object
        score: float

    c1 = _Cand(SimpleNamespace(metadata={"title": "RZCUT-3616E-2H 常见故障与排查指南"}, page_content="3616E 投影异常"), 0.92)
    c2 = _Cand(SimpleNamespace(metadata={"title": "RZCUT-3616E-2H 常见故障与排查指南"}, page_content="3616E 伺服报警"), 0.80)
    c3 = _Cand(SimpleNamespace(metadata={"title": "RZGIC-6016EF 常见故障与排查指南"}, page_content="6016EF 投影异常"), 0.31)

    query = "RZCUT-3616E-2H 和 RZGIC-6016EF 在现场出现投影异常时分别怎么排查？"
    selected = ensure_multi_model_coverage(query, [c1, c2, c3], [c1, c2], limit=2, min_score=0.1)
    assert [c.document.metadata["title"] for c in selected] == [
        "RZCUT-3616E-2H 常见故障与排查指南",
        "RZGIC-6016EF 常见故障与排查指南",
    ]


def test_part_number_does_not_penalize_its_assembly_drawing():
    # Q09，2516E-X轴装配爆炸图.PDF 第 1 页，物料表序号 28。
    question = "零件编号 3616A-X-014 对应什么部件？"
    drawing = _make_cand("a3ade8989b7b57dc", 0.93115234375, title="2516E-X轴装配爆炸图.PDF",
                         page_content="序号：28；代号/零件号：3616A-X-014；名称：电机顶紧件；数量：1")
    assert apply_model_score_weights(question, [drawing]) == [drawing]
    assert extract_model_specs(question) == []


def test_extract_models_distinguishes_bom_codes_from_machine_variants():
    for code in ("3616A-X-014", "2516e-y-002", "1018F-2H-X-003-1", "2516E-02-005-A",
                 "2516Z-002-2", "3616E-W-028-2", "1618SM-02-027"):
        assert extract_model_specs(code) == []
    for text, expected in (
        ("3616A机型", ["3616A"]),
        ("2516E设备中的3616A-X-014零件", ["2516E"]),
        ("2516E-X轴装配爆炸图.PDF", ["2516E"]),
        ("RZCUT-3616E-2H 和 RZCRT-2516E 的 3616A-X-014", ["RZCUT-3616E-2H", "RZCRT-2516E"]),
        ("3016EF-2H-30C", ["3016EF"]),
    ):
        assert [m.canonical for m in extract_model_specs(text)] == expected
    meta = {"title": "3616A-X-014", "source_pdf_name": "2516E-X轴装配爆炸图.PDF"}
    assert [m.canonical for m in extract_document_models(meta)] == ["2516E"]


def test_mixed_query_keeps_only_explicit_machine_for_filter_weight_and_coverage():
    question = "RZCRT-2516E 的 3616A-X-014"
    target = _make_cand("target", 0.5, title="RZCRT-2516E")
    other = _make_cand("other", 0.6, title="RZGIC-3616A")
    generic = _make_cand("generic", 0.7, title="通用")
    candidates = [generic, other, target]
    assert filter_conflicting_model_candidates(question, candidates) == [generic, target]
    assert apply_model_score_weights(question, [target])[0].score == 0.6
    assert ensure_multi_model_coverage(question, candidates, [generic], limit=2) == [generic]
