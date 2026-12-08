"""用生产检索图跑冻结 Gold，复用离线检索评分契约。"""
from collections.abc import Mapping
from datetime import datetime, timezone
import os
from pathlib import Path

from evaluation.answer_quality.assets import build_whole_page_asset_aliases
from evaluation.answer_quality.retrieval import (
    _CollectionQuery, _active_release_digest,
    _gold_page_equivalence_groups, _run_metadata, score_retrieval_evidence,
)
from qy_rag.retrieval.active_releases import IndexScopeValue, active_release_filter, index_scope_rows
from evaluation.schemas.answer_quality_evaluation import (
    AnswerQualityGold, RetrievalBaselineReport, RetrievalEvidence,
    RetrievalQuestionEvidence, RetrievalRunSettings,
)


def run_production_retrieval(
    gold: AnswerQualityGold,
    gold_path: Path,
    settings: RetrievalRunSettings,
    *,
    active_release_ids: Mapping[str, IndexScopeValue],
) -> RetrievalBaselineReport:
    """以冻结的活动发布范围运行生产检索图，按命中块对账。"""
    from qdrant_client import QdrantClient
    from qy_rag.agent.graph import build_retrieval_graph
    from qy_rag.retrieval.qdrant_store import QdrantChunkStore, validate_qdrant_endpoint
    from qy_rag.retrieval.retriever import make_retriever

    model_path = settings.model_path.expanduser().resolve()
    config_path = model_path / "config.json"
    if not config_path.is_file():
        raise FileNotFoundError(f"BGE-M3 config.json not found: {config_path}")
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    api_key = os.getenv("QDRANT_API_KEY", "").strip() or None
    validate_qdrant_endpoint(settings.qdrant_url, api_key=api_key)
    client = QdrantClient(url=settings.qdrant_url,
                          api_key=api_key, timeout=60)
    try:
        store = QdrantChunkStore(
            embedding_path=model_path, client=client, collection=settings.collection,
            hybrid=(settings.retrieval_mode == "hybrid"), device=settings.device)
        reranker = None
        reranker_raw = os.getenv("RERANKER_MODEL_PATH", "models/bge-reranker-v2-m3").strip()
        if reranker_raw and Path(reranker_raw).expanduser().is_dir():
            from qy_rag.retrieval.reranker import CrossEncoderReranker

            reranker = CrossEncoderReranker(reranker_raw, device=settings.device)
        retriever = make_retriever(
            store.connect(), k=settings.top_k,
            data_dir=settings.data_dir, database_url=settings.database_url,
            active_release_ids=active_release_ids, reranker=reranker)
        graph = build_retrieval_graph(retriever)
        evidence = []
        for question in gold.questions:
            windows = graph.invoke({"question": question.question})["evidence_windows"]
            evidence.append(RetrievalQuestionEvidence(
                question_id=question.id,
                evidence=[_production_evidence(window, rank)
                          for rank, window in enumerate(windows, start=1)],
            ))
        info = client.get_collection(settings.collection)
        active_count = client.count(
            settings.collection, count_filter=active_release_filter(index_scope_rows(active_release_ids)),
            exact=True).count
        if not active_count:
            raise ValueError("Qdrant has no points for the active PDF releases")
        result = _CollectionQuery(
            evidence, _dense_vector_size(info), int(info.points_count or 0),
            int(active_count), len(active_release_ids), _active_release_digest(active_release_ids))
    finally:
        client.close()
    groups = _gold_page_equivalence_groups(gold, settings.data_dir)
    metadata = _run_metadata(
        settings, model_path, config_path, result, started_at, groups, retriever=retriever)
    asset_aliases, alias_records = build_whole_page_asset_aliases(
        {citation.doc_id for question in gold.questions for citation in question.citations},
        settings.data_dir,
        active_release_ids=active_release_ids,
    )
    return score_retrieval_evidence(
        gold, result.question_evidence, metadata, gold_path,
        page_equivalence_groups=groups,
        asset_aliases=asset_aliases,
        alias_records=alias_records,
    )


def _dense_vector_size(collection_info) -> int:
    vectors = collection_info.config.params.vectors
    if isinstance(vectors, Mapping):
        if "" in vectors:
            return int(vectors[""].size)
        return int(next(iter(vectors.values())).size)
    return int(vectors.size)


def _production_evidence(window, rank: int) -> RetrievalEvidence:
    from qy_rag.agent.graph import (
        associated_images_for_citation, citations_for_windows, matched_source_record,
    )
    from qy_rag.schemas.api import EvidenceCitation, EvidenceImage, EvidenceWindow

    raw = window.metadata
    citation = EvidenceCitation.model_validate(citations_for_windows([window])[0])
    images = []
    for image in raw.get("images", []):
        images.append(EvidenceImage.model_validate({
            **image, "evidence_rank": 1, "original_url": image["asset_ref"],
            "display_url": image["display_ref"],
        }))
    projection = EvidenceWindow(
        rank=1, content=window.page_content,
        matched_chunk_id=citation.matched_chunk_id, images=images)
    linked = associated_images_for_citation(citation, projection)
    return RetrievalEvidence(
        rank=rank, score=raw["retrieval_score"],
        parent_id=raw.get("parent_id"), doc_id=citation.doc_id,
        chunk_id=citation.matched_chunk_id,
        page_numbers=citation.page_numbers if matched_source_record(citation) else [],
        asset_references=[image.asset_ref for image in linked], text=raw["matched_content"])
