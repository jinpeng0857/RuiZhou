# 工业 RAG 全链路数据流架构图

> 图例：实线 `-->` 为主链路数据传递（格式：`文件:函数() | 数据结构(关键字段)`）；虚线 `-.->` 为外部存储读写、常驻服务调用或本地模式/降级分支；圆柱体 `[()]` 为持久化存储或常驻服务。

## 图 1：工业 RAG 离线入库链路

```mermaid
flowchart TD
    subgraph WIKI["售后工单 → Wiki 支线"]
        W1["工单脱敏与清洗\nscripts/process_work_orders.py"]
        W2["Wiki 只读校验\nscripts/validate_wiki.py"]
        W3["人工修改 Frontmatter\nstatus: unverified → verified"]
    end

    N0["流水线总调度\nscripts/run_pipeline.py"]
    N1["源文档发现\nsrc/qy_rag/ingestion/pdf_discovery.py"]
    N2["多格式解析与路由\nscripts/parse_pdfs.py\nsrc/qy_rag/parsing/router.py"]
    N3["布局清洗与审计\nscripts/clean_layouts.py\nsrc/qy_rag/ingestion/layout_cleaning.py"]
    N4["图片资产落盘与增强\nsrc/qy_rag/ingestion/assets.py\nsrc/qy_rag/ingestion/image_binding.py"]
    N5["父子切块与后清洗\nscripts/build_chunks.py\nsrc/qy_rag/ingestion/chunk_pipeline.py"]
    N6["混合向量化与入库发布\nscripts/index_chunks.py\nsrc/qy_rag/retrieval/qdrant_store.py"]
    N7["活跃文档退役同步\nscripts/sync_active_documents.py"]

    subgraph INFRA_OFF["外部存储与常驻服务（线上主链）"]
        PG_OFF[("PostgreSQL 127.0.0.1:5432\nqy_rag.document_versions / processing_runs\nchunks / chunk_versions / assets\nqdrant_sync / index_publications")]
        QD_OFF[("Qdrant 127.0.0.1:6333\nqy_rag_chunks_v1\ndense + langchain-sparse")]
        MS_OFF[("常驻模型服务 127.0.0.1:8001\nscripts/run_model_server.py\nPOST /embed")]
        CKPT_OFF[("SQLite 断点库\ndata/processed/embedding_checkpoints.sqlite3\nembedding_checkpoints")]
        FS_OFF[("本地数据与资产目录\ndata/source_documents/ · interim/ · cleaned/\ndata/assets/ · processed/")]
    end

    subgraph LOCAL_OFF["本地模式分支（无 PG / 无常驻服务）"]
        SQLITE_OFF[("本地 SQLite 状态库\ndata/processed/ingestion_state.sqlite3\nchunks / failures / index_publications")]
        PSTORE_OFF[("本地父块存储\ndata/parent_store/")]
        BGE_LOCAL["进程内 BGE-M3\nsrc/qy_rag/embedding/bge_m3.py"]
    end

    W1 -- "process_work_orders.py:_export_wiki() | Markdown(wiki_id, models, status=unverified)" --> W2
    W2 -- "validate_wiki.py:validate_wiki_file() | list[str](errors)" --> W3
    W3 -- "markdown_parser.py:is_verified_markdown() | Path(status=verified)" --> N1

    N0 -- "run_pipeline.py:main() | CLI(stage, data_dir, database_url, collection)" --> N1
    N1 -- "pdf_discovery.py:discover_documents() | list[Path](.pdf/.xlsx/.docx/.md)" --> N2
    N2 -- "router.py:PageRouter.parse() | ParseResult(doc_id, parser, layout_path, manifest_path) + DocumentRecord" --> N3
    N3 -- "layout_cleaning.py:clean_layout_record() | DocumentRecord(layout_blocks, tables, figures, applicable_models) + CleaningReport" --> N4
    N4 -- "assets.py:persist_document_assets() | AssetBundle(figure_refs, cell_refs, records, failures)" --> N5
    N5 -- "chunk_pipeline.py:split_documents() | DocumentBundle(parents, children[doc_id, parent_id, chunk_id, image_bindings, source_pdf_sha256, index_generation])" --> N6
    N6 -- "qdrant_store.py:QdrantChunkStore.upsert() | dict(indexed, unchanged, updated, skipped, failed, deleted)" --> N7

    N1 -. "读源文档" .-> FS_OFF
    N2 -. "写 interim/*_layout.json & parser_runs/" .-> FS_OFF
    N2 -. "postgres.py:PostgresIngestionStateStore.start_run()" .-> PG_OFF
    N3 -. "读写 interim/ -> cleaned/" .-> FS_OFF
    N3 -. "postgres.py:PostgresIngestionStateStore.record_artifact()" .-> PG_OFF
    N4 -. "写 data/assets/<doc_id>/ & assets.jsonl" .-> FS_OFF
    N5 -. "写 processed/*_{parents,chunks}.jsonl" .-> FS_OFF
    N5 -. "postgres.py:PostgresIngestionStateStore.save_parent() / save_chunk() / save_assets()" .-> PG_OFF
    N5 -. "本地分支: ingestion_state.py:IngestionStateStore" .-> SQLITE_OFF
    N6 -. "bge_m3.py:_RemoteModelServerEmbeddings.embed_documents()" .-> MS_OFF
    N6 -. "本地分支: bge_m3.py:_LocalSentenceTransformerEmbeddings" .-> BGE_LOCAL
    N6 -. "embedding_checkpoints.py:EmbeddingCheckpointStore.save_many()" .-> CKPT_OFF
    N6 -. "PointStruct(id, vector, payload) -> upsert" .-> QD_OFF
    N6 -. "postgres.py:PostgresIngestionStateStore.publish_indexed_document_version()" .-> PG_OFF
    N6 -. "本地分支: ingestion_state.py:IngestionStateStore.publish_index_scope()" .-> SQLITE_OFF
    N6 -. "本地分支: retriever.py:save_parents()" .-> PSTORE_OFF
    N7 -. "postgres.py:PostgresIngestionStateStore.retire_missing_publications()" .-> PG_OFF
    N7 -. "scripts/cleanup_stale_qdrant_points.py" .-> QD_OFF
```

## 图 2：工业 RAG 在线问答链路

```mermaid
flowchart TD
    Q1["FastAPI 在线入口\nsrc/qy_rag/api/main.py"]
    Q2["多轮问题改写\nsrc/qy_rag/agent/answerer.py"]
    Q3["活动快照与混合召回\nsrc/qy_rag/retrieval/active_releases.py\nsrc/qy_rag/retrieval/retriever.py"]
    Q4["机型匹配、本地重排与加权\nsrc/qy_rag/retrieval/model_matching.py\nsrc/qy_rag/retrieval/reranker.py"]
    Q5["父块元数据与窗口组装\nsrc/qy_rag/retrieval/retriever.py\nsrc/qy_rag/api/main.py"]
    Q6["证据投影与 LLM 生成\nsrc/qy_rag/agent/graph.py\nsrc/qy_rag/agent/answerer.py"]
    Q7["引用与图片后置校验\nsrc/qy_rag/api/presenters.py\nsrc/qy_rag/api/main.py"]
    Q_SEARCH["搜索公开响应\nPOST /search"]
    Q_ANS["问答响应输出\nPOST /answer · /answer/stream"]

    subgraph INFRA_ON["外部存储与常驻服务（线上主链）"]
        PG_ON[("PostgreSQL 127.0.0.1:5432\nqy_rag.index_publications\ndocument_versions / chunk_versions / qdrant_sync")]
        QD_ON[("Qdrant 127.0.0.1:6333\nqy_rag_chunks_v1\nquery_batch_points + scroll")]
        MS_ON[("常驻模型服务 127.0.0.1:8001\nsrc/qy_rag/serving/model_server.py\nPOST /embed · POST /rerank")]
        ASSETS_ON[("本地图片资产目录\ndata/assets/<doc_id>/assets.jsonl\nGET /assets/{asset_path}")]
        LLM_ON[("OpenAI 兼容 LLM API\nQY_RAG_ANSWER_API_URL\nChat Completions")]
    end

    subgraph LOCAL_ON["本地模式与降级分支"]
        SQLITE_ON[("本地 SQLite 快照\ndata/processed/ingestion_state.sqlite3\nindex_publications")]
        PSTORE_ON[("本地父块存储\ndata/parent_store/")]
        LOCAL_M["进程内模型与 MMR 降级\nsrc/qy_rag/embedding/bge_m3.py\nsrc/qy_rag/retrieval/reranker.py"]
    end

    Q1 -- "main.py:answer() / answer_stream() | AnswerRequest(question, top_k, history)" --> Q2
    Q1 -- "main.py:search_endpoint() | EvidenceRequest(question, top_k)" --> Q3
    Q2 -- "answerer.py:OpenAICompatibleAnswerer.rewrite_question() | tuple(effective_question, rewritten_question, rewrite_usage)" --> Q3
    Q3 -- "retriever.py:EvidenceRetriever._candidates() | list[_Candidate](document, score)" --> Q4
    Q4 -- "model_matching.py:apply_model_score_weights() / ensure_multi_model_coverage() | list[_Candidate](document, score)" --> Q5
    Q5 -- "main.py:_assemble_evidence() | EvidenceBundle(evidence_windows, citations, _answer_sources)" --> Q6
    Q5 -- "presenters.py:_public_search_response() | SearchResponse(evidence_windows, citations)" --> Q_SEARCH
    Q6 -- "answerer.py:OpenAICompatibleAnswerer.__call__() / generate_stream() | AnswerDraft(status, answer, citation_numbers)" --> Q7
    Q7 -- "main.py:_build_answer_response() | AnswerResponse(status, answer, citations, images, rewritten_question, token_usage)" --> Q_ANS

    Q2 -. "history 非空 -> rewrite_question()" .-> LLM_ON
    Q3 -. "active_releases.py:load_active_index_scopes()" .-> PG_ON
    Q3 -. "本地分支: ingestion_state.py:read_local_index_scopes()" .-> SQLITE_ON
    Q3 -. "POST /embed (dense_vec)" .-> MS_ON
    Q3 -. "retriever.py:EvidenceRetriever._hybrid_rrf_matches() -> query_batch_points" .-> QD_ON
    Q4 -. "model_matching.py:filter_conflicting_model_candidates() -> POST /rerank" .-> MS_ON
    Q4 -. "本地分支: reranker.py:CrossEncoderReranker / retriever.py:_mmr_select()" .-> LOCAL_M
    Q5 -. "postgres.py:load_retrieval_parents()" .-> PG_ON
    Q5 -. "本地分支: retriever.py:_LocalJsonDocStore.mget()" .-> PSTORE_ON
    Q5 -. "retriever.py:EvidenceRetriever._batch_window_children() -> scroll" .-> QD_ON
    Q5 -. "asset_manifest.py:load_document_assets()" .-> ASSETS_ON
    Q6 -. "graph.py:prepare_answer() 通过 -> Chat Completions" .-> LLM_ON
    Q7 -. "presenters.py:_selected_images() -> AnswerImage(original_url, display_url)" .-> ASSETS_ON
```
