"""统一 LangChain 检索入口（v0.9.0）：结构化单元 -> 父子检索块。

正文沿标题路径组织；超限表格按完整逻辑行拆分，并在每块重复表头。
表格的原始 cell_id、图片路径和视觉关联仍保留在 metadata 中。


"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from qy_rag.schemas.document import DocumentRecord
from qy_rag.schemas.image_enhancement import ImageEnhancementSettings
from qy_rag.embedding.text_input import embedding_text_for
from qy_rag.ingestion.parser_provenance import ensure_supported_parser


def _id(*pieces: Any) -> str:
    """对多个来源字段生成稳定短 ID；相同输入可得到相同索引 ID。
    """
    return hashlib.sha256("|".join(map(str, pieces)).encode("utf-8")).hexdigest()[:20]


def _unique(items: Iterable[Any]) -> list[Any]:
    """按出现顺序去重，同时排除 None，保证元数据引用干净。
    """
    return list(dict.fromkeys(x for x in items if x is not None))


def _doc(text: str, **metadata: Any):
    """创建 LangChain Document，文本放 page_content，来源等信息放 metadata。
    """
    from langchain_core.documents import Document
    return Document(page_content=text, metadata=metadata)


_NUMBERED_ITEM_START = re.compile(
    r"(?m)^[ \t]*(?:(?P<arabic>[1-9]\d*)[.、．)]"
    r"|[（(](?P<wrapped>[1-9]\d*|[一二两三四五六七八九十]+)[）)]"
    r"|(?P<chinese>[一二两三四五六七八九十]+)[、．.]"
    r"|(?P<circled>[①-⑳])"
    r"|第(?P<step>[1-9]\d*|[一二两三四五六七八九十]+)步"
    r"|步骤(?P<labelled_step>[1-9]\d*|[一二两三四五六七八九十]+)[：:、．.])"
    r"[ \t]*(?=\S)"
)
_CHUNK_SEPARATORS = ["\n\n", "\n", "。", "；", "，", " ", ""]
_CHINESE_NUMBER_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _numbered_item_value(match: re.Match[str]) -> int:
    """将编号标记转换成整数，供连续步骤识别使用。"""
    marker = next(value for value in match.groupdict().values() if value is not None)
    if marker.isdecimal():
        return int(marker)
    if "①" <= marker <= "⑳":
        return ord(marker) - ord("①") + 1
    total = 0
    digit = 0
    for character in marker:
        if character == "十":
            total += (digit or 1) * 10
            digit = 0
        else:
            digit = _CHINESE_NUMBER_DIGITS[character]
    return total + digit


@dataclass(frozen=True)
class _TextFragment:
    """A splitter output paired with its direct Python character interval."""
    text: str
    start: int
    end: int


def _numbered_markers_follow(previous, following, matches_by_source: list[list]) -> bool:
    same_source = (following[0] == previous[0]
                   and following[1] == previous[1] + 1)
    next_source = (
        following[0] == previous[0] + 1
        and following[1] == 0
        and previous[1] == len(matches_by_source[previous[0]]) - 1
        and following[3] == 0
    )
    return following[2] == previous[2] + 1 and (same_source or next_source)


def _numbered_marker_sequences(matches_by_source: list[list]) -> list[list[tuple[int, int, int, int]]]:
    """Find consecutive markers within or across adjacent source blocks."""
    references = [
        (source_index, match_index, _numbered_item_value(match), match.start())
        for source_index, matches in enumerate(matches_by_source)
        for match_index, match in enumerate(matches)
    ]

    sequences: list[list[tuple[int, int, int, int]]] = []
    current: list[tuple[int, int, int, int]] = []
    for reference in references:
        if current and _numbered_markers_follow(current[-1], reference, matches_by_source):
            current.append(reference)
            continue
        if len(current) > 1:
            sequences.append(current)
        current = [reference]
    if len(current) > 1:
        sequences.append(current)
    return sequences


def _numbered_item_segments(sources: list) -> list[list[tuple[str, bool, int, int]]]:
    """Split only consecutive numbered items that start at a line or block boundary."""
    matches_by_source = [list(_NUMBERED_ITEM_START.finditer(source.page_content))
                         for source in sources]
    sequences = _numbered_marker_sequences(matches_by_source)

    valid_markers = [set() for _ in sources]
    cut_offsets = [set() for _ in sources]
    for sequence in sequences:
        for source_index, match_index, _, start in sequence:
            valid_markers[source_index].add(match_index)
        for previous, following in zip(sequence, sequence[1:]):
            if previous[0] == following[0]:
                cut_offsets[following[0]].add(following[3])

    segmented_sources = []
    for source_index, source in enumerate(sources):
        text = source.page_content
        offsets = [0, *sorted(cut_offsets[source_index]), len(text)]
        segments = []
        for start, end in zip(offsets, offsets[1:]):
            is_list_item = any(
                match_index in valid_markers[source_index]
                and start <= match.start() < end
                for match_index, match in enumerate(matches_by_source[source_index])
            )
            segments.append((text[start:end], is_list_item, start, end))
        segmented_sources.append(segments)
    return segmented_sources


def _slice_source_spans(spans: list[dict], start: int, end: int) -> list[dict]:
    """Map a page_content slice to ordered canonical source intervals."""
    result = []
    local_start = 0
    for span in spans:
        if not isinstance(span, dict):
            continue
        element_id, source_start, source_end = (
            span.get("element_id"), span.get("start"), span.get("end"))
        if (not isinstance(element_id, str) or type(source_start) is not int
                or type(source_end) is not int or source_start < 0
                or source_end <= source_start):
            continue
        local_end = local_start + source_end - source_start
        overlap_start, overlap_end = max(start, local_start), min(end, local_end)
        if overlap_start < overlap_end:
            result.append({
                "element_id": element_id,
                "start": source_start + overlap_start - local_start,
                "end": source_start + overlap_end - local_start,
            })
        local_start = local_end
    return result


def _split_keep_separator(text: str, offset: int, separator: str) -> list[_TextFragment]:
    """Split text while retaining every separator at the next fragment's start."""
    if not separator:
        return [_TextFragment(character, offset + index, offset + index + 1)
                for index, character in enumerate(text)]
    matches = list(re.finditer(re.escape(separator), text))
    if not matches:
        return [_TextFragment(text, offset, offset + len(text))] if text else []
    fragments = []
    if matches[0].start():
        fragments.append(_TextFragment(text[:matches[0].start()], offset,
                                       offset + matches[0].start()))
    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        fragments.append(_TextFragment(text[start:end], offset + start, offset + end))
    return fragments


def _join_text_fragments(fragments: list[_TextFragment]) -> _TextFragment | None:
    """Join adjacent source slices and account for TextSplitter whitespace trimming."""
    text = "".join(fragment.text for fragment in fragments)
    if not text.strip():
        return None
    left = len(text) - len(text.lstrip())
    right = len(text.rstrip())
    return _TextFragment(text.strip(), fragments[0].start + left,
                         fragments[0].start + right)


def _merge_text_fragments(fragments: list[_TextFragment], *, chunk_size: int,
                          chunk_overlap: int, measure) -> list[_TextFragment]:
    """Merge contiguous split pieces using the same budget and overlap rules."""
    chunks = []
    current = []
    total = 0
    for fragment in fragments:
        fragment_length = measure(fragment.text)
        if total + fragment_length > chunk_size:
            if current:
                chunk = _join_text_fragments(current)
                if chunk is not None:
                    chunks.append(chunk)
                while total > chunk_overlap or (total + fragment_length > chunk_size and total > 0):
                    total -= measure(current[0].text)
                    current.pop(0)
            elif fragment_length > chunk_size:
                chunks.append(fragment)
                continue
        current.append(fragment)
        total += fragment_length
    if current:
        chunk = _join_text_fragments(current)
        if chunk is not None:
            chunks.append(chunk)
    return chunks


def _select_split_separator(text: str, separators: list[str]) -> tuple[str, list[str]]:
    """Select the first available separator and return the finer fallback list."""
    for index, separator in enumerate(separators):
        if not separator:
            return separator, []
        if separator in text:
            return separator, separators[index + 1:]
    return separators[-1], []


def _split_text_with_offsets(text: str, offset: int, separators: list[str], *,
                             chunk_size: int, chunk_overlap: int, measure
                             ) -> list[_TextFragment]:
    """Recursively split text and return its exact Python character slices."""
    separator, finer_separators = _select_split_separator(text, separators)
    fragments = _split_keep_separator(text, offset, separator)
    chunks = []
    pending = []
    for fragment in fragments:
        if measure(fragment.text) < chunk_size:
            pending.append(fragment)
            continue
        chunks.extend(_merge_text_fragments(
            pending, chunk_size=chunk_size, chunk_overlap=chunk_overlap, measure=measure))
        pending.clear()
        if finer_separators:
            chunks.extend(_split_text_with_offsets(
                fragment.text, fragment.start, finer_separators,
                chunk_size=chunk_size, chunk_overlap=chunk_overlap, measure=measure))
        else:
            chunks.append(fragment)
    chunks.extend(_merge_text_fragments(
        pending, chunk_size=chunk_size, chunk_overlap=chunk_overlap, measure=measure))
    return chunks


def _load_layout(layout_path: Path) -> DocumentRecord:
    """从保存的 JSON 加载并校验统一 DocumentRecord，避免重复执行解析器。
    """
    return DocumentRecord.model_validate_json(layout_path.read_text(encoding="utf-8"))


@dataclass
class DocumentBundle:
    """父文档 parents 和检索子块 children 的结果容器。
    """
    parents: list
    children: list


def _table_segment_metadata(base: dict, segments: list[dict]) -> dict:
    """将表头与当前完整数据行的来源元数据汇总到一个表格分块。"""
    metadata = {key: value for key, value in base.items() if not key.startswith("_table_")}
    segment_metadata = [segment["metadata"] for segment in segments]
    from qy_rag.ingestion.image_binding import merge_image_bindings
    metadata["image_bindings"] = merge_image_bindings(segment_metadata)
    for field in ("cell_ids", "page_numbers", "figure_ids", "image_paths",
                  "asset_ref", "source_refs", "row_image_refs", "cell_provenance",
                  "source_unit_ids"):
        values = [item for segment in segment_metadata for item in segment.get(field, [])]
        metadata[field] = _unique(values) if field in {
            "cell_ids", "page_numbers", "figure_ids", "image_paths", "asset_ref",
            "source_refs", "source_unit_ids"
        } else values
    metadata["source_spans"] = list({
        (span.get("element_id"), span.get("start"), span.get("end")): span
        for segment in segment_metadata
        for span in segment.get("source_spans", [])
        if isinstance(span, dict)
    }.values())
    bbox_items = [item for segment in segment_metadata for item in segment.get("bboxes", [])]
    metadata["bboxes"] = list({json.dumps(item, sort_keys=True): item for item in bbox_items}.values())
    metadata["asset_persist_failures"] = list({
        item["element_id"]: item for segment in segment_metadata
        for item in segment.get("asset_persist_failures", [])
    }.values())
    metadata["has_embedded_images"] = bool(metadata["row_image_refs"])
    metadata["raw_table_html"] = None
    return metadata


def _row_image_refs(row: dict) -> tuple[str, ...]:
    return tuple(
        binding["asset_ref"]
        for binding in row.get("metadata", {}).get("image_bindings", [])
        if binding.get("asset_ref")
    )


def _table_row_parts(source, chunk_size: int, measure) -> list[list[dict]] | None:
    """按完整逻辑行装箱；含独立图片的行不与其他含图行混装，避免无关串图。"""
    metadata = source.metadata
    rows = metadata.get("_table_row_segments", [])
    has_row_images = len(rows) > 1 and any(_row_image_refs(row) for row in rows)
    if (measure(source.page_content, metadata) <= chunk_size and not has_row_images) or not rows:
        return None
    header = metadata.get("_table_header_text", "")
    parts: list[list[dict]] = []
    pending: list[dict] = []
    for row in rows:
        candidate = pending + [row]
        text = "\n".join([header, *(item["text"] for item in candidate)]).strip()
        pending_refs = {ref for item in pending for ref in _row_image_refs(item)}
        row_refs = set(_row_image_refs(row))
        image_conflict = bool(pending) and bool(pending_refs or row_refs) and pending_refs != row_refs
        if pending and (image_conflict or measure(text, {"element_type": "table"}) > chunk_size):
            parts.append(pending)
            pending = [row]
        else:
            pending = candidate
    if pending:
        parts.append(pending)
    return parts


def _oversized_table_documents(source, group_key: str, *, chunk_size: int,
                               measure, size_unit: str,
                               counter_metadata: dict) -> tuple[list, list] | None:
    """为超限表格创建按完整数据行分组的父文档与检索子块。"""
    parts = _table_row_parts(source, chunk_size, measure)
    if parts is None:
        return None
    metadata = source.metadata
    header = metadata.get("_table_header_text", "")
    headers = metadata.get("_table_header_segments", [])
    rows = metadata.get("_table_row_segments", [])
    parents, children = [], []
    for part_index, part in enumerate(parts):
        text = "\n".join([header, *(row["text"] for row in part)]).strip()
        part_metadata = _table_segment_metadata(metadata, headers + part)
        row_indices = [row["row_index"] for row in part]
        parent_id = f"parent_{_id(group_key, 'table-part', part_index, row_indices)}"
        common = dict(part_metadata)
        common.update(counter_metadata)
        common.update(
            parent_id=parent_id, chunking_strategy="structured_v1", element_type="table",
            is_atomic=True, table_part_index=part_index + 1, table_part_count=len(parts),
            table_part_row_count=len(part), table_total_data_rows=len(rows),
            table_row_indices=row_indices,
        )
        parents.append(_doc(text, **common))
        child_metadata = dict(common)
        actual_length = measure(text, common)
        is_oversized = actual_length > chunk_size
        child_metadata.update(
            chunk_id=_id(parent_id, part_index, text), chunk_index=part_index,
            **_embedding_length_fields(
                text, common, measure, size_unit, chunk_size, chunk_length=actual_length),
            oversized_atomic=is_oversized,
            oversized_atomic_reason=("single_logical_row_exceeds_limit"
                                     if is_oversized else None),
        )
        children.append(_doc(text, **child_metadata))
    return parents, children


def _embedding_length_fields(text: str, metadata: dict, measure,
                             size_unit: str, chunk_size: int, *,
                             chunk_length: int | None = None) -> dict:
    """Record the length and digest of the exact text later sent to Embedding."""
    embedding_text = embedding_text_for(_doc(text, **metadata)) or ""
    return {
        "chunk_length": measure(text, metadata) if chunk_length is None else chunk_length,
        "chunk_length_unit": size_unit,
        "chunk_size_limit": chunk_size,
        "embedding_input_sha256": hashlib.sha256(embedding_text.encode("utf-8")).hexdigest(),
        "length_counter": "hf_tokenizer" if size_unit == "token" else "python_characters",
        "length_tokenizer_path": metadata.get("length_tokenizer_path"),
        "length_tokenizer_id": metadata.get("length_tokenizer_id"),
    }


def _parser_manifest(record: DocumentRecord, data_dir: str | Path | None):
    versions = {engine: "not-recorded" for engine in ("opendataloader", "mineru")}
    page_engines = {}
    if data_dir is None:
        return versions, page_engines
    manifest_path = Path(data_dir) / "parser_runs" / record.doc_id / "manifest.json"
    if not manifest_path.is_file():
        return versions, page_engines
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("doc_id") != record.doc_id:
        return versions, page_engines
    versions.update(manifest.get("parser_versions", {}))
    page_engines = {item["page_number"]: item["engine"]
                    for item in manifest.get("page_decisions", [])}
    return versions, page_engines


def load_documents_with_assets(layout_path: str | Path, *,
                               data_dir: str | Path | None = None,
                               parser_version: str = "not-recorded",
                               enhancement_settings: ImageEnhancementSettings | None = None):
    """读取布局 JSON，并生成文本、表格单元格、图片三个来源类型的 LangChain Document。

    参数：layout_path 指向 *_layout.json。
    返回：LangChain Document 列表，每条都有 page_content 与 metadata。
    注意：只读取已有解析结果，不在这里运行 PDF 解析器。
    """
    layout_path = Path(layout_path)
    record = _load_layout(layout_path)
    # 仅验证解析来源；不在分块阶段重新解析 PDF。
    ensure_supported_parser(record.parser, source=layout_path)
    # 正文、表格和图片统一由结构化分块器按实际来源构建。
    from qy_rag.ingestion.structured_chunking import build_structured_documents
    from qy_rag.ingestion.assets import persist_document_assets
    parser_versions, page_engines = _parser_manifest(record, data_dir)
    # 解析布局位于 <project>/<data>/{interim,cleaned}；其中 `data/...` 资产路径
    # 相对项目根目录，而 `assets/...` 等路径仍可由 data_dir 候选解析。
    assets = (persist_document_assets(record, data_dir=data_dir,
                                      source_base=layout_path.parent.parent.parent,
                                      parser_version=parser_versions,
                                      enhancement_settings=enhancement_settings)
              if data_dir is not None else None)
    documents = build_structured_documents(record, assets=assets)
    figures = {item.figure_id: item for item in record.figures}
    tables = {item.table_id: item for item in record.tables}
    blocks = {item.block_id: item for item in record.layout_blocks}
    for document in documents:
        metadata = document.metadata
        engines = set()
        engines.update(figures[item].engine for item in metadata.get("figure_ids", [])
                       if item in figures and figures[item].engine)
        table_ids = metadata.get("source_table_ids", [])
        if metadata.get("table_id") in tables:
            table_ids = [*table_ids, metadata["table_id"]]
        engines.update(tables[item].engine for item in table_ids
                       if item in tables and tables[item].engine)
        engines.update(blocks[item].engine for item in metadata.get("block_ids", [])
                       if item in blocks and blocks[item].engine)
        if not engines:
            engines.update(page_engines[page] for page in metadata.get("page_numbers", [])
                           if page in page_engines)
        if not engines:
            engines.update(record.parser.split("+") if "+" in record.parser else [record.parser])
        ordered_engines = [engine for engine in ("opendataloader", "mineru") if engine in engines]
        ordered_engines.extend(sorted(engines - set(ordered_engines)))
        metadata["parser_name"] = "+".join(ordered_engines)
        found_versions = [f"{engine}={parser_versions.get(engine, parser_version)}"
                          for engine in ordered_engines]
        metadata["parser_version"] = (found_versions[0].split("=", 1)[1]
                                       if len(found_versions) == 1 else ";".join(found_versions))
    return documents, assets


def _add_heading_source(metadata: dict, heading_source: dict | None) -> bool:
    """为实际输出的本页章节标题登记一个规范来源区间。"""
    if not heading_source or heading_source["page_no"] not in metadata.get("page_numbers", []):
        return False
    span = {key: heading_source[key] for key in ("element_id", "start", "end")}
    metadata.setdefault("source_spans", []).insert(0, span)
    metadata.setdefault("source_unit_ids", []).insert(0, span["element_id"])
    return True


_SOURCE_LIST_FIELDS = (
    "page_numbers", "page_image_paths", "figure_ids", "cell_ids",
    "block_ids", "source_refs", "image_paths", "asset_ref", "bboxes",
    "reading_orders", "source_unit_ids",
)


def _build_length_counter(tokenizer_path: str | Path | None) -> tuple[Any, str, dict[str, Any]]:
    if tokenizer_path is not None and Path(tokenizer_path).is_dir():
        # tokenizer 只能从本地路径加载，不会意外下载模型文件。
        from transformers import AutoTokenizer
        tokenizer = AutoTokenizer.from_pretrained(str(tokenizer_path), local_files_only=True)
        return (
            lambda value: len(tokenizer.encode(value, add_special_tokens=False)),
            "token",
            {
                "length_counter": "hf_tokenizer",
                "length_tokenizer_path": str(Path(tokenizer_path)),
                "length_tokenizer_id": getattr(tokenizer, "name_or_path", None),
            },
        )
    return (
        len,
        "character",
        {
            "length_counter": "python_characters",
            "length_tokenizer_path": None,
            "length_tokenizer_id": None,
        },
    )


def _combine_source_metadata(sources: list) -> dict:
    """只合并当前分块实际包含的来源；不把整节的 ID 全塞给每个子块。"""
    merged = {
        key: value for key, value in sources[0].metadata.items()
        if not key.startswith("_table_") and key != "_heading_source"
    }
    from qy_rag.ingestion.image_binding import merge_image_bindings
    merged["image_bindings"] = merge_image_bindings([source.metadata for source in sources])
    for field in _SOURCE_LIST_FIELDS:
        values = [item for source in sources for item in source.metadata.get(field, [])]
        if field == "bboxes":
            merged[field] = list({json.dumps(item, sort_keys=True): item for item in values}.values())
        else:
            merged[field] = _unique(values)
    merged["source_spans"] = list({
        (span.get("element_id"), span.get("start"), span.get("end")): span
        for source in sources
        for span in source.metadata.get("source_spans", [])
        if isinstance(span, dict)
    }.values())
    merged["asset_persist_failures"] = list({
        item["element_id"]: item for source in sources
        for item in source.metadata.get("asset_persist_failures", [])
    }.values())
    return merged


def split_documents(documents: list, *, chunk_size: int = 500,
                    chunk_overlap: int = 0, tokenizer_path: str | Path | None = None) -> DocumentBundle:
    """在 LangChain 框架下按结构切块，遵守下面三个不可破坏的约束。

    1. 不跨标题章节拼接正文，父文档对应一个最细粒度的 section_id。
    2. 表格只按完整逻辑行拆分超限的逻辑表，每块重复表头；不拆单元格。
    3. 图片若已关联表格单元格，已在表格行内，不额外拆出无上下文的检索块。

    对正文使用与 RecursiveCharacterTextSplitter 相同的分隔符、递归顺序和重叠规则，
    但在每次切分时同时携带源字符区间；多个短段落可合并且保留各自来源区间。
    """
    if chunk_size <= 0 or chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ValueError("chunk_size must be positive and overlap < chunk_size")
    count_value, size_unit, counter_metadata = _build_length_counter(tokenizer_path)

    def measure(value: str, metadata: dict | None = None) -> int:
        embedding_text = embedding_text_for(_doc(value, **(metadata or {}))) or ""
        return count_value(embedding_text)

    combined_metadata = _combine_source_metadata

    # 章节是正文分组边界；表格/图片按元素身份单独作为一组。
    grouped: dict[str, list] = defaultdict(list)
    source_run: dict[int, int] = {}
    previous_text_key: str | None = None
    run_index = 0
    for position, source in enumerate(documents):
        meta = source.metadata
        element_type = meta.get("element_type") or meta.get("node_type", "text")
        if meta.get("is_diagram_text"):
            identity = f"diagram:{(meta.get('figure_ids') or [position])[0]}"
        elif element_type in {"table", "table_cell"}:
            identity = f"table:{meta.get('table_id') or position}"
        elif element_type in {"image", "figure"}:
            identity = f"image:{(meta.get('figure_ids') or [position])[0]}"
        else:
            # 理论上 section_id 唯一；heading_path 是额外保险，防止坏数据把两节混合。
            identity = (f"section:{meta.get('section_id') or '__document__'}:"
                        + " / ".join(meta.get("heading_path") or meta.get("headings") or []))
        group_key = f"{meta.get('doc_id', 'unknown')}::{identity}"
        grouped[group_key].append(source)
        if element_type in {"text", "paragraph"} and not meta.get("is_diagram_text"):
            if group_key != previous_text_key:
                run_index += 1
            source_run[id(source)] = run_index
            previous_text_key = group_key
        else:
            # 表格和独立图片是硬边界，不能把它们前后的短段拼成一个检索子块。
            previous_text_key = None

    parents, children = [], []
    for group_key, sources in grouped.items():
        parent_id = f"parent_{_id(group_key)}"
        first = sources[0].metadata
        element_type = first.get("element_type") or first.get("node_type", "text")
        is_atomic = element_type in {"table", "table_cell", "image", "figure"} or bool(first.get("is_diagram_text"))
        path = list(first.get("heading_path") or first.get("headings") or [])
        context = "章节路径：" + " > ".join(path) + "\n" if path else ""
        heading_source = first.get("_heading_source")

        if is_atomic and element_type == "table" and len(sources) == 1:
            table_documents = _oversized_table_documents(
                sources[0], group_key, chunk_size=chunk_size,
                measure=measure, size_unit=size_unit,
                counter_metadata=counter_metadata)
            if table_documents is not None:
                table_parents, table_children = table_documents
                parents.extend(table_parents)
                children.extend(table_children)
                continue

        # 父文档保留整节或整个原子对象（可供命中后回源）。
        parent_meta = combined_metadata(sources)
        parent_meta.update(parent_id=parent_id, chunking_strategy="structured_v1",
                           element_type=("table" if element_type == "table_cell" else
                                         "image" if element_type == "figure" else element_type),
                           is_atomic=is_atomic)
        parent_text = "\n\n".join(source.page_content for source in sources)
        if not is_atomic and context:
            parent_text = context + parent_text
            _add_heading_source(parent_meta, heading_source)
        parents.append(_doc(parent_text, **parent_meta))

        if is_atomic:
            # 图片与无法按行拆分的表格保持完整；仍超限时显式标记。
            for position, source in enumerate(sources):
                item_meta = {key: value for key, value in source.metadata.items()
                             if not key.startswith("_table_")}
                item_meta.update(counter_metadata)
                actual_length = measure(source.page_content, item_meta)
                is_oversized = actual_length > chunk_size
                item_meta.update(parent_id=parent_id, chunk_id=_id(parent_id, position, source.page_content),
                                 chunk_index=position, element_type=parent_meta["element_type"],
                                 is_atomic=True, chunking_strategy="structured_v1",
                                 oversized_atomic=is_oversized,
                                 oversized_atomic_reason=("atomic_image_or_table"
                                                          if is_oversized else None),
                                 **_embedding_length_fields(source.page_content, item_meta,
                                                            measure, size_unit, chunk_size))
                children.append(_doc(source.page_content, **item_meta))
            continue

        # 正文：先预留“章节路径”在向量输入中的长度，防止标题前缀把 chunk 撑超限。
        # 如果标题本身过长，只保留 metadata.heading_path，不牺牲正文的最小预算。
        prefix_budget = measure(context)
        if prefix_budget >= chunk_size - max(8, chunk_size // 8):
            context = ""
            prefix_budget = 0
        text_chunk_size = chunk_size - prefix_budget
        text_chunk_overlap = min(chunk_overlap, text_chunk_size - 1)
        fragments = []
        numbered_segments = _numbered_item_segments(sources)
        next_list_run = -1
        for source, segments in zip(sources, numbered_segments):
            for text, is_list_item, segment_start, segment_end in segments:
                segment_metadata = dict(source.metadata)
                if "source_spans" in segment_metadata:
                    segment_metadata["source_spans"] = _slice_source_spans(
                        segment_metadata["source_spans"], segment_start, segment_end)
                run = source_run.get(id(source), 0)
                if is_list_item:
                    run = next_list_run
                    next_list_run -= 1
                measure_segment = lambda value: measure(value, segment_metadata)
                for fragment_span in _split_text_with_offsets(
                        text, 0, _CHUNK_SEPARATORS, chunk_size=text_chunk_size,
                        chunk_overlap=text_chunk_overlap, measure=measure_segment):
                    fragment_metadata = dict(segment_metadata)
                    if "source_spans" in segment_metadata:
                        fragment_metadata["source_spans"] = _slice_source_spans(
                            segment_metadata["source_spans"], fragment_span.start,
                            fragment_span.end)
                    from qy_rag.ingestion.image_binding import filter_image_bindings
                    filter_image_bindings(fragment_metadata)
                    fragments.append((_doc(fragment_span.text, **fragment_metadata), run))

        pending: list = []
        pending_texts: list[str] = []
        child_index = 0
        has_heading_source = False

        def flush_pending():
            nonlocal child_index, has_heading_source
            if not pending:
                return
            text = "\n\n".join(pending_texts)
            if context:
                text = context + text
            item_meta = combined_metadata(pending)
            if context and not has_heading_source:
                has_heading_source = _add_heading_source(item_meta, heading_source)
            item_meta.update(counter_metadata)
            item_meta.update(parent_id=parent_id, element_type="text", is_atomic=False,
                             chunking_strategy="structured_v1", chunk_index=child_index,
                             chunk_id=_id(parent_id, child_index, text),
                             **_embedding_length_fields(text, item_meta, measure,
                                                        size_unit, chunk_size))
            children.append(_doc(text, **item_meta))
            child_index += 1
            pending.clear()
            pending_texts.clear()

        previous_run: int | None = None
        for fragment, run in fragments:
            next_content = fragment.page_content
            if not next_content.strip():
                continue
            if pending and run != previous_run:
                flush_pending()  # 中间存在表格/图片，即使同章节也不跨结构装箱。
            candidate = "\n\n".join(pending_texts + [next_content])
            # 计入重复标题路径的长度，避免只算正文后超出设定长度。
            if pending and measure(context + candidate) > chunk_size:
                flush_pending()
            pending.append(fragment)
            pending_texts.append(next_content)
            previous_run = run
        flush_pending()
    parents, children = _merge_small_sibling_parents(
        parents, children, measure=measure, combined_metadata=combined_metadata,
    )
    return DocumentBundle(parents=parents, children=children)


_STEP_HEADING_RE = re.compile(
    r"^(?:(?:步骤|Step)\s*[\d一二两三四五六七八九十]+|[（(][\d一二两三四五六七八九十]+[）)]|\d+[.、．)])",
    re.IGNORECASE,
)
DEFAULT_MAX_MERGED_PARENT_TOKENS = 1500


def _parent_merge_group_key(parent_meta: dict[str, Any]) -> tuple[str, str, tuple[str, ...]] | None:
    """为可合并的相邻小父块生成同上级章节分组键；图片/整页图文本块不参与合并。"""
    element_type = parent_meta.get("element_type") or parent_meta.get("node_type", "text")
    if element_type not in {"text", "table"} or parent_meta.get("is_diagram_text"):
        return None
    doc_id = str(parent_meta.get("doc_id") or "")
    heading_path = [str(h) for h in (parent_meta.get("heading_path") or parent_meta.get("headings") or []) if h]
    if not doc_id or not heading_path:
        return None
    # 步骤型子标题归入其上级章节；同章节路径下的连续小父块共享同一分组键。
    if len(heading_path) >= 2 and _STEP_HEADING_RE.match(heading_path[-1].strip()):
        shared_prefix = tuple(heading_path[:-1])
    else:
        shared_prefix = tuple(heading_path)
    return (doc_id, element_type, shared_prefix)


def _merge_small_sibling_parents(
    parents: list,
    children: list,
    *,
    measure,
    combined_metadata,
    max_parent_tokens: int = DEFAULT_MAX_MERGED_PARENT_TOKENS,
) -> tuple[list, list]:
    """合并同上级章节下相邻的小父块（总长度 <= max_parent_tokens），并同步子块 parent_id 与 chunk_index。"""
    if len(parents) <= 1:
        return parents, children

    children_by_parent: dict[str, list] = defaultdict(list)
    for child in children:
        children_by_parent[child.metadata["parent_id"]].append(child)

    merged_parents: list = []
    merged_children: list = []
    buffer: list = []
    buffer_key: tuple[str, str, tuple[str, ...]] | None = None
    buffer_tokens = 0

    def flush_buffer() -> None:
        nonlocal buffer, buffer_key, buffer_tokens
        if not buffer:
            return
        if len(buffer) == 1:
            single = buffer[0]
            merged_parents.append(single)
            merged_children.extend(children_by_parent.get(single.metadata["parent_id"], []))
        else:
            merged_text = "\n\n".join(item.page_content for item in buffer if item.page_content)
            merged_meta = combined_metadata(buffer)
            new_parent_id = buffer[0].metadata["parent_id"]
            merged_meta["parent_id"] = new_parent_id
            if buffer_key is not None:
                merged_meta["heading_path"] = list(buffer_key[2])
                merged_meta["headings"] = list(buffer_key[2])
            merged_parents.append(_doc(merged_text, **merged_meta))
            next_index = 0
            for item in buffer:
                for child in children_by_parent.get(item.metadata["parent_id"], []):
                    child_meta = dict(child.metadata)
                    child_meta["parent_id"] = new_parent_id
                    child_meta["chunk_index"] = next_index
                    merged_children.append(_doc(child.page_content, **child_meta))
                    next_index += 1
        buffer = []
        buffer_key = None
        buffer_tokens = 0

    for parent in parents:
        key = _parent_merge_group_key(parent.metadata)
        parent_tokens = measure(parent.page_content, parent.metadata)
        if key is None:
            flush_buffer()
            merged_parents.append(parent)
            merged_children.extend(children_by_parent.get(parent.metadata["parent_id"], []))
            continue
        if buffer and key == buffer_key and buffer_tokens + parent_tokens <= max_parent_tokens:
            buffer.append(parent)
            buffer_tokens += parent_tokens
        else:
            flush_buffer()
            buffer = [parent]
            buffer_key = key
            buffer_tokens = parent_tokens
    flush_buffer()
    return merged_parents, merged_children


def write_documents_jsonl(docs: list, path: str | Path) -> Path:
    """把 LangChain Document 逐条保存为 JSONL，以便索引阶段复用。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for doc in docs:
            handle.write(json.dumps({"page_content": doc.page_content, "metadata": doc.metadata}, ensure_ascii=False) + "\n")
    return path



def _parse_document_lines(lines) -> list:
    from langchain_core.documents import Document

    return [Document(**json.loads(line)) for line in lines if line.strip()]


def read_published_chunk_pair(children_path: Path, *, receipt: dict | None = None) -> DocumentBundle:
    """Read the UTF-8 parent and child records committed by one receipt."""
    doc_id = children_path.stem.removesuffix("_chunks")
    parents_path = children_path.with_name(f"{doc_id}_parents.jsonl")
    receipt_path = children_path.with_name(f"{doc_id}_chunk_cache.json")
    try:
        if receipt is None:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        expected = {Path(name).name: digest for name, digest in receipt["outputs"].items()}
        files = []
        for path in (parents_path, children_path):
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != expected.get(path.name):
                raise ValueError(f"Chunk output digest mismatch: {path}")
            files.append(_parse_document_lines(content.decode("utf-8").split("\n")))
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        raise ValueError(
            f"Invalid chunk publication ({type(exc).__name__}); rebuild chunks"
        ) from exc
    return DocumentBundle(parents=files[0], children=files[1])
