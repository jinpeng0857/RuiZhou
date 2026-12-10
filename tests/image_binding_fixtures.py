"""正式图片关系的问答测试夹具。"""

def bind_evidence_images(evidence):
    """为问答夹具显式声明给定图片与来源的正式关系。"""
    windows = {window.rank: window for window in evidence.evidence_windows}
    for citation in evidence.citations:
        window = windows.get(citation.n)
        for source in citation.source_chunks:
            units = source.setdefault("source_unit_ids", [source["chunk_id"]])
            source["image_bindings"] = [{
                "source_unit_ids": units, "asset_ref": image.asset_ref,
                "figure_id": image.figure_id, "page_no": image.page_no,
                "relation_type": "parser", "evidence": {},
            } for image in (window.images if window else [])
                if image.page_no and image.doc_id == source.get("doc_id")
                and source["chunk_id"] in (getattr(image, "source_chunk_ids", []) or [])]
    return evidence
