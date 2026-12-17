"""Index PostgreSQL chunks into Qdrant or retry recorded chunk failures."""
from __future__ import annotations
import argparse, os, sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).resolve().parents[1])]
from qy_rag.cli_support import report_cli_error
from qy_rag.retrieval.active_releases import release_id_for_metadata
from qy_rag.schemas.image_enhancement import ImageEnhancementSettings
from qy_rag.storage.database_config import get_database_url
from qy_rag.storage.stage_cache import file_sha256
from scripts.image_enhancement_cli import add_image_enhancement_arguments, image_enhancement_settings_from_args


class _IndexProgress:
    def __init__(self):
        self.completed = 0

    def __call__(self, event: str, index: int, total: int, chunk_id: str) -> None:
        self.completed += int(event == "completed")
        filled = int(24 * self.completed / total) if total else 0
        bar = "#" * filled + "-" * (24 - filled)
        status = "已处理" if event == "completed" else f"正在处理 {index}/{total}"
        print(f"\rQdrant 入库 [{bar}] {self.completed}/{total} ({(self.completed / total if total else 0):.0%}) {status}: {chunk_id}",
              end="\n" if event == "completed" and self.completed == total else "", flush=True)


def _verify_source_file(metadata: dict, release_id: str, data_dir: Path | None, verified_paths: dict[Path, str]) -> None:
    raw_path = metadata.get("source_pdf_path") or metadata.get("source_path") or metadata.get("source")
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError(f"Registered source file unavailable for {metadata['doc_id']}")
    src = Path(raw_path).expanduser()
    candidates = [data_dir / src, data_dir.parent / src] if (data_dir is not None and not src.is_absolute()) else [src]
    found = {p.resolve() for p in candidates if p.is_file()}
    if len(found) > 1:
        raise ValueError(f"Ambiguous registered source file for {metadata['doc_id']}")
    if not found:
        raise ValueError(f"Registered source file unavailable for {metadata['doc_id']}")
    source = found.pop()
    if verified_paths.setdefault(source, file_sha256(source)) != release_id:
        raise ValueError(f"Registered source release does not match source for {metadata['doc_id']}")


def _postgres_documents(state, role: str, doc_ids: set[str] | None = None, *, data_dir: Path | None = None) -> list:
    from langchain_core.documents import Document
    documents, verified_paths = [], {}
    for row in state.list_chunks_for_indexing(role=role):
        if doc_ids is not None and row["doc_id"] not in doc_ids:
            continue
        metadata, registered = dict(row["metadata"]), row["source_sha256"]
        if role == "child":
            state.bind_index_target(row["doc_id"], row["document_version_id"], row["run_id"])
            _verify_source_file({"doc_id": row["doc_id"], "source_path": row["source_path"]}, registered, data_dir, verified_paths)
            if release_id_for_metadata(metadata) not in (None, registered):
                raise ValueError(f"Chunk PDF release does not match registration for {row['doc_id']}")
        metadata["source_pdf_sha256"] = metadata["release_id"] = registered
        documents.append(Document(page_content=row["content"], metadata=metadata))
    return documents


def _retry_chunks(data_dir: Path, args, state, doc_ids: set[str] | None = None) -> None:
    failures = [f for f in state.list_failures() if doc_ids is None or f["doc_id"] in doc_ids]
    if not failures:
        print("No failed chunks to retry.")
        return
    retry_asset_elements: dict[str, set[str]] = {}
    for f in failures:
        if f["processing_stage"] not in {"asset_persist", "asset_binding"}:
            continue
        el_ids = {a["element_id"] for a in f["details"].get("assets", [])}
        if chunk := state.get_chunk(f["doc_id"], f["chunk_id"]):
            el_ids.update(chunk["metadata"].get("figure_ids", []), chunk["metadata"].get("cell_ids", []))
        retry_asset_elements.setdefault(f["doc_id"], set()).update(el_ids)
    if retry_asset_elements:
        from qy_rag.ingestion.pipeline import run_ingestion
        enh = getattr(args, "image_enhancement_settings", ImageEnhancementSettings())
        for doc_id in retry_asset_elements:
            run_ingestion(data_dir=data_dir, model_path=args.embedding_model, doc_ids={doc_id},
                          database_url=getattr(args, "database_url", None),
                          collection=getattr(args, "collection", "qy_rag_chunks_v1"), enhancement_settings=enh)


def _acquire_postgres_index_locks(state, *, retry_failed: bool, selected_doc_ids: set[str] | None) -> tuple[set[str], set[str]]:
    lock_doc_ids = state.list_document_ids() | state.list_sync_doc_ids() | state.list_publishable_document_ids()
    if retry_failed:
        lock_doc_ids |= {f["doc_id"] for f in state.list_failures(stages=["vector_upsert"]) if f.get("chunk_id") != "__reconcile__"}
    if selected_doc_ids is not None:
        lock_doc_ids &= selected_doc_ids
    state.acquire_document_locks(lock_doc_ids)
    return lock_doc_ids, state.list_document_ids() & lock_doc_ids


def _publish_postgres_index(state, document_ids: set[str], result: dict) -> None:
    failed_doc_ids = {item["doc_id"] for item in result["errors"]}
    for doc_id in (document_ids & state.list_publishable_document_ids()) - failed_doc_ids:
        try:
            state.publish_indexed_document_version(doc_id)
        except RuntimeError as exc:
            result["failed"] += 1
            result["errors"].append({"doc_id": doc_id, "chunk_id": "__publish__", "stage": "publication", "reason": type(exc).__name__})


def _index_documents(args, selected_doc_ids: set[str] | None) -> int:
    data_dir = Path(args.data_dir)
    from qy_rag.storage.postgres import PostgresEmbeddingCheckpointStore, PostgresIngestionStateStore
    state = PostgresIngestionStateStore(args.database_url, collection=args.collection)
    checkpoint_store = PostgresEmbeddingCheckpointStore(state)
    try:
        if args.retry_failed:
            _retry_chunks(data_dir, args, state, selected_doc_ids)
        lock_doc_ids, active_doc_ids = _acquire_postgres_index_locks(state, retry_failed=args.retry_failed, selected_doc_ids=selected_doc_ids)
        if args.retry_failed:
            document_ids = state.list_sync_doc_ids() | state.list_publishable_document_ids() | {
                f["doc_id"] for f in state.list_failures(stages=["vector_upsert"]) if f.get("chunk_id") != "__reconcile__"
            }
            document_ids = (document_ids & selected_doc_ids if selected_doc_ids is not None else document_ids) & lock_doc_ids
            children = _postgres_documents(state, "child", document_ids, data_dir=data_dir)
            if not children and not document_ids:
                return 1 if any(f.get("chunk_id") != "__reconcile__" for f in state.list_failures()) else 0
        else:
            (state.queue_all_current_chunks if args.full_reindex else state.enqueue_unverified_chunks)(lock_doc_ids)
            document_ids = (state.list_sync_doc_ids() | state.list_publishable_document_ids())
            document_ids = (document_ids & selected_doc_ids if selected_doc_ids is not None else document_ids) & lock_doc_ids
            children = _postgres_documents(state, "child", document_ids, data_dir=data_dir)
            if args.full_reindex:
                document_ids |= active_doc_ids & lock_doc_ids
            if not document_ids:
                print(f"No pending Qdrant sync tasks for {args.collection}.")
                return 0
        try:
            from qy_rag.retrieval.qdrant_store import QdrantChunkStore
            store = QdrantChunkStore(embedding_path=args.embedding_model, collection=args.collection, url=args.qdrant_url,
                                     device=args.device, hybrid=True, state_store=state, checkpoint_store=checkpoint_store,
                                     api_key=os.getenv("QDRANT_API_KEY") or None)
        except Exception as exc:
            from qy_rag.retrieval.qdrant_store import embedding_text_for
            failures = 0
            for doc in children:
                m = doc.metadata
                state.save_chunk(doc)
                if embedding_text_for(doc) is None:
                    for stage in ("embedding", "vector_upsert"):
                        state.mark_stage_succeeded(m["doc_id"], m["chunk_id"], stage)
                    state.mark_chunk_status(m["doc_id"], m["chunk_id"], "no_vector")
                else:
                    state.record_failure(m["doc_id"], m["chunk_id"], "vector_upsert", type(exc).__name__, type(exc).__name__,
                                         details={"embedding_model": args.embedding_model, "initialization": True})
                    failures += 1
            print(f"Vector store initialization failed for {failures} semantic chunks: {type(exc).__name__}")
            return 1 if failures else 0

        result = store.upsert(children, reconcile=False, document_ids=document_ids, batch_size=args.batch_size,
                              stage_parallel=not args.no_stage_parallel, progress_callback=_IndexProgress())
        _publish_postgres_index(state, document_ids, result)
        print(f"Qdrant {args.collection} (batch_size={args.batch_size}): indexed={result['indexed']}, unchanged={result['unchanged']}, "
              f"updated={result['updated']}, skipped={result['skipped']}, failed={result['failed']}, deleted={result['deleted']}")
        for err in result["errors"]:
            print(f"FAILED {err['doc_id']}/{err['chunk_id']} [{err['stage']}]: {err['reason']}")
        remaining = [f for f in state.list_failures() if (selected_doc_ids is None or f["doc_id"] in selected_doc_ids) and f.get("chunk_id") != "__reconcile__"]
        if remaining:
            print(f"{len(remaining)} failure record(s) remain in {state.path}")
        return 1 if result["failed"] or remaining else 0
    except (OSError, ValueError, ImportError, RuntimeError) as exc:
        return report_cli_error(exc, exit_code=1)
    finally:
        checkpoint_store.close()
        state.close()


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data-dir", default="data")
    cli.add_argument("--embedding-model", default="models/bge-m3")
    cli.add_argument("--device", default="cpu", help="cpu or cuda")
    cli.add_argument("--qdrant-url", default=os.getenv("QDRANT_URL", "http://localhost:6333"))
    cli.add_argument("--collection", default="qy_rag_chunks_v1")
    cli.add_argument("--batch-size", type=int, default=32, help="dense/sparse embedding and Qdrant upsert batch size")
    cli.add_argument("--no-stage-parallel", action="store_true", help="disable overlap between encoding and Qdrant batch writes")
    cli.add_argument("--database-url", default=get_database_url(), help="PostgreSQL connection string for chunks and Qdrant sync state")
    cli.add_argument("--doc-id", action="append", default=None, help="limit indexing/reconciliation to this doc_id; may repeat")
    cli.add_argument("--retry-failed", action="store_true", help="retry recorded failed chunks without parsing PDFs")
    cli.add_argument("--full-reindex", action="store_true", help="requeue all current PostgreSQL chunks for this collection")
    add_image_enhancement_arguments(cli)
    args = cli.parse_args(argv)
    try:
        args.image_enhancement_settings = image_enhancement_settings_from_args(args)
    except ValueError as exc:
        cli.error(type(exc).__name__)
    if args.batch_size <= 0:
        cli.error("--batch-size must be positive")
    if not args.database_url:
        cli.error("--database-url is required")
    from qy_rag.storage.index_access import index_access
    with index_access(args.data_dir, args.collection, args.database_url):
        return _index_documents(args, set(args.doc_id) if args.doc_id else None)


if __name__ == "__main__":
    raise SystemExit(main())
