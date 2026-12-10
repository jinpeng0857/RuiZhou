"""Index existing chunk JSONL into Qdrant or retry recorded chunk failures."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qy_rag.cli_support import report_cli_error
from qy_rag.ingestion.chunk_pipeline import read_published_chunk_pair
from qy_rag.retrieval.active_releases import release_id_for_metadata
from qy_rag.storage.stage_cache import file_sha256
from qy_rag.schemas.image_enhancement import ImageEnhancementSettings
from qy_rag.storage.ingestion_state import IngestionStateStore
from qy_rag.storage.database_config import get_database_url
from scripts.image_enhancement_cli import (
    add_image_enhancement_arguments, image_enhancement_settings_from_args,
)


class _IndexProgress:
    def __init__(self):
        self.completed = 0

    def __call__(self, event: str, index: int, total: int, chunk_id: str) -> None:
        if event == "completed":
            self.completed += 1
        processed = self.completed
        bar_width = 24
        filled = int(bar_width * processed / total) if total else 0
        bar = "#" * filled + "-" * (bar_width - filled)
        percentage = processed / total if total else 0
        status = "已处理" if event == "completed" else f"正在处理 {index}/{total}"
        line = f"\rQdrant 入库 [{bar}] {processed}/{total} ({percentage:.0%}) {status}: {chunk_id}"
        print(line, end="\n" if event == "completed" and processed == total else "", flush=True)


def _verify_source_file(metadata: dict, release_id: str, data_dir: Path | None,
                        verified_paths: dict[Path, str]) -> None:
    """按登记原件的字节摘要核验身份，不套用 PDF 资产的格式限制。"""
    raw_path = metadata.get("source_pdf_path") or metadata.get("source_path") or metadata.get("source")
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError(f"Registered source file unavailable for {metadata['doc_id']}")
    source_path = Path(raw_path).expanduser()
    candidates = [source_path]
    if data_dir is not None and not source_path.is_absolute():
        candidates = [data_dir / source_path, data_dir.parent / source_path]
    source_paths = {path.resolve() for path in candidates if path.is_file()}
    if len(source_paths) > 1:
        raise ValueError(f"Ambiguous registered source file for {metadata['doc_id']}")
    if not source_paths:
        raise ValueError(f"Registered source file unavailable for {metadata['doc_id']}")
    source = source_paths.pop()
    if source not in verified_paths:
        verified_paths[source] = file_sha256(source)
    if verified_paths[source] != release_id:
        raise ValueError(f"Registered source release does not match source for {metadata['doc_id']}")


def _postgres_documents(state, role: str, doc_ids: set[str] | None = None,
                        *, data_dir: Path | None = None) -> list:
    from langchain_core.documents import Document

    documents = []
    verified_paths: dict[Path, str] = {}
    for row in state.list_chunks_for_indexing(role=role):
        if doc_ids is not None and row["doc_id"] not in doc_ids:
            continue
        if role == "child" and getattr(state, "uses_postgres", False):
            state.bind_index_target(row["doc_id"], row["document_version_id"], row["run_id"])
        metadata = dict(row["metadata"])
        registered = row["source_sha256"]
        if role == "child":
            _verify_source_file({"doc_id": row["doc_id"], "source_path": row["source_path"]},
                               registered, data_dir, verified_paths)
            if release_id_for_metadata(metadata) not in (None, registered):
                raise ValueError(f"Chunk PDF release does not match registration for {row['doc_id']}")
        metadata["source_pdf_sha256"] = registered
        metadata["release_id"] = registered
        documents.append(Document(page_content=row["content"], metadata=metadata))
    return documents


def _read_children(processed: Path, doc_ids: set[str] | None = None, *, state=None) -> list:
    if getattr(state, "uses_postgres", False):
        return _postgres_documents(state, "child", doc_ids, data_dir=processed.parent)
    documents = [document for path in sorted(processed.glob("*_chunks.jsonl"))
                 if doc_ids is None or path.stem.removesuffix("_chunks") in doc_ids
                 for document in read_published_chunk_pair(path).children]
    return [document for document in documents
            if doc_ids is None or document.metadata.get("doc_id") in doc_ids]


def _verify_local_releases(children: list, data_dir: Path) -> None:
    verified_paths: dict[Path, str] = {}
    for chunk in children:
        release = release_id_for_metadata(chunk.metadata)
        if release is not None:
            _verify_source_file(chunk.metadata, release, data_dir, verified_paths)


def _asset_element_ids(failure: dict) -> set[str]:
    return {asset["element_id"] for asset in failure["details"].get("assets", [])}


def _retry_chunks(data_dir: Path, args, state: IngestionStateStore,
                  doc_ids: set[str] | None = None) -> list:
    failures = [failure for failure in state.list_failures()
                if doc_ids is None or failure["doc_id"] in doc_ids]
    if not failures:
        print("No failed chunks to retry.")
        return []

    asset_failures = [failure for failure in failures
                      if failure["processing_stage"] in {"asset_persist", "asset_binding"}]
    retry_asset_elements: dict[str, set[str]] = {}
    for failure in asset_failures:
        element_ids = _asset_element_ids(failure)
        chunk = state.get_chunk(failure["doc_id"], failure["chunk_id"])
        if chunk:
            metadata = chunk["metadata"]
            element_ids.update(metadata.get("figure_ids", []))
            element_ids.update(metadata.get("cell_ids", []))
        retry_asset_elements.setdefault(failure["doc_id"], set()).update(element_ids)
    if retry_asset_elements:
        from qy_rag.ingestion.pipeline import run_ingestion
        enhancement_settings = getattr(
            args, "image_enhancement_settings", ImageEnhancementSettings())
        for doc_id in retry_asset_elements:
            # Reuse selected parser layouts; this does not invoke any PDF parser.
            run_ingestion(data_dir=data_dir, model_path=args.embedding_model,
                          doc_ids={doc_id}, database_url=getattr(args, "database_url", None),
                          collection=getattr(args, "collection", "qy_rag_chunks_v1"),
                          enhancement_settings=enhancement_settings)

    queued = {(failure["doc_id"], failure["chunk_id"])
              for failure in state.list_failures()
              if doc_ids is None or failure["doc_id"] in doc_ids
              if failure["processing_stage"] in {"embedding", "vector_upsert"}}
    recovered_assets = {}
    for doc_id, element_ids in retry_asset_elements.items():
        recovered_assets[doc_id] = element_ids

    if getattr(state, "uses_postgres", False):
        return []

    documents = _read_children(data_dir / "processed", state=state)
    selected = []
    for document in documents:
        metadata = document.metadata
        doc_id, chunk_id = metadata.get("doc_id"), metadata.get("chunk_id")
        if (doc_id, chunk_id) in queued:
            selected.append(document)
            continue
        if doc_id in recovered_assets:
            source_ids = set(metadata.get("figure_ids", [])) | set(metadata.get("cell_ids", []))
            if source_ids & recovered_assets[doc_id] and not metadata.get("asset_persist_failures"):
                selected.append(document)
    return selected


def _acquire_postgres_index_locks(state, *, retry_failed: bool,
                                  selected_doc_ids: set[str] | None) -> tuple[set[str], set[str]]:
    """锁定一次发现的工作集；本轮不再追加新文档，避免锁序反转。"""
    active_doc_ids = state.list_document_ids()
    lock_doc_ids = (active_doc_ids | state.list_sync_doc_ids()
                    | state.list_publishable_document_ids())
    if retry_failed:
        lock_doc_ids |= {failure["doc_id"] for failure in
                         state.list_failures(stages=["vector_upsert"])
                         if failure.get("chunk_id") != "__reconcile__"}
    if selected_doc_ids is not None:
        lock_doc_ids &= selected_doc_ids
    state.acquire_document_locks(lock_doc_ids)
    active_doc_ids = state.list_document_ids() & lock_doc_ids
    return lock_doc_ids, active_doc_ids


def _publication_error(result: dict, doc_id: str, exc: Exception) -> None:
    result["failed"] += 1
    result["errors"].append({"doc_id": doc_id, "chunk_id": "__publish__",
                             "stage": "publication", "reason": type(exc).__name__})


def _publish_postgres_index(state, document_ids: set[str], result: dict) -> None:
    failed_doc_ids = {item["doc_id"] for item in result["errors"]}
    publishable_doc_ids = state.list_publishable_document_ids()
    for doc_id in (document_ids & publishable_doc_ids) - failed_doc_ids:
        try:
            state.publish_indexed_document_version(doc_id)
        except RuntimeError as exc:
            _publication_error(result, doc_id, exc)


def _local_bundle_scope(pair) -> tuple[str, str, str | None] | None:
    """读取同一份分块收据内的文档、源摘要与索引代次。"""
    scopes = {(item.metadata["doc_id"], release_id_for_metadata(item.metadata),
               item.metadata.get("index_generation"))
              for item in [*pair.parents, *pair.children]}
    if not scopes:
        return None
    if len(scopes) != 1:
        raise ValueError("Published chunk pair contains inconsistent index scopes")
    doc_id, release_id, generation = scopes.pop()
    if release_id is None:
        if generation is not None:
            raise ValueError(f"Missing verifiable PDF release for {doc_id}")
        return None
    return doc_id, release_id, generation


def _read_local_index_bundle(path: Path) -> tuple:
    """读取同一份收据描述的父子块和资产结果。"""
    doc_id = path.stem.removesuffix("_chunks")
    receipt_path = path.with_name(f"{doc_id}_chunk_cache.json")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    return read_published_chunk_pair(path, receipt=receipt), receipt


def _publish_local_index(state, collection: str, staged_publications: dict,
                         previous_scopes: list | None, result: dict) -> None:
    failed_doc_ids = {item["doc_id"] for item in result["errors"]}
    asset_failure_doc_ids = {failure["doc_id"] for failure in state.list_failures(
        stages=["asset_persist", "asset_binding"])}
    previous_by_doc = {doc_id: (release_id, generation)
                       for doc_id, release_id, generation in previous_scopes or []}
    for path, (scope, receipt) in staged_publications.items():
        doc_id, release_id, generation = scope
        if doc_id in failed_doc_ids or (previous_scopes is None and generation is None):
            continue
        try:
            if generation is not None and (
                    doc_id in asset_failure_doc_ids
                    or receipt.get("result", {}).get("document_asset_failures")):
                raise RuntimeError(f"Unresolved asset failures prevent publication for {doc_id}")
            current_pair, current_receipt = _read_local_index_bundle(path)
            if current_receipt != receipt or _local_bundle_scope(current_pair) != scope:
                raise RuntimeError(f"Chunk generation changed during indexing for {doc_id}")
            state.publish_index_scope(
                collection, doc_id, release_id, generation,
                expected_scope=previous_by_doc.get(doc_id))
        except (OSError, ValueError, RuntimeError) as exc:
            _publication_error(result, doc_id, exc)


def main(argv=None) -> int:
    """Index prebuilt chunks or retry only items recorded in the SQLite queue."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data-dir", default="data")
    cli.add_argument("--embedding-model", default="models/bge-m3")
    cli.add_argument("--device", default="cpu", help="cpu or cuda")
    cli.add_argument("--qdrant-url", default=os.getenv("QDRANT_URL", "http://localhost:6333"))
    cli.add_argument("--collection", default="qy_rag_chunks_v1")
    cli.add_argument("--batch-size", type=int, default=32,
                     help="dense/sparse embedding and Qdrant upsert batch size")
    cli.add_argument("--no-stage-parallel", action="store_true",
                     help="disable overlap between encoding and Qdrant batch writes")
    cli.add_argument("--database-url", default=get_database_url(),
                     help="use PostgreSQL chunks and durable Qdrant sync state")
    cli.add_argument("--doc-id", action="append", default=None,
                     help="limit indexing/reconciliation to this doc_id; may repeat")
    cli.add_argument("--retry-failed", action="store_true",
                     help="retry recorded failed chunks without parsing PDFs")
    cli.add_argument("--full-reindex", action="store_true",
                     help="requeue all current PostgreSQL chunks for this collection")
    add_image_enhancement_arguments(cli)
    args = cli.parse_args(argv)
    try:
        args.image_enhancement_settings = image_enhancement_settings_from_args(args)
    except ValueError as exc:
        cli.error(type(exc).__name__)
    if args.batch_size <= 0:
        cli.error("--batch-size must be positive")
    selected_doc_ids = set(args.doc_id) if args.doc_id else None
    if args.full_reindex and not args.database_url:
        cli.error("--full-reindex requires --database-url")
    from qy_rag.storage.index_access import index_access

    with index_access(args.data_dir, args.collection, args.database_url):
        return _index_documents(args, selected_doc_ids)


def _index_documents(args, selected_doc_ids: set[str] | None) -> int:
    """在集合共享锁内执行索引，集合锁先于已有文档锁。"""
    data_dir = Path(args.data_dir)
    processed = data_dir / "processed"
    child_files = sorted(processed.glob("*_chunks.jsonl"))
    if not args.database_url and not child_files:
        print("No indexed documents. First run: python scripts/build_chunks.py")
        return 1

    if args.database_url:
        from qy_rag.storage.postgres import PostgresIngestionStateStore
        state = PostgresIngestionStateStore(args.database_url, collection=args.collection)
    else:
        state = IngestionStateStore(processed / "ingestion_state.sqlite3")
    checkpoint_store = None
    try:
        from qy_rag.storage.embedding_checkpoints import EmbeddingCheckpointStore
        checkpoint_store = EmbeddingCheckpointStore(processed / "embedding_checkpoints.sqlite3")
        local_publications = {}
        parents = []
        previous_local_scopes = None
        if getattr(state, "uses_postgres", False):
            if args.retry_failed:
                _retry_chunks(data_dir, args, state, selected_doc_ids)
            lock_doc_ids, active_doc_ids = _acquire_postgres_index_locks(
                state, retry_failed=args.retry_failed, selected_doc_ids=selected_doc_ids)
        if args.retry_failed:
            if getattr(state, "uses_postgres", False):
                document_ids = (state.list_sync_doc_ids() | state.list_publishable_document_ids()
                                | {failure["doc_id"] for failure in
                                   state.list_failures(stages=["vector_upsert"])
                         if failure.get("chunk_id") != "__reconcile__"})
                if selected_doc_ids is not None:
                    document_ids &= selected_doc_ids
                document_ids &= lock_doc_ids
                children = _postgres_documents(state, "child", document_ids, data_dir=data_dir)
                if not children and not document_ids:
                    return 1 if any(failure.get("chunk_id") != "__reconcile__"
                                    for failure in state.list_failures()) else 0
            else:
                retry_candidates = _retry_chunks(data_dir, args, state, selected_doc_ids)
                children = retry_candidates
                if selected_doc_ids is not None:
                    children = [item for item in children
                                if item.metadata.get("doc_id") in selected_doc_ids]
                generated_doc_ids = {item.metadata["doc_id"] for item in children
                                     if item.metadata.get("index_generation") is not None}
                if generated_doc_ids:
                    children = [item for item in children
                                if item.metadata["doc_id"] not in generated_doc_ids]
                    for path in child_files:
                        if path.stem.removesuffix("_chunks") in generated_doc_ids:
                            pair, receipt = _read_local_index_bundle(path)
                            scope = _local_bundle_scope(pair)
                            if scope is None or scope[2] is None:
                                raise ValueError(f"Staged index generation disappeared: {path}")
                            local_publications[path] = (scope, receipt)
                            children.extend(pair.children)
                            parents.extend(pair.parents)
                document_ids = None
                if not children:
                    return 1 if state.list_failures() else 0
        else:
            if getattr(state, "uses_postgres", False):
                if args.full_reindex:
                    state.queue_all_current_chunks(lock_doc_ids)
                else:
                    state.enqueue_unverified_chunks(lock_doc_ids)
                document_ids = (state.list_sync_doc_ids() | state.list_publishable_document_ids())
                if selected_doc_ids is not None:
                    document_ids &= selected_doc_ids
                document_ids &= lock_doc_ids
                children = _postgres_documents(state, "child", document_ids, data_dir=data_dir)
                if args.full_reindex:
                    document_ids |= active_doc_ids & lock_doc_ids
                if not document_ids:
                    print(f"No pending Qdrant sync tasks for {args.collection}.")
                    return 0
            else:
                children, document_ids = [], set()
                for path in child_files:
                    if selected_doc_ids is not None and path.stem.removesuffix("_chunks") not in selected_doc_ids:
                        continue
                    pair, receipt = _read_local_index_bundle(path)
                    scope = _local_bundle_scope(pair)
                    if scope is not None:
                        local_publications[path] = (scope, receipt)
                    children.extend(pair.children)
                    parents.extend(pair.parents)
                    document_ids.update(parent.metadata["doc_id"] for parent in pair.parents)
        if not getattr(state, "uses_postgres", False):
            _verify_local_releases(children, data_dir)
            previous_local_scopes = state.list_index_scopes(args.collection)
            if previous_local_scopes is None and any(
                    scope[2] is not None for scope, _ in local_publications.values()):
                raise RuntimeError(
                    f"Generated chunk receipt has no index publication state for {args.collection}; "
                    "build chunks using this collection before indexing")
            if parents:
                from qy_rag.retrieval.retriever import save_parents

                save_parents(parents, data_dir / "parent_store")

        try:
            from qy_rag.retrieval.qdrant_store import QdrantChunkStore
            store = QdrantChunkStore(
                embedding_path=args.embedding_model, collection=args.collection,
                url=args.qdrant_url, device=args.device, hybrid=True,
                state_store=state, checkpoint_store=checkpoint_store,
                api_key=os.getenv("QDRANT_API_KEY") or None)
        except Exception as exc:
            from qy_rag.retrieval.qdrant_store import embedding_text_for
            failures = 0
            for document in children:
                metadata = document.metadata
                state.save_chunk(document)
                if embedding_text_for(document) is None:
                    for stage in ("embedding", "vector_upsert"):
                        state.mark_stage_succeeded(metadata["doc_id"], metadata["chunk_id"], stage)
                    state.mark_chunk_status(metadata["doc_id"], metadata["chunk_id"], "no_vector")
                    continue
                state.record_failure(metadata["doc_id"], metadata["chunk_id"],
                                     "vector_upsert", type(exc).__name__, type(exc).__name__,
                                     details={"embedding_model": args.embedding_model,
                                              "initialization": True})
                failures += 1
            print(f"Vector store initialization failed for {failures} semantic chunks: "
                  f"{type(exc).__name__}")
            return 1 if failures else 0

        result = store.upsert(children, reconcile=(not args.retry_failed and previous_local_scopes is None),
                              document_ids=document_ids,
                              batch_size=args.batch_size,
                              stage_parallel=not args.no_stage_parallel,
                              progress_callback=_IndexProgress())
        if getattr(state, "uses_postgres", False):
            _publish_postgres_index(state, document_ids, result)
        else:
            _publish_local_index(
                state, args.collection, local_publications, previous_local_scopes, result)
        print(f"Qdrant {args.collection} (batch_size={args.batch_size}): "
              f"indexed={result['indexed']}, unchanged={result['unchanged']}, "
              f"updated={result['updated']}, "
              f"skipped={result['skipped']}, failed={result['failed']}, deleted={result['deleted']}")
        for error in result["errors"]:
            print(f"FAILED {error['doc_id']}/{error['chunk_id']} [{error['stage']}]: {error['reason']}")
        remaining_failures = [failure for failure in state.list_failures()
                              if (selected_doc_ids is None or failure["doc_id"] in selected_doc_ids)
                              and (not getattr(state, "uses_postgres", False)
                                   or failure.get("chunk_id") != "__reconcile__")]
        if remaining_failures:
            print(f"{len(remaining_failures)} failure record(s) remain in {state.path}")
        return 1 if result["failed"] or remaining_failures else 0
    except (OSError, ValueError, ImportError, RuntimeError) as exc:
        return report_cli_error(exc, exit_code=1)
    finally:
        if checkpoint_store is not None:
            checkpoint_store.close()
        state.close()


if __name__ == "__main__":
    raise SystemExit(main())
