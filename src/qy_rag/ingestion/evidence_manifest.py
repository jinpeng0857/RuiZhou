"""从物理解析布局构建离线证据锚点和旁路清单。"""

from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import file_digest, sha256
import json
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter

from qy_rag.schemas.document import DocumentRecord, PageRecord, TableRecord
from qy_rag.schemas.evidence import (
    AnchorPrecision,
    CharacterSpan,
    DocIdentity,
    ElementKind,
    EvidenceManifest,
    EvidenceRelease,
    Sha256,
    SourceAnchor,
    TableReference,
)


_MANIFEST_NAME = "manifest.json"
_ANCHORS_NAME = "anchors.jsonl"
_NON_TEXT_BLOCKS = frozenset({"table", "picture", "image", "figure", "chart"})
_SHA256_ADAPTER = TypeAdapter(Sha256)


@dataclass(frozen=True)
class _SourceElement:
    kind: ElementKind
    uid: str
    page_no: int
    engine: str
    quote: str
    bbox: list[float] | None = None
    parser_span: list[int] | None = None
    source_ref: str | None = None
    table_ref: TableReference | None = None


def build_source_anchors(
    layout: DocumentRecord,
    release: EvidenceRelease,
    text_artifact_sha256: str,
    *,
    content_sha256: str,
) -> list[SourceAnchor]:
    """用原始 PDF 和布局的指纹构建锚点，拒绝无效指纹或页内重复来源。"""
    content_sha256 = _SHA256_ADAPTER.validate_python(content_sha256).lower()
    text_artifact_sha256 = _SHA256_ADAPTER.validate_python(text_artifact_sha256).lower()
    pages_by_number = {page.page_number: page for page in layout.pages}
    if len(pages_by_number) != len(layout.pages):
        raise ValueError("原始布局含重复页码")

    anchors = [
        _build_anchor(element, pages_by_number, release, content_sha256, text_artifact_sha256)
        for element in _iter_source_elements(layout)
    ]
    if len({anchor.anchor_id for anchor in anchors}) != len(anchors):
        raise ValueError("原始布局含重复的页内物理元素 ID")
    return anchors


def write_evidence_manifest(
    layout_path: Path,
    source_pdf_path: Path,
    output_dir: Path,
    release: EvidenceRelease,
) -> EvidenceManifest:
    """首次原子发布证据目录，既有输出仅接受逐字节一致的重复导出。"""
    layout_path = layout_path.resolve(strict=True)
    source_pdf_path = source_pdf_path.resolve(strict=True)
    output_dir = output_dir.resolve()
    _check_output_paths(output_dir, (layout_path, source_pdf_path))

    layout_bytes = layout_path.read_bytes()
    layout = DocumentRecord.model_validate_json(layout_bytes)
    text_artifact_sha256 = sha256(layout_bytes).hexdigest()
    identity = _build_doc_identity(release, source_pdf_path)
    anchors = build_source_anchors(
        layout, release, text_artifact_sha256, content_sha256=identity.content_sha256,
    )
    anchor_bytes = "".join(anchor.model_dump_json() + "\n" for anchor in anchors).encode("utf-8")
    manifest = EvidenceManifest(
        identity=identity,
        doc_id=layout.doc_id,
        release_id=release.release_id,
        version_id=release.version_id,
        text_artifact_path=str(layout_path),
        text_artifact_sha256=text_artifact_sha256,
        anchors_sha256=sha256(anchor_bytes).hexdigest(),
        anchor_count=len(anchors),
        unanchored_cell_count=_count_unanchored_cells(layout, anchors),
        precision=_measure_precision(anchors),
    )
    _publish_outputs(output_dir, manifest, anchor_bytes)
    return manifest


def _build_doc_identity(release: EvidenceRelease, source_pdf_path: Path) -> DocIdentity:
    with source_pdf_path.open("rb") as source_pdf:
        content_sha256 = file_digest(source_pdf, "sha256").hexdigest()
    return DocIdentity(
        doc_key=release.doc_key,
        source_path=str(source_pdf_path),
        business_version=release.business_version,
        applicable_models=release.applicable_models,
        content_sha256=content_sha256,
    )


def _build_anchor(
    element: _SourceElement,
    pages_by_number: dict[int, PageRecord],
    release: EvidenceRelease,
    content_sha256: str,
    text_artifact_sha256: str,
) -> SourceAnchor:
    page = pages_by_number.get(element.page_no)
    if page is None:
        raise ValueError(f"无法定位 {element.kind} {element.uid}：页 {element.page_no} 不在原始布局")
    return SourceAnchor(
        anchor_id=_build_anchor_id(element, release, content_sha256, text_artifact_sha256),
        doc_key=release.doc_key,
        release_id=release.release_id,
        version_id=release.version_id,
        element_kind=element.kind,
        element_uid=element.uid,
        page_no=element.page_no,
        bbox=_validate_page_bbox(element.bbox, page),
        charspan=_find_charspan(page.raw_text, element.quote, element.parser_span),
        table_ref=element.table_ref,
        quote_sha256=sha256(element.quote.encode("utf-8")).hexdigest(),
        engine=element.engine,
        artifact_sha256=text_artifact_sha256,
        source_ref=element.source_ref,
        text_class="extracted",
    )


def _validate_page_bbox(bbox: list[float] | None, page: PageRecord) -> list[float] | None:
    if bbox is None or len(bbox) != 4 or not all(isfinite(value) for value in bbox):
        return None
    left, top, right, bottom = bbox
    if not (0 <= left <= right and 0 <= top <= bottom):
        return None
    if _exceeds_page_limit(right, page.width) or _exceeds_page_limit(bottom, page.height):
        return None
    return bbox


def _exceeds_page_limit(coordinate: float, dimension: float | None) -> bool:
    return dimension is not None and isfinite(dimension) and coordinate > dimension


def _build_anchor_id(
    element: _SourceElement,
    release: EvidenceRelease,
    content_sha256: str,
    text_artifact_sha256: str,
) -> str:
    identity = (
        release.release_id, release.doc_key, content_sha256, text_artifact_sha256,
        element.kind, element.uid, element.page_no,
    )
    identity_text = json.dumps(identity, ensure_ascii=False, separators=(",", ":"))
    return "anc_" + sha256(identity_text.encode("utf-8")).hexdigest()


def _find_charspan(
    page_text: str, quote: str, parser_span: list[int] | None,
) -> CharacterSpan | None:
    if not quote:
        return None
    if parser_span is not None and len(parser_span) == 2:
        start, end = parser_span
        if 0 <= start < end <= len(page_text) and page_text[start:end] == quote:
            return start, end

    start = page_text.find(quote)
    if start == -1 or page_text.find(quote, start + 1) != -1:
        return None
    return start, start + len(quote)


def _iter_source_elements(layout: DocumentRecord) -> Iterator[_SourceElement]:
    for page in layout.pages:
        yield _SourceElement(
            kind="page", uid=str(page.page_number), page_no=page.page_number,
            engine=layout.parser, quote=page.raw_text,
        )
    yield from _iter_text_elements(layout)
    for table in layout.tables:
        yield from _iter_table_elements(table, layout.parser)
    for figure in layout.figures:
        yield _SourceElement(
            kind="figure", uid=figure.figure_id, page_no=figure.page_number,
            engine=figure.engine or layout.parser, quote="",
            bbox=figure.bbox if figure.bbox_origin == "top_left" else None,
            source_ref=figure.source_ref,
        )


def _iter_text_elements(layout: DocumentRecord) -> Iterator[_SourceElement]:
    for block in layout.layout_blocks:
        if block.kind in _NON_TEXT_BLOCKS:
            continue
        yield _SourceElement(
            kind="text_block", uid=block.block_id, page_no=block.page_number,
            engine=block.engine or layout.parser, quote=block.text, bbox=block.bbox,
            parser_span=block.charspan, source_ref=block.source_ref,
        )


def _iter_table_elements(table: TableRecord, parser: str) -> Iterator[_SourceElement]:
    engine = table.engine or parser
    table_pages = tuple(dict.fromkeys(table.page_numbers))
    if not table_pages:
        raise ValueError(f"表格 {table.table_id} 缺少来源页码")
    only_page = table_pages[0] if len(table_pages) == 1 else None
    for page_no in table_pages:
        # 跨页表的单个框没有所属页，无法安全归到任一页。
        yield _SourceElement(
            kind="table", uid=table.table_id, page_no=page_no, engine=engine,
            quote=table.caption or "", bbox=table.bbox if only_page is not None else None,
            source_ref=table.source_ref,
        )
    for cell in table.cells:
        page_no = cell.page_number if cell.page_number is not None else only_page
        if page_no is None:
            continue
        if page_no not in table_pages or cell.table_id != table.table_id:
            raise ValueError(f"单元格 {cell.cell_id} 的来源页或表格与物理表 {table.table_id} 不匹配")
        yield _SourceElement(
            kind="table_cell", uid=cell.cell_id, page_no=page_no, engine=engine,
            quote=cell.text, bbox=cell.bbox, source_ref=cell.content_ref,
            table_ref=TableReference(table_id=table.table_id, row=cell.row_index, col=cell.column_index),
        )


def _count_unanchored_cells(layout: DocumentRecord, anchors: list[SourceAnchor]) -> int:
    source_cell_count = sum(len(table.cells) for table in layout.tables)
    anchored_cell_count = sum(anchor.element_kind == "table_cell" for anchor in anchors)
    return source_cell_count - anchored_cell_count


def _measure_precision(anchors: list[SourceAnchor]) -> AnchorPrecision:
    missing_bbox_count = sum(anchor.bbox is None for anchor in anchors)
    return AnchorPrecision(
        page_only_count=missing_bbox_count,
        missing_bbox_count=missing_bbox_count,
        missing_charspan_count=sum(anchor.charspan is None for anchor in anchors),
    )


def _check_output_paths(output_dir: Path, source_paths: tuple[Path, Path]) -> None:
    for filename in (_MANIFEST_NAME, _ANCHORS_NAME):
        destination = output_dir / filename
        if destination.resolve() in source_paths:
            raise ValueError(f"输出 {destination} 与输入文件重合")
        if destination.is_dir():
            raise IsADirectoryError(f"无法写入证据输出 {destination}：目标是目录")


def _publish_outputs(
    output_dir: Path, manifest: EvidenceManifest, anchor_bytes: bytes,
) -> None:
    manifest_bytes = (manifest.model_dump_json(indent=2) + "\n").encode("utf-8")
    if output_dir.exists():
        _check_published_outputs(output_dir, manifest_bytes, anchor_bytes)
        return

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir.parent) as temporary_dir:
        staged_output_dir = Path(temporary_dir) / "evidence"
        staged_output_dir.mkdir()
        (staged_output_dir / _MANIFEST_NAME).write_bytes(manifest_bytes)
        (staged_output_dir / _ANCHORS_NAME).write_bytes(anchor_bytes)
        try:
            staged_output_dir.rename(output_dir)
        except OSError:
            # 同目录并发发布时，已发布目录含两个文件，目录重命名不会覆盖它。
            if not output_dir.exists():
                raise
            _check_published_outputs(output_dir, manifest_bytes, anchor_bytes)


def _check_published_outputs(output_dir: Path, manifest_bytes: bytes, anchor_bytes: bytes) -> None:
    for filename, expected_bytes in (
        (_MANIFEST_NAME, manifest_bytes), (_ANCHORS_NAME, anchor_bytes),
    ):
        destination = output_dir / filename
        if not destination.is_file():
            raise ValueError(f"证据输出 {output_dir} 不完整，缺少 {filename}")
        if destination.read_bytes() != expected_bytes:
            raise ValueError(f"证据输出 {output_dir} 与本次导出不同，拒绝覆盖 {filename}")
