from __future__ import annotations

from types import SimpleNamespace

from PIL import Image

from qy_rag.ingestion.duplicate_pages import detect_duplicate_page_groups


def test_detect_duplicate_page_groups_uses_exact_pixels_and_skips_missing_images(tmp_path):
    repeated_image = tmp_path / "repeated.png"
    Image.new("RGB", (8, 6), color=(20, 40, 60)).save(repeated_image)
    distinct_image = tmp_path / "distinct.png"
    Image.new("RGB", (8, 6), color=(60, 40, 20)).save(distinct_image)
    document = SimpleNamespace(doc_id="doc001", pages=[
        SimpleNamespace(page_number=1, page_image=str(repeated_image)),
        SimpleNamespace(page_number=2, page_image="missing.png"),
        SimpleNamespace(page_number=3, page_image=str(repeated_image)),
        SimpleNamespace(page_number=4, page_image=str(distinct_image)),
    ])

    groups = detect_duplicate_page_groups(document, data_dir=tmp_path)

    assert len(groups) == 1
    assert groups[0].doc_id == "doc001"
    assert groups[0].canonical_page_no == 1
    assert groups[0].page_numbers == [1, 3]
    assert len(groups[0].pixel_sha256) == 64
