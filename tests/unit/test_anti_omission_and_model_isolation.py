from __future__ import annotations

from types import SimpleNamespace

from qy_rag.agent.answerer import (
    DEFAULT_ANSWER_MAX_TOKENS,
    OpenAICompatibleAnswerer,
    load_answerer_config,
)
from qy_rag.retrieval.model_matching import (
    apply_model_score_weights,
    filter_conflicting_model_candidates,
)
from qy_rag.retrieval.retriever import (
    _Candidate,
    collect_source_images,
    quoteable_sources,
)


def _cand(title: str, doc_id: str, score: float = 0.9) -> _Candidate:
    doc = SimpleNamespace(
        page_content=title,
        metadata={"doc_id": doc_id, "title": title, "heading_path": [title]},
    )
    return _Candidate(document=doc, score=score)


def test_quoteable_sources_includes_cross_page_children_of_same_table_parent():
    matched = {
        "doc_id": "d1",
        "release_id": "r1",
        "index_generation": "g1",
        "parent_id": "p_steps",
        "chunk_id": "c1",
        "element_type": "table",
        "page_numbers": [3],
    }
    sibling_p4 = {
        "doc_id": "d1",
        "release_id": "r1",
        "index_generation": "g1",
        "parent_id": "p_steps",
        "chunk_id": "c2",
        "element_type": "table",
        "page_numbers": [4],
    }
    other_parent = {
        "doc_id": "d1",
        "release_id": "r1",
        "index_generation": "g1",
        "parent_id": "p_other",
        "chunk_id": "c3",
        "element_type": "table",
        "page_numbers": [5],
    }

    selected = quoteable_sources(matched, [matched, sibling_p4, other_parent])
    assert [s["chunk_id"] for s in selected] == ["c1", "c2"]


def test_model_isolation_filters_conflicting_model_only_for_single_model_query():
    e_cand = _cand("E型机安全保护装置组3.3.02.00205", "doc_e", score=0.8)
    ef_cand = _cand("EF型机安全保护装置组3.3.02.00215", "doc_ef", score=0.8)
    generic_cand = _cand("通用安全操作规范", "doc_gen", score=0.8)
    candidates = [e_cand, ef_cand, generic_cand]

    e_ranked = apply_model_score_weights("E型机安全保护装置有哪些零件？", candidates)
    assert [c.document.metadata["doc_id"] for c in e_ranked] == ["doc_e", "doc_gen", "doc_ef"]
    assert e_ranked[-1].score < e_ranked[1].score * 0.5

    ef_ranked = apply_model_score_weights("EF型安全保护装置底板号是多少？", candidates)
    assert [c.document.metadata["doc_id"] for c in ef_ranked] == ["doc_ef", "doc_gen", "doc_e"]
    assert ef_ranked[-1].score < ef_ranked[1].score * 0.5

    both = filter_conflicting_model_candidates("E型与EF型安全保护装置有什么区别？", candidates)
    assert [c.document.metadata["doc_id"] for c in both] == ["doc_e", "doc_ef", "doc_gen"]


def test_answerer_config_and_request_include_max_tokens():
    base_env = {
        "QY_RAG_ANSWER_API_URL": "http://127.0.0.1:8000/v1",
        "QY_RAG_ANSWER_MODEL_ID": "test-model",
    }
    default_cfg = load_answerer_config(base_env)
    assert default_cfg is not None
    assert default_cfg.max_tokens == DEFAULT_ANSWER_MAX_TOKENS == 4096

    custom_cfg = load_answerer_config({**base_env, "QY_RAG_ANSWER_MAX_TOKENS": "3072"})
    assert custom_cfg is not None
    assert custom_cfg.max_tokens == 3072


def test_collect_source_images_prefers_local_figures_over_whole_page_renders(tmp_path, monkeypatch):
    from qy_rag.retrieval import retriever as retriever_module

    assets = [
        {
            "doc_id": "doc-manual",
            "page_no": 3,
            "element_id": "cell-img-1",
            "asset_ref": "assets/doc-manual/table_0003_cell_0005.png",
            "render_method": "pymupdf_region",
            "source_pdf_sha256": "r1",
        },
        {
            "doc_id": "doc-manual",
            "page_no": 3,
            "element_id": "page-img-3",
            "asset_ref": "assets/doc-manual/p0003_vector_300dpi.png",
            "render_method": "pymupdf_page",
            "source_pdf_sha256": "r1",
        },
        {
            "doc_id": "doc-cad",
            "page_no": 1,
            "element_id": "cad-page-1",
            "asset_ref": "assets/doc-cad/p0001_vector_300dpi.png",
            "render_method": "pymupdf_page",
            "source_pdf_sha256": "r2",
        },
    ]
    monkeypatch.setattr(
        retriever_module,
        "load_document_assets",
        lambda _dir, doc_id, **_kw: [a for a in assets if a["doc_id"] == doc_id],
    )
    sources = [
        {
            "doc_id": "doc-manual",
            "release_id": "r1",
            "chunk_id": "c-manual",
            "source_unit_ids": ["u1"],
            "image_bindings": [
                {"source_unit_ids": ["u1"], "asset_ref": "assets/doc-manual/table_0003_cell_0005.png", "page_no": 3, "relation_type": "table_row"},
                {"source_unit_ids": ["u1"], "asset_ref": "assets/doc-manual/p0003_vector_300dpi.png", "page_no": 3, "relation_type": "parser"},
            ],
        },
        {
            "doc_id": "doc-cad",
            "release_id": "r2",
            "chunk_id": "c-cad",
            "source_unit_ids": ["u2"],
            "image_bindings": [
                {"source_unit_ids": ["u2"], "asset_ref": "assets/doc-cad/p0001_vector_300dpi.png", "page_no": 1, "relation_type": "parser"},
            ],
        },
    ]

    result = collect_source_images(sources, tmp_path)
    assert [img["asset_ref"] for img in result] == [
        "assets/doc-manual/table_0003_cell_0005.png",
        "assets/doc-cad/p0001_vector_300dpi.png",
    ]
