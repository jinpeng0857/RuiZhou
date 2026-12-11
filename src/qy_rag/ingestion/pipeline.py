"""统一入库入口：读取解析 JSON，构造 LangChain 文档，生成并落盘检索块。"""
import os
import shutil
from contextlib import ExitStack, contextmanager
from tempfile import mkdtemp
from pathlib import Path
from typing import Any
import json
import hashlib
import re
import warnings

from qy_rag.ingestion.parser_provenance import (
    SUPPORTED_LAYOUT_PARSERS, ensure_supported_parser, file_sha256, source_pdf_path,
)
from qy_rag.ingestion.duplicate_pages import detect_duplicate_page_groups
from qy_rag.ingestion.chunk_pipeline import (
    DocumentBundle, load_documents_with_assets, read_published_chunk_pair,
    split_documents, write_documents_jsonl,
)
from qy_rag.ingestion.post_chunk_cleaning import clean_chunk_documents, validate_chunk_documents
from qy_rag.retrieval.active_releases import release_id_for_metadata
from qy_rag.schemas.cleaning_report import SUPPORTED_CLEANING_REPORT_SCHEMA_VERSIONS
from qy_rag.schemas.document import DocumentRecord
from qy_rag.schemas.image_enhancement import ImageEnhancementSettings
from qy_rag.storage.asset_manifest import snapshot_document_assets
from qy_rag.storage.ingestion_state import IngestionStateStore
from qy_rag.storage.stage_cache import (
    stage_fingerprint,
)


def _source_path_and_hash(layout: Path, root: Path, payload: dict) -> tuple[Path, str]:
    source_file = source_pdf_path(payload, root)
    if source_file is None:
        raise FileNotFoundError(f"Source PDF unavailable for {layout}: {payload.get('source_path')!r}")
    source_hash = file_sha256(source_file)
    manifest_path = root / "parser_runs" / payload["doc_id"] / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (manifest.get("doc_id") != payload["doc_id"]
                or manifest.get("source_pdf_sha256") != source_hash):
            raise ValueError(f"Source PDF does not match parser manifest: {source_file}")
    return source_file, source_hash


def _chunk_source(layout: Path, root: Path, payload: dict,
                  receipt_path: Path) -> tuple[Path, str] | None:
    """允许无原件的布局诊断，但已绑定原件的文档必须继续提供原件。"""
    manifest_path = root / "parser_runs" / payload["doc_id"] / "manifest.json"
    if source_pdf_path(payload, root) is not None or manifest_path.is_file():
        return _source_path_and_hash(layout, root, payload)
    if receipt_path.is_file():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if receipt.get("result", {}).get("source_pdf_sha256"):
            return _source_path_and_hash(layout, root, payload)
    if _previous_chunks_have_source_identity(root, payload["doc_id"]):
        return _source_path_and_hash(layout, root, payload)
    return None


def _previous_chunks_have_source_identity(root: Path, doc_id: str) -> bool:
    """Preserve an existing PDF binding when upgrading chunks without receipts."""
    processed = root / "processed"
    for role in ("parents", "chunks"):
        path = processed / f"{doc_id}_{role}.jsonl"
        if not path.is_file():
            continue
        with path.open(encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid previous chunk record at {path}:{line_number}") from exc
                metadata = row.get("metadata") if isinstance(row, dict) else None
                if not isinstance(metadata, dict):
                    raise ValueError(f"Invalid previous chunk metadata at {path}:{line_number}")
                if metadata.get("source_pdf_sha256") or metadata.get("release_id"):
                    return True
    return False


def _bind_source_identity(bundle: DocumentBundle,
                          verified_source: tuple[Path, str] | None) -> bool:
    """Bind the verified PDF digest to parent and child records."""
    if verified_source is None:
        return False
    source_hash = verified_source[1]
    changed = False
    for document in (*bundle.parents, *bundle.children):
        for field in ("source_pdf_sha256", "release_id"):
            existing = document.metadata.get(field)
            if (existing is not None
                    and (not isinstance(existing, str) or existing.lower() != source_hash)):
                raise ValueError(f"Chunk {field} does not match source PDF")
        if document.metadata.get("source_pdf_sha256") != source_hash:
            document.metadata["source_pdf_sha256"] = source_hash
            changed = True
    return changed


def _stamp_local_generation(bundle: DocumentBundle, root: Path, doc_id: str) -> bool:
    """Bind a deterministic index generation to the exact child and asset input."""
    documents = (*bundle.parents, *bundle.children)
    if not documents or any(not item.metadata.get("source_pdf_sha256") for item in documents):
        return False
    digest = hashlib.sha256()
    for item in documents:
        metadata = {key: value for key, value in item.metadata.items() if key != "index_generation"}
        digest.update(json.dumps([item.page_content, metadata], ensure_ascii=False,
                                 sort_keys=True).encode("utf-8"))
    manifest = root / "assets" / doc_id / "assets.jsonl"
    content = manifest.read_bytes() if manifest.is_file() else b""
    digest.update(hashlib.sha256(content).digest())
    generation = digest.hexdigest()
    snapshot_document_assets(root, doc_id, generation, content=content)
    changed = any(item.metadata.get("index_generation") != generation for item in documents)
    for item in documents:
        item.metadata["index_generation"] = generation
    return changed


def _generation_metadata(value: Any, generation: str) -> Any:
    if isinstance(value, list):
        return [_generation_metadata(item, generation) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in {"chunk_id", "parent_id"} and isinstance(item, str) and item:
            result[key] = f"{item}@{generation}"
        elif key in {"related_image_chunk_ids", "related_text_chunk_ids"}:
            result[key] = [f"{chunk_id}@{generation}" for chunk_id in item]
        else:
            result[key] = _generation_metadata(item, generation)
    return result


def _bind_postgres_generation(bundle: DocumentBundle, report: dict, run_id) -> dict:
    """Scope PG staging identifiers to one run while keeping local JSONL identities stable."""
    generation = str(run_id)
    for item in (*bundle.parents, *bundle.children):
        metadata = _generation_metadata(item.metadata, generation)
        metadata["index_generation"] = generation
        item.metadata = metadata
    return _generation_metadata(report, generation)


def _matches_published_postgres_outputs(state, doc_id: str, source_hash: str,
                                        bundle: DocumentBundle) -> bool:
    scope = next((item for item in state.list_active_index_scopes()
                  if item[0] == doc_id), None)
    if (scope is None or scope[1] != source_hash or not scope[2]
            or doc_id in state.list_sync_doc_ids()):
        return False
    generation = scope[2]
    expected = {}
    for role, items in (("parent", bundle.parents), ("child", bundle.children)):
        for document in items:
            metadata = _generation_metadata(document.metadata, generation)
            metadata["index_generation"] = generation
            if role == "child":
                metadata["release_id"] = source_hash
            chunk_id = metadata.get("chunk_id") or metadata["parent_id"]
            expected[(role, chunk_id)] = (document.page_content, metadata)
    current = state.list_chunks(doc_id=doc_id)
    if (len(expected) != len(bundle.parents) + len(bundle.children)
            or len(current) != len(expected)
            or any(row["role"] == "child" and row["status"] not in {"indexed", "no_vector"}
                   for row in current)):
        return False
    actual = {(row["role"], row["chunk_id"]): (row["content"], row["metadata"])
              for row in current}
    return expected == actual


def _initialize_local_publication(state: IngestionStateStore, root: Path, collection: str) -> None:
    """校验分块对后，在同一事务中登记集合及已部署发布范围。"""
    if state.list_index_scopes(collection) is not None:
        return
    releases: list[tuple[str, str, str | None]] = []
    processed = root / "processed"
    candidates = {
        entry.name.removesuffix(suffix)
        for suffix in ("_chunks.jsonl", "_parents.jsonl", "_chunk_cache.json")
        for entry in processed.glob(f"*{suffix}")
    }
    for doc_id in sorted(candidates):
        path = processed / f"{doc_id}_chunks.jsonl"
        try:
            bundle = read_published_chunk_pair(path)
            scopes: set[tuple[str | None, str | None]] = set()
            for item in (*bundle.parents, *bundle.children):
                metadata = item.metadata
                if metadata.get("doc_id") != doc_id:
                    raise ValueError("Chunk document identity differs from the pair filename")
                release_id = release_id_for_metadata(metadata)
                generation = metadata.get("index_generation")
                if generation is not None and (
                    not isinstance(generation, str) or not generation.strip() or release_id is None
                ):
                    raise ValueError("Invalid chunk publication generation")
                scopes.add((release_id, generation))
            if len(scopes) > 1:
                raise ValueError("Chunk pair contains inconsistent publication identities")
        except ValueError as exc:
            raise ValueError(f"Cannot initialize index publication from {path}: {exc}") from exc
        if bundle.children and scopes:
            release_id, generation = scopes.pop()
            if release_id is not None and generation is None:
                releases.append((doc_id, release_id, None))
    state.ensure_index_publications(collection, releases)


def _snapshot_legacy_assets(root: Path, doc_id: str) -> None:
    manifest = root / "assets" / doc_id / "assets.jsonl"
    if not manifest.is_file():
        return
    content = manifest.read_bytes()
    releases = {json.loads(line).get("source_pdf_sha256")
                for line in content.decode("utf-8").splitlines() if line.strip()}
    for release_id in releases:
        if isinstance(release_id, str) and re.fullmatch(r"[a-f0-9]{64}", release_id):
            snapshot_document_assets(root, doc_id, release_id, source_sha256=release_id,
                                     content=content)


@contextmanager
def _lock_local_chunk_outputs(root: Path, doc_id: str):
    """Serialize local producers of a document's working artifacts."""
    lock_dir = (root / "processed" / "chunk_locks").resolve()
    lock_path = (lock_dir / f"{doc_id}.lock").resolve()
    if lock_path.parent != lock_dir:
        raise ValueError("Invalid chunk output lock identity")
    lock_dir.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _chunk_stage_fingerprint(layout: Path, root: Path, payload: dict,
                             model_path: str | Path, config: dict[str, Any]) -> str:
    source_file = source_pdf_path(payload, root)
    candidates = [layout]
    if source_file is not None:
        candidates.append(source_file)
    for field, path_key in (("figures", "image_path"), ("pages", "page_image")):
        for item in payload.get(field, []):
            value = item.get(path_key)
            if value:
                path = Path(value).expanduser()
                if not path.is_absolute():
                    options = (root / path, Path.cwd() / path)
                    path = next((option for option in options if option.is_file()), options[0])
                candidates.append(path)
    tokenizer_dir = Path(model_path).expanduser().resolve()
    candidates.extend(tokenizer_dir / name for name in (
        "config.json", "tokenizer.json", "tokenizer_config.json",
        "special_tokens_map.json", "vocab.txt", "sentencepiece.bpe.model"))
    manifest = root / "assets" / payload["doc_id"] / "assets.jsonl"
    candidates.append(manifest)
    candidates.append(root / "parser_runs" / payload["doc_id"] / "manifest.json")
    missing = []
    if manifest.is_file():
        try:
            asset_rows = [json.loads(line) for line in manifest.read_text(
                encoding="utf-8").splitlines() if line.strip()]
            candidates.extend(root / row["asset_ref"] for row in asset_rows
                              if row.get("asset_ref"))
        except (OSError, ValueError, KeyError):
            missing.append("invalid_asset_manifest")
    unique_candidates = sorted({path.resolve() for path in candidates}, key=lambda path: path.as_posix())
    existing = [path for path in unique_candidates if path.is_file()]
    missing.extend(path.as_posix() for path in unique_candidates if not path.is_file())
    return stage_fingerprint(existing, {**config, "missing_inputs": missing})


def _publish_chunk_pair(bundle: DocumentBundle, receipt_path: Path,
                        paths: list[Path], fingerprint: str, result: dict) -> None:
    """先准备父子文件和收据，安装失败时恢复上一组文件。"""
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(mkdtemp(prefix=f".{receipt_path.stem}-", dir=receipt_path.parent))
    preserve_staging = False
    try:
        targets = [*paths, receipt_path]
        candidates = [staging / path.name for path in targets]
        for documents, candidate in zip((bundle.parents, bundle.children), candidates):
            write_documents_jsonl(documents, candidate)
        receipt = {"fingerprint": fingerprint, "result": result,
                   "outputs": {path.as_posix(): file_sha256(candidate)
                               for path, candidate in zip(paths, candidates)}}
        candidates[-1].write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        backups = _backup_chunk_outputs(staging, targets)
        try:
            _install_chunk_outputs(targets, candidates, backups)
        except (OSError, KeyboardInterrupt):
            preserve_staging = any(backup.is_file() for backup in backups.values())
            raise
    finally:
        if not preserve_staging:
            shutil.rmtree(staging)


def _backup_chunk_outputs(staging: Path, targets: list[Path]) -> dict[Path, Path]:
    backups = {}
    for target in targets:
        if target.is_file():
            backup = staging / f"{target.name}.bak"
            shutil.copyfile(target, backup)
            backups[target] = backup
    return backups


def _install_chunk_outputs(targets: list[Path], candidates: list[Path],
                           backups: dict[Path, Path]) -> None:
    installed = []
    try:
        for target, candidate in zip(targets, candidates, strict=True):
            installed.append(target)
            os.replace(candidate, target)
    except (OSError, KeyboardInterrupt) as install_error:
        try:
            for target in reversed(installed):
                if target in backups:
                    os.replace(backups[target], target)
                else:
                    target.unlink(missing_ok=True)
        except (OSError, KeyboardInterrupt) as rollback_error:
            raise OSError(f"Chunk install failed: {install_error}; rollback failed: "
                          f"{rollback_error}; staging: {candidates[0].parent}") from install_error
        backups.clear()
        raise


def _start_postgres_chunk_run(state, layout: Path, root: Path, *, model_path,
                              chunk_size: int, chunk_overlap: int,
                              require_cleaned: bool, business_version: str | None,
                              verified_source: tuple[Path, str] | None = None):
    if not getattr(state, "uses_postgres", False):
        return None
    payload = json.loads(layout.read_text(encoding="utf-8"))
    source_file, source_hash = verified_source or _source_path_and_hash(layout, root, payload)
    return state.start_run(
        payload["doc_id"], "chunk", source_path=str(source_file), source_sha256=source_hash,
        business_version=business_version,
        applicable_models=payload.get("applicable_models"),
        document_metadata={"title": payload.get("title"), "parser": payload.get("parser")},
        config={"chunk_size": chunk_size, "chunk_overlap": chunk_overlap,
                "require_cleaned": require_cleaned, "model_path": str(model_path)},
        parser_versions={"parser": payload.get("parser", "not-recorded")},
        model_versions={"embedding_model": str(model_path)})


def _save_postgres_chunk_outputs(state, run_id, doc_id: str, root: Path,
                                 layout: Path, parents: list, children_path: Path,
                                 parents_path: Path) -> set[str]:
    parent_ids = set()
    for parent in parents:
        state.save_parent(parent)
        parent_ids.add(parent.metadata.get("parent_id") or parent.metadata.get("chunk_id"))
    manifest = root / "assets" / doc_id / "assets.jsonl"
    if manifest.is_file():
        assets = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()
                  if line.strip()]
        for asset in assets:
            path = root / asset["asset_ref"]
            asset["storage_path"] = str(path.resolve())
            asset["file_exists"] = path.is_file()
        state.save_assets(doc_id, assets)
        state.record_artifact(run_id, doc_id, "chunk", "asset_manifest", manifest,
                              data_dir=root, source_paths=[layout])
    state.record_artifact(run_id, doc_id, "chunk", "parent_chunks", parents_path,
                          data_dir=root, source_paths=[layout])
    state.record_artifact(run_id, doc_id, "chunk", "child_chunks", children_path,
                          data_dir=root, source_paths=[layout])
    return parent_ids


def _select_current_layouts(root: Path, doc_ids: set[str] | None,
                            require_cleaned: bool) -> list[Path]:
    # 以 interim 文件为基准逐一寻找清洗产物：禁止混入过期 cleaned 布局。
    # 这样用户重新解析 PDF 后，旧清洗结果不会在入库时偷偷覆盖新布局。
    interim_layouts = sorted((root / "interim").glob("*_layout.json"))
    if not interim_layouts:
        raise FileNotFoundError(f"No selected parser layout found under {root/'interim'}; run scripts/parse_pdfs.py")
    # 预检每份 interim 的真实来源，不能仅靠清洗报告证明解析器归属。
    # 这一步在写入任何 *_chunks.jsonl 之前执行，避免一半文档成功一半失败。
    selected_layouts = []
    for original in interim_layouts:
        try:
            payload = json.loads(original.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"布局 JSON 读取失败 ({type(exc).__name__})") from exc
        if doc_ids is not None and payload.get("doc_id") not in doc_ids:
            continue
        ensure_supported_parser(payload.get("parser"), source=original)
        selected_layouts.append(original)
    if doc_ids is not None and not selected_layouts:
        raise FileNotFoundError(f"No parser layout found for requested doc_ids: {sorted(doc_ids)}")
    layouts = []
    for original in selected_layouts:
        clean = root / "cleaned" / original.name
        if clean.is_file():
            audit = root / "cleaned" / original.name.replace("_layout.json", "_clean_report.json")
            audit_info = {}
            if audit.is_file():
                try:
                    audit_info = json.loads(audit.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    pass
            # 报告版本、真实来源与文件摘要必须匹配，才能使用清洗结果。
            valid = (audit_info.get("schema_version") in SUPPORTED_CLEANING_REPORT_SCHEMA_VERSIONS
                     and audit_info.get("source_parser") in SUPPORTED_LAYOUT_PARSERS
                     and audit_info.get("source_layout_sha256") == file_sha256(original)
                     and audit_info.get("cleaned_layout_sha256") == file_sha256(clean)
                     and bool(audit_info.get("config_sha256")))
            if valid:
                # 审计文件可被手改，所以还要检查 cleaned JSON 本身的 parser 标签。
                try:
                    clean_parser = json.loads(clean.read_text(encoding="utf-8")).get("parser")
                except (ValueError, OSError) as exc:
                    raise ValueError(
                        f"无法读取清洗布局 ({type(exc).__name__})") from exc
                ensure_supported_parser(clean_parser, source=clean)
                if clean_parser != audit_info["source_parser"]:
                    raise ValueError(f"清洗布局和审计来源不一致：{clean}；请重新运行 python scripts/clean_layouts.py")
                layouts.append(clean)
                continue
            if require_cleaned:
                raise ValueError(f"清洗文件或来源审计过期、不匹配：{clean} / {audit}；"
                                 "请重新运行 python scripts/clean_layouts.py")
            warnings.warn(f"{clean.name} 清洗来源审计已过期或缺少校验摘要，暂使用 interim；"
                          "建议重新运行 scripts/clean_layouts.py", stacklevel=3)
            layouts.append(original)
        elif require_cleaned:
            raise FileNotFoundError(
                f"缺少最新的清洗布局 {clean}；请先运行 python scripts/clean_layouts.py")
        else:
            warnings.warn(f"{original.name} 未有最新清洗结果，暂使用原始布局。"
                          "建议先运行 scripts/clean_layouts.py", stacklevel=3)
            layouts.append(original)
    return layouts


def _record_chunk_asset_states(
    state: Any,
    *,
    doc_id: str,
    root: Path,
    children: list[Any],
    binding_failures: dict[str, list[dict[str, Any]]],
    reuse_published: bool,
    stats: dict[str, Any],
) -> tuple[set[str], bool]:
    active_chunk_ids: set[str] = set()
    has_failures = False
    for chunk in children:
        metadata = chunk.metadata
        chunk_id = metadata["chunk_id"]
        active_chunk_ids.add(chunk_id)
        if reuse_published:
            continue
        state.save_chunk(chunk)
        persisted_failures = metadata.get("asset_persist_failures", [])
        if persisted_failures:
            has_failures = True
            state.record_failure(
                doc_id, chunk_id, "asset_persist", "Asset persistence failed",
                "AssetPersistenceError", details={"asset_count": len(persisted_failures)})
            stats["asset_failures"] += len(persisted_failures)
        else:
            state.mark_stage_succeeded(doc_id, chunk_id, "asset_persist")
        missing_refs = [ref for ref in metadata.get("asset_ref", []) if not (root / ref).is_file()]
        recorded_failures = binding_failures.get(chunk_id, [])
        if missing_refs or recorded_failures:
            has_failures = True
            failed_refs = list(dict.fromkeys(
                missing_refs + [ref for item in recorded_failures for ref in item["asset_ref"]]))
            state.record_failure(
                doc_id, chunk_id, "asset_binding",
                recorded_failures[0]["failure_reason"] if recorded_failures
                else "Chunk references missing asset files",
                "AssetBindingError", details={"asset_count": len(failed_refs)})
            stats["binding_failures"] += len(failed_refs)
        else:
            state.mark_stage_succeeded(doc_id, chunk_id, "asset_binding")
    return active_chunk_ids, has_failures


def run_ingestion(*, data_dir: str | Path = "data", model_path: str | Path = "models/bge-m3",
                  chunk_size: int = 500, chunk_overlap: int = 0,
                  require_cleaned: bool = False,
                  doc_ids: set[str] | None = None,
                  database_url: str | None = None,
                  collection: str = "qy_rag_chunks_v1",
                  business_version: str | None = None,
                  enhancement_settings: ImageEnhancementSettings | None = None
                   ) -> dict[str, int | str | list[dict[str, Any]]]:
    """生成并保存检索块，返回计数与未绑定元素的文档或页级资产失败。"""
    root = Path(data_dir)
    if not Path(model_path).expanduser().is_dir():
        raise FileNotFoundError("Tokenizer directory not found")
    selected_enhancement_settings = enhancement_settings or ImageEnhancementSettings()
    layouts = _select_current_layouts(root, doc_ids, require_cleaned)
    stats = {"documents": 0, "parents": 0, "chunks": 0, "oversized_tables": 0,
             "asset_failures": 0, "binding_failures": 0, "duplicate_chunks_removed": 0,
             "duplicate_page_groups": 0, "linked_image_text": 0, "json_validated": 0,
             "chunk_cache_hits": 0, "chunk_recomputations": 0}
    document_asset_failures: list[dict[str, Any]] = []
    partial_result = False
    if database_url:
        from qy_rag.storage.postgres import PostgresIngestionStateStore
        state = PostgresIngestionStateStore(database_url, collection=collection)
    else:
        state = IngestionStateStore(root / "processed" / "ingestion_state.sqlite3")
    active_runs = {}
    local_locks = ExitStack()
    try:
        if not database_url:
            _initialize_local_publication(state, root, collection)
        for layout in layouts:
            payload = json.loads(layout.read_text(encoding="utf-8"))
            doc_id = payload["doc_id"]
            receipt_path = root / "processed" / f"{doc_id}_chunk_cache.json"
            if getattr(state, "uses_postgres", False):
                state.acquire_document_locks({doc_id})
            else:
                local_locks.enter_context(_lock_local_chunk_outputs(root, doc_id))
            verified_source = _chunk_source(layout, root, payload, receipt_path)
            parents_path = root / "processed" / f"{doc_id}_parents.jsonl"
            children_path = root / "processed" / f"{doc_id}_chunks.jsonl"
            chunk_config = {
                "chunk_size": chunk_size,
                "chunk_overlap": chunk_overlap,
                "tokenizer_path": str(Path(model_path).expanduser().resolve()),
                "enhancement_settings": selected_enhancement_settings,
            }
            _snapshot_legacy_assets(root, doc_id)
            document_record = DocumentRecord.model_validate(payload)
            duplicate_page_groups = detect_duplicate_page_groups(
                document_record, data_dir=root)
            documents, assets = load_documents_with_assets(
                layout,
                data_dir=root, enhancement_settings=selected_enhancement_settings)
            asset_bundle_failed = bool(assets.failures)
            asset_failures = [
                {key: failure[key] for key in (
                    "doc_id", "page_no", "error_type", "failure_reason"
                ) if failure.get(key) is not None}
                for failure in assets.failures
                if not failure.get("element_id")
            ]
            document_asset_failures.extend(asset_failures)
            bundle = split_documents(documents, chunk_size=chunk_size,
                                     chunk_overlap=chunk_overlap,
                                     tokenizer_path=model_path)
            bundle.children, post_chunk_report = clean_chunk_documents(
                bundle.children, data_dir=root,
                duplicate_page_groups=duplicate_page_groups)
            _bind_source_identity(bundle, verified_source)
            validate_chunk_documents(bundle.parents, require_chunk_id=False)
            if not database_url:
                _stamp_local_generation(bundle, root, doc_id)
            duplicate_page_count = len(duplicate_page_groups)
            fingerprint = _chunk_stage_fingerprint(layout, root, payload, model_path,
                                                  chunk_config)
            has_asset_failures = (
                bool(assets.failures) or bool(post_chunk_report["binding_failures"])
                or any(chunk.metadata.get("asset_persist_failures")
                       for chunk in bundle.children))
            _publish_chunk_pair(bundle, receipt_path, [parents_path, children_path],
                                "" if has_asset_failures else fingerprint, {
                                    "post_chunk_report": post_chunk_report,
                                    "duplicate_page_count": duplicate_page_count,
                                    "document_asset_failures": asset_failures,
                                    "source_pdf_sha256": verified_source[1] if verified_source else None,
                                })
            stats["chunk_recomputations"] += 1
            document_has_asset_failures = (
                asset_bundle_failed or bool(post_chunk_report["binding_failures"]))
            reuse_published = (
                not document_has_asset_failures
                and not any(chunk.metadata.get("asset_persist_failures")
                            for chunk in bundle.children)
                and getattr(state, "uses_postgres", False)
                and verified_source is not None
                and _matches_published_postgres_outputs(
                    state, doc_id, verified_source[1], bundle))
            run_id = None if reuse_published else _start_postgres_chunk_run(
                state, layout, root, model_path=model_path, chunk_size=chunk_size,
                chunk_overlap=chunk_overlap, require_cleaned=require_cleaned,
                business_version=business_version, verified_source=verified_source)
            if run_id is not None:
                active_runs[doc_id] = run_id
                post_chunk_report = _bind_postgres_generation(bundle, post_chunk_report, run_id)
                snapshot_document_assets(root, doc_id, str(run_id))
                active_parent_ids = _save_postgres_chunk_outputs(
                    state, run_id, doc_id, root, layout, bundle.parents,
                    children_path, parents_path)
            else:
                active_parent_ids = set()
            binding_failures = {}
            for failure in post_chunk_report["binding_failures"]:
                binding_failures.setdefault(failure["chunk_id"], []).append(failure)
            active_chunk_ids, chunk_asset_failures = _record_chunk_asset_states(
                state, doc_id=doc_id, root=root, children=bundle.children,
                binding_failures=binding_failures, reuse_published=reuse_published, stats=stats,
            )
            document_has_asset_failures |= chunk_asset_failures
            stats["documents"] += 1
            stats["parents"] += len(bundle.parents)
            stats["chunks"] += len(bundle.children)
            stats["duplicate_chunks_removed"] += post_chunk_report["duplicate_chunks_removed"]
            stats["duplicate_page_groups"] += duplicate_page_count
            stats["linked_image_text"] += post_chunk_report["linked_image_text"]
            stats["json_validated"] += len(bundle.parents) + len(bundle.children)
            stats["oversized_tables"] += sum(
                c.metadata.get("element_type") == "table" and c.metadata.get("oversized_atomic", False)
                for c in bundle.children)
            partial_result |= document_has_asset_failures
            if not reuse_published:
                state.remove_stale_chunks(doc_id, active_chunk_ids)
            if run_id is not None:
                state.remove_stale_parents(doc_id, active_parent_ids)
                try:
                    state.finish_run(run_id, status="partial" if document_has_asset_failures else "succeeded",
                                     result={"parents": len(active_parent_ids),
                                             "chunks": len(active_chunk_ids)})
                finally:
                    if getattr(state, "uses_postgres", False):
                        state.release_document_lock(doc_id)
                active_runs.pop(doc_id)
            elif reuse_published:
                state.release_document_lock(doc_id)
            local_locks.close()
    except Exception as exc:
        for doc_id, run_id in active_runs.items():
            try:
                state.finish_run(run_id, status="failed", error=exc)
            finally:
                if getattr(state, "uses_postgres", False):
                    state.release_document_lock(doc_id)
        raise
    finally:
        local_locks.close()
        state.close()
    status = "partial" if partial_result else "succeeded"
    return {**stats, "status": status, "document_asset_failures": document_asset_failures}
