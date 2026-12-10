"""离线证据的字段契约与拒绝条件。"""

import pytest
from pydantic import ValidationError

pytestmark = pytest.mark.offline_manifest


def test_identity_preserves_supplied_values():
    from qy_rag.schemas.evidence import DocIdentity

    identity = DocIdentity(
        doc_key="catalog-key",
        source_path="folder/source.pdf",
        content_sha256="0" * 64,
        applicable_models=["QY-15", "QY-18"],
    )
    assert identity.doc_key == "catalog-key"
    assert identity.source_path == "folder/source.pdf"
    assert identity.business_version is None
    assert identity.applicable_models == ["QY-15", "QY-18"]


@pytest.mark.parametrize("field,value", [
    ("doc_key", "  "),
    ("source_path", ""),
    ("content_sha256", "0" * 63),
    ("content_sha256", "z" * 64),
])
def test_identity_rejects_malformed_fields(field, value):
    from qy_rag.schemas.evidence import DocIdentity

    fields = {"doc_key": "catalog-key", "source_path": "source.pdf", "content_sha256": "0" * 64}
    fields[field] = value
    with pytest.raises(ValidationError):
        DocIdentity.model_validate(fields)


@pytest.fixture
def anchor_fields():
    return {
        "anchor_id": "anc_test",
        "doc_key": "catalog-key",
        "release_id": "release-a",
        "element_kind": "text_block",
        "element_uid": "block-1",
        "page_no": 1,
        "quote_sha256": "1" * 64,
        "artifact_sha256": "2" * 64,
        "engine": "opendataloader",
        "text_class": "extracted",
    }


@pytest.mark.parametrize("field,value", [
    ("page_no", 0),
    ("page_no", True),
    ("page_no", "2"),
    ("version_id", 0),
    ("element_kind", "paragraph"),
    ("element_kind", "table_cell"),
    ("table_ref", {"table_id": "table-a", "row": 0, "col": 0}),
    ("text_class", "inferred"),
    ("review_status", "pending"),
    ("quote_sha256", "1" * 63),
    ("artifact_sha256", "x" * 64),
    ("bbox", [0, 0, 1]),
    ("bbox", [2, 0, 1, 1]),
    ("bbox", [-1, 0, 1, 1]),
    ("bbox", [0, 0, float("inf"), 1]),
    ("bbox", [False, 0, 1, 1]),
    ("bbox_norm", [0.0, 0.2, 1.1, 0.5]),
    ("charspan", [0, 0]),
    ("charspan", [4, 2]),
    ("charspan", [-1, 2]),
    ("charspan", [False, 2]),
    ("charspan", [0, 2.0]),
    ("charspan", [0, 2, 3]),
])
def test_anchor_rejects_malformed_fields(anchor_fields, field, value):
    from qy_rag.schemas.evidence import SourceAnchor

    anchor_fields[field] = value
    with pytest.raises(ValidationError):
        SourceAnchor.model_validate(anchor_fields)


def test_table_reference_requires_nonnegative_zero_based_coordinates():
    from qy_rag.schemas.evidence import TableReference

    assert TableReference(table_id="table-1", row=0, col=0).col == 0
    with pytest.raises(ValidationError):
        TableReference(table_id="table-1", row=0, col=-1)


def test_citation_round_trips_and_validates_coordinates():
    from qy_rag.schemas.evidence import Citation

    citation = Citation(
        anchor_id="anc_test",
        release_id="release-a",
        doc_title="产品手册",
        business_version=None,
        page_no=1,
        section_path=["安装"],
        element_kind="table_cell",
        quote="接线端子",
        bbox_norm=(0.11, 0.2, 0.8, 1.0),
        page_image_url="/citations/anc_test/page",
        text_class="derived",
        review_status="verified",
    )
    fields = citation.model_dump()
    assert Citation.model_validate_json(citation.model_dump_json()) == citation
    with pytest.raises(ValidationError):
        Citation.model_validate(dict(fields, page_no=0))
    with pytest.raises(ValidationError):
        Citation.model_validate(dict(fields, bbox_norm=(0.4, 0.2, 0.2, 0.3)))
