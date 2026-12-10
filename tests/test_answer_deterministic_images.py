from image_binding_fixtures import bind_evidence_images
import pytest
from pydantic import ValidationError

from qy_rag.api import main
from qy_rag.agent.answerer import OpenAICompatibleAnswerer
from qy_rag.schemas.api import (
    AnswerDraft, AnswerSourceProjection, EvidenceBundle, EvidenceCitation,
    EvidenceImage, EvidenceWindow,
)


def evidence_bundle():
    evidence = EvidenceBundle()
    for rank in (1, 2):
        chunk_id = f"step-{rank}"
        evidence.citations.append(EvidenceCitation(
            n=rank, doc_id="manual", matched_chunk_id=chunk_id, page_numbers=[3],
            source_chunks=[{"doc_id": "manual", "chunk_id": chunk_id,
                            "release_id": "release", "page_numbers": [3]}],
        ))
        evidence.evidence_windows.append(EvidenceWindow(
            rank=rank, content="步骤正文", matched_chunk_id=chunk_id,
            images=[EvidenceImage(
                evidence_rank=rank, doc_id="manual", asset_ref="assets/manual/shared.png",
                display_ref="assets/manual/shared.png", original_url="/assets/manual/shared.png",
                display_url="/assets/manual/shared.png", page_no=3, figure_id="figure-1",
                source_chunk_ids=[chunk_id],
            )],
        ))
        evidence._answer_sources.append(AnswerSourceProjection(
            citation_number=rank, source_id=chunk_id, doc_id="manual", release_id="release",
            page_numbers=[3], quoteable_text="步骤正文",
        ))
    return bind_evidence_images(evidence)


def test_answer_draft_accepts_three_fields_and_rejects_retired_image_selection():
    fields = {"status": "answered", "answer": "步骤[1]", "citation_numbers": [1]}
    assert AnswerDraft.model_validate(fields).citation_numbers == [1]
    with pytest.raises(ValidationError):
        AnswerDraft.model_validate({**fields, "image_refs": []})
    assert set(OpenAICompatibleAnswerer.answer_schema()["required"]) == set(fields)


def test_cited_images_are_attached_once_in_citation_order_with_all_ranks(monkeypatch):
    draft = {"status": "answered", "answer": "步骤二[2]，步骤一[1]", "citation_numbers": [2, 1]}
    monkeypatch.setattr(main, "_generate_answer", lambda *_: AnswerDraft.model_validate(draft))
    result = main._answer_response("步骤？", evidence_bundle())
    assert len(result.images) == 1
    assert result.images[0].evidence_rank == 2
    assert result.images[0].evidence_ranks == [2, 1]


def test_uncited_images_are_not_attached(monkeypatch):
    evidence = evidence_bundle()
    evidence.evidence_windows[0].images = []
    draft = {"status": "answered", "answer": "步骤一[1]", "citation_numbers": [1]}
    monkeypatch.setattr(main, "_generate_answer", lambda *_: AnswerDraft.model_validate(draft))
    assert main._answer_response("步骤？", evidence).images == []
