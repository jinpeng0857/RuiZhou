"""只读解析原件，暂存并发布离线图证据。"""

from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import file_digest, sha256
from pathlib import Path
from stat import FILE_ATTRIBUTE_REPARSE_POINT
from tempfile import TemporaryDirectory
from typing import Literal

from pymupdf import Pixmap
from pymupdf.mupdf import FzErrorFormat, FzErrorLibrary, FzErrorLimit, FzErrorSyntax, FzErrorUnsupported
from pydantic import TypeAdapter

from qy_rag.ingestion.figure_manifest import build_figure_manifest
from qy_rag.schemas.document import DocumentRecord
from qy_rag.schemas.evidence import EvidenceRelease
from qy_rag.schemas.figure_evidence import FigureFailure, FigureManifest, FigureSource, RelationDecision


@dataclass(frozen=True)
class FigureExportPaths:
    """显式的唯一输入布局、源 PDF、发布目录及可选输入。"""

    layout_path: Path
    source_pdf_path: Path
    output_dir: Path
    source_base: Path | None = None
    relations_path: Path | None = None


@dataclass(frozen=True)
class _RasterFailure:
    path: str
    reason: Literal["missing_raster", "unreadable_raster"]


_DECISIONS_ADAPTER = TypeAdapter(list[RelationDecision])
_RASTER_SIGNATURES = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a",
                      b"II*\x00", b"MM\x00*", b"BM")


def export_figure_manifest(paths: FigureExportPaths, release: EvidenceRelease) -> FigureManifest:
    """从显式路径读取已校验的核验决定并导出。"""
    decisions = []
    if paths.relations_path is not None:
        decisions = _DECISIONS_ADAPTER.validate_json(paths.relations_path.read_bytes())
    return write_figure_manifest(paths.layout_path, paths.source_pdf_path, paths.output_dir,
                                 release, source_base=paths.source_base, decisions=decisions)


def write_figure_manifest(layout_path: Path, source_pdf_path: Path, output_dir: Path,
                          release: EvidenceRelease, *, source_base: Path | None = None,
                          decisions: Sequence[RelationDecision] = ()) -> FigureManifest:
    """从原件和布局构建完整发布，已有目录只接受逐字节一致的导出。"""
    layout_path = layout_path.resolve(strict=True)
    source_pdf_path = source_pdf_path.resolve(strict=True)
    output_dir = output_dir.absolute()
    if _is_redirected(output_dir):
        raise ValueError(f"拒绝覆盖链接路径：{output_dir}")
    output_dir = output_dir.resolve()
    layout_bytes = layout_path.read_bytes()
    layout = DocumentRecord.model_validate_json(layout_bytes)
    source = FigureSource(doc_key=release.doc_key, doc_id=layout.doc_id, release_id=release.release_id,
                          source_pdf_path=str(source_pdf_path), source_pdf_sha256=_hash_file(source_pdf_path),
                          layout_sha256=sha256(layout_bytes).hexdigest(), version_id=release.version_id)
    source_base = (source_base or layout_path.parent).resolve(strict=True)
    if not source_base.is_dir():
        raise ValueError(f"栅格来源基准不是目录：{source_base}")
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".figure-export-", dir=output_dir.parent) as staging:
        staging_dir = Path(staging)
        rasters, failures = _stage_rasters(layout, source_base, staging_dir)
        manifest = build_figure_manifest(layout, source, None, rasters, decisions)
        manifest = _attach_failures(manifest, failures)
        _stage_manifest(staging_dir, manifest)
        _publish(staging_dir, output_dir)
    return manifest


def _hash_file(path: Path) -> str:
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def _stage_rasters(layout: DocumentRecord, base_dir: Path, staging_dir: Path
                   ) -> tuple[dict[str, str], dict[str, _RasterFailure]]:
    rasters = {}
    failures = {}
    for figure in layout.figures:
        if not figure.image_path:
            continue
        source_path = _resolve_raster_path(base_dir, figure.image_path)
        try:
            if not source_path.is_file():
                raise FileNotFoundError(source_path)
            raw_bytes = source_path.read_bytes()
        except FileNotFoundError:
            failures[figure.figure_id] = _RasterFailure(figure.image_path, "missing_raster")
            continue
        except OSError:
            failures[figure.figure_id] = _RasterFailure(figure.image_path, "unreadable_raster")
            continue
        if not _is_raster_image(raw_bytes):
            failures[figure.figure_id] = _RasterFailure(figure.image_path, "unreadable_raster")
            continue
        digest = sha256(raw_bytes).hexdigest()
        _stage_original(staging_dir, digest, raw_bytes)
        rasters[figure.figure_id] = digest
    return rasters, failures


def _resolve_raster_path(base_dir: Path, image_path: str) -> Path:
    parser_path = Path(image_path)
    if ".." in parser_path.parts or (parser_path.anchor and not parser_path.is_absolute()):
        raise ValueError(f"栅格路径必须位于来源基准目录内：{image_path}")
    try:
        source_path = (base_dir / parser_path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"无法解析栅格路径：{image_path}") from exc
    if not source_path.is_relative_to(base_dir):
        raise ValueError(f"栅格路径超出来源基准目录：{image_path}")
    return source_path


def _is_raster_image(raw_bytes: bytes) -> bool:
    if not raw_bytes.startswith(_RASTER_SIGNATURES):
        return False
    try:
        image = Pixmap(raw_bytes)
    except (FzErrorFormat, FzErrorLibrary, FzErrorLimit, FzErrorSyntax, FzErrorUnsupported):
        return False
    return image.width > 0 and image.height > 0


def _stage_original(staging_dir: Path, digest: str, raw_bytes: bytes) -> None:
    destination = staging_dir / "originals" / digest
    destination.parent.mkdir(exist_ok=True)
    try:
        with destination.open("xb") as original:
            original.write(raw_bytes)
    except FileExistsError:
        if _hash_file(destination) != digest or destination.read_bytes() != raw_bytes:
            raise ValueError(f"原始资产与其内容哈希不一致，拒绝覆盖 {destination.name}") from None


def _attach_failures(manifest: FigureManifest, failures: dict[str, _RasterFailure]) -> FigureManifest:
    failure_records = []
    for figure in manifest.figures:
        failure = failures.get(figure.figure_id)
        if failure is not None:
            failure_records.append(FigureFailure(
                doc_key=figure.doc_key, doc_id=figure.doc_id, release_id=figure.release_id,
                asset_id=figure.asset_id, figure_id=figure.figure_id, source_path=failure.path, reason=failure.reason,
            ))
    return FigureManifest.model_validate(manifest.model_dump() | {"failures": failure_records})


def _stage_manifest(staging_dir: Path, manifest: FigureManifest) -> None:
    content = (manifest.model_dump_json(indent=2) + "\n").encode("utf-8")
    (staging_dir / "manifest.json").write_bytes(content)
    (staging_dir / "manifest.sha256").write_bytes((sha256(content).hexdigest() + "\n").encode("ascii"))


def _publish(staging_dir: Path, output_dir: Path) -> None:
    # 排他保留发布名，使并发发布不会替换已有的空目录或非完整目录。
    lock_path = output_dir.with_name(f".{output_dir.name}.figure-publish.lock")
    try:
        lock = lock_path.open("xb")
    except FileExistsError as exc:
        raise ValueError(f"发布正在进行或上次中断，拒绝覆盖 {output_dir}") from exc
    try:
        with lock:
            if output_dir.exists() or output_dir.is_symlink():
                _check_identical(staging_dir, output_dir)
                return
            staging_dir.rename(output_dir)
    finally:
        lock_path.unlink()


def _inventory(root: Path) -> tuple[set[Path], set[Path]]:
    if _is_redirected(root) or not root.is_dir():
        raise ValueError(f"发布目录无效，拒绝覆盖 {root}")
    dirs = set()
    files = set()
    for path in root.rglob("*"):
        if _is_redirected(path):
            raise ValueError(f"发布目录存在链接，拒绝覆盖 {path}")
        if path.is_dir():
            dirs.add(path.relative_to(root))
        elif path.is_file():
            files.add(path.relative_to(root))
        else:
            raise ValueError(f"发布目录含非普通文件，拒绝覆盖 {path}")
    return dirs, files


def _is_redirected(path: Path) -> bool:
    try:
        file_status = path.lstat()
    except FileNotFoundError:
        return False
    return path.is_symlink() or bool(getattr(file_status, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def _check_identical(staging_dir: Path, output_dir: Path) -> None:
    staged = _inventory(staging_dir)
    if staged != _inventory(output_dir):
        raise ValueError(f"发布目录与完整清单不同，拒绝覆盖 {output_dir}")
    for relative_path in sorted(staged[1]):
        if (staging_dir / relative_path).read_bytes() != (output_dir / relative_path).read_bytes():
            raise ValueError(f"发布文件内容不同，拒绝覆盖 {output_dir / relative_path}")
