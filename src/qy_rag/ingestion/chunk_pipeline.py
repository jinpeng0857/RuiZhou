"""统一 LangChain 检索入口：结构化单元 -> 父子检索块。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable

from qy_rag.embedding.text_input import embedding_text_for
from qy_rag.ingestion.parser_provenance import ensure_supported_parser
from qy_rag.schemas.document import DocumentRecord
from qy_rag.schemas.image_enhancement import ImageEnhancementSettings

_NUMBERED_ITEM_START = re.compile(
    r"(?m)^[ \t]*(?:(?P<arabic>[1-9]\d*)[.、．)]"
    r"|[（(](?P<wrapped>[1-9]\d*|[一二两三四五六七八九十]+)[）)]"
    r"|(?P<chinese>[一二两三四五六七八九十]+)[、．.]"
    r"|(?P<circled>[①-⑳])"
    r"|第(?P<step>[1-9]\d*|[一二两三四五六七八九十]+)步"
    r"|步骤(?P<labelled_step>[1-9]\d*|[一二两三四五六七八九十]+)[：:、．.])[ \t]*(?=\S)"
)
_CHUNK_SEPARATORS = ["\n\n", "\n", "。", "；", "，", " ", ""]
_CHINESE_NUMBER_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_NOISE_CAD_TITLE = re.compile(r"^(?:model|layout\s*\d*|模型|布局\s*\d*)$", re.I)
_SOURCE_LIST_FIELDS = (
    "page_numbers", "page_image_paths", "figure_ids", "cell_ids", "block_ids",
    "source_refs", "image_paths", "asset_ref", "bboxes", "reading_orders", "source_unit_ids",
)
_STEP_HEADING_RE = re.compile(
    r"^(?:(?:步骤|Step)\s*[\d一二两三四五六七八九十]+|[（(][\d一二两三四五六七八九十]+[）)]|\d+[.、．)])", re.I,
)
DEFAULT_MAX_MERGED_PARENT_TOKENS = 1500


def _id(*pieces: Any) -> str:
    return hashlib.sha256("|".join(map(str, pieces)).encode("utf-8")).hexdigest()[:20]


def _unique(items: Iterable[Any]) -> list[Any]:
    return list(dict.fromkeys(x for x in items if x is not None))


def _doc(text: str, **metadata: Any):
    from langchain_core.documents import Document
    return Document(page_content=text, metadata=metadata)


def _numbered_item_value(match: re.Match[str]) -> int:
    marker = next(v for v in match.groupdict().values() if v is not None)
    if marker.isdecimal():
        return int(marker)
    if "①" <= marker <= "⑳":
        return ord(marker) - ord("①") + 1
    total = digit = 0
    for ch in marker:
        if ch == "十":
            total += (digit or 1) * 10
            digit = 0
        else:
            digit = _CHINESE_NUMBER_DIGITS[ch]
    return total + digit


@dataclass(frozen=True)
class _TextFragment:
    text: str
    start: int
    end: int


def _numbered_item_segments(sources: list) -> list[list[tuple[str, bool, int, int]]]:
    matches_by_src = [list(_NUMBERED_ITEM_START.finditer(s.page_content)) for s in sources]
    refs = [(si, mi, _numbered_item_value(m), m.start())
            for si, ms in enumerate(matches_by_src) for mi, m in enumerate(ms)]
    seqs: list[list[tuple[int, int, int, int]]] = []
    cur: list[tuple[int, int, int, int]] = []
    for ref in refs:
        if cur and ref[2] == cur[-1][2] + 1 and (
            (ref[0] == cur[-1][0] and ref[1] == cur[-1][1] + 1)
            or (ref[0] == cur[-1][0] + 1 and ref[1] == 0 and cur[-1][1] == len(matches_by_src[cur[-1][0]]) - 1 and ref[3] == 0)
        ):
            cur.append(ref)
        else:
            if len(cur) > 1:
                seqs.append(cur)
            cur = [ref]
    if len(cur) > 1:
        seqs.append(cur)
    valid = [set() for _ in sources]
    cuts = [set() for _ in sources]
    for seq in seqs:
        for si, mi, _, _ in seq:
            valid[si].add(mi)
        for prev, nxt in zip(seq, seq[1:]):
            if prev[0] == nxt[0]:
                cuts[nxt[0]].add(nxt[3])
    result = []
    for si, src in enumerate(sources):
        text = src.page_content
        offsets = [0, *sorted(cuts[si]), len(text)]
        result.append([
            (text[s:e], any(mi in valid[si] and s <= m.start() < e for mi, m in enumerate(matches_by_src[si])), s, e)
            for s, e in zip(offsets, offsets[1:])
        ])
    return result


def _slice_source_spans(spans: list[dict], start: int, end: int) -> list[dict]:
    result, local_start = [], 0
    for span in spans:
        if not isinstance(span, dict):
            continue
        eid, ss, se = span.get("element_id"), span.get("start"), span.get("end")
        if not isinstance(eid, str) or type(ss) is not int or type(se) is not int or ss < 0 or se <= ss:
            continue
        local_end = local_start + se - ss
        os_, oe_ = max(start, local_start), min(end, local_end)
        if os_ < oe_:
            result.append({"element_id": eid, "start": ss + os_ - local_start, "end": ss + oe_ - local_start})
        local_start = local_end
    return result


def _split_keep_separator(text: str, offset: int, separator: str) -> list[_TextFragment]:
    if not separator:
        return [_TextFragment(ch, offset + i, offset + i + 1) for i, ch in enumerate(text)]
    matches = list(re.finditer(re.escape(separator), text))
    if not matches:
        return [_TextFragment(text, offset, offset + len(text))] if text else []
    frags = [_TextFragment(text[:matches[0].start()], offset, offset + matches[0].start())] if matches[0].start() else []
    for i, m in enumerate(matches):
        s, e = m.start(), (matches[i + 1].start() if i + 1 < len(matches) else len(text))
        frags.append(_TextFragment(text[s:e], offset + s, offset + e))
    return frags


def _join_text_fragments(fragments: list[_TextFragment]) -> _TextFragment | None:
    text = "".join(f.text for f in fragments)
    if not text.strip():
        return None
    left = len(text) - len(text.lstrip())
    return _TextFragment(text.strip(), fragments[0].start + left, fragments[0].start + len(text.rstrip()))


def _merge_text_fragments(fragments: list[_TextFragment], *, chunk_size: int,
                          chunk_overlap: int, measure) -> list[_TextFragment]:
    chunks, current, total = [], [], 0
    for frag in fragments:
        flen = measure(frag.text)
        if total + flen > chunk_size:
            if current:
                if (chunk := _join_text_fragments(current)) is not None:
                    chunks.append(chunk)
                while total > chunk_overlap or (total + flen > chunk_size and total > 0):
                    total -= measure(current.pop(0).text)
            elif flen > chunk_size:
                chunks.append(frag)
                continue
        current.append(frag)
        total += flen
    if current and (chunk := _join_text_fragments(current)) is not None:
        chunks.append(chunk)
    return chunks


def _split_text_with_offsets(text: str, offset: int, separators: list[str], *,
                             chunk_size: int, chunk_overlap: int, measure) -> list[_TextFragment]:
    sep, finer = next(((s, separators[i + 1:] if s else []) for i, s in enumerate(separators) if not s or s in text),
                      (separators[-1], []))
    chunks, pending = [], []
    for frag in _split_keep_separator(text, offset, sep):
        if measure(frag.text) < chunk_size:
            pending.append(frag)
            continue
        chunks.extend(_merge_text_fragments(pending, chunk_size=chunk_size, chunk_overlap=chunk_overlap, measure=measure))
        pending.clear()
        if finer:
            chunks.extend(_split_text_with_offsets(frag.text, frag.start, finer,
                                                   chunk_size=chunk_size, chunk_overlap=chunk_overlap, measure=measure))
        else:
            chunks.append(frag)
    chunks.extend(_merge_text_fragments(pending, chunk_size=chunk_size, chunk_overlap=chunk_overlap, measure=measure))
    return chunks


@dataclass
class DocumentBundle:
    """父文档 parents 和检索子块 children 的结果容器。"""

    parents: list
    children: list


def _merge_provenance_fields(merged: dict, metadata_list: list[dict]) -> None:
    from qy_rag.ingestion.image_binding import merge_image_bindings
    merged["image_bindings"] = merge_image_bindings(metadata_list)
    merged["source_spans"] = list({
        (s.get("element_id"), s.get("start"), s.get("end")): s
        for m in metadata_list for s in m.get("source_spans", []) if isinstance(s, dict)
    }.values())
    merged["bboxes"] = list({
        json.dumps(item, sort_keys=True): item for m in metadata_list for item in m.get("bboxes", [])
    }.values())
    merged["asset_persist_failures"] = list({
        item["element_id"]: item for m in metadata_list for item in m.get("asset_persist_failures", [])
    }.values())


def _table_segment_metadata(base: dict, segments: list[dict]) -> dict:
    metadata = {k: v for k, v in base.items() if not k.startswith("_table_")}
    seg_meta = [s["metadata"] for s in segments]
    _merge_provenance_fields(metadata, seg_meta)
    unique_fields = {"cell_ids", "page_numbers", "figure_ids", "image_paths", "asset_ref", "source_refs", "source_unit_ids"}
    for f in (*unique_fields, "row_image_refs", "cell_provenance"):
        vals = [item for sm in seg_meta for item in sm.get(f, [])]
        metadata[f] = _unique(vals) if f in unique_fields else vals
    metadata["has_embedded_images"] = bool(metadata["row_image_refs"])
    metadata["raw_table_html"] = None
    return metadata


def _row_image_refs(row: dict) -> tuple[str, ...]:
    return tuple(b["asset_ref"] for b in row.get("metadata", {}).get("image_bindings", []) if b.get("asset_ref"))


def _build_chunk_prefix(metadata: dict[str, Any]) -> str:
    doc_label = str(metadata.get("title") or "").strip()
    if not doc_label or _NOISE_CAD_TITLE.fullmatch(doc_label):
        source = str(metadata.get("source_pdf_name") or metadata.get("source") or "").strip()
        if source:
            doc_label = Path(source.replace("\\", "/")).stem.strip()
    doc_label = doc_label or str(metadata.get("doc_id") or "").strip()
    raw_models = metadata.get("applicable_models")
    models = ([raw_models.strip()] if isinstance(raw_models, str) and raw_models.strip()
              else _unique(str(m).strip() for m in raw_models if str(m).strip()) if isinstance(raw_models, (list, tuple)) else [])
    headings = [str(h).strip() for h in (metadata.get("heading_path") or metadata.get("headings") or [])
                if str(h).strip() and not _NOISE_CAD_TITLE.fullmatch(str(h).strip())]
    parts = [p for p in (doc_label, "/".join(models), " > ".join(headings)) if p]
    return f"[{' | '.join(parts)}]\n" if parts else ""


def _prepend_chunk_prefix(text: str, prefix: str) -> str:
    return text if not prefix or text.startswith(prefix) else prefix + text


def _embedding_length_fields(text: str, metadata: dict, measure, size_unit: str, chunk_size: int, *,
                             chunk_length: int | None = None) -> dict:
    emb_text = embedding_text_for(_doc(text, **metadata)) or ""
    return {
        "chunk_length": measure(text, metadata) if chunk_length is None else chunk_length,
        "chunk_length_unit": size_unit, "chunk_size_limit": chunk_size,
        "embedding_input_sha256": hashlib.sha256(emb_text.encode("utf-8")).hexdigest(),
        "length_counter": "hf_tokenizer" if size_unit == "token" else "python_characters",
        "length_tokenizer_path": metadata.get("length_tokenizer_path"),
        "length_tokenizer_id": metadata.get("length_tokenizer_id"),
    }


def _oversized_table_documents(source, group_key: str, *, chunk_size: int, measure,
                               size_unit: str, counter_metadata: dict) -> tuple[list, list] | None:
    meta = source.metadata
    prefix = _build_chunk_prefix(meta)
    if prefix and measure(prefix, {"element_type": "table"}) >= chunk_size - max(8, chunk_size // 8):
        prefix = ""
    rows = meta.get("_table_row_segments", [])
    has_row_images = len(rows) > 1 and any(_row_image_refs(r) for r in rows)
    if (measure(_prepend_chunk_prefix(source.page_content, prefix), meta) <= chunk_size and not has_row_images) or not rows:
        return None
    header = meta.get("_table_header_text", "")
    parts: list[list[dict]] = []
    pending: list[dict] = []
    for row in rows:
        cand = pending + [row]
        text = _prepend_chunk_prefix("\n".join([header, *(r["text"] for r in cand)]).strip(), prefix)
        p_refs = {ref for item in pending for ref in _row_image_refs(item)}
        r_refs = set(_row_image_refs(row))
        if pending and ((bool(p_refs or r_refs) and p_refs != r_refs) or measure(text, {"element_type": "table"}) > chunk_size):
            parts.append(pending)
            pending = [row]
        else:
            pending = cand
    if pending:
        parts.append(pending)
    headers = meta.get("_table_header_segments", [])
    parents, children = [], []
    for idx, part in enumerate(parts):
        text = _prepend_chunk_prefix("\n".join([header, *(r["text"] for r in part)]).strip(), prefix)
        row_indices = [r["row_index"] for r in part]
        parent_id = f"parent_{_id(group_key, 'table-part', idx, row_indices)}"
        common = {
            **_table_segment_metadata(meta, headers + part), **counter_metadata,
            "parent_id": parent_id, "chunking_strategy": "structured_v1", "element_type": "table",
            "is_atomic": True, "table_part_index": idx + 1, "table_part_count": len(parts),
            "table_part_row_count": len(part), "table_total_data_rows": len(rows), "table_row_indices": row_indices,
        }
        parents.append(_doc(text, **common))
        actual_len = measure(text, common)
        oversized = actual_len > chunk_size
        children.append(_doc(text, **{
            **common, "chunk_id": _id(parent_id, idx, text), "chunk_index": idx,
            **_embedding_length_fields(text, common, measure, size_unit, chunk_size, chunk_length=actual_len),
            "oversized_atomic": oversized,
            "oversized_atomic_reason": "single_logical_row_exceeds_limit" if oversized else None,
        }))
    return parents, children


def _parser_manifest(record: DocumentRecord, data_dir: str | Path | None):
    versions = {e: "not-recorded" for e in ("opendataloader", "mineru")}
    if data_dir is None:
        return versions, {}
    mpath = Path(data_dir) / "parser_runs" / record.doc_id / "manifest.json"
    if not mpath.is_file():
        return versions, {}
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    if manifest.get("doc_id") != record.doc_id:
        return versions, {}
    versions.update(manifest.get("parser_versions", {}))
    return versions, {item["page_number"]: item["engine"] for item in manifest.get("page_decisions", [])}


def load_documents_with_assets(layout_path: str | Path, *, data_dir: str | Path | None = None,
                               parser_version: str = "not-recorded",
                               enhancement_settings: ImageEnhancementSettings | None = None):
    """读取布局 JSON，生成文本、表格与图片三类 LangChain Document 及资产记录。"""
    layout_path = Path(layout_path)
    record = DocumentRecord.model_validate_json(layout_path.read_text(encoding="utf-8"))
    ensure_supported_parser(record.parser, source=layout_path)
    from qy_rag.ingestion.assets import persist_document_assets
    from qy_rag.ingestion.structured_chunking import build_structured_documents
    parser_versions, page_engines = _parser_manifest(record, data_dir)
    assets = (persist_document_assets(record, data_dir=data_dir, source_base=layout_path.parent.parent.parent,
                                      parser_version=parser_versions, enhancement_settings=enhancement_settings)
              if data_dir is not None else None)
    documents = build_structured_documents(record, assets=assets)
    figures = {f.figure_id: f for f in record.figures}
    tables = {t.table_id: t for t in record.tables}
    blocks = {b.block_id: b for b in record.layout_blocks}
    for doc in documents:
        meta = doc.metadata
        engines = (
            {figures[i].engine for i in meta.get("figure_ids", []) if i in figures and figures[i].engine}
            | {tables[i].engine for i in (*meta.get("source_table_ids", []), meta.get("table_id")) if i in tables and tables[i].engine}
            | {blocks[i].engine for i in meta.get("block_ids", []) if i in blocks and blocks[i].engine}
        )
        if not engines:
            engines = {page_engines[p] for p in meta.get("page_numbers", []) if p in page_engines}
        if not engines:
            engines = set(record.parser.split("+") if "+" in record.parser else [record.parser])
        ordered = [e for e in ("opendataloader", "mineru") if e in engines]
        ordered.extend(sorted(engines - set(ordered)))
        meta["parser_name"] = "+".join(ordered)
        vers = [f"{e}={parser_versions.get(e, parser_version)}" for e in ordered]
        meta["parser_version"] = vers[0].split("=", 1)[1] if len(vers) == 1 else ";".join(vers)
    return documents, assets


def _add_heading_source(metadata: dict, heading_source: dict | None) -> bool:
    if not heading_source or heading_source["page_no"] not in metadata.get("page_numbers", []):
        return False
    span = {k: heading_source[k] for k in ("element_id", "start", "end")}
    metadata.setdefault("source_spans", []).insert(0, span)
    metadata.setdefault("source_unit_ids", []).insert(0, span["element_id"])
    return True


def _build_length_counter(tokenizer_path: str | Path | None) -> tuple[Any, str, dict[str, Any]]:
    if tokenizer_path is not None and Path(tokenizer_path).is_dir():
        from transformers import AutoTokenizer
        tok = AutoTokenizer.from_pretrained(str(tokenizer_path), local_files_only=True)
        return (
            lambda v: len(tok.encode(v, add_special_tokens=False)), "token",
            {"length_counter": "hf_tokenizer", "length_tokenizer_path": str(Path(tokenizer_path)),
             "length_tokenizer_id": getattr(tok, "name_or_path", None)},
        )
    return len, "character", {"length_counter": "python_characters", "length_tokenizer_path": None, "length_tokenizer_id": None}


def _combine_source_metadata(sources: list) -> dict:
    merged = {k: v for k, v in sources[0].metadata.items() if not k.startswith("_table_") and k != "_heading_source"}
    meta_list = [s.metadata for s in sources]
    _merge_provenance_fields(merged, meta_list)
    for f in _SOURCE_LIST_FIELDS:
        if f != "bboxes":
            merged[f] = _unique(item for m in meta_list for item in m.get(f, []))
    return merged


def split_documents(documents: list, *, chunk_size: int = 500, chunk_overlap: int = 0,
                    tokenizer_path: str | Path | None = None) -> DocumentBundle:
    """按章节与原子元素结构切块，返回父文档与检索子块集合。"""
    if chunk_size <= 0 or chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ValueError("chunk_size must be positive and overlap < chunk_size")
    from qy_rag.ingestion.image_binding import filter_image_bindings
    count_value, size_unit, counter_meta = _build_length_counter(tokenizer_path)

    def measure(value: str, metadata: dict | None = None) -> int:
        return count_value(embedding_text_for(_doc(value, **(metadata or {}))) or "")

    grouped: dict[str, list] = defaultdict(list)
    source_run: dict[int, int] = {}
    prev_text_key: str | None = None
    run_index = 0
    for pos, src in enumerate(documents):
        m = src.metadata
        et = m.get("element_type") or m.get("node_type", "text")
        if m.get("is_diagram_text"):
            ident = f"diagram:{(m.get('figure_ids') or [pos])[0]}"
        elif et in {"table", "table_cell"}:
            ident = f"table:{m.get('table_id') or pos}"
        elif et in {"image", "figure"}:
            ident = f"image:{(m.get('figure_ids') or [pos])[0]}"
        else:
            ident = f"section:{m.get('section_id') or '__document__'}:" + " / ".join(m.get("heading_path") or m.get("headings") or [])
        gkey = f"{m.get('doc_id', 'unknown')}::{ident}"
        grouped[gkey].append(src)
        if et in {"text", "paragraph"} and not m.get("is_diagram_text"):
            if gkey != prev_text_key:
                run_index += 1
            source_run[id(src)] = run_index
            prev_text_key = gkey
        else:
            prev_text_key = None

    parents, children = [], []
    for gkey, sources in grouped.items():
        parent_id = f"parent_{_id(gkey)}"
        first = sources[0].metadata
        et = first.get("element_type") or first.get("node_type", "text")
        # 售后案例的现场检查和处理方式必须一起召回。
        is_case = len(sources) == 1 and re.match(
            r"^案例编号：\d+；机型：.*?；主题：.*?；故障现象：.*?；现场检查：.*?；处理方式：",
            sources[0].page_content,
        ) is not None
        is_atomic = is_case or et in {"table", "table_cell", "image", "figure"} or bool(first.get("is_diagram_text"))
        context, heading_src = _build_chunk_prefix(first), first.get("_heading_source")
        if is_atomic and et == "table" and len(sources) == 1:
            table_docs = _oversized_table_documents(sources[0], gkey, chunk_size=chunk_size, measure=measure,
                                                    size_unit=size_unit, counter_metadata=counter_meta)
            if table_docs is not None:
                parents.extend(table_docs[0])
                children.extend(table_docs[1])
                continue
        norm_et = "table" if et == "table_cell" else "image" if et == "figure" else et
        parent_meta = {**_combine_source_metadata(sources), "parent_id": parent_id,
                       "chunking_strategy": "structured_v1", "element_type": norm_et, "is_atomic": is_atomic}
        parent_text = "\n\n".join(s.page_content for s in sources)
        if (not is_atomic or norm_et == "table") and context:
            parent_text = _prepend_chunk_prefix(parent_text, context)
            if not is_atomic:
                _add_heading_source(parent_meta, heading_src)
        parents.append(_doc(parent_text, **parent_meta))
        if is_atomic:
            for pos, src in enumerate(sources):
                im = {k: v for k, v in src.metadata.items() if not k.startswith("_table_")}
                im.update(counter_meta)
                itext = src.page_content
                if norm_et == "table":
                    tp = _build_chunk_prefix(im)
                    if tp and measure(tp, {"element_type": "table"}) < chunk_size - max(8, chunk_size // 8):
                        itext = _prepend_chunk_prefix(itext, tp)
                oversized = measure(itext, im) > chunk_size
                im.update(parent_id=parent_id, chunk_id=_id(parent_id, pos, itext), chunk_index=pos,
                          element_type=norm_et, is_atomic=True, chunking_strategy="structured_v1",
                          oversized_atomic=oversized,
                          oversized_atomic_reason="atomic_image_or_table" if oversized else None,
                          **_embedding_length_fields(itext, im, measure, size_unit, chunk_size))
                children.append(_doc(itext, **im))
            continue

        prefix_budget = measure(context)
        if prefix_budget >= chunk_size - max(8, chunk_size // 8):
            context, prefix_budget = "", 0
        text_size = chunk_size - prefix_budget
        text_overlap = min(chunk_overlap, text_size - 1)
        fragments, next_list_run = [], -1
        for src, segments in zip(sources, _numbered_item_segments(sources)):
            for seg_text, is_list_item, seg_s, seg_e in segments:
                sm = dict(src.metadata)
                if "source_spans" in sm:
                    sm["source_spans"] = _slice_source_spans(sm["source_spans"], seg_s, seg_e)
                run = next_list_run if is_list_item else source_run.get(id(src), 0)
                if is_list_item:
                    next_list_run -= 1
                for fspan in _split_text_with_offsets(seg_text, 0, _CHUNK_SEPARATORS, chunk_size=text_size,
                                                      chunk_overlap=text_overlap, measure=lambda v, _m=sm: measure(v, _m)):
                    fm = dict(sm)
                    if "source_spans" in sm:
                        fm["source_spans"] = _slice_source_spans(sm["source_spans"], fspan.start, fspan.end)
                    filter_image_bindings(fm)
                    fragments.append((_doc(fspan.text, **fm), run))
        pending, pending_texts, child_index, has_heading_src = [], [], 0, False

        def flush_pending():
            nonlocal child_index, has_heading_src
            if not pending:
                return
            text = _prepend_chunk_prefix("\n\n".join(pending_texts), context)
            im = _combine_source_metadata(pending)
            if context and not has_heading_src:
                has_heading_src = _add_heading_source(im, heading_src)
            im.update(counter_meta, parent_id=parent_id, element_type="text", is_atomic=False,
                      chunking_strategy="structured_v1", chunk_index=child_index,
                      chunk_id=_id(parent_id, child_index, text),
                      **_embedding_length_fields(text, im, measure, size_unit, chunk_size))
            children.append(_doc(text, **im))
            child_index += 1
            pending.clear()
            pending_texts.clear()

        prev_run: int | None = None
        for frag, run in fragments:
            nxt = frag.page_content
            if not nxt.strip():
                continue
            if pending and (run != prev_run or measure(context + "\n\n".join(pending_texts + [nxt])) > chunk_size):
                flush_pending()
            pending.append(frag)
            pending_texts.append(nxt)
            prev_run = run
        flush_pending()
    parents, children = _merge_small_sibling_parents(parents, children, measure=measure)
    return DocumentBundle(parents=parents, children=children)


def _parent_merge_group_key(meta: dict[str, Any]) -> tuple[str, str, tuple[str, ...]] | None:
    et = meta.get("element_type") or meta.get("node_type", "text")
    if et not in {"text", "table"} or meta.get("is_diagram_text"):
        return None
    doc_id = str(meta.get("doc_id") or "")
    hp = [str(h) for h in (meta.get("heading_path") or meta.get("headings") or []) if h]
    if not doc_id or not hp:
        return None
    prefix = tuple(hp[:-1]) if len(hp) >= 2 and _STEP_HEADING_RE.match(hp[-1].strip()) else tuple(hp)
    return (doc_id, et, prefix)


def _merge_small_sibling_parents(parents: list, children: list, *, measure,
                                 max_parent_tokens: int = DEFAULT_MAX_MERGED_PARENT_TOKENS) -> tuple[list, list]:
    if len(parents) <= 1:
        return parents, children
    children_by_parent: dict[str, list] = defaultdict(list)
    for c in children:
        children_by_parent[c.metadata["parent_id"]].append(c)
    merged_p, merged_c, buf, buf_key, buf_tok = [], [], [], None, 0

    def flush():
        nonlocal buf, buf_key, buf_tok
        if not buf:
            return
        if len(buf) == 1:
            merged_p.append(buf[0])
            merged_c.extend(children_by_parent.get(buf[0].metadata["parent_id"], []))
        else:
            new_pid = buf[0].metadata["parent_id"]
            mm = {**_combine_source_metadata(buf), "parent_id": new_pid}
            if buf_key is not None:
                mm["heading_path"] = mm["headings"] = list(buf_key[2])
            merged_p.append(_doc("\n\n".join(i.page_content for i in buf if i.page_content), **mm))
            idx = 0
            for item in buf:
                for c in children_by_parent.get(item.metadata["parent_id"], []):
                    merged_c.append(_doc(c.page_content, **{**c.metadata, "parent_id": new_pid, "chunk_index": idx}))
                    idx += 1
        buf, buf_key, buf_tok = [], None, 0

    for p in parents:
        key = _parent_merge_group_key(p.metadata)
        ptok = measure(p.page_content, p.metadata)
        if key is None:
            flush()
            merged_p.append(p)
            merged_c.extend(children_by_parent.get(p.metadata["parent_id"], []))
        elif buf and key == buf_key and buf_tok + ptok <= max_parent_tokens:
            buf.append(p)
            buf_tok += ptok
        else:
            flush()
            buf, buf_key, buf_tok = [p], key, ptok
    flush()
    return merged_p, merged_c


def write_documents_jsonl(docs: list, path: str | Path) -> Path:
    """把 LangChain Document 逐条保存为 JSONL，以便索引阶段复用。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for doc in docs:
            handle.write(json.dumps({"page_content": doc.page_content, "metadata": doc.metadata}, ensure_ascii=False) + "\n")
    return path


def read_published_chunk_pair(children_path: Path, *, receipt: dict | None = None) -> DocumentBundle:
    """读取同一份 receipt 提交的 UTF-8 父子分块 JSONL 文件。"""
    from langchain_core.documents import Document
    doc_id = children_path.stem.removesuffix("_chunks")
    parents_path = children_path.with_name(f"{doc_id}_parents.jsonl")
    receipt_path = children_path.with_name(f"{doc_id}_chunk_cache.json")
    try:
        receipt = receipt if receipt is not None else json.loads(receipt_path.read_text(encoding="utf-8"))
        expected = {Path(name).name: digest for name, digest in receipt["outputs"].items()}
        files = []
        for path in (parents_path, children_path):
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != expected.get(path.name):
                raise ValueError(f"Chunk output digest mismatch: {path}")
            files.append([Document(**json.loads(line)) for line in content.decode("utf-8").split("\n") if line.strip()])
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        raise ValueError(f"Invalid chunk publication ({type(exc).__name__}); rebuild chunks") from exc
    return DocumentBundle(parents=files[0], children=files[1])
