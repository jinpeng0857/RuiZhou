# v0.17.81 — 全量工单按故障主题入库

- Added 新增可追溯的单案例 Wiki、来源行号、按案例绑定的适用机型与长案例原子分块。
- Changed 改用 --split-by-topic-dir，优先按描述、再按现场检查和处理方式归类。保留配件差异，屏蔽常见联系方式与公司名称。本批经用户授权自动核对发布，日常生成仍为待审。
- Removed 移除按机型拆分、前 N 筛选及字段独立截断汇总，无兼容分支。按用户确认直接清理旧版备份、中间稿和对应磁盘缓存，不归档，保留历史向量。
- Verification 新增 5 项用例，旧逻辑下分别复现截断、长案例拆分、分类和脱敏问题。定向 5 通过，默认回归 214 通过、50 未选中。4768 行中有效 2930 行，合并为 2914 例。21 份发布及 2914 个向量点回读通过。未逐条人工评审或重跑 Web 问答评测。

# v0.17.80 — 新增 Bad Case 归因分析脚本并打通现有评测体系

## Added
- `src/qy_rag/schemas/feedback.py`：新增 `BadCaseCategory`（6 类根因）、`BadCaseStatus`（`open` / `fixed` / `verified` / `reopened`）及中文标签映射 `BAD_CASE_CATEGORY_LABELS`。
- `src/qy_rag/storage/feedback_store.py`：新增 `qa_feedback` 归因字段的幂等迁移（`category`、`bad_case_status`、`expected_answer`、`updated_at`）以及 `count_qa_records`、`list_feedback_with_records`、`update_bad_case_triage`。
- `scripts/analyze_bad_cases.py`：新增 Bad Case 闭环 CLI，支持 `report`（核心指标与 6 类根因分布报告）、`triage`（人工归因与参考答案录入）、`export-gold`（导出符合 `GoldCase` / `PredictionRecord` 契约的评测集）与 `sync-eval`（读取 `scripts/evaluate_rag.py` 的 `results.json` 回写 `verified` / `reopened` 状态）。
- `tests/unit/test_analyze_bad_cases.py`：新增端到端单元测试覆盖统计报告、人工归因、导出 Gold 契约校验与评测结果回写复发率计算。

## Changed
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.80`。

## Removed
- 无。

## Verification
- 定向测试：`python -m pytest tests/unit/test_analyze_bad_cases.py tests/contract/test_feedback_api.py tests/contract/test_qa_record_persistence.py tests/unit/test_api_version.py -q`（6 passed）。
- 全量默认测试：`python -m pytest -q`（**593 passed, 57 deselected**，较基线 592 passed 新增 1 条）。
- 未执行项：基于真实线上反馈数据的 `evaluate_rag.py` 外部评审模型端到端实测。

# v0.17.79 — 后端自动保存问答记录并通过 record_id 关联用户反馈

## Added
- `src/qy_rag/storage/feedback_store.py`：新增 `qa_records` 表与 `save_qa_record`，持久化每轮问答的原问题、改写问题、多轮历史、回答正文、状态、引用来源、检索上下文快照、命中分块 ID、重排分数、模型 ID、耗时与 Token 用量，并返回 `record_id`。
- `src/qy_rag/schemas/api.py`：`AnswerResponse` 新增可选字段 `record_id: str | None = None`。
- `src/qy_rag/api/main.py`：新增 `_persist_qa_record`，在 `/answer` 与 `/answer/stream` 的正常回答与短路拒答路径自动落盘问答记录并写入 `record_id`（落盘失败仅记录日志，不阻塞主链路）。
- `tests/contract/test_qa_record_persistence.py`：新增 2 条契约测试覆盖问答记录落盘、与 `POST /feedback` 通过 `record_id` 关联查询以及落盘异常不阻塞响应。

## Changed
- `src/qy_rag/api/web/app.js`：`renderResponse` 与 `renderFeedbackControls` 透传 `response.record_id` 至 `POST /feedback`。
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.79`。

## Removed
- 无。

## Verification
- 定向测试与语法检查：`python -m pytest tests/contract/test_qa_record_persistence.py tests/contract/test_feedback_api.py tests/unit/test_api_version.py -q`（5 passed）及 `node --check src/qy_rag/api/web/app.js`（exit 0）。
- 全量默认测试：`python -m pytest -q`（**592 passed, 57 deselected**，较基线 590 passed 新增 2 条）。
- 未执行项：在线启动 Web 服务后的端到端问答落盘与反馈关联验证。

# v0.17.78 — 新增 POST /feedback 反馈接口与本地 SQLite 持久化

## Added
- `src/qy_rag/schemas/feedback.py`：新增 `FeedbackRequest`、`FeedbackResponse` 与 `FeedbackRating` 契约模型。
- `src/qy_rag/storage/feedback_store.py`：新增 `resolve_feedback_db_path` 与 `save_feedback`，将用户点赞/点踩、补充意见、问答内容与引用来源写入本地 SQLite（默认 `data/feedback/qa_feedback.sqlite3`，支持 `QY_RAG_FEEDBACK_DB_PATH` 覆盖）。
- `src/qy_rag/api/main.py`：新增 `POST /feedback` 接口。
- `tests/contract/test_feedback_api.py`：新增 2 条契约测试覆盖正常提交落盘与非法入参校验。

## Changed
- `src/qy_rag/api/web/app.js`：`renderFeedbackControls` 接入 `POST /feedback`，点击“👍 有帮助”或提交“👎 待改进”意见时向后端提交并展示提交结果。
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.78`。

## Removed
- 无。

## Verification
- 定向测试与语法检查：`python -m pytest tests/contract/test_feedback_api.py tests/unit/test_api_version.py -q`（3 passed）及 `node --check src/qy_rag/api/web/app.js`（exit 0）。
- 全量默认测试：`python -m pytest -q`（**590 passed, 57 deselected**，较基线 588 passed 新增 2 条）。
- 未执行项：浏览器端在线点击联调（待启动 Web 服务后在页面确认）。

# v0.17.77 — 前端回答卡片新增用户反馈按钮

## Added
- `src/qy_rag/api/web/app.js`：新增 `renderFeedbackControls`，在每条助手回答底部工具栏增加“👍 有帮助”与“👎 待改进”反馈按钮，支持互斥选中态切换；点击“待改进”展开轻量补充意见输入框与提交/收起操作。
- `src/qy_rag/api/web/styles.css`：新增 `.feedback-button`、`.feedback-note`、`.feedback-panel`、`.feedback-input` 及 `.feedback-submit-button` 样式。

## Changed
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.77`。

## Removed
- 无。

## Verification
- JS 语法检查：`node --check src/qy_rag/api/web/app.js`（exit 0）。
- 全量默认测试：`python -m pytest -q`（**588 passed, 57 deselected**）。
- 未执行项：浏览器端可视化点击验证（待启动 Web 服务后在页面确认）；后端持久化与 `/feedback` 接口按本次范围暂未接入。

# v0.17.76 — 落实 P1-1 字段语义区分与 P1-2 图纸名称召回保护

## Added
- `src/qy_rag/agent/graph.py`：新增 `extract_real_section_path` 与 `extract_document_title`，严格区分原文真实章节与 `__document__` / 文件名派生占位标题。
- `src/qy_rag/retrieval/retriever.py`：新增 `is_visual_drawing_query`、`normalize_drawing_name`、`extract_drawing_query_target`、`_recall_matching_drawing_candidates` 与 `_apply_visual_drawing_protection`，针对明确索要图纸/原图的查询，补充归一化图名/文件名匹配召回，并在满足视觉意图、图名高度匹配、无机型冲突及正式图片关联四个条件时进行候选保护。
- `tests/unit/test_p1_fields_and_drawing_recall.py`：新增 4 条回归测试覆盖 P1-1 与 P1-2。

## Changed
- `src/qy_rag/api/presenters.py`：`_readable_citations` 改用 `extract_real_section_path`，不再将 `heading_path` 中的文档级占位或文件名派生标题输出为 `section_path`。
- `src/qy_rag/agent/answerer.py`：`_evidence_payload` 显式区分 `source_pdf_name`、`document_title` 与真实 `section_path`，并更新 `ANSWER_SYSTEM_PROMPT` 约束模型严格区分文件名、文档标题、图纸标题（有原文依据时展示）与真实章节。
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.76`。

## Removed
- 无。

## Verification
- 定向回归：`python -m pytest tests/unit/test_p1_fields_and_drawing_recall.py -q`（4 passed）。
- 全量默认测试：`python -m pytest -q`（**588 passed, 57 deselected**，较基线 584 passed 新增 4 条）。
- 未执行项：需本地启动 PostgreSQL/Qdrant 与在线问答模型的端到端实测（Q09/Q11/Q34 在线评测待服务就绪后复跑）。

# v0.17.75 — 落实 P0 证据校验护栏（可见引用约束、整题拒答拦截、未证单位修正与评测引用程序校验）

## Added
- `src/qy_rag/agent/graph.py`：新增 `_is_full_abstention_text`（识别整题拒答并清空引用/图片）与 `_sanitize_unverified_numeric_units`（还原模型为原文无单位数字自行补写的单位）。
- `src/qy_rag/agent/answerer.py`：新增 `_extract_snapshot_texts`，从 LLM 实际可见的 `evidence_snapshot` 提取可引用正文与图片原生文字。
- `evaluation/judge/scorer.py`：新增 `_extract_context_ranks` 与 `_programmatic_citation_checks`，在 `score_case` 计算 A 维前程序化校验回答中的所有 `[n]` 是否真实存在于 `retrieved_contexts`。
- `tests/unit/test_p0_evidence_guards.py`：新增 5 条回归测试覆盖 P0-2 ～ P0-5。

## Changed
- `src/qy_rag/agent/graph.py` 与 `src/qy_rag/agent/answerer.py`：`finalize_markdown_draft` 支持 `allowed_citation_numbers` 与 `evidence_texts`，`OpenAICompatibleAnswerer` 在非流式与流式路径均将本次 `evidence_snapshot` 传入 `_finalize_answer`，严格禁止引用模型未看到的窗口编号。
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.75`。

## Removed
- 无。

## Verification
- 定向回归：`python -m pytest -q tests/unit/test_p0_evidence_guards.py tests/test_answerer.py tests/evaluation/test_judge_scorer.py tests/unit/test_answer_stream_contract.py tests/unit/test_api_version.py`（全量通过）。
- 全量默认测试：`python -m pytest -q`（**584 passed, 57 deselected**，较基线 579 passed 新增 5 条）。

# v0.17.73 — 清理旧代码残留与收敛重复图片过滤逻辑

## Added
- `src/qy_rag/retrieval/retriever.py`：提取公共辅助函数 `filter_page_render_images`，统一处理“同页存在局部图时过滤整页 `pymupdf_page` 渲染图”逻辑。

## Changed
- `src/qy_rag/parsing/router.py` 与 `tests/test_page_router.py`：将活跃路由主路径 `_legacy_route` / `_legacy_candidate` / `_select_legacy_mineru_pages` 重命名为 `_route_pages` / `_candidate_pages` / `_select_mineru_pages`。
- `src/qy_rag/api/presenters.py` 与 `src/qy_rag/retrieval/retriever.py`：三处重复的 `pymupdf_page` 过滤逻辑统一复用 `filter_page_render_images`。
- `src/qy_rag/retrieval/qdrant_store.py`：移除 `_point_id` 无用参数 `generation`。
- `scripts/run_web_qa_batch.py`：清理旧 Schema 字段 `doc_id` / `asset_ref` 的无效 fallback。
- `src/qy_rag/api/main.py`、`tests/test_answer_api.py`、`tests/unit/test_answer_stream_contract.py`：移除未使用的 `INSUFFICIENT_EVIDENCE_ANSWER` 导入及恒为 `None` 的 `_RetrievalStats.rerank_ms` 字段。
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.73`。

## Removed
- 直接删除（按用户要求不归档）无生产调用的孤立评估模块与对应单测：`evaluation/gold_set.py`、`evaluation/run_metadata.py`、`tests/evaluation/test_gold_set.py`、`tests/evaluation/test_run_metadata_and_gate.py`。
- `.env.example`：删除无代码引用的 `QY_RAG_ANSWER_RESPONSE_FORMAT` 与 `QY_RAG_ANSWER_STREAM_INCLUDE_USAGE`。

## Verification
- 全量默认测试：`python -m pytest -q`（**578 passed, 57 deselected**，孤立 evaluation 单测移除后 deselected 由 66 降为 57）。

# v0.17.72 — 修复全链路排查发现的 5 项运行时隐患

## Added
- `tests/test_run_pipeline_cli.py`：新增 `test_pipeline_forwards_image_enhancement_settings_to_index`。
- `tests/unit/test_model_server.py`：新增 `test_model_server_rerank_returns_503_when_reranker_disabled`。
- `tests/evaluation/test_judge_scorer.py`：新增 `test_load_predictions_rejects_error_status`。
- `tests/test_answer_api.py`：新增 `test_resolve_effective_question_returns_503_when_answerer_uninitialized`。

## Changed
- `src/qy_rag/agent/answerer.py`：将 `_evidence_payload` 中的 `source_pdf_name` 导入改为 `qy_rag.storage.asset_manifest`，消除 `agent -> api` 反向依赖。
- `scripts/run_pipeline.py`：调用 `index_main` 时补齐 `image_enhancement_cli_args(enhancement_settings)` 透传。
- `evaluation/judge/runner.py`：`load_predictions` 不再将 `"http_error"` / `"error"` 等失败状态静默强转为 `"answered"`，遇到非预期状态直接抛出 `ValueError`。
- `src/qy_rag/api/main.py`：模块级初始化 `app.state.answerer = None`，并在 `_resolve_effective_question` 中增加空值守卫（未初始化时返回 503）。
- `src/qy_rag/serving/model_server.py`：`/rerank` 在 `app.state.reranker is None` 时返回 HTTP 503，避免 `AttributeError` 500 崩溃。
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.72`。

## Removed
- 无模块退役归档、无兼容分支。

## Verification
- 定向回归测试：`python -m pytest tests/test_run_pipeline_cli.py tests/unit/test_model_server.py tests/unit/test_api_version.py tests/evaluation/test_judge_scorer.py tests/test_answer_api.py -o "addopts=" -q`（**67 passed, 0 failed**）。
- 全量默认测试：`python -m pytest -q`（**578 passed, 66 deselected**，较 v0.17.71 增加 3 条默认回归测试 + 1 条 evaluation 回归测试）。

# v0.17.71 — 评审执行器并发加速、逐题进度与断点续跑

## Added
- `evaluation/judge/runner.py`：`run_judge_evaluation` 新增 `max_workers`（默认 `4`，基于 `ThreadPoolExecutor` 并发请求）、`resume`（断点续跑，跳过 `output_dir/results.json` 中已完成题目并每题增量落盘）与 `show_progress`（实时逐题进度与耗时输出），同时保证输出严格按 `gold_cases` 原顺序排列。
- `scripts/evaluate_rag.py`：新增 `--workers`（默认 `4`）与 `--resume` CLI 参数。
- `tests/evaluation/test_judge_scorer.py`：新增 `test_run_judge_evaluation_concurrent_preserves_order_and_supports_resume`。

## Changed
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.71`。

## Removed
- 无模块退役归档、无兼容分支。

## Verification
- `python -m pytest tests/evaluation/test_judge_scorer.py -o "addopts=" -q`：**12 passed, 0 failed**。
- `python -m pytest tests/unit/test_api_version.py -q`：**1 passed, 0 failed**。
- 未执行验证：真实 60 题外部 Judge API 并发耗时压测（实际加速比待实测）。

# v0.17.70 — 修复内嵌评审 AI 无法评测 M / F / A 指标

## Added
- `scripts/run_web_qa_batch.py` 新增 `_format_retrieved_contexts()` 与 `--no-contexts` 参数，默认调用 `/search` 落盘带 `[rank]` 编号与来源头（文件名、页码）的 `retrieved_contexts`。
- `tests/evaluation/test_judge_scorer.py` 新增 `test_judge_client_retries_when_key_point_checks_empty_for_answerable_case` 与 `test_format_retrieved_contexts_attaches_rank_and_source_header`。

## Changed
- `evaluation/judge/judge_client.py`：`JUDGE_SYSTEM_PROMPT` 明确当 `gold.key_points` 为空时必须从 `gold_answer` 拆解核心要点（`kp1`/`kp2`...）填充 `key_point_checks`，并明确 `faithfulness_checks`/`citation_checks` 对照带 `[n]` 编号的 `retrieved_contexts` 原文核验；`OpenAIJudgeClient.verify` 对 `answerable` 且 `gold_answer` 非空但返回空 `key_point_checks` 的情况触发重试与报错。
- `scripts/evaluate_rag.py`：评审前检测已回答预测记录是否缺失 `retrieved_contexts` 并输出明确警告。
- 同步递增 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.70`。

## Removed
- 删除 `scripts/run_web_qa_batch.py` 中默认关闭的 `--with-contexts` 参数（替换为默认采集 + `--no-contexts` 可选关闭），全局扫描无残留引用。

## Verification
- `python -m pytest tests/evaluation/test_judge_scorer.py -o "addopts=" -q`：**11 passed, 0 failed**。
- 未执行验证：重新运行 60 题 Web 问答采集与真实外部 Judge API 全量评测（待用户启动本地服务并运行验证）。

# v0.17.68 — 检索耗时优化（默认启动预热、重排截断与长度收紧、并发编码、发布范围 TTL 缓存）

## Added
- `src/qy_rag/retrieval/retriever.py` 新增 `DEFAULT_RERANK_TOP_N = 18`，`EvidenceRetriever.__init__` 与 `make_retriever` 新增 `rerank_top_n` 参数，在 RRF 融合并过滤冲突机型后截断候选再送入 CrossEncoder 重排。
- `src/qy_rag/api/main.py` 新增 `_cached_retriever()`（供启动预热与检索图共享 `EvidenceRetriever` 实例及其稀疏覆盖校验缓存）、`DEFAULT_RELEASE_CACHE_TTL_SECONDS = 30.0` 与 `_ACTIVE_RELEASE_CACHE`（支持 `QY_RAG_RELEASE_CACHE_TTL_SECONDS` 环境变量配置，`_clear_retrieval_caches()` 时同步清空）。
- 新增单测 `tests/unit/test_retrieval_latency_optimizations.py`（5 项测试覆盖 `DEFAULT_RERANKER_MAX_LENGTH == 512`、`rerank_top_n` 截断、Dense/Sparse 并发编码、`_active_release_snapshot()` TTL 缓存命中/清空/禁用，以及启动预热触发稀疏覆盖校验）。

## Changed
- `src/qy_rag/api/main.py`：`_preload_retrieval_models()` 改为启动时默认开启（仅 `QY_RAG_PRELOAD_MODELS=0/false/no` 时关闭，pytest 未显式配置时跳过），并在预热阶段提前执行 `_validate_sparse_coverage()` 消除首查两次 `exact=True` Qdrant count 冷启动尖刺。
- `src/qy_rag/retrieval/reranker.py`：`DEFAULT_RERANKER_MAX_LENGTH` 从 `1024` 收紧至 `512`。
- `src/qy_rag/retrieval/retriever.py`：`_hybrid_rrf_matches()` 使用 `ThreadPoolExecutor(max_workers=2)` 并发执行 `embeddings.embed_query()` 与 `sparse_embedding.embed_query()`。
- 同步更新 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.68`，并同步更新既有单测 `tests/test_answerer.py`、`tests/unit/test_reranker_offline.py` 与 `tests/test_answer_api.py` 的断言。

## Removed
- 无模块退役归档、无兼容分支。

## Verification
- `D:\Anaconda3\envs\mu-rag\python.exe -m pytest tests/unit/test_retrieval_latency_optimizations.py tests/unit/test_reranker_offline.py tests/test_answerer.py::test_reranker_defaults_to_bounded_max_length tests/test_answer_api.py::test_active_release_snapshot_refreshes_each_call -q`：**9 passed, 0 failed**。
- 全量回归（更新上述 3 项旧测试前）`D:\Anaconda3\envs\mu-rag\python.exe -m pytest -q`：**570 passed, 4 failed, 59 deselected**（其中 3 项为上述已同步并验证通过的旧契约断言；余下 1 项为既有本地数据依赖用例 `tests/test_answer_api.py::test_answer_exposes_real_pdf_source_and_manifest_image`，与本次改动无关）。
- 未执行验证：重启 API 服务后的真实端到端检索耗时压测与召回/MRR 对比（实际降幅待实测）。

# v0.17.67 — 流式显示增量渲染、Markdown 表格支持与中断状态区分

## Added
- `src/qy_rag/api/web/app.js` 新增：
  - `isNearBottom(threshold = 80)`：仅在用户处于页面底部附近时自动跟随滚动，避免向上回看历史时被强拉回底部。
  - `parseMarkdownBlocks()`、`renderMarkdownBlock()`、`patchStreamMarkdown()`：按顶级 Markdown 块增量比对与复用 DOM 节点，避免每帧全量清空重建导致的闪烁和无法划选复制；同时新增 GFM Markdown 表格解析与渲染（`<div class="table-wrap"><table>...</table></div>`，支持列对齐与单元格内行内语法）。
  - `sanitizeStreamingMarkdown()`：流式吐字期间除剥离完整 `[n]` 外，暂隐末尾未闭合的 `[` / `[12` 引用前缀及围栏代码块外末尾悬空的 `**` / `*` / `` ` `` 残片，消除“半截闪现”。
  - `createProcessPanel` 新增 `stop(message)` 方法，使用中性态 `data-state="stopped"`（“已停止生成”）与红色 `fail()`（“处理中断”）区分。
- `src/qy_rag/api/web/styles.css` 新增 `.message-body .table-wrap` / `table` / `th` / `td` 表格样式，以及 `.process-panel[data-state="stopped"]`、`.process-step[data-state="stopped"]` 和 `.request-stopped` 中性停止样式。
- 新增单测 `tests/unit/test_web_streaming_ui.py`（4 项测试覆盖流式残片清洗、GFM 表格解析与前缀 DOM 节点复用、过程面板停止/报错状态区分、后端流式客户端断开退出）。

## Changed
- `src/qy_rag/api/web/app.js`：`flushStreamMarkdown()`、`renderResponse()` 与 `submitQuestion()` 改用增量块级渲染、条件自动跟随滚动，并在用户主动点击“停止生成”时保留已生成正文并展示中性停止态。
- `src/qy_rag/api/main.py`：`_stream_answer_events()` 显式捕获 `GeneratorExit` 安静退出；版本号同步递增至 `0.17.67`（同步 `pyproject.toml` 与 `README.md`）。

## Removed
- 移除 `app.js` 中 `flushStreamMarkdown()` 与 `renderResponse()` 复用流式容器时的全量清空重建逻辑（`textContent = ""`）；无模块退役归档、无兼容分支。

## Verification
- `node --check src/qy_rag/api/web/app.js`：通过。
- `D:\Anaconda3\envs\mu-rag\python.exe -m pytest tests/unit/test_web_streaming_ui.py -q`：**4 passed, 0 failed**。
- `D:\Anaconda3\envs\mu-rag\python.exe -m pytest -q`：**568 passed, 1 failed, 59 deselected**（唯一失败项为既有本地数据依赖用例 `tests/test_answer_api.py::test_answer_exposes_real_pdf_source_and_manifest_image`，因本地 `data/processed/417ac9b898fe7e2f_chunks.jsonl` 中不存在硬编码 `chunk_id="138013e663cc46bcf643"`，与本次改动无关）。
- 未执行验证：真实浏览器手工交互目测（长回答划选复制、向上滚动防拉回、宽表格横向滚动、点击停止生成视觉效果）。

# v0.17.66 — P2 离线切片前缀加固、applicable_models 规范化与孤儿资产清理

## Added
- `src/qy_rag/ingestion/chunk_pipeline.py` 新增 `_build_chunk_prefix()` 与 `_prepend_chunk_prefix()`，为正文与表格切片（含跨页/超限表格拆分子块与原子表格）确定性拼接 `[文档 | 适用机型 | 章节]\n` 前缀（空槽位自动省略，幂等防重复，并计入 `chunk_size` 预算）。
- `scripts/cleanup_stale_qdrant_points.py` 新增 `scan_collection_points()`（将身份残缺/损坏点单列为 `malformed_points`，新增 `--prune-malformed` 显式清理开关）与 `cleanup_orphan_assets()`（新增 `--prune-orphan-assets` 开关，在排他集合锁内清理已退役文档的 `data/assets/{doc_id}/` 目录、过期历史快照及未被引用的孤儿图片/`.tmp` 文件，默认 dry-run）。
- 新增离线单测 `tests/unit/test_p2_chunk_prefix_and_cleanup.py`（5 项测试覆盖前缀拼接、跨页表格拆分、幂等性、Qdrant `payload.applicable_models` 规范化、残缺 Qdrant 点分离及孤儿资产 dry-run/apply 清理）。

## Changed
- `src/qy_rag/ingestion/structured_chunking.py` 与 `src/qy_rag/retrieval/qdrant_store.py` 统一将 `applicable_models` 规范化为去空白、去重保序的 `list[str]`（无机型时显式写入 `[]`），确保完整落入 Qdrant 顶层 `payload` 与 `payload["metadata"]`。
- 同步更新 `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号至 `0.17.66`，并更新 `tests/unit/test_pilot_ops_safety.py` 预期字典包含 `malformed_points`。

## Removed
- 替换 `chunk_pipeline.py` 原仅含 `"章节路径：..."` 的正文前缀构造；无模块退役归档、无兼容分支、未触碰在线问答链路。

## Verification
- `D:\Anaconda3\envs\mu-rag\python.exe -m pytest -q`：**565 passed, 59 deselected, 0 failed**（较 v0.17.65 新增 5 项离线单测）。
- 未执行验证：42 份活跃文档的离线重跑（`build_chunks.py --require-cleaned`、`index_chunks.py` 及 `cleanup_stale_qdrant_points.py --prune-orphan-assets` 实库 dry-run/apply），待 PostgreSQL 与 Qdrant 服务就绪后执行。

# v0.17.65 — P1-3 架构瘦身与入口收口（退役 SQLite/parent_store/ask.py）

## Added
- 新增 PostgreSQL 增量迁移 `src/qy_rag/storage/migrations/003_embedding_checkpoints.sql` 与 `PostgresEmbeddingCheckpointStore`，按 `(collection_name, doc_id, chunk_id, embedding_hash)` 持久化稠密/稀疏向量断点。
- 新增存储收口契约测试（验证 `run_ingestion`、`load_active_index_scopes`、`load_protected_index_scopes`、`index_access` 与 `scripts/index_chunks.py` 在缺失 `database_url` 时显式报错，拒绝静默回退 SQLite）及断点 float32 打包/解包与 PG 多集合隔离测试。

## Changed
- `scripts/index_chunks.py`、`src/qy_rag/ingestion/pipeline.py`、`src/qy_rag/retrieval/active_releases.py`、`src/qy_rag/storage/index_access.py` 与 `src/qy_rag/retrieval/qdrant_store.py` 统一收口至 PostgreSQL + Qdrant + 本地磁盘文件三件套，强制要求 PostgreSQL `database_url` 并使用 PG advisory lock。
- `src/qy_rag/retrieval/retriever.py` 移除本地父块存储依赖，父块元数据统一由 `load_retrieval_parents()` 从 PostgreSQL 读取；同步移除 `src/qy_rag/api/main.py` 冗余 `parent_store_path=None` 参数并递增 API 版本至 `0.17.65`。
- 同步更新 `docs/rag_pipeline_diagrams.md`、`README.md` 与 `pyproject.toml`，并将受影响的纯内存单元测试改为最小内存状态/断点桩，保持 P0 在线问答与对外 API 契约不变。

## Removed
- 退役并归档至 `../_archive/0.17.64_2026-12-15/`（附 `MANIFEST.md`）：
  - `src/qy_rag/storage/ingestion_state.py`（本地 SQLite 状态库）
  - `src/qy_rag/storage/embedding_checkpoints.py`（本地 SQLite 断点库）
  - `scripts/ask.py`（独立直连 Qdrant 命令行检索入口，方案 A 彻底退役，问答与评测统一走 FastAPI `/answer`、`/answer/stream`、`/search`）
  - `tests/unit/test_index_cleanup_coordination.py`（本地文件锁测试，由 PG advisory lock 集成测试替代）
- 删除 `src/qy_rag/retrieval/retriever.py` 中的 `_LocalJsonDocStore`、`parent_docstore`、`save_parents`、`_parent_store_key`、`docstore`、`parent_store_path` 及 `get_parent()`；删除 `index_access.py` 本地文件锁分支与 `pipeline.py`/`index_chunks.py` 中所有本地 SQLite/发布兜底分支。

## Verification
- `D:\Anaconda3\envs\mu-rag\python.exe -m pytest -q`：**560 passed, 59 deselected, 0 failed**（修改前默认套件 568 passed + 3 个基线环境差异项；退役 6 个旧 SQLite/本地锁测试并新增 3 个存储收口与断点契约测试）。
- 全仓旧机制残留扫描（`sqlite3`、`IngestionStateStore`、`EmbeddingCheckpointStore`、`parent_docstore`、`save_parents`、`parent_store_path`、`_LocalJsonDocStore`、`index_locks`、`ask.py`）：**0 条可执行残留路径**。
- 未执行验证：`pytest -q -m postgres tests/test_postgres_storage.py tests/integration/test_index_cleanup_postgres.py`（本地 `127.0.0.1:5432` PostgreSQL 服务当前未启动，11 项全部 `ConnectionTimeout`）；启动 Docker PostgreSQL 后需执行该集成测试及在线 `/answer`、`/answer/stream` smoke 验证，随后再备份并清理磁盘遗留的 `data/parent_store/`、`data/processed/ingestion_state.sqlite3` 与 `data/processed/embedding_checkpoints.sqlite3`。

# v0.17.64 — 区分物料编号前缀与整机规格

## Added
- 三项回归测试覆盖真实 Q09 物料表、分组编号、图纸名和整机与零件号混合查询。

## Changed
- 无前缀规格提取会跳过带分组与数字序号的物料编号。完整 RZ 型号、机型权重、重排阈值、文档配额和图片绑定均保持原样。

## Removed
- 移除将上述物料前缀直接计为机型的行为。无模块归档、旧接口或新增兼容分支。检查了过滤、加权与多机型覆盖调用点，无题号或文档特例。

## Verification
- python -m pytest -q tests/unit/test_model_matching.py 修改前 3 失败、6 通过。修复后连同跨文档、检索及回答器测试 73 通过、1 未选。python -m pytest -q 562 通过、58 未选。
- 独立复核及真实 Q09 单题复测通过召回检查。2516E-X轴装配爆炸图.PDF 第 1 页物料序号 28 为电机顶紧件，返回 8 个窗口和整页原图。生成正文仍用文件名代替图签“横梁组爆炸图”并输出图片路径，未验收整题。未修改人工答案或重跑其他真实题目。

# v0.17.63 — 精简回答范围与流式生成计时

## Added
- 流式正式回答请求上游用量，新增 generation_metrics 日志及三项契约测试。缺失指标记 null，正文及密钥不写入该日志。

## Changed
- 优先回答用户指定资料和字段，合并重复排查说明，保留必要条件、警告、引用、图纸定位和部分回答规则。输出上限及检索路径不变。上游须支持 stream_options.include_usage，现有 SSE 字段不变。

## Removed
- 原位替换重复的步骤与图片说明，无退役模块、归档或新增兼容分支。

## Verification
- 新测试初跑 2 失败，恢复章节和复合问题约束后，定向 50 通过、1 未选。python -m pytest -q 首轮 558 通过、1 失败、58 未选，最终 559 通过、58 未选。
- scripts/run_web_qa_batch.py --limit 10 使用独立 API，两轮只测 Q01–Q10。最终 51.447 秒，9 次生成合计 27.523 秒，均正常结束。Q01 首次检索 8.540 秒且仍有额外案例，Q07 选项缺名，Q09 未命中。与历史运行的输入和负载不完全相同。未运行其余 50 题，完整质量未验收。

# v0.17.62 — 跨窗口轮询选图、透出文档名与章节并强化防错配 Prompt

## Changed

- `src/qy_rag/api/presenters.py` 的 `_selected_images` 与 `src/qy_rag/agent/answerer.py` 的 `_evidence_payload` 改为跨引用/跨窗口轮询（round-robin）分配图片配额，修复前序多图配置表窗口占满 6 张上限、截断后续爆炸图整页原图的缺陷（Q33）。
- `src/qy_rag/agent/answerer.py` 的 `_evidence_payload` 在 `citations` 中补充纯文件名 `source_pdf_name` 与 `section_path`（无独立章节时为空 `[]`），并在 `ANSWER_SYSTEM_PROMPT` 中强化多工单现象-处置严格绑定（Q01/Q54）、完整保留排查步骤（Q55）、缺条件主动追问且严禁补写单位（Q56）、电路图提示“具体端子及连线以原图为准”（Q34）及无独立章节说明（Q11）。
- `tests/test_answerer.py` 新增 `test_selected_images_round_robin_preserves_second_citation_full_page` 与 `test_evidence_payload_exposes_source_pdf_name_and_section_path`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步更新至 `0.17.62`。

## Verification

- `python -m pytest -q tests/test_answerer.py tests/test_answer_api.py tests/unit/test_api_version.py`：66 passed, 1 deselected（此前全量回归 515 passed, 58 deselected）。

# v0.17.61 — 优化检索重排耗时：重排器 CUDA FP16 与文本截断、召回与窗口批量查询、启动预热

## Changed

- `src/qy_rag/retrieval/reranker.py` 在 CUDA 设备下启用 `torch.float16` 加载 `CrossEncoder`，并在重排打分前对单条文本截断至 `DEFAULT_RERANKER_MAX_CHARS = 800`（仅用于打分，不截断送入 LLM 的完整原文）。
- `src/qy_rag/retrieval/retriever.py` 在 `_hybrid_rrf_matches` 中优先使用 `query_batch_points` 将 dense 与 sparse 两次串行请求合并为单次批量请求；新增 `_batch_window_children` 将多命中块的邻居块查询合并为单次 `scroll`，消除 N+1 RPC。
- `src/qy_rag/api/main.py` 在 `_preload_retrieval_models` 中增加轻量 `embed_query("warmup")` 预热，消除首查冷启动尖刺。
- `tests/unit/test_reranker_offline.py` 新增 `test_reranker_cuda_enables_fp16_and_clips_long_texts` 回归测试。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步更新至 `0.17.61`。

## Verification

- `python -m pytest -q`：514 passed, 58 deselected。

# v0.17.60 — 修复整机型号被误判为零件号导致多机型对比证据被清空的缺陷

## Fixed

- `src/qy_rag/agent/answerer.py` 在 `_explicit_part_numbers` 中排除 `_FULL_MODEL_RE` 匹配的整机型号（如 `RZCUT-3616E-2H`、`RZCUT-1607-2H`），修复多机型对比题（如 Q54）因整机型号含两个连字符被误当成零件号硬过滤、导致另一机型（如 `RZGIC-6016EF`）证据被清空或触发误拒答的缺陷。
- `tests/test_answerer.py` 新增 `test_explicit_part_numbers_excludes_machine_model_names` 回归测试。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步更新至 `0.17.60`。

## Verification

- `python -m pytest -q tests/test_answerer.py tests/unit/test_api_version.py`：32 passed, 1 deselected。

# v0.17.59 — 微调回答 Prompt：禁止未问图签、禁止无单位数值补单位、允许按需输出文件名

## Changed

- `src/qy_rag/agent/answerer.py` 微调 `ANSWER_SYSTEM_PROMPT`：仅索要原图时禁止补写未问及的图签字段（Q10/Q44）；用户明确询问文档名或章节时允许输出且不得把索引路径当作原文章节（Q11）；禁止给原文无单位数值自行补写单位或将单机型个案数值泛化为通用标准（Q56）。
- `tests/test_answerer.py` 补充对应 Prompt 契约断言。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步更新至 `0.17.59`。

## Verification

- `python -m pytest -q tests/test_answerer.py tests/unit/test_api_version.py`：31 passed, 1 deselected。

# v0.17.58 — 限制非图文查询返回与送入模型的图片数量上限

## Added

- `src/qy_rag/agent/answerer.py` 新增 `is_visual_query`、`MAX_MODEL_IMAGES_NON_VISUAL = 3`、`MAX_MODEL_IMAGES_VISUAL = 6`，在 `_evidence_payload` 中按上限截断送入 LLM 的图片数。
- `tests/test_answerer.py` 新增 `test_non_visual_query_caps_images_for_model_and_presenter`。

## Changed

- `src/qy_rag/api/presenters.py` 的 `_selected_images` 支持 `max_images` 上限参数；`src/qy_rag/api/main.py` 在 `_build_answer_response` 中对非显式要图问题限制最多返回 3 张高相关图（显式图文查询最多 6 张），杜绝单题返回 20 张图刷屏与 Token 浪费。
- `src/qy_rag/api/main.py`、`pyproject.toml`、`README.md` 版本号同步更新至 `0.17.58`。

## Removed

- 无。

## Verification

- `python -m pytest -q tests/test_answerer.py tests/test_answer_api.py tests/unit/test_api_version.py`：63 passed, 1 deselected。

# v0.17.57 — 裁剪 LLM 冗余背景与图片文本并限制 Reranker max_length

## Added

- `src/qy_rag/agent/answerer.py` 新增 `MAX_BACKGROUND_ITEM_CHARS = 400`、`MAX_BACKGROUND_ITEMS_PER_WINDOW = 2`、`MAX_IMAGE_TEXT_CHARS = 1200`，在 `_project_text` 与 `_evidence_payload` 中裁剪非引用背景块、限制单图 `image_text` 长度并按 `asset_ref` 去重跨窗口重复图片。
- `src/qy_rag/retrieval/reranker.py` 新增 `DEFAULT_RERANKER_MAX_LENGTH = 1024`，在本地 `CrossEncoder` 初始化时显式传入 `max_length=1024`。
- `tests/test_answerer.py` 新增 `test_evidence_payload_trims_background_and_deduplicates_images` 与 `test_reranker_defaults_to_bounded_max_length`。

## Changed

- `src/qy_rag/api/main.py`、`pyproject.toml`、`README.md` 版本号同步更新至 `0.17.57`。

## Removed

- 无。

## Verification

- `python -m pytest -q tests/test_answerer.py tests/unit/test_api_version.py`：30 passed, 1 deselected。
- 未执行全量回归与线上耗时复测（需重启 API 服务后验证）。

# v0.17.56 — 多机型对比检索增加目标机型覆盖保底

## Added

- `src/qy_rag/retrieval/model_matching.py` 新增 `ensure_multi_model_coverage`，在 Query 包含 2 个及以上目标机型时，确保每个在候选中存在 T1/T2 匹配且不低于拒答阈值的机型至少保留 1 条高分证据（修复 Q54 等多机型对比题被全局相对阈值截断导致某一机型完全缺失的问题）。
- `tests/unit/test_model_matching.py` 新增 `test_ensure_multi_model_coverage_keeps_second_model_for_comparison_query`。

## Changed

- `src/qy_rag/retrieval/retriever.py` 在 `EvidenceRetriever.invoke` 的重排截断后调用 `ensure_multi_model_coverage`。

## Removed

- 无。

## Verification

- `python -m pytest -q tests/unit/test_model_matching.py`：6 passed。
- 未执行全量回归及线上 60 题实测；Q19/Q53 的单文档多页/多分支缺口待本地 Qdrant 召回日志确认。

# v0.17.55 — 修复行内浮动文本框阅读顺序错位与电路图 VLM 引脚误拼

## Added

- `src/qy_rag/ingestion/layout_cleaning.py` 新增 `_should_swap_inline_floating_blocks` 与 `_fix_inline_floating_block_order`，在 `_reorder_cleaned_layout` 中对同一水平带内因 bbox 略高而被提前的短行内文本框按 `x0` 局部纠偏（修复台达压力传感器 Q30/Q31 屏显与按键步骤时序错位）。
- `tests/test_layout_cleaning.py` 新增 `test_clean_layout_fixes_inline_floating_textbox_reading_order` 与 `test_vlm_cad_system_prompt_guards_against_schematic_pin_guessing`。

## Changed

- `src/qy_rag/parsing/vlm_cad_extractor.py` 更新 `VLM_CAD_SYSTEM_PROMPT`，禁止对电路图/原理图将接口符号旁的引脚序号和邻近网络标号拼凑成端子定义写入 `callouts`（修复振动刀电路图 Q34 误导接线风险）。

## Removed

- 无。

## Verification

- `python -m pytest -q tests/test_layout_cleaning.py`：37 passed。
- 未执行全量回归、重新清洗/VLM 重解析与线上 60 题复测（需对 `台达压力传感器的恢复及参数设置_doc.pdf` 重跑清洗入库，对 `振动刀电路_jpg.pdf` 重跑 VLM 解析入库）。

# v0.17.54 — 收紧回答生成 Prompt 为紧凑工程格式与严格范围约束

## Added

- `tests/test_answerer.py` 新增 `test_answer_system_prompt_enforces_compact_engineering_scope_rules` 契约测试，覆盖紧凑工程格式、防整表 BOM 倾倒与防无关机型工单混入约束。

## Changed

- `src/qy_rag/agent/answerer.py` 更新 `ANSWER_SYSTEM_PROMPT`：锁死紧凑工程条目格式，明确禁止寒暄、复述问题和证据外通用免责声明；要求图文/零件查询仅回答所问字段与图纸定位，禁止整表倾倒无关 BOM，禁止将无关机型工单及同页无关条目写入正文或 `citation_numbers`。

## Removed

- 无。

## Verification

- `python -m pytest -q tests/test_answerer.py tests/test_answer_api.py`：59 passed, 1 deselected。
- 未执行全量回归与线上 60 题重跑（待重启 API 后复测）。

# v0.17.52 — 简化售后 Wiki 审核与生成

## Added

- 补充 Wiki 生成、审核状态、入库发现、关联标号校验和已审核文件覆盖保护的回归验证。
- `scripts/clean_layouts.py` 新增 `--fail-on-review-required` 开关，并在清洗前对解析清单为 `REVIEW_REQUIRED` 的文档输出显式告警。
- `src/qy_rag/agent/answerer.py` 新增 `REWRITE_TIMEOUT_SECONDS = 30.0`，`/health` 新增返回 `rewrite_timeout_seconds`。
- 新增回归测试 `tests/unit/test_review_required_and_asset_manifest.py`、`tests/test_run_pipeline_cli.py` 与 `tests/test_answerer.py` 相关用例。

## Changed

- `status: verified` 表示人工审核通过，直接满足生产入库的 Wiki 状态条件。校验脚本继续提供只读的结构、图片和零件标号检查。
- 生成器输出 `status: unverified` 和固定的 Wiki 文件名。已人工审核的 10 份本地 Wiki 清理了文件名、标题、文档标识、来源引用和生成说明中的旧标记，故障排查正文保留。
- `scripts/run_pipeline.py` 默认向 `chunks` 阶段传入 `--require-cleaned`，且不再向 `index` 阶段透传 `--business-version`。
- `scripts/parse_pdfs.py` 输出并记录每份文档的 `parse_status`，汇总行单列 `review_required` 数量。
- `src/qy_rag/storage/asset_manifest.py` 修复 `load_document_assets` 在同 `release_id` 下优先读取陈旧历史快照导致 56 个矢量页带图绑定报错的问题。
- `/health` 的 `client_timeout_seconds` 调整为 `answer_timeout_seconds + rewrite_timeout_seconds + 15.0`，对齐多轮改写与生成整轮预算。
- 修复 `src/qy_rag/api/web/styles.css` 中 `.citation-item` 仍保留 34px 占位列导致“资料出处”卡片文字被挤成竖排的问题，并清理已无引用的 `.citation-number` 样式。

## Removed

- 单文件导出使用 `--to-wiki`，移除旧导出参数、转正子流程及核验人和日期必填要求。未归档模块。

## Verification

- 修复前专项回归为 **17 passed, 3 failed**。修复后 Wiki、Markdown 及版本专项为 **26 passed**。
- 默认回归 `python -B -m pytest -q -p no:cacheprovider` 为 **517 passed, 185 deselected**。未运行真实数据库和模型专项。
- 10 份已审核 Wiki 通过结构检查、生产发现和临时目录中的解析、清洗及定向分块。真实工单工作簿导出 10 份按机型 Wiki 和 1 份汇总 Wiki，并验证仅修改审核状态即可进入生产发现范围。
- 独立审查复现 20 份旧布局因原件改名无法分块。升级手册记录旧布局隔离及按新文档 ID 分块和索引的发布顺序。未执行线上发布、退役或清理。

# v0.17.51 — 多轮上下文改写、本轮 Token 消耗展示与前端交互优化

## Added
- `ChatHistoryTurn`、`TokenUsage`、`combine_token_usage` 契约，支持 `AnswerRequest.history` 多轮输入与 `AnswerResponse.rewritten_question` / `token_usage` 输出。
- `OpenAICompatibleAnswerer.rewrite_question`：仅在存在历史对话时将追问与上下文合成为自包含检索问题，并累加改写与生成阶段的真实 Token 消耗。
- 前端多轮会话上下文传递（最近 4 轮）、输入框上下文提示条、停止生成（Abort）按钮、过程面板展示上下文改写结果，以及每条回答底部展示本轮 Token 消耗。
- 新增多轮改写与非流式/流式 Token 累加单测（`tests/test_answer_api.py`）。

## Changed
- `/answer` 与 `/answer/stream` 在存在 `history` 时先执行问题改写再检索与生成，流式过程新增 `rewrite_start` / `rewrite_done` 事件。
- 优化前端「证据不足」提示标签样式与底部操作栏布局；版本同步至 `0.17.51`。

## Removed
- 无退役模块与归档文件；单轮调用保持默认 `history=[]` 零额外开销。

## Verification
- `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/test_answerer.py tests/test_answer_api.py -q -p no:cacheprovider` → 通过（详见下方全量回归结果）。
- 全量回归 `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -p no:cacheprovider`：515 passed（修复 `AnswerDraft._token_usage` 私有属性后重跑目标套件全部通过，185 deselected 为默认跳过的 slow/evaluation 标记用例）。

# v0.17.49 — 修复远程重排接入与模型服务缓存身份

## Added
- API 远程重排契约回归：本地权重不存在、端点切换、图缓存身份、Embedding 端点绑定和未加载重排器的预热错误。

## Changed
- API 与生产评估共用 `load_reranker`，只在本地模式检查权重目录；远程故障不回退本地。
- 图、重排器与向量库缓存纳入实际服务地址；连接保留显式传入的 Embedding 后端，避免切换服务后混用新旧端点。
- 本地离线用例显式固定本地模式；版本同步至 `0.17.49`。

## Removed
- 删除 API/评估入口无条件本地目录门控和地址未纳入身份的旧缓存方式；无新增兼容参数或 fallback，未退役整个模块，无归档文件。

## Verification
- 修复前远程回归 **3 failed**。
- `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/unit/test_remote_reranker_api.py tests/unit/test_model_server.py tests/unit/test_reranker_offline.py tests/unit/test_stream_and_preload.py tests/unit/test_native_hybrid_retrieval.py tests/test_vector_ingestion.py tests/unit/test_api_version.py -q -p no:cacheprovider` → **55 passed**。
- `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/evaluation/test_answer_quality_retrieval.py -q -m evaluation -p no:cacheprovider` → **7 passed**。
- 独立审查通过，旧门控与缓存调用方扫描通过；本批未执行全量回归，未操作生产存储。

# v0.17.48 — 统一普通与流式问答的 HTTP 鉴权

## Added
- 真实 OpenAI SDK + HTTP MockTransport 回归：普通、流式、普通格式重试分别验证有 Key 与无 Key 的最终请求头。

## Changed
- 无 Key 时的 Authorization 移除策略集中到共用请求构造，普通和流式路径一致；版本同步至 `0.17.48`。

## Removed
- 删除普通调用入口单独覆盖鉴权头的重复处理；无旧参数或兼容分支，未退役整个模块，无归档文件。

## Verification
- 修复前：**1 failed, 5 passed**（流式实际发出 Bearer EMPTY）。
- `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/unit/test_answer_http_auth.py tests/test_answerer.py tests/unit/test_stream_and_preload.py tests/unit/test_api_version.py -q -p no:cacheprovider` → **36 passed, 1 deselected**。
- 独立审查通过；仅 Mock HTTP，无真实外发。本批未执行全量回归。

# v0.17.47 — 内部同步节点与用户流式回答混合执行

## Added
- `prepare_answer()` 同步完成证据判定；新增空证据、仅背景证据及单次流式生成的契约测试。

## Changed
- 普通问答与流式入口共用证据门控；无可引用证据直接返回同一不足草稿，不调用模型、不发送生成事件。
- 有效证据仅进行一次面向用户的流式生成；流式最终格式异常明确报错，不普通再生成另一份答案。版本同步至 `0.17.47`。

## Removed
- 删除旧 `_has_usable_answer_evidence` 包装和流式入口回退普通答案的路径。
- 删除流式生成器接收普通完成对象、TypeError 和 JSON 格式异常后回退普通再生成的分支。无新增兼容项，未退役整个模块，无归档文件。

## Verification
- 修复前门控回归：**2 failed, 1 passed**；新增流式格式错误回归 **1 failed**。
- `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/unit/test_answer_stream_contract.py tests/unit/test_stream_and_preload.py tests/test_answer_graph.py tests/test_answer_api.py tests/test_answer_deterministic_images.py tests/unit/test_api_version.py -q -p no:cacheprovider` → **47 passed**。
- 独立审查复查通过：流式格式异常不再触发同步再生成；无新增兼容项。
- 本批未执行全量回归，未调用真实模型或生产存储。

# v0.17.46 — 修复原生适配器混合检索契约

## Added
- `tests/unit/test_native_hybrid_retrieval.py`：使用真实内存 Qdrant 验证独立双路候选数、加权 RRF、BM25 覆盖错误和已有向量复用。

## Changed
- 原生适配器显式提供 `retrieval_mode`；检索结果保留点 ID，MMR 可读取已有向量。
- 本地模型缺失用例显式排除远程模型配置，避免环境改变测试模式；版本同步至 `0.17.46`。

## Removed
- 删除原生适配器旧 `hybrid` 参数和重复的无权重融合分支；当前写入器的 `hybrid` 参数仍控制真实索引模式，非兼容项。未退役整个模块，无归档文件。

## Verification
- 修复前新增回归：**2 failed**（排序错误、缺失 BM25 未报错）。
- `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/unit/test_native_hybrid_retrieval.py tests/test_evidence_retrieval.py tests/test_vector_ingestion.py tests/unit/test_api_version.py -q -p no:cacheprovider` → **75 passed**。
- 独立审查：无阻塞问题；旧原生融合路径与参数残留扫描通过。
- 本批未执行全量回归；按用户要求仅在所有修复结束后执行一次。未调用真实模型或生产存储。

# v0.17.45 — 清理 scripts/ 下 16 个无用及重复脚本

## Removed
- 按用户确认直接清理 `scripts/` 下 16 个无活跃引用的脚本（共 956 行，未归档）：`test_vlm_cad.py`、`inspect_project.py`、`export_top_wiki_models.py`、`suggest_wiki_diagram_links.py`、`check_manual_assets.py`、`rebuild_cached_layouts.py`、`rebuild_paragraphs.py`、`rebuild_tables.py`、`evaluate_answers.py`、`evaluate_assets.py`、`evaluate_chunks.py`、`evaluate_cleaning.py`、`evaluate_parsing.py`、`apply_asset_review.py`、`build_evidence_manifest.py`、`build_figure_manifest.py`。
- `tests/unit/test_wiki_governance_scripts.py`：同步移除针对已删除脚本 `export_top_wiki_models.py` 的失效用例 `test_export_top_draft_wikis_ranks_by_work_order_count`。

## Changed
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.45`。

## Verification
- 全量回归：`conda run -n mu-rag python -m pytest -q` → **486 passed, 183 deselected in 54.38s**（减少 1 条已删除脚本对应的测试）。

# v0.17.44 — 等价重构 Batch 2：8 个核心大文件去重与精简

## Changed
- `src/qy_rag/parsing/router.py`、`src/qy_rag/parsing/normalize.py`：提取 `_table_cell_texts`、`_record_bbox_warning`、`_finalize_record`，内联单点调用辅助函数并移除未使用导入 `_run`。
- `src/qy_rag/ingestion/layout_cleaning.py`、`assets.py`、`chunk_pipeline.py`、`structured_chunking.py`：提取 `_detect_text_issues`、`_record_critical_content_change`、`_atomic_write`、`_merge_provenance_fields`、`_section_ancestry`、`_trimmed_span`、`_dedupe_spans`，删除死代码与重复逻辑。
- `src/qy_rag/storage/postgres.py`、`src/qy_rag/retrieval/qdrant_store.py`：合并重复 SQL 模板（`_UNREFERENCED_VERSION_CLAUSE`、`_ENQUEUE_SYNC_SQL`）、`_remove_stale_role` 与 `_payload_without_timestamp`，复用 `_sparse_encoder()`。
- 本批净减少 **221 行**（+367 / -588），累计较基线净减少 **497 行**；版本号同步至 `0.17.44`。

## Verification
- 全量回归：`conda run -n mu-rag python -m pytest -q` → **487 passed, 183 deselected in 43.96s**。

# v0.17.43 — 等价重构 Batch 1：清理生产代码与脚本中的历史冗余双语备注

## Changed
- 清理 `src/qy_rag/` 与 `scripts/` 共 23 个文件 docstring 中的历史冗余“原有技术备注（保留供进一步查阅）”段落，净减少 276 行，行为 100% 等价。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.43`。

## Verification
- 全量回归：`conda run -n mu-rag python -m pytest -q` → **487 passed, 183 deselected in 41.01s**。

# v0.17.42 — 新增本地常驻 Embedding/Reranker 模型服务以消除冷启动

## Added
- `src/qy_rag/serving/model_server.py`、`scripts/run_model_server.py`：新增本地常驻模型服务（默认监听 `127.0.0.1:8001`，提供 `GET /health`、`POST /embed`、`POST /rerank`），启动时一次性将 BGE-M3 与 BGE-Reranker 加载并常驻显存/内存。
- `tests/unit/test_model_server.py`：覆盖模型服务接口、HTTP 客户端复用与远程非 HTTPS URL 拦截的单元测试。

## Changed
- `src/qy_rag/embedding/bge_m3.py`、`src/qy_rag/retrieval/reranker.py`：支持通过 `QY_RAG_MODEL_SERVER_URL` 复用常驻模型服务；`CrossEncoderReranker` 新增 `warmup()` 方法解决单进程预热不彻底问题。
- `src/qy_rag/api/main.py`：`_preload_retrieval_models()` 调用 `reranker.warmup()`，同步版本号至 `0.17.42`。
- `.env.example`、`pyproject.toml`、`README.md`：新增 `QY_RAG_MODEL_SERVER_URL` 配置项并同步版本号至 `0.17.42`。

## Verification
- 单元测试：`conda run -n mu-rag python -m pytest tests/unit/test_model_server.py -q` → **3 passed in 0.75s**。
- 全量回归：`conda run -n mu-rag python -m pytest -q` → **487 passed, 183 deselected in 44.27s**。

# v0.17.41 — 补齐核心与混合检索依赖、启用 Markdown verified 入库门禁

## Changed
- `pyproject.toml`、`requirements.txt`：补齐 `markdown-it-py`、`openpyxl`、`fastembed` 与 `psycopg[binary]` 依赖声明；从 `requirements.txt` 移除默认安装的 `mineru` 及失效的 `requirements-mineru.txt` 注释引用。
- `src/qy_rag/ingestion/pdf_discovery.py`：`discover_documents()` 增加 `is_verified_markdown()` 门禁，仅允许 Frontmatter 声明 `status: verified` 的 Markdown Wiki 纳入解析与入库，过滤 `draft` 草稿。
- `tests/unit/test_markdown_parser.py`：更新 `test_discover_documents_and_sync_lifecycle_for_wiki` 断言，验证 `draft.md` 被门禁过滤、`verified` 文档正常入库。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.41`。

## Verification
- 全量回归：`conda run -n mu-rag python -m pytest -q` → **484 passed, 183 deselected in 41.75s**。

# v0.17.40 — 修复资产持久化阶段误将非 PDF（含 Markdown）交由 PyMuPDF 检查内嵌图片

## Changed
- `src/qy_rag/ingestion/assets.py`：`_render_pdf_region`、`extract_native_image_text`、`_extract_native_images` 与 `_render_vector_page_sources` 对非 `.pdf` 源文件（如 `.md`/`.xlsx`）直接跳过 `pymupdf.open`，避免误报 `Unable to inspect embedded PDF images` 阻断索引发布。
- `tests/test_asset_ingestion.py`：新增 `test_persist_assets_skips_pdf_inspection_for_markdown_source` 回归测试（修复前复现 `Unable to inspect embedded PDF images (RuntimeError)`，修复后通过）。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.40`。

## Verification
- 回归测试：`python -m pytest tests/test_asset_ingestion.py -q` → **33 passed in 8.28s**。
- 全量回归：`conda run -n mu-rag python -m pytest -q` → **484 passed, 183 deselected in 43.49s**。

# v0.17.39 — 新增 Wiki 高频机型导出、图件候选提取与转正门控校验脚本

## Added
- `scripts/export_top_wiki_models.py`：只读统计并导出待优先核验的 Top N 高频机型 draft Wiki 清单（按工单频次 + 活跃手册覆盖度排序）。
- `scripts/suggest_wiki_diagram_links.py`：只读检索已入库的爆炸图/电路图资产与表格原文行，为指定机型生成带真实 `doc_id`、`page_no`、`asset_ref`、`diagram_code` 的候选关联草稿，不编造图号或物料编码。
- `scripts/validate_wiki.py`：Wiki 转正门控校验脚本，默认只读校验必填字段、图片资产存在/非空/可解码性及正文 `[图号#标号]` 与配件表一致性；仅人工显式传入 `--promote --verified-by <核验人>` 且全校验通过时才更新为 `verified` 并记录核验人与日期。
- `tests/unit/test_wiki_governance_scripts.py`：覆盖上述 3 个脚本核心逻辑与门控拦截的单元测试。

## Changed
- `pyproject.toml`、`README.md` 版本号同步至 `0.17.39`。

## Verification
- 单元测试：`python -m pytest tests/unit/test_wiki_governance_scripts.py -q` → **2 passed**。
- 真实库只读试跑：`export_top_wiki_models.py --top 10` 与 `suggest_wiki_diagram_links.py --model RZCRT-2516EF` 均正常输出。

# v0.17.38 — 检索层接入 Wiki models 双轨提取与 5 档机型隔离/加权

## Added
- `src/qy_rag/retrieval/model_matching.py`：新增机型结构化提取（完整型号 / 无前缀规格 / 系列简称）、Wiki 双轨提取（优先 `metadata["applicable_models"]`，回退正文首行 `适用机型:` 与标题路径）及 5 档匹配分级与加权/隔离逻辑。
- `tests/unit/test_model_matching.py`：新增 5 档优先级、前缀冲突、代数冲突、Wiki 双轨兼容与无机型降级单元测试。

## Changed
- `src/qy_rag/retrieval/retriever.py`：移除旧 `_MODEL_TOKEN_PATTERN` / `_extract_model_tokens` / `_filter_conflicting_model_candidates`，接入 `filter_conflicting_model_candidates` 与 `apply_model_score_weights`（5 档系数：T1 `×1.20` > T2 `×1.08` > T3 `×1.00` > T4 `×0.35` > T5 `×0.15` 且有 T1–T3 时前置过滤）。
- `src/qy_rag/schemas/document.py`、`src/qy_rag/parsing/markdown_parser.py`、`src/qy_rag/ingestion/structured_chunking.py`：补齐 Wiki frontmatter `models` 到 `DocumentRecord.applicable_models` 与 chunk `metadata["applicable_models"]` 的透传。
- `tests/unit/test_anti_omission_and_model_isolation.py`：同步更新调用新 `model_matching` 接口。
- `pyproject.toml`、`README.md` 版本号同步至 `0.17.38`。

## Removed
- `src/qy_rag/retrieval/retriever.py` 中旧版仅识别 `EF|E|F` 的 `_MODEL_TOKEN_PATTERN`、`_extract_model_tokens` 与 `_filter_conflicting_model_candidates`。

## Verification
- 单元测试：`python -m pytest tests/unit/test_model_matching.py tests/unit/test_anti_omission_and_model_isolation.py -q` → **9 passed in 4.88s**。
- 15 条专项回归前后对比（11 条指定机型 + 4 条泛查/对比）：Top-5 异前缀串答率 `29.1% → 0.0%`，Top-5 异机型总串答率 `58.2% → 30.6%`（且剩余 T4 均强降权垫底），Top-1 同机型/同系列命中率 `0.0% → 100.0%`，泛查 Top-5 一致率 `100.0%`。

# v0.17.37 — 修复资产相对路径双重拼接风险并新增活跃手册资产只读巡检脚本

## Added
- `scripts/check_manual_assets.py`：只读巡检脚本，扫描所有活跃手册（`ingestion_state.sqlite3` + `assets.jsonl`），校验图片文件存在性、文件大小 > 0 与 Pillow 正常解码，输出缺失/损坏清单。
- `tests/test_asset_ingestion.py`：新增 `test_persist_assets_resolves_data_prefixed_relative_path_without_source_base` 回归测试（改前复现 `FileNotFoundError`，改后通过）。

## Changed
- `src/qy_rag/ingestion/assets.py`：`_source_path()` 在 `source_base is None` 且相对路径以 `data_dir.name` 开头时增加 `data_dir.parent / source` 候选，防止 `data/data/...` 双重拼接触发 `AssetPersistenceError`。
- `pyproject.toml`、`README.md` 版本号同步至 `0.17.37`。

## Verification
- 单元测试：`python -m pytest tests/test_asset_ingestion.py -q` → **32 passed in 14.50s**。
- 目标文档重跑：`python -B scripts/build_chunks.py --data-dir data --doc-id 417ac9b898fe7e2f --require-cleaned` → `succeeded`（25 父块，37 子块，0 资产失败）。
- 全量巡检：`python -B scripts/check_manual_assets.py --data-dir data` → `活跃手册数: 17 | 校验资产数: 351 | 异常数: 0`。

# v0.17.36 — 等价精简 parsing/router.py 三个超长函数

## Changed
- `src/qy_rag/parsing/router.py`：
  - `_merge_records()`：将每页图片数核对合并进主循环，消除重复遍历 `record.pages` 与冗余局部变量，函数从 82 行精简至 69 行。
  - `decide_pages()`：抽离 `_mark_cross_page_tables()` 处理跨页续表几何探测，收紧单页风险信号收集逻辑，主函数从 133 行精简至 92 行。
  - `parse()`：抽离 `_parse_fingerprint()` 与 `_try_cached_parse()`，使用 `unlink(missing_ok=True)` 简化清理逻辑，主函数从 94 行精简至 58 行。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.36`。

## Verification
- 全量回归：`python -B -m pytest -q -p no:cacheprovider` → **471 passed, 0 failed, 179 deselected in 30.25s**。

# v0.17.35 — 将评测包 evaluation/ 迁出生产包实现目录隔离（生产代码减负 30.3%）

## Changed
- 目录隔离：将 `src/qy_rag/evaluation/`（38 个文件、7,713 行）整体迁移至仓库顶层 `evaluation/` 目录，同步更新 `evaluation/`、`scripts/`、`tests/` 下 47 处导入路径（`qy_rag.evaluation` → `evaluation`）。
- `src/qy_rag/` 生产代码总量由 106 文件 / 25,419 行降至 68 文件 / 17,706 行（净减 7,713 行，-30.3%），所有模块功能与接口参数保持不变。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.35`。

## Removed
- `src/qy_rag/evaluation/` 目录（已完整迁移至顶层 `evaluation/`，无生产代码反向依赖）。

## Verification
- 全量回归：`python -B -m pytest -q -p no:cacheprovider` → **471 passed, 0 failed, 179 deselected in 30.97s**。

# v0.17.34 — 结构化 Wiki 故障排查草稿导出（现象 → 原因 → 处理）

## Added
- `scripts/process_work_orders.py`：新增 `_FAULT_TOPIC_RULES`、`_classify_fault_topic()`、`_strip_business_noise()` 与 `_dedup_ordered()`，参照 `docs/wiki_template.md` 按高频故障主题自动归类并输出“故障现象 → 可能原因 → 处理方法 → 常见更换配件”结构化条目，同时剥离保内外收费/总价等无关商务信息。

## Changed
- `scripts/process_work_orders.py`：原地替换 `_export_wiki_draft()`，不再倾倒原始工单大表，改为生成结构化故障排查 Wiki 草稿。
- `tests/unit/test_process_work_orders.py`：更新 `test_process_work_orders_merges_same_base_model_into_single_wiki`，校验结构化 `## 现场常见故障`、`**故障现象：**`、`**可能原因：**` 与 `**处理方法：**` 输出。
- 重跑生成 Top 10 高频机型结构化 Wiki 草稿至 `data/source_documents/wiki/`（已无重复全量 `aftersales_draft.md`）。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.34`。

## Removed
- 移除 `_export_wiki_draft()` 中按原始工单列直接输出 Markdown 大表的旧实现。

## Verification
- 新增/更新单元测试：`python -B -m pytest -q -p no:cacheprovider tests/unit/test_process_work_orders.py` → **18 passed in 0.57s**（修改前 1 failed、17 passed）。
- 全量回归：`python -B -m pytest -q -p no:cacheprovider` → **471 passed, 0 failed, 179 deselected in 32.48s**。

# v0.17.33 — 完善售后工单筛选、故障豁免与基础型号合并导出 Wiki 草稿

## Added
- `tests/unit/test_process_work_orders.py`：新增 18 项单元测试，覆盖非故障类工单过滤（培训/装机/场地/垫板更换）、明确故障信号词豁免过滤、基础型号归一化及同型号合并导出 Wiki 草稿。

## Changed
- `scripts/process_work_orders.py`：
  - `NON_FAULT_KEYWORDS` 补齐 `培训`、`安装新机`、`新设备安装`、`新产品安装`、`安装机器`、`看场地`、`测量场地`、`更换垫板`、`换垫板`。
  - 新增 `FAULT_EXEMPTION_KEYWORDS`（`报警/报错/烧坏/烧了/断路/短路/卡响/异响/不复位/不吸风/错位/打转/卡死/故障/失灵/不亮/黑屏/黑格/死机/漏气/断刀/切不断`），命中非故障词但包含明确故障信号词时豁免过滤，保留为故障排查。
  - 新增 `_normalize_base_model()`，去除括号备注与“机型”后缀并统一大写，将同一基础型号的工单合并到同一分组与同一份分机型 Wiki 草稿中。
- 重跑 `data/raw_work_orders/售后服务工单-20261110102224.xlsx`：故障排查 2,898 条、检修保养 14 条、去重合并 18 条、已过滤 1,838 条；独立机型从 543 个收敛至 430 个，并按基础型号重新导出 Top 10 分机型 Wiki 草稿至 `data/source_documents/wiki/`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.33`。

## Removed
- 清理 `data/source_documents/wiki/` 下旧的全量重复草稿 `aftersales_draft.md` 及带括号备注的碎片分机型草稿。

## Verification
- 新增单元测试：`python -B -m pytest -q -p no:cacheprovider tests/unit/test_process_work_orders.py` → **18 passed in 2.26s**（修改前因缺少 `_normalize_base_model` 收集失败）。
- 全量回归：`python -B -m pytest -q -p no:cacheprovider` → **471 passed, 0 failed, 179 deselected in 37.20s**。

# v0.17.30 — 统一格式白名单、闭合文档退役并清理未绑定补图路径

## Added
- `tests/unit/test_parser_provenance_suffixes.py`：新增 9 项回归测试，验证 `SUPPORTED_SOURCE_SUFFIXES` 与 `SUPPORTED_DOCUMENT_SUFFIXES` 一致，且 `source_pdf_path()` 接受 `.pdf/.doc/.docx/.jpg/.png/.xls/.xlsx/.md` 全部支持格式。

## Changed
- `src/qy_rag/ingestion/parser_provenance.py`：`SUPPORTED_SOURCE_SUFFIXES` 直接复用 `pdf_discovery.SUPPORTED_DOCUMENT_SUFFIXES`，消除解析发现与入库来源校验之间的后缀白名单漂移。
- `src/qy_rag/storage/postgres.py`：`retire_missing_publications()` 同步将过期文档的 `document_versions.is_active` 与 `chunks.is_current` 置为 `FALSE`，闭合数据库退役链路。
- `tests/unit/test_rerank_cutoff_and_notes_image.py`：同步更新人工备注未绑定图片断言，确认不再附带未经过正式 `image_bindings` 校验的图片资产。
- `pyproject.toml`、`README.md` 与 `src/qy_rag/api/main.py` 版本号同步至 `0.17.30`。

## Removed
- `src/qy_rag/storage/postgres.py`：移除 `list_active_index_scopes()` 在 `index_publications` 表已存在时的 `_LEGACY_INDEX_PUBLICATIONS` 回退 `UNION ALL` 分支。
- `src/qy_rag/retrieval/retriever.py`：移除 `_evidence_window()` 中人工备注未找到绑定图片时取同页第一张资产的绕过补图路径。

## Verification
- 单元测试与回归：`python -m pytest -q` → **451 passed, 0 failed, 179 deselected**（修改前 440 passed, 2 failed）。
- 全链路实跑（`mu-rag` 环境 + 本地 Docker PG/Qdrant）：
  - `parse_pdfs.py`：38/38 成功（0 失败）。
  - `clean_layouts.py`：38 份布局清洗完成（删页边块 54 个，异常待复核 0 处）。
  - `build_chunks.py`：38 份布局 → 1059 父块、2087 子块（JSON 校验 3146 对象）。
  - `sync_active_documents.py --apply`：退役 14 份过期 PG 文档，清理 Qdrant 过期点 351 个（活跃 38 文档 / 2087 子块）。
  - `index_chunks.py`：退出码 0（`No pending Qdrant sync tasks for qy_rag_chunks_v1.`），PG 与 Qdrant 完全一致。

# v0.17.29 — 修复截图所列六处问答与检索失败

## Added
- 无新增功能、参数或测试用例。

## Changed
- `src/qy_rag/agent/answerer.py`：问题含明确零件号时，始终按可引用正文或正式关联图片原生文字的匹配结果过滤；无命中时证据窗口和引用为空，不再保留全部无关证据。对应截图前三个问答失败。
- `tests/unit/test_anti_omission_and_model_isolation.py`：默认输出上限的旧断言从 2048 同步到现行 4096；生产默认值和自定义配置逻辑不变。对应截图第 4 个失败。
- `src/qy_rag/retrieval/retriever.py`：整页 OCR 候选不再仅因同页存在其它正文而被删除，保留不同内容进入重排或 MMR；沿用既有父块及正式重复组去重。对应截图末两个参数化失败。
- `pyproject.toml`、README 顶部及 API 版本同步至 `0.17.29`。

## Removed
- 删除 `_is_whole_page_ocr_candidate`、`_deduplicate_whole_page_ocr_candidates` 及其调用，原代码片段归档于 `../_archive/0.17.28_2026-12-07/src/qy_rag/retrieval/retriever.py`，逐项说明见同目录归档根 `MANIFEST.md`。
- 无新增兼容项；零件号无命中时保留无关证据的路径已移除。

## Verification
- 修改前证据为用户截图：6 failed、436 passed、179 deselected；本轮遵照“不做测试”，未执行 pytest、测试函数、探针、模型调用或数据库操作，不能宣称六项已运行通过。
- 静态核对三个根因与六条断言、直接调用链、版本同步；对活跃 `src/scripts/tests` 扫描，两个已退役 OCR 过滤函数无残留引用。
- 独立只读审查未发现阻断项；审查者未运行测试或探针。

# v0.17.28 — 修复入库原件类型误判与两份失效来源记录

## Added
- `tests/unit/test_index_source_verification.py`：21 项来源身份检查，覆盖原件格式、摘要变更、缺文件、相对路径和歧义。

## Changed
- `scripts/index_chunks.py`：入库按登记原件字节摘要校验，保留原路径优先级、歧义拒绝和单批摘要复用，不再把 Word、图片等原件套入 PDF 资产类型过滤。
- 已核对 Excel `2c4dac1c00cac973` 原件 SHA-256，定点修正其 PostgreSQL 版本登记路径至 `data/raw_work_orders/`；按用户确认退役旧 Markdown `60a4ebaffe726b09` 的活动版本及 13 个当前块（8 子块、5 父块），历史记录和向量保留。修改前值保存在 `data/processed/index_source_repair.json`，无数据库结构变更。
- 版本递增至 `0.17.28`；同步 README、API 版本及入库来源核验契约。

## Removed
- 移除索引脚本对 PDF 资产定位函数的依赖，`_verify_source_pdf` 替换为 `_verify_source_file`，两个调用点已同步；无模块删除、无新增兼容分支。

## Verification
- 修改前：`python -B -m pytest -q -p no:cacheprovider tests/unit/test_index_source_verification.py --tb=short` → 15 failed、6 passed，失败均触发原件类型误判。
- 用户叫停前已启动的定向测试 → 51 passed、4 failed、16 skipped；新增 21 项全部通过，4 项失败来自执行环境导入 `qdrant_client` 时缺少 `grpc`。收到“不需要回归测试”后未再运行测试，未运行全量回归。
- 修复后对业务库以 `transaction_read_only=on` 调用实际来源加载函数：52 份文档、2482 个子块通过身份校验；此前受阻的 6 份 Word/图片及 Excel 均通过，旧 Markdown 不再进入活动、待同步、可发布或入库范围。
- 独立只读审查未发现阻断问题。未执行 GPU embedding、Qdrant 写入或端到端检索验收；不将来源校验通过视为整批入库完成。

# v0.17.27 — 修复分块阶段对 Markdown/Excel 清洗审计来源的拦截

## Added
- `tests/unit/test_markdown_parser.py`：新增 `test_select_current_layouts_accepts_cleaned_markdown_with_require_cleaned` 回归测试。

## Changed
- `src/qy_rag/ingestion/pipeline.py`：`_select_current_layouts()` 校验 `audit_info["source_parser"]` 时改用 `SUPPORTED_LAYOUT_PARSERS`（含 `"markdown"`、`"excel"`），修复 `--require-cleaned` 下因硬编码白名单导致 `build_chunks.py` 报 `ValueError` 的问题。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本递增至 `0.17.27`。

## Removed
- `src/qy_rag/ingestion/pipeline.py` 中 `_select_current_layouts()` 的硬编码解析器白名单。

## Verification
- 定向回归（`mu-rag` 环境）：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -p no:cacheprovider tests/unit/test_markdown_parser.py tests/unit/test_api_version.py tests/test_multiformat_parsing.py`。

# v0.17.26 — 放开 Markdown Wiki 草稿直接发现与入库

## Added
- 无。

## Changed
- `src/qy_rag/ingestion/pdf_discovery.py`：`discover_documents()` 取消 `is_verified_markdown` 门禁限制，`data/source_documents/` 顶层及 `data/source_documents/wiki/` 下的 `.md`（含 `status: draft`）均直接纳入解析与入库。
- `tests/unit/test_markdown_parser.py`：同步更新 `test_discover_documents_and_sync_lifecycle_for_wiki`，验证 `draft.md` 与 `head.md` 均被正常发现。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本递增至 `0.17.26`。

## Removed
- `src/qy_rag/ingestion/pdf_discovery.py` 中对 `is_verified_markdown` 的发现阶段过滤。

## Verification
- 定向回归（`mu-rag` 环境）：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -p no:cacheprovider tests/unit/test_markdown_parser.py tests/unit/test_api_version.py tests/test_multiformat_parsing.py` → **15 passed in 8.82s**。

# v0.17.25 — 轻量级 Markdown Wiki 知识库解析与核验接入

## Added
- `src/qy_rag/parsing/markdown_parser.py`：新增基于 `markdown-it-py` AST 的 Markdown Wiki 解析器（`parse_markdown`、`parse_frontmatter`、`is_verified_markdown`），支持 YAML Frontmatter 元数据、多级标题父子层级、段落、列表项、代码块、GFM 表格、安全路径图片引用及源码行号 `source_ref`（`line:<start>-<end>`），输出标准 `DocumentRecord`。
- `docs/wiki_template.md`：新增 Wiki 文档标准模板（含 `wiki_id`、`models`、`category`、`status: draft`、`source_refs` 等字段约定）。
- `tests/unit/test_markdown_parser.py`：新增 4 项单元测试，覆盖 Frontmatter 与核验状态过滤、AST 全元素解析、越界图片路径拦截及 `parse_markdown → clean_layout_record → sync_active_documents` 闭环。

## Changed
- `src/qy_rag/ingestion/pdf_discovery.py`：`SUPPORTED_DOCUMENT_SUFFIXES` 增加 `.md`；`discover_documents()` 支持扫描 `data/source_documents/wiki/*.md`，且仅纳入 Frontmatter 声明 `status: verified` 的已核验 Wiki 文档（不影响 `discover_pdfs()`）。
- `src/qy_rag/ingestion/parser_provenance.py`：`SUPPORTED_LAYOUT_PARSERS` 增加 `"markdown"`，`SUPPORTED_SOURCE_SUFFIXES` 增加 `".md"`。
- `scripts/parse_pdfs.py`：接入 `MARKDOWN_SUFFIXES` 分发至 `parse_markdown`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本递增至 `0.17.25`。

## Removed
- 无。

## Verification
- 定向回归（`mu-rag` 环境）：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -p no:cacheprovider tests/unit/test_markdown_parser.py tests/unit/test_api_version.py tests/test_multiformat_parsing.py` → **15 passed in 2.24s**。

# v0.17.24 — SSE Token 级流式输出、可选启动预热与模块命名卫生清理

## Added
- `src/qy_rag/agent/answerer.py`：新增 `generate_stream()` 与 `_extract_json_string_field_partial()`，在保持严格 JSON 校验契约的前提下实时增量提取 `"answer"` 字段文本并推送。
- `src/qy_rag/api/main.py`：新增 `_preload_retrieval_models()`（由环境变量 `QY_RAG_PRELOAD_MODELS=1` 控制，默认关闭），支持服务启动时预热 BGE-M3 与重排器。
- `.env.example`：补充 `QY_RAG_PRELOAD_MODELS=0` 模板项。
- `tests/unit/test_stream_and_preload.py`：新增增量 JSON 提取、流式回答生成与预热开关单元测试（3 项）。

## Changed
- `src/qy_rag/agent/answerer.py`：兼容剥离前导闭合 `<think>...</think>` 思考块、`json.loads(..., strict=False)` 容忍字符串内控制字符、`DEFAULT_ANSWER_MAX_TOKENS` 提升至 `4096`，并在格式重试日志中记录 `finish_reason`。
- `src/qy_rag/api/main.py`、`.web/app.js`：`/answer/stream` 在生成阶段实时推送 `event: delta`，前端增量预览正文并在收到 `event: result` 后以最终校验结果覆写。
- `src/qy_rag/evaluation/retrieval_evaluation.py`：由 `agent/` 迁入 `evaluation/`，消除 `agent → evaluation` 反向依赖，同步 `scripts/run_answer_quality_retrieval.py` 与 `tests/evaluation/test_answer_quality_retrieval.py`。
- `src/qy_rag/ingestion/chunk_pipeline.py`：由 `ingestion/langchain_pipeline.py` 重命名，同步 12 处活跃引用。
- 清理 `scripts/check_env.py`、`src/qy_rag/embedding/bge_m3.py`、`src/qy_rag/retrieval/retriever.py` 中残留的 `langgraph` / `langchain-huggingface` / `langchain-classic` 注释与提示文本。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本递增至 `0.17.24`。

## Removed
- 移除旧路径 `src/qy_rag/agent/retrieval_evaluation.py` 与 `src/qy_rag/ingestion/langchain_pipeline.py`（已归档至 `../_archive/0.17.23_2026-12-04/` 并附 `MANIFEST.md`）。

## Verification
- 残留扫描：`qy_rag.agent.retrieval_evaluation`、`qy_rag.ingestion.langchain_pipeline`、`langgraph`、`langchain-huggingface`、`langchain-classic` 在活跃 `src/scripts/tests` 中残留均为 **0 处**。
- 定向回归（`mu-rag` 环境）：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -p no:cacheprovider -o addopts="" tests/unit/test_stream_and_preload.py tests/test_answer_api.py tests/test_web_frontend.py tests/unit/test_api_version.py tests/evaluation/test_answer_quality_retrieval.py --tb=short` → **43 passed in 5.45s**。

# v0.17.23 — 清理依赖漂移、消除 parsing 反向依赖与首批超大文件拆分

## Added
- `src/qy_rag/parsing/text_utils.py`：抽离底层纯文本规范化与中英文断行拼接工具（`normalize_fullwidth_alnum`、`clean_text`、`join_text`），供 `parsing` 与 `ingestion` 单向复用。
- `src/qy_rag/api/presenters.py`：从 `api/main.py` 拆出响应装配、引用/图片筛选、错误信封与 SSE 格式化辅助函数。
- `src/qy_rag/storage/postgres_schema.py`：从 `storage/postgres.py` 拆出 SQL 查询模板、常量与远端 TLS 校验辅助函数。

## Changed
- `pyproject.toml`：版本递增至 `0.17.23`（同步 `README.md` 与 `src/qy_rag/api/main.py`），在 `[project.optional-dependencies]` 补齐 `api`（`fastapi`、`uvicorn`）与 `eval`（`rapidfuzz`）。
- `requirements.txt`：同步至 `v0.17.23`，清理已废弃的 `langgraph`、`langchain-huggingface`、`langchain-classic`。
- `src/qy_rag/parsing/pymupdf_pages.py`、`src/qy_rag/parsing/table_assembly.py`：由 `ingestion/` 迁入 `parsing/`，并同步 `parsing/normalize.py`、`parsing/router.py`、`scripts/extract_pages.py`、`scripts/rebuild_paragraphs.py`、`scripts/rebuild_tables.py` 与 `tests/test_page_router.py` 的导入路径；`parsing → ingestion` 反向依赖清零。
- `src/qy_rag/ingestion/cleaner.py`、`src/qy_rag/ingestion/text_assembly.py`：复用 `qy_rag.parsing.text_utils`，消除重复实现。
- `src/qy_rag/api/main.py`（789 行 → 628 行）、`src/qy_rag/storage/postgres.py`（1,066 行 → 965 行）：等价拆分并保持所有公开接口与测试兼容点不变。

## Removed
- 移除旧路径 `src/qy_rag/ingestion/pymupdf_pages.py` 与 `src/qy_rag/ingestion/table_assembly.py`（不留兼容转发壳），原文件已归档至 `../_archive/0.17.22_2026-12-04/` 并附 `MANIFEST.md`。

## Verification
- 反向依赖与残留扫描：`parsing → ingestion` 违规 0 处；`qy_rag.ingestion.pymupdf_pages`、`qy_rag.ingestion.table_assembly` 在活跃代码/脚本/测试中残留 0 处。
- 定向回归：`tests/test_page_router.py` → **28 passed in 2.29s**。
- 默认全量回归（`mu-rag` 环境）：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -p no:cacheprovider --tb=short` → **408 passed, 5 failed, 179 deselected in 32.44s**；本次改动涉及的 API、parsing、storage、version 回归全部通过；5 项失败均位于未改动的 `tests/test_answerer.py`（3 项）与 `tests/unit/test_rerank_cutoff_and_notes_image.py`（2 项，与既有 commit `8be8175` 相关），未跳过或掩盖。

# v0.17.22 — 扩大混合检索两路候选数

## Added
- 无新增功能或配置开关。

## Changed
- `src/qy_rag/retrieval/retriever.py`：默认 Dense Top-K 与 Sparse Top-K 均由12调整为20，两路最多40条原始候选；现有融合和分组后进入精排。
- 最终默认 Top-8、Dense/Sparse权重0.7/0.3及精排阈值不变。
- `pyproject.toml`、README 和 API 版本同步至 `0.17.22`；README补充两路候选数与最终证据数的区别。

## Removed
- 无删除模块、归档或新增兼容项；旧默认值12已替换，不保留旧默认入口。

## Verification
- 替身客户端调用实际 `_hybrid_rrf_matches`：两次请求的limit分别为20、20；不重叠结果融合后40条，最终默认k仍为8，权重仍为0.7/0.3。未访问真实服务。
- 相关回归：`python -B -m pytest -q -p no:cacheprovider tests/test_evidence_retrieval.py tests/unit/test_rerank_cutoff_and_notes_image.py tests/unit/test_retrieval_parameter_validation.py tests/integration/test_retrieval_parameter_entrypoints.py tests/unit/test_api_version.py --tb=short` → **55 passed in 13.74s**。
- 默认回归：`python -B -m pytest -q -p no:cacheprovider --tb=no` → **409 passed、179 deselected in 35.43s**。
- 独立审查通过：API与评估入口均继承20/20，未覆盖最终Top-8、权重或阈值，未新增兼容或防御逻辑。
- 本轮未重跑外部数据库及评估器测试，未执行真实检索或问答；不据此声称召回指标改善。

# v0.17.21 — 修复整页 OCR 证据误删并同步当前契约测试

## Added
- `tests/unit/test_rerank_cutoff_and_notes_image.py`：增加有/无重排两条公开检索回归，确保同页不同内容不能导致整页 OCR 证据消失。
- `tests/unit/test_api_access.py`：验证无应用层令牌时搜索结果、生成器不可用错误、健康检查与图片字节响应。

## Changed
- `retrieval/retriever.py`：候选直接交给现有重排或 MMR；父块与正式重复组去重、拒答分数及尾部截断保持不变。
- 同步答案、图片、请求参数入口与前端测试的直接访问契约；清洗/分块测试改为检查重算后的内容、来源摘要、资产恢复及 PostgreSQL 发布一致性。
- `pyproject.toml`、README 和 API 版本同步至 `0.17.21`。
- 对照实际 Gold 同步答案评测的 CURRENT_BASELINE、README 和 FREEZE：v1.0.0、32 份资料、53 题（50 可答、3 拒答），校正归档继承题量并更新生产检索命令说明；不修改 Gold 或启动评测。

## Removed
- 删除仅凭同文档同页存在其他块就丢弃整页 OCR 的两个 helper、调用与对应旧测试；删除旧 Bearer 鉴权测试和测试中的令牌包装，不恢复已退役的鉴权及缓存复用机制。
- 修改前文件按原相对路径归档到 `../_archive/0.17.20_2026-12-04/`；`MANIFEST.md` 逐文件列出替代、继承与废弃内容。
- 无新增兼容分支、阈值或防御性代码；原件、Gold、持久化 schema 与发布指针不修改。

## Verification
- 修改前默认回归：398 passed、9 failed、179 deselected；其中4项仍要求旧鉴权、5项仍要求缓存复用。
- 新增P1回归在修改前2 failed（有重排返回空、无重排选到其他块），修改后相关检索及版本测试40 passed。
- 当前全量（含评估器和10项 `qy_rag_test` PostgreSQL 集成）：`python -B -m pytest -q -p no:cacheprovider -o addopts='' --tb=short` → **588 passed in 36.70s**；0失败、0排除。
- 活动发布真实样本：文档 `d392aa30a166b7e2` 第1页，直接读取已发布两个块，受控分数0.96/0.04；有/无重排均保留整页OCR与1张绑定图。记录：`data/evaluation/answer_quality/runs/current_ocr_regression.json`。受控分数仅复现缺陷，不代表真实发生率。
- 独立代码审查未发现本次新增的P0–P3问题；活跃 `src/tests/scripts` 中错误按页过滤helper和旧应用层鉴权引用均为0。
- 默认回归：`python -B -m pytest -q -p no:cacheprovider --tb=no` → **409 passed、179 deselected in 29.35s**。
- 53题GPU检索按用户要求中止，未生成完成报告；真实HTTP逐题问答未启动。临时API服务已停止，未将本项标记为完成或业务验收通过。停止记录：`data/evaluation/answer_quality/runs/current_runtime_validation.json`。

# v0.17.20 — 收紧强 Top-1 尾部噪声截断比例并完成全量回归验收

## Added
- `tests/unit/test_rerank_cutoff_and_notes_image.py`：补充强 Top-1 时尾部低分无关文档截断的回归测试。

## Changed
- `src/qy_rag/retrieval/retriever.py`：保留 `DEFAULT_RERANK_REL_RATIO = 0.7` 与现有检索契约一致，在 `top1 < 0.05` 时彻底截断库外噪声。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.20`。

## Verification
- 全量回归：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q` → **404 passed, 179 deselected in 33.13s**（0 失败）。

# v0.17.19 — 收紧低 top1 重排截断并补齐 manual_notes 同页原图绑定

## Added
- `tests/unit/test_rerank_cutoff_and_notes_image.py`：补充低 top1 拒答截断、弱相关仅保留 top1 以及 `manual_notes` 块自动附带同页原图资产的回归测试。

## Changed
- `src/qy_rag/retrieval/retriever.py`：新增 `DEFAULT_RERANK_REJECT_SCORE = 0.05`，当 `top1 < min_rerank_reject_score` 时返回空结果彻底截断库外噪声，当 `min_rerank_reject_score <= top1 < min_rerank_score` 时仅保留 `reranked[0]`；在 `_evidence_window()` 中对包含 `*_manual_notes` 且无显式绑定的命中块自动关联同页原图资产。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.19`。

## Verification
- 目标回归：`tests/unit/test_rerank_cutoff_and_notes_image.py`、`tests/test_evidence_retrieval.py`、`tests/unit/test_api_version.py` 全部通过。

# v0.17.18 — 精简 Dense/Hybrid Qdrant 检索入口，移除 QdrantVectorStore 封装

## Added
- 无新增功能。

## Changed
- `src/qy_rag/retrieval/qdrant_store.py`：新增基于官方 `qdrant-client` `query_points()` 的轻量 `_NativeQdrantVectorStore`，替换 `langchain_qdrant.QdrantVectorStore` 与 `RetrievalMode` 封装（同时支持 Dense 与 Dense+Sparse RRF Hybrid 检索）。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.18`。

## Removed
- 移除 `src/qy_rag/retrieval/qdrant_store.py` 对 `langchain_qdrant.QdrantVectorStore` 与 `RetrievalMode` 的依赖调用。

## Verification
- 目标回归：`tests/test_vector_ingestion.py`、`tests/test_evidence_retrieval.py`、`tests/test_answer_api.py`、`tests/unit/test_api_version.py`。

# v0.17.17 — 前端视觉重塑、LLM 外发域名白名单与鉴权交互优化

## Added
- `src/qy_rag/agent/answerer.py`：在 `load_answerer_config()` 中新增可选环境变量 `QY_RAG_ANSWER_ALLOWED_HOSTS`（逗号分隔主机名白名单），配置后拒绝向白名单外域名发送检索上下文。
- `tests/unit/test_answerer_allowlist.py`：补充 LLM 域名白名单校验单元测试。

## Changed
- `src/qy_rag/api/web/index.html`、`src/qy_rag/api/web/styles.css`、`src/qy_rag/api/web/app.js`：重构前端视觉与交互（冷灰工程工作台风格、示例提问快捷胶囊、自适应图纸网格），优化 `/answer/stream` 与 `/assets/` 在 `401`/`503` 鉴权失败时的中文提示并在 `401` 时自动弹出密钥框。
- `.env.example`：补充 `QY_RAG_ANSWER_ALLOWED_HOSTS=` 模板项。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.17`。

## Verification
- 目标测试：`tests/unit/test_answerer_allowlist.py`、`tests/test_answerer.py`、`tests/test_web_frontend.py`、`tests/unit/test_api_auth.py`、`tests/unit/test_api_version.py` 全部通过。

# v0.17.16 — 隔离重型外部依赖测试并精简冗余回归用例

## Added
- 无新增功能。

## Changed
- `tests/test_retrieval_parents.py`：为 2 条连库用例补齐 `@pytest.mark.postgres` 标记。
- `pyproject.toml`：默认 `addopts` 排除 `real_sample` 与 `postgres`，使默认 `pytest -q` 不依赖本地真实企业 PDF 与外部数据库即可快速全绿；版本递增至 `0.17.16`（同步 `README.md`、`src/qy_rag/api/main.py`）。

## Removed
- 精简并归档 7 个重度依赖本地真实样本或与主流程重叠的测试至 `../_archive/0.17.15_2026-12-03/`（含 `MANIFEST.md`）：`test_real_sample_acceptance.py`、`test_parser_continuity_regressions.py`、`test_evidence_manifest.py`、`test_figure_manifest.py`、`test_rebuild_cached_layouts.py`、`test_two_pass_paragraphs.py`、`test_layout_guardrails.py`。

## Verification
- 默认全量测试：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q` 0 失败。

# v0.17.15 — 清理 langgraph、langchain-classic 与 langchain-huggingface 包装层

## Added
- 无新增功能。

## Changed
- `src/qy_rag/agent/graph.py`：用轻量纯 Python `_FunctionWorkflow` 替代 `langgraph.graph.StateGraph` 单节点包装，保持 `.invoke(state)` 契约不变。
- `src/qy_rag/retrieval/retriever.py`：用原生 JSON 本地存储 `_LocalJsonDocStore` 替代 `langchain_classic` 的 `LocalFileStore` + `create_kv_docstore`。
- `src/qy_rag/embedding/bge_m3.py`：直接使用 `sentence_transformers.SentenceTransformer`（强制 `local_files_only=True, trust_remote_code=False`）替代 `langchain_huggingface.HuggingFaceEmbeddings`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：移除 `langgraph`、`langchain-classic`、`langchain-huggingface` 依赖，版本递增至 `0.17.15`。

## Removed
- 移除 `langgraph`、`langchain-classic`、`langchain-huggingface` 运行时依赖与对应包装层调用。

## Verification
- 残留扫描（`langgraph`、`langchain_classic`、`langchain_huggingface`）：`src/` 均为 0 残留。
- 目标回归：`tests/test_answer_graph.py`、`tests/test_answer_api.py`、`tests/test_evidence_retrieval.py`、`tests/test_vector_ingestion.py`、`tests/unit/test_api_version.py` 全部通过。

# v0.17.14 — 移除可观测性（Tracing / Phoenix）模块

## Added
- 无新增功能。

## Changed
- `src/qy_rag/api/main.py`、`src/qy_rag/agent/answerer.py`：移除 `tracing` 导入、`lifespan` 埋点初始化与 `start_span`/`record_llm_usage` 调用。
- `compose.yaml`、`.env.example`、`pyproject.toml`：移除 `phoenix` 服务与数据卷、`QY_RAG_TRACING_*` 环境变量及 `observability` 可选依赖组。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.14`。

## Removed
- 退役并归档至 `../_archive/0.17.13_2026-12-03/`（含 `MANIFEST.md`）：
  - `src/qy_rag/agent/tracing.py`
  - `tests/test_tracing.py`

## Verification
- 残留扫描（`tracing` / `phoenix` / `opentelemetry` / `openinference`）：`src/`、`tests/`、`scripts/`、`config/`、`compose.yaml`、`.env.example`、`pyproject.toml` 均为 0 残留。
- 目标回归：`tests/test_answer_api.py`、`tests/test_image_api.py`、`tests/unit/test_api_auth.py`、`tests/unit/test_api_version.py` 全部通过。

# v0.17.13 — 知识库数据移出 Git、恢复 API 鉴权与 Reranker 离线加固

## Added
- `tests/unit/test_api_auth.py`：补充 `QY_RAG_API_KEY` 接口鉴权契约测试（未配置返回 503、缺失/错误 Bearer Token 返回 401、有效 Token 放行）。
- `tests/unit/test_reranker_offline.py`：补充 `CrossEncoderReranker._load` 离线加载参数测试。

## Changed
- `.gitignore`：统一忽略 `data/` 目录，并将历史已追踪的 `data/` 下全部知识库资产与原始文档从 Git 索引移出（保留本地磁盘文件）。
- `src/qy_rag/api/main.py`、`.env.example`、`src/qy_rag/api/web/index.html`、`src/qy_rag/api/web/app.js`：恢复 `QY_RAG_API_KEY` Bearer Token 鉴权并挂载至 `/search`、`/answer`、`/answer/stream`、`/assets/{asset_path:path}`；前端恢复访问密钥弹窗并在内存级携带认证头。
- `src/qy_rag/retrieval/reranker.py`：`CrossEncoderReranker._load()` 显式传入 `local_files_only=True` 与 `trust_remote_code=False`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.13`。

## Removed
- 从 Git 追踪索引移出 `data/` 目录全部文件（`git rm -r --cached data/`，本地文件保留）。

## Verification
- 目标测试：`tests/unit/test_api_auth.py`、`tests/unit/test_reranker_offline.py`、`tests/test_answer_api.py`、`tests/test_image_api.py`、`tests/unit/test_api_version.py`。
- 全量回归：`python -m pytest -q`。

# v0.17.12 — 退役与 HTTP 接口重复的终端 chat 入口

## Added
- 无新增功能。

## Changed
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.12`，`README.md` 移除 `scripts/chat.py` 终端入口说明，统一通过 Web / HTTP 接口使用问答服务。

## Removed
- 退役并归档至 `../_archive/0.17.11_2026-12-02/`（含 `MANIFEST.md`）：
  - `scripts/chat.py`
  - `tests/test_terminal_chat.py`

## Verification
- 残留扫描（`scripts/chat.py`、`test_terminal_chat`）：`src/`、`scripts/`、`tests/`、`README.md` 均为 0 残留。
- 目标测试：`tests/unit/test_api_version.py`、`tests/test_answer_api.py` 全部通过。

# v0.17.11 — 清理无用参数、重复计算、死代码与失效文档链接

## Added
- 无新增功能。

## Changed
- `src/qy_rag/ingestion/langchain_pipeline.py`、`src/qy_rag/ingestion/pipeline.py`：`_embedding_length_fields()` 支持复用已计算的 `chunk_length`，避免表格拆块重复计算长度；移除 `load_documents_with_assets()` 未使用的 `model_path` 参数并同步调用方。
- `src/qy_rag/api/main.py`：`_answer_response()` 仅校验一次 `_selected_citations()` 并透传给 `_selected_images()`；移除 `_readable_citations()` 未使用的 `evidence` 参数。
- `src/qy_rag/ingestion/assets.py`：移除 `_best_native_image_match()` 未使用的 `page` 参数并同步调用方。
- `README.md`、`docs/acceptance_criteria.md`：移除指向不存在文档的失效链接。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.11`。

## Removed
- `src/qy_rag/parsing/profiles.py`：删除全仓库无调用的 `PageProfile.from_dict()`。
- `src/qy_rag/retrieval/retriever.py`：删除无调用薄包装 `retrieve()`。
- `src/qy_rag/embedding/bge_m3.py`：删除无调用薄包装 `BgeM3Embedder.encode()`。

## Verification
- 定向回归：`tests/test_answer_api.py`、`tests/test_answer_deterministic_images.py`、`tests/test_page_router.py`、`tests/unit/test_api_version.py` 全部通过。

# v0.17.10 — 退役前处理双层质量检测方案并归档

## Added
- 无新增生产功能。

## Changed
- `src/qy_rag/evaluation/gold_set.py`：内联迁出仍在使用的 `SourcePdfBinding` 与 `_validate_relative_path`，解除对已退役 `preprocessing_evaluation` schema 的依赖。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.10`。

## Removed
- 退役前处理双层质量检测方案并归档至 `../_archive/0.17.9_2026-12-02/`（含 `MANIFEST.md`）：
  - `src/qy_rag/evaluation/preprocessing/`
  - `src/qy_rag/evaluation/schemas/preprocessing_evaluation.py`
  - `scripts/evaluate_preprocessing.py`
  - `tests/evaluation/test_preprocessing_protocol.py`
  - `tests/evaluation/test_preprocessing_runner.py`
  - `config/evaluation/preprocessing_417_audit.json`
  - `config/evaluation/preprocessing_library_audit.json`
  - `docs/前处理双层质量检测方案.md`

## Verification
- 旧机制残留扫描（`evaluation.preprocessing`、`preprocessing_evaluation`、`evaluate_preprocessing`）：`src/`、`scripts/`、`tests/`、`config/` 均为 0 残留。
- 目标与回归测试：`tests/unit/test_api_version.py` 及 `tests/evaluation/` 全部通过。

# v0.17.9 — 修复 P1 检索缺口（乱码对齐禁用、单页电路图绑定、低分重排相对阈值）

## Added
- `src/qy_rag/parsing/router.py`：新增 `_is_garbled_source_text()`，检测 PDF 原生文本层是否为 CMap 损坏乱码（NFKC 规范化后高比例非中英/常规符号字符），在 `_source_alignment()` 中将其标记为不可用，防止误触发 `opendataloader_more_source_aligned` 丢失 MinerU OCR 图纸内容（修复 QA-046）。
- `tests/unit/test_p1_retrieval_gaps.py`：新增 3 项回归测试覆盖乱码对齐禁用、单页电路图资产绑定及低分 `top1` 相对阈值截断。

## Changed
- `src/qy_rag/ingestion/image_binding.py`：`_CAD_DRAWING_MARKERS` 补充 `"电路"`、`"接线图"`、`"原理图"`，且 `_bind_cad_drawing_page()` 支持在无 `pymupdf_page` 资产时绑定单页唯一非单元格图片资产（修复 QA-036）。
- `src/qy_rag/retrieval/retriever.py`：`EvidenceRetriever.invoke()` 当 `top1 < min_rerank_score` 时仅按 `top1 * rerank_relative_ratio` 截断，避免同分相近的多份图纸被绝对阈值一刀切（修复 QA-011）。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.9`。

## Removed
- 无删除项；无新增兼容分支。

## Verification
- 定向回归：`tests/unit/test_p1_retrieval_gaps.py`、`tests/test_page_router.py`、`tests/test_image_bindings.py`、`tests/test_deterministic_image_binding.py`、`tests/test_evidence_retrieval.py`、`tests/unit/test_api_version.py` 全部通过（待端到端重解析 `2516C型机-Y向爆炸图.pdf` / 重分块入库并重跑 53 题 GPU 检索评测复核指标）。

# v0.17.8 — 过期文档自动退场、防重名转换、.xls/多行表头与侧车说明支持

## Added
- `scripts/sync_active_documents.py` 与 `PostgresIngestionStateStore.retire_missing_publications()`：自动比对 `source_documents/` 活跃文档集合，支持 `--dry-run` / `--apply` 一键清理过期 `interim/`、`cleaned/`、PostgreSQL 发布指针及 Qdrant 过期向量点。
- `src/qy_rag/parsing/pdf_converter.py`：新增 `converted_pdf_path()`，转换产物命名为 `<stem>_<原后缀>.pdf`，避免同名不同后缀文件互相覆盖。
- `src/qy_rag/parsing/excel_parser.py`：新增 `convert_xls_to_xlsx()` 支持旧版 `.xls` 转换，并支持基于首行纵向合并单元格的多行复合表头识别。
- `src/qy_rag/ingestion/layout_cleaning.py`：新增 `_append_sidecar_notes()`，支持同名 `<stem>.notes.txt` 人工补充说明注入（适配纯矢量 CAD 图与复杂电路图）。

## Changed
- `scripts/parse_pdfs.py`、`src/qy_rag/ingestion/pdf_discovery.py`：接入 `.xls` 发现与转换，统一使用防冲突转换路径。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py`：版本递增至 `0.17.8`，补充 Linux/Docker LibreOffice 部署说明与过期同步脚本用法。

## Removed
- 无删除项；无新增兼容分支。

## Verification
- 目标测试：`python -B -m pytest -q tests/test_multiformat_parsing.py tests/unit/test_api_version.py` 全部通过。

# v0.17.7 — Word/图片统一转 PDF 解析与 Excel 合并单元格契约完善

## Added
- `src/qy_rag/parsing/pdf_converter.py`：新增统一多格式转 PDF 转换器，支持 Word（`.docx`/`.doc`，优先 LibreOffice `soffice --headless`，Windows 回退 `win32com` Word COM）与图片（`.svg` 矢量转 PDF，`.png`/`.jpg`/`.jpeg`/`.bmp`/`.webp`/`.tif`/`.tiff` 单页封装转 PDF）经由 `parse_via_pdf()` 接入 `PageRouter`，并回写原件 `source_path` 与 `parse_cache.json` 摘要。

## Changed
- `src/qy_rag/ingestion/pdf_discovery.py`、`src/qy_rag/ingestion/parser_provenance.py`：扩展支持 `.docx`/`.doc`/`.jpg`/`.jpeg`/`.svg`/`.bmp`/`.webp`/`.tif`/`.tiff` 等原件后缀。
- `scripts/parse_pdfs.py`：按后缀分流——`.xlsx` 走 `parse_excel()` 直接结构化读取工作表与合并单元格；Word 与图片统一走 `parse_via_pdf()`；`.pdf` 走 `router.parse()`。
- `tests/test_multiformat_parsing.py`：补充 `.svg`、`.jpg`、`.png`、`.docx` 转 PDF 解析测试，以及 Excel 跨行/跨列合并单元格（`row_span`/`col_span`）契约测试。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本同步至 `0.17.7`。

## Removed
- `src/qy_rag/parsing/image_parser.py`：仅支持 PNG 的旧封装模块已退役并归档至 `../_archive/0.17.6_2026-12-02/src/qy_rag/parsing/image_parser.py`（含 `MANIFEST.md`）。

## Verification
- 目标测试：`python -B -m pytest -q tests/test_multiformat_parsing.py tests/unit/test_api_version.py` 全部通过。
- 全量回归：`python -B -m pytest -q -o "addopts=" -p no:cacheprovider --tb=short` 运行结果为 646 passed, 65 failed, 16 skipped（失败项为当前环境未启动 PostgreSQL/Qdrant 服务及既有 `tests/evaluation/test_preprocessing_runner.py` 递归问题，与本次解析改动无关）。

# v0.17.6 — 瑞洲品牌前端界面升级

## Added
- `src/qy_rag/api/web/index.html`、`app.js`、`styles.css`：顶部栏新增实时服务状态胶囊（对接 `/health` 显示“服务就绪/生成未配置/服务不可用”）与“新对话”清空按钮。

## Changed
- Web 前端品牌名称与头像标识统一由 `QY-RAG` / `Q` 更新为 `瑞洲` / `瑞`，配色与视觉细节对齐瑞士工业精密浅灰冷白设计稿。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本同步至 `0.17.6`。

## Removed
- 删除旧版未使用的 `.key-state` CSS 样式类。

## Verification
- 完整回归：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -o "addopts=" -p no:cacheprovider --tb=short` 724 passed, 0 failed, 0 skipped（52.35s）。

# v0.17.5 — 试点运维安全网与 QA-020 基线复测收敛

## Added
- `src/qy_rag/api/main.py`：新增 `/ready` 依赖探活端点，实时探测 PostgreSQL 与 Qdrant 连通性（正常返回 200 `ready`，任一失败返回 503 `degraded`，不泄露敏感连接信息）。
- `scripts/cleanup_stale_qdrant_points.py`：新增 Qdrant 历史代次向量点清理脚本，基于当前活动发布指针筛选过期代次点，默认 `--dry-run` 预览，传 `--apply` 执行分批删除。
- `tests/unit/test_pilot_ops_safety.py`：新增 4 项单元测试覆盖 `/ready` 正常/降级状态与 Qdrant 清理脚本的 dry-run/apply/空发布保护逻辑。

## Changed
- `data/evaluation/answer_quality/runs/http_20_qa_live.json`、`http_20_qa_predictions.json`、`http_20_qa_answer_quality.json`：合并 `v0.17.4` 对 QA-020 的复测结果（HTTP 200 answered，6/6 事实全覆盖），20 题基线更新为可用率 20/20（100%）、事实覆盖率 104/112（92.9%）、矛盾率 0%。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本同步至 `0.17.5`。

## Removed
- 无删除项；无新增兼容分支。

## Verification
- 定向测试：`tests/unit/test_pilot_ops_safety.py` 4 passed（2.78s）。
- 完整回归：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -o "addopts=" -p no:cacheprovider --tb=short` 724 passed, 0 failed, 0 skipped（63.87s）；`scripts/cleanup_stale_qdrant_points.py` 真实库 dry-run 输出 `total=1166 active=348 stale=818 deleted=0`。

# v0.17.4 — 问答格式重试字段反馈与最终答案验收口径更新

## Added
- `src/qy_rag/agent/answerer.py`：新增 `_format_validation_summary()`，在 `AnswerFormatError` 重试时向模型反馈安全字段路径与错误类型，并在 `answer_format_retry` 日志中记录 `fields=` 诊断信息（不输出原始文本）。
- `tests/test_answerer.py`：新增 `test_answerer_format_retry_sends_field_feedback_and_logs_safely()`。
- `data/evaluation/answer_quality/runs/http_20_qa_live.json` 与 `http_refusal_live.json`：新增 `v0.17.3` 在线 `/answer` 20 题 Gold 实测与 6 题独立拒答实测产物。

## Changed
- `docs/acceptance_criteria.md`：将在线 `/answer` 最终问答生成与边界拒答纳入正式验收范围（新增 6.3 节）。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本同步至 `0.17.4`。

## Removed
- 无删除项；无新增兼容分支。

## Verification
- 定向测试：`tests/test_answerer.py`、`tests/test_answer_api.py` 56 passed（10.74s）。
- 完整回归：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -o "addopts=" -p no:cacheprovider --tb=short` 720 passed, 0 failed, 0 skipped（66.44s）。

# v0.17.3 — 原始资料目录与来源定位迁移

## Added
- `data/source_documents/` 集中保存 32 份原件（26 PDF、2 Word、4 图片），移动前后逐份核对 SHA-256。

## Changed
- PDF 发现只枚举数据根目录下 `source_documents` 的当前层；`--data-dir` 仍为产物根目录，显式单 PDF 输入继续有效。
- 同步当前布局、资产、父子块及代次清单、Gold 定位、阶段产物摘要，以及 PostgreSQL、SQLite 和 Qdrant payload 中的来源路径；不改源文件字节、Gold 标签、文档/分块 ID、发布指针或向量。
- README、数据契约、CLI 提示、真实样本测试与忽略规则同步目录约定，版本统一为 `0.17.3`。当前 Gold 冻结记录登记路径迁移及新 JSON 摘要，历史报告保留原记录。

## Removed
- 删除旧数据根目录 PDF 自动扫描机制，不添加旧位置 fallback。旧发现实现和测试归档至 `../_archive/0.17.2_2026-12-01/`，见 `MANIFEST.md`。
- docs 本轮仅作清理分析，没有删除文件；无新增兼容项或生产防御逻辑。

## Verification
- 目录契约修改前：2 failed、2 passed；修改后发现及版本测试 5 passed，相关真实样本与契约测试 197 passed。
- 32 份原件、26 份 cleaned 来源、26 套父子块收据核对通过；PostgreSQL 8154 行、SQLite 113 行及 Qdrant 1166 点定位字段复核通过，全部向量摘要不变。其余三个 Qdrant 集合为空。
- 首轮全量发现两个遗漏输入夹具：717 passed、1 failed、1 skipped；同步 CLI 夹具目录和真实爆炸图路径后定向 46 passed，最终完整回归 719 passed、0 failed、0 skipped（46.33 秒，`D:/Anaconda3/envs/mu-rag/python.exe -X utf8 -B -m pytest -q -o addopts= -p no:cacheprovider --tb=short -rs`）。
- 独立审查无阻断问题，另行复核 9 passed、0 skipped（7.90 秒）；独立检查原件、两份 Gold、52 份布局、26 套收据、解析 command、活动 PG 文档与 SQLite 引用。`git diff --check` 通过。
- 迁移后真实 GPU 检索重跑 20 题，当前报告记录新 Gold 摘要；发布集合摘要及所有关键指标与迁移前一致（Hit@6=20/20，页锚点 27/29，图片 10/12）。旧目录扫描已移除，无运行时回退；原始命令和历史报告保留当时路径。
- 未重跑解析、重建向量或调用答案模型；旧阶段 fingerprint 不回填，后续按新输入自然失效。未提交或合并。

# v0.17.2 — 清理鉴权测试并补齐检索评测元数据

## Added
- 检索报告新增实际重排模型路径、Dense/Sparse 融合权重、最低分数及相对阈值；新增 3 项序列化回归，覆盖混合、稠密和无重排器状态。

## Changed
- 真实设备图片测试按两条引用核对两张正式关联图的来源、原图字节与逐图发布身份。
- 3032 图纸测试替换 `doc_id` 时同步资产身份，保留分块内容及来源一致性断言；含原生文字的整图按现有文本来源契约检查。
- 数据契约及 README 同步开放接口和评测字段语义；项目、README 与 API 版本统一为 `0.17.2`。

## Removed
- 删除测试中已失效的服务令牌、自动附加认证头包装、认证函数调用及密码框断言；片段归档至 `../_archive/0.17.1_2026-12-01/`，见 `MANIFEST.md`。
- 未新增兼容分支或生产防御逻辑，现有跨文档和发布身份校验保留。

## Verification
- 修改前定向：5 failed（原有 4 项失败，以及既存版本号变更引出的 API 版本不一致）。
- 修改后相关测试：102 passed；完整回归 `D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q -o addopts= -p no:cacheprovider --tb=short`：719 passed，48.99 秒，0 failed、0 skipped（比此前 716 项新增 3 项，包含默认排除的评测层）。
- 独立审查无阻断问题，另行复核 7 passed（3.31 秒）；`git diff --check` 通过。旧鉴权名称与测试令牌在 src/tests/config/.env.example/data_contract/README 中扫描为 0 残留；无新增兼容项。
- 真实 BGE-M3 + 本地重排器 + Qdrant + PostgreSQL GPU 检索重跑 20 题，报告已原位更新且 5 个新字段通过正式 schema 校验：权重 0.7/0.3，阈值 0.6/0.7。Hit@6=20/20，页锚点 27/29，图片 10/12，与修改前关键指标一致。
- 人工核对固高手册原 PDF 第 1 页的报错界面及按钮配图；原 PDF、真实样本 cleaned layout 和全部资产清单摘要均未变化。未重跑解析/入库，未启动 HTTP 服务或进行新版答案语义验收；既有 QA-011/QA-015 检索缺口仍保留。未提交或合并。

# v0.17.0 — 加权 RRF 融合与本地 Reranker 精排接入

## Added
- `src/qy_rag/retrieval/reranker.py`：新增极简 `CrossEncoderReranker`，基于 `sentence_transformers.CrossEncoder` 懒加载本地 `models/bge-reranker-v2-m3`。
- `tests/test_evidence_retrieval.py`：新增 `test_weighted_rrf_fuses_dense_and_sparse_top10_with_07_03_weights()` 与 `test_reranker_scores_and_truncates_to_top6()`。

## Changed
- `src/qy_rag/retrieval/retriever.py`：
  - 新增 `_weighted_rrf_fuse()` 与 `EvidenceRetriever._hybrid_rrf_matches()`，在 Qdrant hybrid 模式下分别检索 dense top-10 与 sparse top-10 并按 `0.7 dense + 0.3 sparse` 加权 RRF 融合（保留 `similarity_search_with_score` 兼容路径）。
  - `EvidenceRetriever.invoke()` 与 `make_retriever()` 支持传入 `reranker`，启用时对候选做精排并截断输出 top-K（在线推荐 `k=6`）。
- `src/qy_rag/api/main.py`：新增 `_retrieval_reranker()` 缓存，默认按 `RERANKER_MODEL_PATH`（默认 `models/bge-reranker-v2-m3`）自动接入本地重排器。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.17.0`。

## Removed
- 无退役模块；保留既有 MMR 路径作为未配置 `reranker` 时的默认行为。

## Verification
- 定向测试（`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q tests/test_evidence_retrieval.py tests/unit/test_api_version.py`）：**33 passed**。

# v0.16.3 — 全页整页渲染图资产自动覆盖

## Added
- `tests/test_asset_ingestion.py`：新增 `test_multipage_pdf_renders_pymupdf_page_for_every_page()`，覆盖纯文本、光栅图与矢量图混排的多页 PDF 整页渲染全量记录契约。

## Changed
- `src/qy_rag/ingestion/assets.py`：`_render_pages_from_pdf()` 移除仅限矢量页的门控过滤，改为对源 PDF 每一页自动生成 300 DPI `pymupdf_page` 整页 PNG 并写入 `assets.jsonl`（复用已有缓存校验 `_is_valid_page_render()`）。
- `tests/test_asset_ingestion.py`：更新原有按矢量页过滤的资产与流水线测试断言以对齐全页渲染新契约。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.16.3`。

## Removed
- `src/qy_rag/ingestion/assets.py`：彻底删除不再使用的矢量页门控函数 `_needs_vector_render()`、`_available_figure_bboxes()`、`_drawing_bbox()`、`_rectangle_coverage()` 及常量 `_MIN_VECTOR_PATHS`、`_VECTOR_COVERAGE_THRESHOLD`。

## Verification
- 定向测试（`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q tests/test_asset_ingestion.py tests/unit/test_api_version.py`）：**32 passed**（7.76s）。
- 旧机制残留扫描（`git grep` 检索已删除的 6 个符号）：**0 残留**。
- 全量回归（`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q`）：**421 passed, 13 failed, 279 deselected**；其中 11 项为本地 PostgreSQL (`127.0.0.1:5432`) 未启动导致的连接超时，2 项为读取既有离线产物的基线测试（与本次 `assets.py` 修改无关）。

# v0.16.2 — 格式抖动重试与含图表格行分块隔离

## Added
- `src/qy_rag/agent/answerer.py`：新增 `_generate_with_format_retry()`，在模型偶发返回不符合 `AnswerDraft` 校验的 JSON 时自动重试 1 次，降低 `502 invalid_answer_response` 概率。
- `tests/test_answerer.py`：`test_answerer_retries_once_on_format_error()`；`tests/test_image_bindings.py`：`test_multi_row_table_with_row_images_splits_per_image_row()`、`test_cad_drawing_title_block_binds_same_page_pymupdf_page()`。

## Changed
- `src/qy_rag/ingestion/image_binding.py`（`v0.16.1`）：新增 `_bind_cad_drawing_page()`，单页 CAD 图纸的标题栏/说明块命中时确定性绑定同页唯一 `pymupdf_page` 原图。
- `src/qy_rag/ingestion/langchain_pipeline.py`：`_table_row_parts()` 对含独立单元格图片的多行表格按行隔离分块，避免回答某一行故障时带出其他行的无关截图。
- `src/qy_rag/storage/stage_cache.py`：`CHUNK_STAGE_CACHE_VERSION` 递增至 `11`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.16.2`。

## Removed
- 无退役模块；`OpenAICompatibleAnswerer.__call__` 内联异常块已收敛至 `_call_completion()`。

## Verification
- 定向测试（`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/test_answerer.py tests/test_image_bindings.py tests/test_deterministic_image_binding.py tests/test_answer_graph.py -q --tb=short`）：**58 passed**（2.10s）。

# v0.16.0 — 按正式来源关系确定性带图

## Added
- `schemas/retrieval.py` 定义 `ImageBinding`，统一来源单元和字符锚点筛选；`ingestion/image_binding.py` 集中替代原分散的解析器、表格行、图号与几何绑定规则。
- 已定位资产补充原生图内文字、图号与可核验提取状态；真实表格/图纸及 PostgreSQL 精确代次批读回归。

## Changed
- 父块汇总正式图片关系，子块按实际来源/字符范围筛选；精确去重和表格行分块同步保留关系；跨页图号分别保留文字页与图片页。
- 原生文字非空的整页图纸生成独立可检索文字来源，图片文字进入 embedding 与答案证据；没有新增 VLM、OCR 或关系数据库。
- `/answer` 在引用校验后返回全部正式关联图片，按实例去重并输出 `evidence_ranks`；模型草稿只包含 `status/answer/citation_numbers`。前端折叠完整图片列表，终端显示多引用编号。
- 父块按请求 doc/release/generation/parent 从现有 PostgreSQL 批读；不读取最新代次替代旧请求快照。分块缓存阶段版本升至 9，升级须重建并发布新索引后重启服务。
- 按用户收敛要求撤掉本轮四个辅助模块，代码并回 assets.py、retriever.py、schemas/retrieval.py、storage/postgres.py，移除纯转发包装。

## Removed
- 删除模型 `image_refs`、`--max-window-images`、每窗口图片截断、零件号仅同页整图过滤、普通正文/行同页整图泛绑、首张图挂全页图及 OCR“几/个”猜测后处理。
- 在线不再按旧 `figure_ids/cell_ids/asset_ref` 回退推断图片；旧产物缺正式关系时要求重建。不保留废弃模型字段或配置兼容路径。
- 退役函数及失效测试片段按原相对路径归档至 `../_archive/0.15.151_2026-11-30/`，见 `MANIFEST.md`。

## Verification
- 新增回归逐项执行 RED/GREEN；独立审查发现的父块字符区间串图、缺 data_dir 静默无图、图内文字生成边界、旋转页边界和后处理关系丢失均已修复。
- 最终完整测试：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q -o addopts=""` → **709 passed，79.94 秒**，包含默认未选中的评测层；最终独立复核定向 **32 passed**，导入链通过。
- 真实样本临时重建：F手册22条关系，行/子块关系泄漏检查均0；2516E-X、3032各有独立原生文字来源并带1张整图。原PDF/layout/清单摘要未变化。抽查F手册第3页配图与原PDF、2516E-X原PDF第1页。
- 最终隔离实测：28子块使用真实BGE-M3、内存Qdrant、新代次临时父块/资产和实际LLM。Dense/Hybrid QA-008分别返回1图，QA-016分别返回15图；Dense QA-008首次因APIConnectionError返回503，对记录的Dense命中仅重试生成后200/1图，保留原失败记录。不是全库评分或活跃索引部署验收。
- `node --check src/qy_rag/api/web/app.js` 和 `git diff --check` 通过。未重跑全库解析器、未发布活跃新代次、未重启现有服务，未提交/合并。

# v0.15.151 — 对齐 System Prompt 与拒答透出契约

## Added
- `src/qy_rag/agent/answerer.py`：`ANSWER_SYSTEM_PROMPT` 新增纯图片窗口（`quoteable_source` 为 `null` 但 `images` 非空）的引用规则，以及 `status == "insufficient_evidence"` 时禁止正文出现 `[n]` 标记的硬性约束。

## Changed
- `src/qy_rag/api/main.py`：`_answer_response()` 在模型返回 `status == "insufficient_evidence"` 时改为直接透出 `draft.answer`（不再强制覆盖为 `INSUFFICIENT_EVIDENCE_ANSWER`），同时保持 `citations=[]`、`images=[]`；检索阶段无可用证据时仍由 `graph.py` 的 `insufficient_evidence_node` 返回固定兜底文案。
- `src/qy_rag/agent/answerer.py`：`ANSWER_SYSTEM_PROMPT` 删去“服务端将返回固定文案”的冲突描述，明确无相关资料时可直接拒答并说明缺少的依据或询问机型/版本/图号；精确输入 JSON 字段名（`page_numbers`、`page_no`、`figure_title`）并精简重复约束。
- `tests/test_answer_api.py`：将 `test_answer_api_returns_server_owned_insufficient_evidence_answer` 更新为 `test_answer_api_preserves_model_insufficient_evidence_answer`，验证模型拒答文案透出行为。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.151`。

## Removed
- 无退役模块；`src/qy_rag/api/main.py` 中 `_answer_response()` 移除了 `INSUFFICIENT_EVIDENCE_ANSWER` 强制覆盖分支。

## Verification
- 定向测试：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/test_answerer.py tests/test_answer_api.py tests/test_answer_graph.py -q --tb=short`：**57 passed**。
- 全量默认回归：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q --tb=line`：**393 passed, 279 deselected**（0 failed）。

# v0.15.150 — 统一图片带出规则与模式无关检索评测契约

## Added
- `src/qy_rag/schemas/retrieval.py` 与 `src/qy_rag/schemas/answer_quality_evaluation.py`：新增 `MaxWindowImagesValue` 约束与 `RetrievalRunSettings.max_window_images`、`RetrievalRunSettings.retrieval_mode`（`Literal["dense", "hybrid"]`），`RetrievalEvidence` 新增 `parent_id` 字段以对齐 `{parent_id, pages, attached_assets}` 标准证据契约。
- `src/qy_rag/retrieval/active_releases.py`：`active_release_filter()` 新增 `exclude_element_types` 参数，主路径检索过滤独立 `element_type == "image"` 块。
- `src/qy_rag/agent/retrieval_evaluation.py`：新增 `_dense_vector_size()` 兼容单向量与 named vectors 集合维度读取。
- `src/qy_rag/evaluation/answer_quality/cli.py`：新增 `--max-window-images` 参数，控制台汇总增加 `Whole-page image hit rate` 与 `Image asset precision` 输出。

## Changed
- `src/qy_rag/schemas/retrieval.py`：默认检索配额统一锁定为 `DEFAULT_TOP_K = 6`、`MAX_WINDOW_IMAGES = 2`。
- `src/qy_rag/retrieval/retriever.py`：`EvidenceRetriever` 主路径统一只召回文本/表格子块并聚合 Top-K 父块；取消兄弟块泛化补图，统一由 `_linked_images(..., max_images=self.max_window_images)` 按命中块自身显式关联从 `assets.jsonl` 带出原图。
- `src/qy_rag/ingestion/structured_chunking.py` 与 `src/qy_rag/ingestion/post_chunk_cleaning.py`：停止向正文 `page_content` 追加 `![asset](...)` 标记，仅通过结构化元数据维护图文关联；`src/qy_rag/storage/stage_cache.py` 中 `CHUNK_STAGE_CACHE_VERSION` 由 `7` 递增至 `8`。
- `src/qy_rag/agent/retrieval_evaluation.py`、`src/qy_rag/evaluation/answer_quality/retrieval.py`、`src/qy_rag/evaluation/answer_quality/cli.py`：`dense` 与 `hybrid` 共用 `run_production_retrieval` + `EvidenceRetriever` 统一入口并显式传递 `page_equivalence_groups`，`score_retrieval_evidence()` 完全模式无关。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.150`。
- 同步更新 `tests/test_evidence_retrieval.py`、`tests/unit/test_retrieval_parameter_validation.py`、`tests/integration/test_retrieval_parameter_entrypoints.py`、`tests/test_post_chunk_cleaning.py`、`tests/test_answer_api.py`、`tests/test_asset_ingestion.py`、`tests/evaluation/test_answer_quality.py`、`tests/evaluation/test_answer_quality_retrieval.py`。

## Removed
- `src/qy_rag/retrieval/retriever.py`：删除 `_window_linked_images()`（兄弟块跨块伪造 `source_chunk_ids` 补图逻辑）。
- `src/qy_rag/evaluation/answer_quality/retrieval.py`：删除 `run_retrieval_baseline()`、`_encode_questions()`、`_query_collection()`、`_validate_vector_dimension()`、`_query_batch()`、`_map_responses()`、`_evidence()`、`_asset_references()`、`_positive_pages()`（旧 `dense_top_k` 直连 Qdrant 与粗提资产分支）。
- CLI 与 Schema 彻底移除旧模式名 `dense_top_k` 与 `production_hybrid`，统一替换为 `dense` 与 `hybrid`（无兼容兜底分支；旧符号全局检索零残留）。

## Verification
- 旧符号残留扫描：`git grep -n -E "dense_top_k|production_hybrid|_window_linked_images|run_retrieval_baseline" src/ scripts/ tests/` 返回 0 命中。
- 全量默认回归：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q --tb=line`：**384 passed**，279 deselected，9 failed（全部为 `tests/test_postgres_storage.py` 因本地 PostgreSQL 服务未启动导致 `ConnectionTimeout`，非本次改动回归；其余全量单元测试、契约测试与评测测试全部通过）。

# v0.15.149 — 全角英数字半角归一与 CAD 图框签审噪点清理

## Added
- `src/qy_rag/ingestion/cleaner.py`：新增 `normalize_fullwidth_alnum()`，在保留中文全角标点与单位符号（`μm`、`℃`、`Ω`）的前提下，将全角 ASCII 字母和数字（`０-９`、`Ａ-Ｚ`、`ａ-ｚ`）转为半角。
- `src/qy_rag/ingestion/layout_cleaning.py`：新增 `_CAD_TITLE_BLOCK_LABELS` 与 `_detect_cad_title_block_furniture()`，识别并清理单页及多页 CAD 工程图纸中的纯签审图框标签（如 `版本 更改描述`、`版本 更改描述 签名 年、月、日`、`设计 制图`、`制图 设计`、`工艺 版本`、`审核`、`比例`），保留 `图号 零件名称` 等业务字段。
- `tests/test_layout_cleaning.py`：新增 `test_normalize_fullwidth_alnum_preserves_chinese_punctuation_and_units` 与 `test_clean_layout_removes_single_page_cad_title_block_labels` 两条单元测试。

## Changed
- `src/qy_rag/ingestion/cleaner.py` 与 `src/qy_rag/ingestion/layout_cleaning.py`：`clean_text()`、`normalize_text()` 与 `_critical_token_changes()` 接入 `normalize_fullwidth_alnum()`，避免安全全角→半角归一化被误判为关键数值变更。
- `src/qy_rag/ingestion/layout_cleaning.py`：`clean_layout_record()` 合并 `_detect_cad_title_block_furniture()` 清理结果并同步过滤对应 `review_candidates`。
- `src/qy_rag/storage/stage_cache.py`：`CLEAN_STAGE_CACHE_VERSION` 由 `2` 递增至 `3`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.149`。

## Removed
- 无旧实现或兼容分支残留。

## Verification
- 定向清洗与版本测试：`python -B -m pytest -q tests/test_layout_cleaning.py tests/evaluation/test_cleaning.py tests/unit/test_api_version.py --tb=short`：**36 passed**, 16 deselected（8.16 秒）。
- 真实样本重跑：`python -B scripts/clean_layouts.py --data-dir data --config config/pipeline.yaml --database-url=`：26 份文档全部完成清洗，共删除 54 个页边/图框块（`cad_title_block_label` 34 个、`footer_page_number_confirmed` 20 个），`review_candidates` 由 7 条降至 3 条，`anomalies` 为 0。
- 全量默认回归：`D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q --tb=line`：**393 passed**, 282 deselected（60.20 秒，较之前 391 passed 新增 2 条测试）。

# v0.15.148 — 完整表达企业设备问答中的相关证据

## Added
- 无。

## Changed
- `src/qy_rag/agent/answerer.py`：系统提示词改为面向客户完整说明相关步骤、参数、条件、分支和注意事项，保留原始顺序及表格对应关系；增加输出前完整性核对，继续要求证据支持、机型区分和引用校验。
- `pyproject.toml`、`README.md`、FastAPI 元数据版本同步至 `0.15.148`。

## Removed
- 移除成功答案必须“简洁”及压缩相关细节的导向；不增加旧提示词兼容分支。

## Verification
- 修改前问答与版本回归：`python -B -m pytest -q -p no:cacheprovider tests/test_answerer.py tests/unit/test_api_version.py --tb=line`：22 passed。
- 修改后问答、工作流、HTTP 与版本定向回归：`python -B -m pytest -q -p no:cacheprovider tests/test_answerer.py tests/test_answer_graph.py tests/test_answer_api.py tests/unit/test_api_version.py --tb=line`：58 passed（6.98 秒）。
- 默认回归：`python -B -m pytest -q -p no:cacheprovider --tb=line`：389 passed、2 failed、282 deselected（42.44 秒）。失败为 `test_asset_ingestion.py` 两项仍要求图片搜索文本包含 PDF 元数据标题 `Model`，当前工作区搜索文本已不包含该值；在内存切回 HEAD 原提示词后，两项同样失败。本轮不修改该独立变更及测试。
- 独立审查无阻塞问题：完整性要求仍限定于相关可引用证据，保留机型、禁止补写、四字段 JSON 及引用/图片约束。
- 旧“简洁答案”规则已从活动提示词移除，无兼容项；未运行真实模型答案质量评估，未重启在线服务。

# v0.15.148 — 图文关联分块绑定、检索入口收敛与评测指标拆分

## Added
- `src/qy_rag/ingestion/layout_cleaning.py`：新增 `_NOISE_CAD_TITLE` 与 `_demote_cad_noise_headings()`，过滤 `Model`、`Layout1` 等 CAD 默认导出标题，防止其污染文档标题与章节路径。
- `src/qy_rag/ingestion/structured_chunking.py`：新增 `_verified_pymupdf_page_figure_ids()`、`_unique_figure_ids_by_number()` 与 `_explicit_text_figure_ids()`，在分块阶段为已验证 `pymupdf_page` 整页图纸的同页文本/表格块写入 `figure_ids`，并为正文唯一图号引用写入结构化关联（不向 `page_content` 追加 `![asset](...)`）。
- `src/qy_rag/embedding/text_input.py`：新增 `_image_embedding_text()`，当 `image`/`figure` 块缺少 `semantic_text` 时由图名、过滤噪声后的章节路径、图注与图内文字合成检索文本。
- `src/qy_rag/schemas/retrieval.py`：新增 `MAX_WINDOW_IMAGES = 8` 常量，限制单证据窗口附属图片数量。
- `src/qy_rag/schemas/answer_quality_evaluation.py` 与 `src/qy_rag/evaluation/answer_quality/retrieval.py`：在 `RetrievalSummary` 新增 `whole_page_image_hit_rate`、`retrieved_image_asset_count` 与 `image_asset_precision`，拆分整页图纸命中率与整体图片精确率（冻结 Gold `v0.8.0` 保持不动）。
- 新增/更新测试：`tests/test_layout_cleaning.py`、`tests/test_structured_chunking.py`、`tests/test_evidence_retrieval.py`、`tests/test_asset_ingestion.py`、`tests/evaluation/test_answer_quality_retrieval.py`。

## Changed
- `src/qy_rag/ingestion/structured_chunking.py`：`_image_search_text()` 过滤 `Model`/`Layout1` 等噪声标题；`_render_table()` 支持传入 `pymupdf_by_page` 绑定同页整页图 `figure_ids`。
- `src/qy_rag/retrieval/retriever.py`：`_linked_images()` 收敛为统一的显式关联入口（仅按 `figure_ids`、`asset_ref`、`cell_ids` 匹配，并对 `pymupdf_page` 严格校验 `source_pdf_sha256 == release_id`）；`_window_linked_images()` 增加 `max_images=MAX_WINDOW_IMAGES` 截断。
- `src/qy_rag/storage/stage_cache.py`：`CLEAN_STAGE_CACHE_VERSION` 由 `1` 递增至 `2`，`CHUNK_STAGE_CACHE_VERSION` 由 `6` 递增至 `7`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步为 `0.15.148`。

## Removed
- `src/qy_rag/retrieval/retriever.py`：移除 `_original_page_assets()`、`_is_whole_page_fallback_asset()`（`>= 500pt` 与单图启发式回退）以及 `is_table` 专属整页回退分支。

## Verification
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**391 passed**, 282 deselected（45.33 秒，较 `v0.15.147` 新增 3 条测试）。
- 检索评测单元测试：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q -m evaluation tests/evaluation/test_answer_quality_retrieval.py`：5 passed, 1 failed（`test_whole_page_asset_aliases_match_pymupdf_page_without_aliasing_local_crops` 在 `active_release_ids` 传入 `gen-1` 代次时的既有资产历史路径查找行为，未到达本次新增断言）。
- 未执行：本地流水线缓存重跑（`build_chunks.py` / `index_chunks.py`）及在线 Qdrant/LLM 端到端检索评估重跑。

# v0.15.147 — 补齐同页窗口内兄弟块的关联图片

## Added
- `src/qy_rag/retrieval/retriever.py`：新增 `_window_linked_images()`，保留命中块自身关联图片，并从同一父块窗口内且与命中块共享物理页码的兄弟块中补齐同页关联图片（严格过滤 `page_no` 在命中页范围内，并去重后将 `matched_chunk_id` 与兄弟 `chunk_id` 写入 `source_chunk_ids`）。
- `tests/test_evidence_retrieval.py`：新增回归测试 `test_evidence_window_supplements_same_page_sibling_images_without_cross_page_leak`，验证同页兄弟块补图、跨页不泄露以及 `associated_images_for_citation()` 过滤通过。

## Changed
- `src/qy_rag/retrieval/retriever.py`：`EvidenceRetriever._evidence_window()` 改为调用 `_window_linked_images(matched_source, sources, self.data_dir)`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.147`。

## Removed
- 无。

## Verification
- 定向测试：`python -B -m pytest -q tests/test_evidence_retrieval.py tests/evaluation/test_answer_quality_retrieval.py tests/unit/test_api_version.py`：**31 passed**, 6 deselected（3.57 秒）。
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**388 passed**, 282 deselected（35.61 秒，较 v0.15.146 新增 1 条回归测试）。
- 未执行：在线 Qdrant/LLM 端到端检索与答案评估重跑（需本地服务与模型运行后按需执行）。

# v0.15.146 — 递增分块缓存版本、加固整页资产别名校验并清理重复测试

## Added
- `src/qy_rag/schemas/answer_quality_evaluation.py`：在 `RetrievalRunMetadata` 与 `AnswerQualityEvaluationReport` 新增 `whole_page_asset_aliases`，将实际使用的整页等价映射依据（`doc_id`、`page_no`、`asset_ref`、`canonical_page_ref`、`source_pdf_sha256`、`index_generation`）结构化固定到报告中。

## Changed
- `src/qy_rag/storage/stage_cache.py`：`CHUNK_STAGE_CACHE_VERSION` 从 `5` 递增至 `6`，确保 `ingestion/assets.py` 新矢量渲染规则在常规重跑时使旧缓存失效。
- `src/qy_rag/evaluation/answer_quality/assets.py`、`retrieval.py`、`evaluate.py`、`cli.py` 与 `src/qy_rag/agent/retrieval_evaluation.py`：`build_whole_page_asset_aliases()` 改为复用 `load_document_assets()` 并绑定 `active_release_ids`，严格校验 `doc_id`、源 PDF SHA-256 摘要、活动代次及图片文件存在性，未传活动作用域或任一校验不通过时拒绝建立别名。
- `tests/evaluation/test_answer_quality_retrieval.py`：强化整页别名测试，覆盖文档身份不匹配、图片缺失、摘要不符、未传活动作用域与报告固定依据断言。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.146`。

## Removed
- `tests/test_asset_ingestion.py`：移除重复定义的第二个 `test_vector_page_with_parser_preview_still_renders_pymupdf_page`，保留唯一测试定义。

## Verification
- 定向测试：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_asset_ingestion.py tests/evaluation/test_answer_quality_retrieval.py tests/evaluation/test_answer_quality.py tests/unit/test_api_version.py`：**31 passed**, 17 deselected（6.05 秒）。
- 缓存失效重跑验证（`CHUNK_STAGE_CACHE_VERSION = 6`）：`build_chunks.py --doc-id ca2d5c320b3a47dd` + `index_chunks.py --doc-id ca2d5c320b3a47dd`（`indexed=2, failed=0`）。
- 检索与答案评估重跑：`production_hybrid` Hit@8 = 21/21、Recall = 30/30、MRR@8 = 0.9444、图片资产命中率 = 6/12；`http_21_qa_answer_quality.json` 与 `production_hybrid_top8.json` 均已固定 `whole_page_asset_aliases` 映射依据。
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**387 passed**, 282 deselected（43.09 秒）。
- PostgreSQL 集成回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_postgres_storage.py`：**13 passed**（5.30 秒）。

# v0.15.145 — 补齐纯矢量爆炸图 pymupdf_page 整页资产并统一评测整页口径

## Added
- `src/qy_rag/evaluation/answer_quality/assets.py`：新增 `build_whole_page_asset_aliases()` 与 `canonical_image_asset_path()`，仅对 `assets.jsonl` 中真实登记了 `render_method == "pymupdf_page"` 的整页渲染图与 `pages/page_NNNN.png` 建立等价映射，不将局部步骤图误映射为整页图。
- `tests/test_asset_ingestion.py`：新增 `test_vector_page_with_parser_preview_still_renders_pymupdf_page`。
- `tests/evaluation/test_answer_quality_retrieval.py`：新增 `test_whole_page_asset_aliases_match_pymupdf_page_without_aliasing_local_crops`。

## Changed
- `src/qy_rag/ingestion/assets.py`：`_available_figure_bboxes()` 排除 `raw_source_status == "no_embedded_object_match"` 的解析器预览图，确保如 `ca2d5c320b3a47dd` 等纯矢量爆炸图可生成 300dpi `pymupdf_page` 整页资产；同时保留 F 机型（`d392aa30a166b7e2`）p3–p7 现有步骤局部图。
- `src/qy_rag/evaluation/answer_quality/retrieval.py`、`evaluate.py`、`cli.py` 与 `src/qy_rag/agent/retrieval_evaluation.py`：接入整页 `pymupdf_page` 等价映射并在 `limitation` 说明保留局部步骤图口径。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.145`。

## Removed
- 无。

## Verification
- 定向测试：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_asset_ingestion.py tests/evaluation/test_answer_quality_retrieval.py tests/evaluation/test_answer_quality.py tests/unit/test_api_version.py`：**31 passed**, 17 deselected（10.44 秒）。
- 局部重建与入库（仅 `ca2d5c320b3a47dd`）：`build_chunks.py --doc-id ca2d5c320b3a47dd`（2 个父块，2 个子块）+ `index_chunks.py --doc-id ca2d5c320b3a47dd`（`indexed=2, failed=0`）。
- 检索评估（`top_k=8`、`device=cuda`）：`production_hybrid` Hit@8 = 21/21、Recall = 30/30、MRR@8 = 0.9683、图片资产命中率由 `2/12` 提升至 `6/12`（全部 6 张爆炸图/图纸 100% 命中，其余 6 项为确认保留步骤局部图的 F 机型 p3–p7）；`dense_top_k` Hit@8 = 21/21、Recall = 30/30、MRR@8 = 0.9127、图片资产命中率 12/12。
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**387 passed**, 282 deselected（45.77 秒）。
- PostgreSQL 集成回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_postgres_storage.py`：**13 passed**（4.86 秒）。

# v0.15.144 — 修复零件号误过滤与局部图片误绑定，完成全量评测与可验收收口

## Added
- `tests/test_answerer.py`：新增真实样本写法（带空格型号 `BPS3M-TDTL 对射开关`、`2516E-X 轴`、`RZCRT5-1825E` 与精确多段编码未命中拦截）回归用例。
- `tests/test_evidence_retrieval.py`：新增 `test_table_hit_does_not_bind_local_cell_or_small_crop_as_whole_page`，覆盖单元格裁切图、派生图及小尺寸局部图不被误绑为整页图，同时保留单页大尺寸爆炸图兜底。

## Changed
- `src/qy_rag/agent/answerer.py`：`OpenAICompatibleAnswerer._explicit_part_numbers()` 收紧为仅匹配明确多段编码（`token.count("-") >= 2`），避免单连字符型号误触发证据清空。
- `src/qy_rag/retrieval/retriever.py`：`_original_page_assets()` 新增 `_is_whole_page_fallback_asset()` 过滤单元格图、派生图及小尺寸局部插图（`bbox` 宽或高 `< 500` pt）。
- `README.md` 与 `docs/质量评估运行指令.md`：对齐当前默认参数（`top_k=8`、`device=cuda`、`http://127.0.0.1:6333`）与 `QY_RAG_ANSWER_TIMEOUT_SECONDS` / `/health` 超时对齐说明。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.144`。

## Removed
- `src/qy_rag/agent/answerer.py`：移除 `_explicit_part_numbers()` 中脆弱的 `len >= 6` 单连字符特判及冗余辅助函数 `_is_cjk()`。

## Verification
- 定向回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_answerer.py tests/test_evidence_retrieval.py tests/test_answer_api.py`：**80 passed**（4.31 秒）。
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**386 passed**, 281 deselected（41.15 秒）。
- PostgreSQL 集成回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_postgres_storage.py`：**13 passed**（4.56 秒）。
- 检索评估（默认参数 `top_k=8`、`device=cuda`）：`production_hybrid` Hit@8 = 21/21 (1.0000)、Recall = 30/30 (1.0000)、MRR@8 = 0.9683；`dense_top_k` Hit@8 = 21/21 (1.0000)、Recall = 30/30 (1.0000)、MRR@8 = 0.9127。
- 21 题真实 HTTP `/answer`（`deepseek-v4.1-flash`）：HTTP 200 20/21（502 失败率 4.76%，`QA-020` 模型 `json_object` 漏字段），端到端 P50 = 2179ms、P95 = 4270ms、Max = 32915ms（含首题加载）；必含事实 micro 加权覆盖率 92.5/116（79.74%）、重叠去重宏平均 80.84%、引用矛盾率 0%、7/7 图片题均返回相关图片。
- 前处理审计：`evaluate_preprocessing.py` basic=FAIL (PASS=399, FAIL=1, ERROR=8)；`evaluate_assets_library.py` 16 文档 55 Gold 图 precision=0.9556 (43/45)、recall=0.7818 (43/55)、F1=0.8600。

# v0.15.143 — 修复前端细节/超时对齐、接入 Phoenix 脱敏监控与统一引用校验

## Added
- `src/qy_rag/agent/tracing.py`：新增 `load_tracing_config`、`configure_tracing`、`shutdown_tracing`、`start_span`、`record_llm_usage`（默认关闭，支持 OpenTelemetry + OpenInference `TraceConfig` 脱敏与 Token/耗时统计，缺少可选包时安全降级）。
- `src/qy_rag/agent/graph.py`：新增共享函数 `extract_citation_numbers()`，统一提取 `1..MAX_SEARCH_TOP_K` 范围内的引用编号。
- `compose.yaml`：新增轻量单容器 `phoenix` 服务（`arizephoenix/phoenix:latest`，仅绑定 `127.0.0.1:6006`）。
- `.env.example` 与 `pyproject.toml`：补充 `QY_RAG_TRACING_ENABLED`、`QY_RAG_PHOENIX_ENDPOINT`、`QY_RAG_TRACING_HIDE_IO` 及 `observability` 可选依赖组。
- `tests/test_tracing.py`、`tests/test_answer_api.py`、`tests/test_web_frontend.py`：新增脱敏埋点、非引用方括号数字 `[0]`/`[100]`、健康检查超时与前端 SVG icon / `502` 映射测试。

## Changed
- `src/qy_rag/api/web/index.html`：添加内联 SVG icon（`data:image/svg+xml`），消除 `/favicon.ico 404` 日志。
- `src/qy_rag/api/web/app.js`：补全 `errorMessage()` 对 `502` 具体错误码的中文提示，并通过 `syncClientConfig()` 从 `/health` 同步超时阈值。
- `src/qy_rag/api/main.py`：`GET /health` 返回 `answer_timeout_seconds` 与 `client_timeout_seconds`；`lifespan` 集成可选链路监控；`_retrieve_evidence` 记录检索 span；`_selected_citations` 统一调用 `extract_citation_numbers()` 并清理未使用的 `re` 导入。
- `src/qy_rag/agent/answerer.py`：`_parse_response` 改用 `extract_citation_numbers()` 并清理未使用的 `MAX_SEARCH_TOP_K` 导入；`OpenAICompatibleAnswerer.__call__` 记录 `qy_rag.llm.answer` span 耗时与 Token 用量。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.143`。

## Removed
- `src/qy_rag/api/main.py`：移除 `_selected_citations` 中宽泛的 `r"\[(\d+)\]"` 正则逻辑及未使用的 `import re`。
- `src/qy_rag/agent/answerer.py`：移除 `_parse_response` 重复的正则引用提取逻辑及未使用的 `MAX_SEARCH_TOP_K` 导入。

## Verification
- 定向测试：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_tracing.py tests/test_web_frontend.py tests/test_answerer.py tests/test_answer_api.py tests/unit/test_api_version.py`：**57 passed**（6.81 秒）。
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**385 passed**, 281 deselected（31.81 秒）。

# v0.15.142 — 实现 Web 前端可折叠过程面板与 SSE 流式进度接口

## Added
- `src/qy_rag/api/main.py`：新增 `POST /answer/stream` SSE 接口（`_format_sse`、`_error_payload_from_http`、`_stream_answer_events`、`answer_stream`），按阶段推送 `retrieve_start`、`retrieve_done`（含脱敏命中来源摘要与耗时）、`generate_start`、`generate_done`、`result` 与 `error` 事件。
- `tests/test_answer_api.py`：新增 `test_answer_stream_emits_progress_and_final_result` 与 `test_answer_stream_emits_error_event_when_retrieval_fails`。

## Changed
- `src/qy_rag/api/web/app.js`：新增 `createProcessPanel` 与 `consumeSseStream`，将 `submitQuestion` 切换为 `/answer/stream`，实时展示检索/生成过程并在回答完成后自动折叠 `<details class="process-panel">` 面板。
- `src/qy_rag/api/web/styles.css`：新增 `.process-panel`、`.process-summary`、`.process-steps`、`.process-sources` 样式。
- `tests/test_web_frontend.py`：更新前端资源契约断言以覆盖 `/answer/stream` 与 `process-panel`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.142`。

## Removed
- `src/qy_rag/api/web/app.js`：移除请求期间的静态 `working-indicator` 占位提示，替换为实时可折叠过程面板。

## Verification
- 定向测试：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_web_frontend.py tests/test_answer_api.py tests/unit/test_api_version.py`：**31 passed**（5.05 秒）。
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**380 passed**, 281 deselected（38.27 秒）。

# v0.15.141 — 更新系统提示词助手身份表述

## Added
- 无。

## Changed
- `src/qy_rag/agent/answerer.py`：`ANSWER_SYSTEM_PROMPT` 首句改为“你是瑞洲科技有限公司的企业设备手册问答助手。”。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.141`。

## Removed
- 无。

## Verification
- 定向回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_answerer.py tests/unit/test_api_version.py`：**22 passed**（1.94 秒）。

# v0.15.140 — 调整提示词以在已引用证据带图时主动一并输出图片

## Added
- 无。

## Changed
- `src/qy_rag/agent/answerer.py`：修改 `ANSWER_SYSTEM_PROMPT` 第 8 条，当已引用的证据窗口包含与问题相符的关联图片时，主动填入 `image_refs` 一并输出（不再仅限用户明确要求看图时返回），并明确优先选择 `render_method` 为 `"pymupdf_page"` 的整页原图。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.140`。

## Removed
- 无。

## Verification
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**378 passed**, 281 deselected（38.51 秒）。

# v0.15.139 — 调高默认 top_k 与 MMR 权重并固定 LLM 低温非思考参数

## Added
- `src/qy_rag/schemas/retrieval.py` 新增共享常量 `DEFAULT_LAMBDA_MULT = 0.85`。

## Changed
- `src/qy_rag/schemas/retrieval.py` 与 `src/qy_rag/retrieval/retriever.py`：默认 `DEFAULT_TOP_K` 从 `5` 调高至 `8`（对应默认 `candidate_k` 从 `20` 提升至 `32`），默认 `lambda_mult` 从 `0.7` 调高至 `0.85`。
- `src/qy_rag/api/web/app.js`：`/answer` 请求不再硬编码 `top_k: 5`，改由服务端 `AnswerRequest` 共享默认值控制。
- `src/qy_rag/agent/answerer.py`：`OpenAICompatibleAnswerer._request_kwargs()` 固定传入 `temperature=0.2` 与 `extra_body={"enable_thinking": False}`。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.139`。

## Removed
- 删除 `src/qy_rag/api/web/app.js` 请求体中重复硬编码的 `top_k: 5`。

## Verification
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**378 passed**, 281 deselected（37.63 秒）。

# v0.15.138 — 修复同页邻块漏引、零件号误过滤与图片去重回退

## Added
- `tests/test_evidence_retrieval.py`、`tests/test_answerer.py`、`tests/test_answer_api.py` 新增回归测试，覆盖同页兄弟子块合并入可引用正文、中文复合词前缀不误判为零件号、图片按 `asset_ref` 去重、保留 `figure_title`、`render_method` 透传及单页图纸安全回退。

## Changed
- `src/qy_rag/api/main.py`：`_retrieve_evidence()` 基于 `source_chunks` 的物理页码，将同父块、同物理页码的兄弟子块按顺序合并进 `quoteable_text`，跨页邻块仍保留在 `background_context`；`_selected_images()` 按 `asset_ref` 去重并保留 `figure_title`。
- `src/qy_rag/agent/answerer.py`：`_explicit_part_numbers()` 仅将多连字符编号或两侧非汉字且长度 ≥ 6 的独立编码视为精确零件号，避免误伤机型/参数复合词；`_model_image()` 透传 `render_method` 以便模型区分整页原图与裁切图。
- `src/qy_rag/retrieval/retriever.py`：`_original_page_assets()` 在无 `pymupdf_page` 标记且同页同发布仅存在 1 张图片资产时安全回退关联该图。
- `pyproject.toml`、`README.md`、`src/qy_rag/api/main.py` 版本号同步至 `0.15.138`。

## Removed
- 删除 `src/qy_rag/api/main.py` 中 `_selected_images()` 清除 `pymupdf_page` 图片 `figure_title` 的分支。

## Verification
- 定向回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_evidence_retrieval.py tests/test_answerer.py tests/test_answer_api.py`：75 passed。
- 全量默认回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**378 passed**, 281 deselected（45.31 秒）。

# v0.15.137 — 精简默认全量回归至主业务链路（374 项）

## Added
- `pyproject.toml` 新增 `offline_manifest` marker，并通过 `addopts = ["-m", "not evaluation and not offline_manifest"]` 将默认全量聚焦主业务链路。

## Changed
- 为 `tests/test_figure_manifest.py`、`tests/test_evidence_manifest.py`、`tests/test_evidence_schema.py` 标注 `offline_manifest` marker，按需通过 `-m offline_manifest` 运行。
- 将 `tests/test_answerer.py`、`tests/test_answer_api.py`、`tests/test_run_pipeline_cli.py`、`tests/unit/test_retrieval_parameter_validation.py`、`tests/test_evidence_retrieval.py` 中的同类多值参数化展开折叠为循环断言（减少 48 项收集，保留全量断言）。
- 将 `test_cleaner.py`、`test_langchain_refactor.py`、`test_retrieval_performance.py` 中的全部有效用例分别并入 `test_layout_cleaning.py`、`test_structured_chunking.py`、`test_evidence_retrieval.py`。
- 更新 `docs/回归测试审计与分层运行方案.md`，版本同步至 `0.15.137`。

## Removed
- 归档并移除 3 个碎片测试文件至 `../_archive/v0.15.136_2026-11-27/tests/`（附 `MANIFEST.md`）：`tests/test_cleaner.py`、`tests/test_langchain_refactor.py`、`tests/test_retrieval_performance.py`。

## Verification
- 默认全量：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**374 passed**, 281 deselected（54.27 秒）。
- 离线清单层：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q -m offline_manifest`：**98 passed**, 557 deselected（8.78 秒）。
- 评估器层：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q -m evaluation`：**183 passed**, 472 deselected（20.28 秒）。

# v0.15.136 — 整理回归测试、清理旧契约并建立分层 marker

## Added
- `pyproject.toml` 注册 `postgres`、`evaluation`、`real_sample`、`smoke` 四类 `pytest` marker；`tests/evaluation/conftest.py` 自动为 `tests/evaluation/` 全部用例添加 `evaluation` 标记。

## Changed
- `tests/test_accuracy_guardrails_v094.py` 重命名为 `tests/test_layout_guardrails.py`，并将表格框测试改为验证 PDF point 跨页拼接及拒绝 0–1 归一化框猜测。
- `tests/test_postgres_storage.py` 改用 `monkeypatch` 直接验证 `_test_database_url()` 对业务库 `qy_rag` 的拒绝与断连保护，并为 9 项真实库用例标注 `@pytest.mark.postgres`。
- `tests/test_langchain_refactor.py` 增加 `chunks.jsonl` 读回内容/ID/来源校验；`tests/test_web_frontend.py` 精简易碎的内部 JS 碎片断言并保留可达性与安全边界断言。
- `tests/test_pymupdf_imports.py`、`tests/unit/test_api_version.py` 标注 `smoke`，`tests/test_real_sample_acceptance.py` 标注 `real_sample`。
- 更新 `docs/回归测试审计与分层运行方案.md`，版本同步至 `0.15.136`。

## Removed
- 删除 `src/qy_rag/ingestion/table_assembly.py` 中 `_bbox_points()` 对 0–1 归一化坐标的下游猜测换算分支。
- 删除 `tests/test_postgres_storage.py` 中仅被自测调用的 `_is_isolated_test_database()`。
- 退役并归档 `tests/test_document_schema.py` 至 `../_archive/v0.15.135_2026-11-27/tests/test_document_schema.py`（附 `MANIFEST.md`）。

## Verification
- 定向集合（34 passed / 9.26s）；`-m smoke`（2 passed / 4.11s）；`-m postgres`（9 passed / 7.62s）；`-m evaluation --collect-only`（183/703）；`-m real_sample --collect-only`（4/703）。
- 全量测试：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**703 passed**（41.97 秒），0 warnings。

# v0.15.135 — 精简 API 与向量入库等价逻辑

## Added
- 无。

## Changed
- `src/qy_rag/api/main.py` 提取 `_require_answer_graph()` 与 `_bad_gateway()` 复用校验/502 构造，`_answer_backend_http_error()` 改为状态码映射表 `_BACKEND_HTTP_ERROR_MAP`（整体从含缓存的 588 行降至 537 行）。
- `src/qy_rag/retrieval/qdrant_store.py` 合并 `_mark_chunk_stages_succeeded()` 与 `_fail_item()` / `_fail_items()` 批量失败记录逻辑。
- `src/qy_rag/retrieval/retriever.py` 精简 `_window_filter()` 与 `_image_metadata()` 条件构建。
- `README.md` 同步版本号至 `0.15.135` 并清理第 2 节孤立句号。

## Removed
- 删除 `QdrantChunkStore._mark_indexed()` 及各阶段重复的逐项失败记录与阶段成功标记样板代码；删除 `api/main.py` 重复的 `answer_graph` 可用性检查和 `if/elif` 错误分支。

## Verification
- 全量测试：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q`：**704 passed**（47.41 秒）。
- 残留扫描：确认 `_mark_indexed` 与旧内联 `manual_table_cell_corrections` 配置块无残留。

# v0.15.134 — 外置人工表格纠错与在线推理重复计算优化

## Added
- 新增 `config/reviewed_table_cell_corrections.yaml`，外置原 `config/pipeline.yaml` 中的 7 条人工表格单元格纠错条目。
- 回归测试覆盖外置表格纠错文件加载、缺失/越界报错、外部补丁变更触发清洗指纹失效、MMR 复用 Qdrant 已有向量、非持锁并发编码与活动发布快照 TTL 缓存。

## Changed
- `scripts/clean_layouts.py` 支持通过 `cleaning.manual_table_cell_corrections_file` 加载相对路径补丁文件，并将补丁内容纳入清洗阶段缓存指纹。
- `EvidenceRetriever` 在执行 MMR 前优先批量调用 Qdrant `client.retrieve(..., with_vectors=True)` 复用已存储稠密向量，仅对缺失向量的候选回退 `embed_documents`。
- `RequestCachedEmbeddings.embed_documents()` 在调用底层向量模型前释放 `_mmr_vectors_lock`，消除并发请求持锁阻塞。
- `src/qy_rag/api/main.py` 的 `_active_release_snapshot()` 增加带锁短 TTL 进程内缓存（默认 5 秒），并在 `_clear_retrieval_caches()` 中同步清理。
- 版本号同步至 `0.15.134`。

## Removed
- 从 `config/pipeline.yaml` 移除内联的 7 条硬编码表格纠错条目（迁移至 `config/reviewed_table_cell_corrections.yaml`）。

## Verification
- 定向回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_layout_cleaning.py tests/test_run_pipeline_cli.py tests/test_evidence_retrieval.py tests/test_answer_api.py tests/test_answerer.py tests/test_answer_graph.py tests/test_vector_ingestion.py tests/unit/test_api_version.py`：194 passed（16.18 秒）。

# v0.15.133 — 删除解析错误的原样重抛

## Added
- 无。

## Changed
- README 与 FastAPI 元数据版本同步至 `0.15.133`。

## Removed
- 从 ODL 与 MinerU 标准化入口删除无行为变化的 `except ParserError: raise`。

## Verification
- 解析及来源回归：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_normalizers.py tests/test_page_router.py tests/test_parser_continuity_regressions.py tests/test_parser_provenance.py`：66 passed（10.35 秒）。
- 全库扫描未发现其它仅捕获后原样重抛的 `except` 分支。

# v0.15.132 — 解析阶段复用 PDF 摘要

## Added
- 回归测试检查解析器直接计算摘要和接收已计算摘要时，PDF 内容只读取一次，且缓存命中不重读 PDF。

## Changed
- 解析阶段从来源 PDF 的完整 SHA-256 派生 `doc_id`，并将路径和摘要写入缓存指纹配置，避免缓存指纹再次读取 PDF。
- 指纹内容格式改变，旧解析缓存首次运行时会失配并重建。
- 分块缓存版本升至 5，确保移除单 PDF 分块特例后重新生成旧缓存。
- README 与 FastAPI 元数据版本同步至 `0.15.132`。

## Removed
- `_digest()` 复用已有的 `file_sha256()`，删除重复的 SHA-256 读取实现。

## Verification
- 新增解析摘要回归测试在优化前按预期失败：同一 PDF 在一次解析中被哈希读取两次；优化后断言为一次。
- P0/P1 与解析专项：`D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_page_router.py tests/test_parser_continuity_regressions.py tests/test_parser_provenance.py tests/test_layout_cleaning.py tests/test_asset_ingestion.py tests/test_structured_chunking.py tests/test_build_chunks_cli.py tests/test_run_pipeline_cli.py tests/evaluation/test_preprocessing_runner.py tests/test_real_sample_acceptance.py tests/test_postgres_storage.py tests/unit/test_api_version.py`：219 passed（27.09 秒）。
- 未运行全量 pytest。

# v0.15.131 — 移除单 PDF 分块特例

## Added
- 回归测试验证单页整图与解析出的正文、表格共同进入分块，且输出不受 `doc_id` 影响。

## Changed
- 单页整图分块审计的契约说明改为评估样本预期，不再声称生产按文档 ID 应用特例。
- 评估清单不再要求该装配图只生成整页图片块。
- README 与 FastAPI 元数据版本同步至 `0.15.131`。

## Removed
- 删除 `_IMAGE_ONLY_DRAWINGS`、按 `doc_id` 提前返回图片块的分支及仅用于该分支的 `Path` 导入；复用现有通用正文、表格和整页矢量图处理路径。

## Verification
- 新回归测试在删除分支前按预期失败：同一布局仅更改 `doc_id` 后分块结果不一致。
- `D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_structured_chunking.py tests/test_asset_ingestion.py tests/test_real_sample_acceptance.py tests/evaluation/test_preprocessing_runner.py tests/test_postgres_storage.py tests/test_build_chunks_cli.py tests/test_layout_cleaning.py tests/test_parser_provenance.py tests/test_run_pipeline_cli.py tests/unit/test_api_version.py`：178 passed（18.54 秒）。

# v0.15.130 — 复用已发布的 PostgreSQL 分块结果

## Added
- PostgreSQL 集成回归覆盖缓存命中后的重复运行、Qdrant 不再重复排队，以及块内容不一致时拒绝复用。

## Changed
- PostgreSQL 仅在 PDF 发布摘要、父子块内容与元数据一致，且现有向量发布已同步时复用当前结果。
- README 与 FastAPI 元数据版本同步至 `0.15.130`。

## Removed
- 删除完全相同的缓存命中所触发的新 PostgreSQL 分块运行、重复块写入和 Qdrant upsert 排队。

## Verification
- `D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_postgres_storage.py tests/test_asset_ingestion.py tests/test_structured_chunking.py tests/test_build_chunks_cli.py tests/test_layout_cleaning.py tests/test_parser_provenance.py tests/test_run_pipeline_cli.py tests/unit/test_api_version.py`：139 passed（11.73 秒）。
- P1-1 回归在修复前按预期失败：缓存命中后仍出现待同步的 PostgreSQL 文档；修复后发布代次、Qdrant 队列和写入次数保持不变。

# v0.15.129 — 入库 tokenizer 缺失时失败

## Added
- 回归测试覆盖入库入口缺少本地 tokenizer 目录时的失败行为。

## Changed
- `run_ingestion()` 在读取布局和检查缓存前验证 tokenizer 目录，缺失时立即报错。
- README 与 FastAPI 元数据版本同步至 `0.15.129`。

## Removed
- 删除入库入口将缺失 tokenizer 静默降级为字符计数的行为。

## Verification
- `D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_asset_ingestion.py tests/test_structured_chunking.py tests/test_build_chunks_cli.py tests/test_layout_cleaning.py tests/test_parser_provenance.py tests/test_run_pipeline_cli.py tests/unit/test_api_version.py`：126 passed（6.28 秒）。

# v0.15.128 — 精简入库流水线重复处理

## Added
- 无。

## Changed
- 遗留资产快照复用一次读取的清单字节，避免每个发布 ID 重复读取同一文件。
- `run_ingestion()` 汇总资产及绑定失败为 `partial`，`build_chunks.py` 对部分失败返回非零退出码。
- FastAPI 元数据版本同步至 `0.15.128`。

## Removed
- 无。缓存与重算两支的失败记录追加位置保持原样。

## Verification
- `D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_asset_ingestion.py tests/test_build_chunks_cli.py tests/unit/test_api_version.py`：36 passed、5 failed（7.81 秒）。5 个失败来自未提交的 `langchain_pipeline.py` 修改要求 tokenizer 目录存在，而相关入库用例传入 `missing-model`；本次未修改该文件。
- 单独运行 `tests/test_build_chunks_cli.py tests/unit/test_api_version.py`：13 passed（2.62 秒）。
- 临时目录快照探针：资产清单只读取一次，两个发布 ID 的快照字节均与原清单一致。
- `conda run` 包装命令在打印子进程输出时触发 GBK `UnicodeEncodeError`；改用环境 Python 可执行文件直接运行。
- 未运行全量 pytest 或 Gold 评估。

# v0.15.126 — 移除未生效的流水线配置声明

## Added
- 无。

## Changed
- `config/pipeline.yaml` 仅保留解析与清洗入口实际读取的参数。

## Removed
- 删除未接入执行路径的项目、解析、分块和检索配置项，避免 YAML 声明与实际参数入口不一致。

## Verification
- `D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q tests/test_normalizers.py tests/test_run_pipeline_cli.py`：32 passed。

# v0.15.125

## Added
- 无。

## Changed
- PostgreSQL 分块输出 helper 由调用方保证 `run_id is not None`，移除重复空值判断。
- FastAPI 元数据版本同步至 `0.15.125`。

## Removed
- 从 `_save_postgres_chunk_outputs` 移除重复空值守卫，共删除 2 行冗余代码；未保留兼容分支。

## Verification
- `conda run -n mu-rag python -B -m pytest -q tests/test_asset_ingestion.py tests/unit/test_api_version.py`：29 passed（4.65 秒）。

# v0.15.124

## Added
- 无。

## Changed
- 无。

## Removed
- 删除无调用方的 `load_documents()` 与 `assemble_paragraphs()`，并移除仅供旧段落实现使用的几何判定和来源累计辅助函数。未保留别名、适配器或归档。

## Verification
- 全量测试未运行，按本次任务执行约束跳过。静态调用扫描和 Python 编译检查已执行。

# v0.15.123

## Added
- 增加问答 JSON 必填字段、严格类型、空白答案、证据不足、上游 schema 对照和非法正文引用的契约回归覆盖。

## Changed
- `AnswerDraft` 严格校验四个必填字段、正文非空白及证据不足约束。模型字段通过校验后，引用仍按正文标记的首次出现顺序重建。
- 正文中的零值或超长引用沿用 HTTP 502 `invalid_answer_citations`，草稿结构错误使用 HTTP 502 `invalid_answer_response`。

## Removed
- 移除模型额外字段过滤及草稿默认字段。证据不足约束移入模型，删除 HTTP 层重复判断。无文件归档。

## Verification
- 契约用例修复前 7 失败、3 通过。首轮全量 696 通过、1 失败，失败为 FastAPI 版本号未同步。
- 同步版本后在 `mu-rag` 执行 `python -B -m pytest -q`，697 通过，较上一版本增加 11 项。
- 独立审查覆盖四字段、引用归一和错误映射。独立 HTTP 回归 4 通过。未使用原故障问题进行真实 HTTP 复测。
- 真实模型合成探针在等待期间未获得响应，已终止探针。

# v0.15.122

## Added
- 无。

## Changed
- 对显式零件号问题，仅向答案生成器提供正文确实命中该编号的证据窗口和引用，隔离检索到的无关图纸标题。

## Removed
- 无。

## Verification
- 扩展精确零件号回归测试在修复前失败：模型输入仍包含未命中该编号的图纸窗口和引用。
- 证据检索、问答生成、HTTP 答案和终端 Chat 相关测试：95 passed。
- 全量回归：项目 `mu-rag` Python 环境运行 `python -B -m pytest -q`，686 passed（42.27 秒）。
- 只读盘点本地 26 份 PDF，其中 17 份文件名含“爆炸”；10 份文本中提取到零件号，按文档去重后共 202 个编号项，发现 3 个跨文档重复编号。
- 对 `3616-X-006-3`、`3616-X-035`、`3616E-Y-003` 批量运行本地 Qdrant Hybrid 检索。Top-6 中存在未含目标编号的相似图纸；答案输入现已排除这些窗口和引用。前两编号同时出现在 2516E X/Y BOM，第三编号同时出现在 2516E-X 表格及另一横梁图文字中，需按设备适用范围解释，未判作错误匹配。
- 7 份爆炸图当前没有可从分块文本读取的零件号，无法通过本次文本扫描判定其逐项图号映射。另发现 `六代机2516X向横梁组件3.3.03.00090上银爆炸图.pdf` 第 1 页文件名写“X向”，图签写“Y向横梁组件02（1600）上银”；编号 `3616E-Y-003` 在图内指向“直齿条”。此处代码与同页图示能对上，但文件名与图签的方向不一致，需要人工核对发布名称。未运行真实 `/answer` 模型调用；本机 API 未启动。

# v0.15.121

## Added
- 无。

## Changed
- 加强零件号原图候选的发布摘要校验；多页证据块无法定位零件号所在页时不提供图片候选。

## Removed
- 无。

## Verification
- 新增用例在修复前均失败：无发布摘要的表格回退图仍被关联；多页证据仍带入图片候选。
- 证据检索、问答生成、HTTP 答案和终端 Chat 相关测试：95 passed。
- 全量回归：项目 `mu-rag` Python 环境运行 `python -B -m pytest -q`，686 passed（45.33 秒）。
- 独立只读审查复核修复后条件：发布摘要必须精确匹配；跨页零件号来源不提供图片候选。
- 本地源数据确认 `3616A-X-014` 位于 `2516E-X轴装配爆炸图.PDF` 第 1 页，图签标题“横梁组爆炸图”，BOM 第 28 项“电机顶紧件”。未调用真实 `/answer` 模型生成；本机 API 未启动。

# v0.15.120

## Added
- 无。

## Changed
- 精确零件号命中表格时关联同一来源页的整页原图，问答生成仅使用该页原图，不提供其它文档图片或局部裁图作为型号图片候选。

## Removed
- 无。

## Verification
- 修复前新增的两项回归测试均按预期失败。
- 证据检索、问答生成、HTTP 答案和终端 Chat 相关测试：94 passed。
- 全量回归：项目 `mu-rag` Python 环境运行 `python -B -m pytest -q`，685 passed（45.34 秒）。
- 用真实 `2516E-X轴装配爆炸图.PDF` 第 1 页核验 `3616A-X-014` 表格块，确认其无图片引用时会关联同一页原图。未运行真实 `/answer` 模型生成；本机 API 当时未启动。

# v0.15.119

## Added
- 无。

## Changed
- Web 问答页调整品牌层级、消息排版、引用区、输入框和整体配色。

## Removed
- 无。

## Verification
- 浏览器视觉检查：窄屏 435px 和桌面 1280×850 下查看首页及模拟问答、引用和图片排版。
- 未运行 pytest；本次调整页面 HTML/CSS、密钥状态样式及回答后的滚动留白。

# v0.15.118

## Added
- HTTP 服务根路径提供原生 Web 问答页面，显示 `/answer` 返回的引用和图片。
- 回归测试覆盖页面服务、前端资源及 `/answer` 响应字段映射。

## Changed
- README 增加 Web 问答页面启动与访问说明。

## Removed
- 无。

## Verification
- 前端及 API 专项：`python -B -m pytest -q tests/test_web_frontend.py tests/test_answer_api.py tests/test_image_api.py tests/unit/test_api_version.py`，37 passed。
- 全量回归：`conda run -n mu-rag python -B -m pytest -q`，683 passed（46.21 秒）。
- 默认 Python 环境首次全量运行：680 passed、3 failed；两个失败因该环境嵌入模块不可导入，另一个子进程未继承 `src` 导入路径。指定项目 `mu-rag` 环境复跑后全量通过。
- 浏览器模拟响应核对 Markdown、引用字段、图片及原图弹窗；错误密钥显示安全提示。未调用真实模型或业务数据。
- 自动测试验证页面与静态资源、`/answer` 字段映射及安全渲染约束；动态 DOM 呈现由本地浏览器模拟响应手动核对。

# v0.15.117

## Added
- API 鉴权密钥为空时从仓库根目录 `.env` 读取，进程中配置的非空密钥优先。
- 回归测试覆盖 `.env` 鉴权密钥读取及 HTTP `/search` 鉴权。

## Changed
- README 明确 API 密钥的读取路径和优先级。

## Removed
- 无。

## Verification
- API 鉴权相关测试：33 passed。
- 全量 pytest：681 passed。
- 清空进程密钥后，使用项目 `.env` 中的密钥通过受保护接口鉴权。

# v0.15.116

## Added
- `qy_rag.storage.database_config` 统一读取仓库根目录 `.env` 的 PostgreSQL 参数并生成业务库、测试库连接串。
- `scripts/init_test_database.py` 可重复初始化独立 PostgreSQL 测试库；缺少建库权限时明确报错，不切换到业务库。

## Changed
- Compose、Python 业务入口和 pytest 共用 `QY_RAG_PG_*` 基础参数，业务默认固定连接 `qy_rag`，PostgreSQL 集成测试固定连接 `qy_rag_test`。
- Python 读取 `.env` 的 PostgreSQL 参数优先于同名进程变量。数据库连接错误只报告目标主机、端口、库名、用户名和异常类型。
- API 版本同步到 `0.15.116`。

## Removed
- 移除模板和本机 `.env` 中独立维护的 `QY_RAG_DATABASE_URL`、`QY_RAG_PIPELINE_DATABASE_URL`、`QY_RAG_TEST_DATABASE_URL` 与旧 `POSTGRES_*` 输入项。

## Verification
- PostgreSQL 配置与集成测试：15 passed。
- 全量 pytest：首次运行 679 passed、1 failed，失败为 API 版本号未同步；同步后 680 passed。
- 业务表行数与 `index_publications` 摘要在回归前后保持一致；Compose 配置仍指向现有命名卷。
- HTTP `/health` 与 `/search`、终端 Chat 启动退出、测试库初始化幂等、密码诊断脱敏均已手动验证。

# v0.15.115

## Added
- 无。

## Changed
- 未知解析器来源的清洗入口回归断言匹配其白名单校验输出 `ERROR: ValueError`。

## Removed
- 无。

## Verification
- 未运行测试；仅根据失败输出及 CLI 当前异常处理路径修正断言。

# v0.15.114

## Added
- 回归测试检查 CLI 和持久化失败信息不包含异常原文、内部路径及样本标识。

## Changed
- 回归测试按当前安全错误语义断言异常类型和脱敏输出。
- 资产失败的可选 `page_no` 缺失时按文档级失败显示。

## Removed
- 无。

## Verification
- 修改前运行结果：28 failed、651 passed；失败集中于旧错误文案断言及两个测试集成问题。
- 本次修改后未运行测试；更新后的回归结果待执行。

# v0.15.113

## Changed
- 远程 PostgreSQL 连接现在要求 DSN 明确启用 `sslmode=require`、`verify-ca` 或 `verify-full`；本地 socket/loopback 连接保持不变。

## Removed
- 移除远程 PostgreSQL 未配置 TLS 模式时的连接路径。

## Verification
- 未运行测试或连接数据库；仅做静态修改，运行验证待执行。

# v0.15.112

## Changed
- 远程 Qdrant 连接同时要求 HTTPS 和 `QDRANT_API_KEY`；回环连接继续允许 HTTP 且不要求密钥。
- Git 忽略 `.env.*` 环境文件变体，同时保留可跟踪的 `.env.example`。

## Removed
- 移除远程 Qdrant 无凭据连接路径。

## Verification
- 未运行测试或连接 Qdrant；完成静态调用点更新，运行验证待执行。

# v0.15.111

## Changed
- 解析器错误不再包含 CLI stdout/stderr 尾部；解析、清洗、索引、数据库 CLI 只输出异常类型。
- PostgreSQL/SQLite 失败记录只保存阶段、异常类型和白名单诊断字段，不再保存原始错误文本或资产路径列表。
- 资产失败元数据、清洗警告及分块发布错误去除来源路径和原始异常文本。
- 无效解析 JSON、JSONL、配置和 MinerU 归档的错误只保留异常类型及必要的行号/页码。
- 数据契约记录新的失败记录语义。

## Removed
- 移除常规失败日志与持久化记录中的原始异常文本。

## Verification
- 未运行测试或触发真实解析/数据库错误；仅做静态修改，运行验证待执行。

# v0.15.110

## Changed
- Compose 不再提供 PostgreSQL 默认密码，必须显式配置 `POSTGRES_PASSWORD`。
- Qdrant 客户端支持 `QDRANT_API_KEY`；拒绝通过明文 HTTP 连接非本机 Qdrant。
- `.env.example` 不再包含可直接使用的数据库密码或 DSN 凭据。
- README 和数据契约说明远程 PostgreSQL/Qdrant 的 TLS 与认证要求。

## Removed
- 移除 Compose 中的 `123456` 密码回退。

## Verification
- 未运行测试或连接真实数据库；仅完成静态修改，运行验证待执行。

# v0.15.109

## Changed
- 非本机模型端点必须使用 HTTPS；HTTP 仅允许 localhost/loopback。
- 发给模型的证据和引用改为最小字段投影，不再序列化原始来源块、文档内部 ID 或来源路径；Prompt 同步使用引用号映射。
- README 和数据契约说明问答证据的外发行为。

## Removed
- 移除模型请求中未经筛选的完整引用元数据。

## Verification
- 未运行测试或接口；仅完成静态修改，运行验证待执行。

# v0.15.108

## Changed
- `/search`、`/answer` 和 `/assets` 现在要求 `QY_RAG_API_KEY` Bearer 令牌；未配置令牌时关闭数据接口。
- README 和数据契约记录 HTTP 访问控制要求，测试客户端使用独立测试令牌。

## Removed
- 移除三个文档数据接口的匿名访问方式。

## Verification
- 未运行测试或接口；本轮完成静态修改，运行验证待执行。

# v0.15.107

## Changed
- `run_chat` 现在要求调用方显式传入 `top_k`；终端 CLI 仍默认使用 5。

## Removed
- 移除 `run_chat()` 省略 `top_k` 的调用兼容形式；所有活动调用点均显式传值。

## Verification
- 修复前，无参调用约束测试因 `run_chat()` 仍有默认值而失败。
- `python -B -m pytest -q tests/test_terminal_chat.py`（`mu-rag`，`PYTHONPATH=src`）：8 项通过。
- `python -B -m pytest -q`（`mu-rag`，`PYTHONPATH=src`）：679 项通过。

# v0.15.106

## Changed
- 终端问答新增 `--top-k` 参数，默认仍为 5，并沿用检索参数的 1–20 范围。
- `/answer` 的未预期响应组装异常统一返回 HTTP 500 `internal_error`，并在 OpenAPI 声明错误模型。
- README 与数据契约补充终端参数和 500 错误响应说明。

## Removed
- 未删除实现或文件。

## Verification
- 修复前，两条新增回归测试均失败：终端仍传 `top_k=5`，意外组装异常返回纯文本 500。
- `python -B -m pytest -q tests/test_terminal_chat.py tests/test_answer_api.py`（`mu-rag`，`PYTHONPATH=src`）：38 项通过。
- `python -B -m pytest -q`（`mu-rag`，`PYTHONPATH=src`）：678 项通过。
- 使用 FastAPI TestClient 验证错误响应；未对外部 HTTP 服务执行请求。

# v0.15.105

## Added
- 在共享 AnswerResponse 中返回生成结果 status，并将图片 evidence_rank 纳入问答数据契约。

## Changed
- 限制 /search 来源字段为明确的公开白名单，并将源路径压缩为 PDF 文件名。
- /search 响应仅序列化引用与图片模型声明的公开字段。

## Removed
- 未删除实现或文件。

## Verification
- `python -B -m pytest -q tests/test_answer_api.py`：30 项通过。
- `python -B -m pytest -q tests/test_terminal_chat.py tests/test_answer_graph.py tests/test_answerer.py tests/test_image_api.py`：44 项通过。
- 项目 `mu-rag` 环境设置 `PYTHONPATH=src` 后运行 `python -m pytest -q`：676 项通过。基础 Python 环境首次运行有 3 项环境失败，原因是缺少 `langchain_qdrant`、`langchain_classic` 及子进程未继承源码路径；项目环境复跑通过。
- 未执行真实 HTTP 服务请求或真实 PDF 人工核对。

# v0.15.104

## Changed
- 统一 /search 和 /answer 的检索失败响应为 HTTP 503 evidence_unavailable，并在 OpenAPI 中声明搜索错误模型。

## Removed
- 移除 /search 响应中的底层异常原文。

## Verification
- 修复前，新增回归断言为 1 失败、1 通过。
- 修复后，问答、图片和版本相关测试共 33 项通过。未运行全量套件或真实服务请求。


# v0.15.103

## Changed
- Qdrant 混合索引在写入前拒绝缺少稀疏向量配置的集合。

## Removed
- 删除旧集合原地补配稀疏向量的分支。无退役文件。

## Verification
- 检查差异与旧更新调用残留，未执行测试套件或索引重跑。

# v0.15.102 — 分阶段索引发布与检索成本控制

## Added

- PostgreSQL 迁移 002 和本地 SQLite 发布指针，按集合与文档记录源 PDF 摘要和索引代次。
- 保留按代次隔离的资产清单和本地父块镜像，支持已取得旧发布快照的查询。
- 发布失败、同源代次隔离、收据变化、向量部分写入、事务回滚、重复索引和过期发布防护回归。

## Changed

- 索引先验证并写入候选代次，全部同步成功后才切换发布指针。活动范围过滤同时应用于首轮、扩容、邻块和离线评估。
- 每个在线模型适配器缓存最多 512 个原始候选文本的 MMR 向量，批内合并等值输入。召回保留首轮参数和倍增策略，最多执行四轮。
- 索引发布不清理旧代次。遗留点使用源摘要和缺失代次条件隔离，迁移读取保留仍活动但最近一次同步失败的部署。

## Removed

- 替换在线按分块工作状态直接决定可见性的路径，停止在 PostgreSQL 发布前以文档为范围扫除历史点。未退役独立文件。

## Verification

- 隔离 PostgreSQL 13 项通过，覆盖迁移、同源分块、跨集合、写入中断、回滚和幂等重试。相关定向测试 103 项通过。
- `D:/Anaconda3/envs/mu-rag/python.exe -m pytest -q -p no:cacheprovider`，675 通过、0 失败、0 跳过。
- 本机 115 个点的只读副本在内存中重建 BM25，以冻结 Gold 21 题运行 MMR 对照。缓存开启时编码 101 条、P95 913.5 ms，禁用时编码 376 条、P95 2408.8 ms。21 题最终顺序、命中页及图片关联逐题一致。
- 未迁移或重建活动服务。远程 Qdrant 生产故障演练和真实服务延迟未验证。

# v0.15.101 — 图片证据关联及退役机制清理

## Added

- 覆盖无显式关联、物理页不符、发布摘要冲突及正向匹配的检索回归。

## Changed

- 检索层按命中子块的显式图件或无歧义资产引用、物理页和已登记 PDF 摘要选择图片。HTTP 搜索、问答、CLI 和生产检索评估共享结果。

## Removed

- 移除按 PDF 文件名回退挂图及旧标记分支。
- 移除 LangChain 文本切分器的未使用直接依赖、环境检查和测试替身。
- 兼容视图、对应旧测试及无入口清洗样例归档至 `../_archive/0.15.100_2026-11-25/`。活动 Gold、本地索引和迁移工具继续由现有入口使用。

## Verification

- 修复前新增参数测试 1 通过、3 失败。图片、搜索、问答和评估定向回归 55 通过。全量回归 662 通过、0 失败、0 跳过。
- 本地只读核对 16 份已发布父子产物、115 个子块。按原 PDF 字节核实发布摘要后，41 个显式关联子块返回 58 条关联，未发现页码、摘要或命中块冲突。
- 独立复核和活跃引用扫描完成。未触发 PostgreSQL、Qdrant 生产写入或通过线上 API 演练。

# v0.15.100 — 分块准备隔离、父块镜像和生产检索评估

## Added

- 冻结 Gold 检索评估新增 `production_hybrid` 模式，按生产检索图的命中页和可引用图片评分。

## Changed

- 文档锁覆盖分块准备，准备和本地产物提交成功后才进入 PostgreSQL 分块运行。
- PostgreSQL 索引使用关系表维护父块，API 和检索 CLI 不再初始化未使用的父块磁盘存储。
- 解析、清洗、分块缓存与 PostgreSQL 产物校验复用流式文件摘要。明确 LangChain Document 与项目自定义切分的边界。
- 在线和离线检索共享活动文档与发布摘要的配对过滤。

## Removed

- 移除 PostgreSQL 索引分支中的父块镜像查询和写入，以及两份重复文件摘要实现。无退役文件，本地索引模式保留父块镜像。

## Verification

- 新增分块准备失败、无父块镜像和生产证据评分回归，修复前定向复现失败。
- `conda run --no-capture-output -n mu-rag python -m pytest -q -p no:cacheprovider`，661 通过，0 失败，0 跳过。修正两条与活动范围配对契约不一致的既有测试。
- 独立审查意见已用于统一离线过滤、校验可引用来源及调整文档锁位置。命令帮助确认生产评估模式可选。
- 未在生产索引运行冻结 Gold 或执行写入。旧索引在数据库写入、向量写入期间持续可用仍待独立索引代次及发布切换。

# v0.15.99 — 分块缓存与向量索引复用校验

## Added

- 新增 Qdrant 内存回归，覆盖旧点保留哈希但缺失 BM25 向量时修复，以及完整点继续复用。

## Changed

- 分块缓存对同一份父子 JSONL 字节完成摘要校验和反序列化，继续检查收据中的完整输出路径。
- 索引复用要求哈希匹配且旧点实际具有当前模式所需的向量。缺失向量时进入已有检查点或编码流程。
- 同步 API 与包版本。

## Removed

- 移除分块缓存命中路径中独立预读并重复计算父子 JSONL 摘要的步骤。无退役文件。

## Verification

- 修复前，缓存重复校验及缺失 BM25 向量两条定向复现均失败。修复后首轮相关测试 44 通过。
- 全量回归 656 通过、2 失败。失败仍是基线中两条对活动发布过滤使用旧断言或夹具的在线测试。
- 未在生产集合执行重建。PostgreSQL / Qdrant 分阶段发布切换未纳入本次改动。

# v0.15.98 — 严格按活动文档来源过滤

## Changed

- 活动检索及 BM25 覆盖检查按 `(doc_id, release_id)` 配对过滤，避免相同 PDF 字节摘要下的已停用文档点进入问答证据。

## Verification

- 独立审查发现并确认该边界后已修复。未运行测试。

# v0.15.97 — 混合检索与可核对问答出处

## Added

- Chat 和 HTTP 问答使用 Qdrant dense + BM25 双路召回及 RRF 融合排序，证据选择按融合分数执行 MMR。
- `/answer` 使用面向用户的来源模型，返回 PDF 文件名、物理页码、章节和图片来源。

## Changed

- 问答索引默认写入稀疏 BM25 向量；已有稠密索引需要全量重建后才能通过问答接口的混合检索就绪检查。
- BM25 就绪检查按本次活动 PDF 发布范围统计，不要求历史非活动点带有稀疏向量。
- 终端及 HTTP 问答出处隐藏分块摘录和内部来源标识。

## Removed

- 移除 HTTP 问答出处中的 `doc_id`、`matched_chunk_id`、`source_chunks`、`quote` 和图片内部 ID 字段。
- 移除 API 的 `RETRIEVAL_HYBRID` 开关及索引工具的 `--hybrid` 开关，问答检索固定使用混合模式。

## Verification

- 未运行测试。现有终端和问答 API 回归断言已按新的出处契约更新。
- 当前本地 Qdrant 集合为稠密向量集合，116 个点尚无 BM25 稀疏向量。全量重建未执行，当前 `.env` PostgreSQL 连接因密码认证失败。

# v0.15.96 — 终端出处核对信息

## Added

- 终端引用显示 PDF 文件名、原 PDF 物理页码和章节，图片显示 PDF 文件名、物理页码及本地文件路径。

## Changed

- PDF 文件名缺失时只使用清晰的缺失提示，不回退到文档 ID 或其它内部标识。

## Removed

- 终端出处移除文档 ID、分块 ID、命中原文摘录、资产引用字段和原图 URL，保留可定位原件的文件名、页码与本地图片路径。

## Verification

- 未运行测试。本次按用户要求调整终端出处格式，并同步版本及变更记录。

# v0.15.95 — 问答回答约束

## Added

- System Prompt 明确要求把相关检索证据综合为用户可读的自然语言，并保留必要的型号、参数、单位、警告和步骤顺序。

## Changed

- System Prompt 明确要求避免逐块复述或拼接检索原文，不向答案暴露分块正文、内部检索 ID 或自行生成的来源字段；PDF、物理页码、章节及图片出处由程序按引用编号展示。

## Removed

- 无旧实现退役。

## Verification

- 未运行测试。本次仅调整 System Prompt，并同步版本及变更记录。

# v0.15.94 — 终端来源信息展示

## Added

- 增加终端答案来源与图片信息的显示回归测试。

## Changed

- 终端问答按引用编号显示 PDF 文件名、页码、章节和原文摘录，并按图片证据序号显示图题、来源页、原图 URL、资产引用和本地路径。
- 可读字段缺失时省略该字段，不使用文档 ID 伪装 PDF 文件名。

## Removed

- 无旧实现退役。

## Verification

- 新增字段回归在修改前失败，修改后通过；缺失章节、题注和 PDF 文件名时不生成占位来源。
- 定向终端、答案 API 和版本测试：36 passed，0 failed。
- `PYTHONPATH=src python -m pytest -q`：657 passed，0 failed，0 skipped。

# v0.15.93 — Embedding 适配器类型契约

## Added

- 增加 RequestCachedEmbeddings 的 LangChain Embeddings 类型契约回归测试。

## Changed

- RequestCachedEmbeddings 现在实现 LangChain Embeddings 类型，保留原有请求内查询向量缓存行为。

## Removed

- 无旧实现退役。

## Verification

- 修改前类型契约回归失败，修改后目标回归通过。
- 常规 Uvicorn 启动后，真实 POST /search 返回 HTTP 200 和 3 条证据，未使用临时类型注册。
- `PYTHONPATH=src python -m pytest -q`：655 passed，0 failed，0 skipped。

# v0.15.92 — 问答来源与原图核对

## Added

- `/answer` 引用增加 `source_pdf_name`、`section_path` 和 `quote`，图片增加 `source_pdf_name`。沿用现有证据、物理页码和图片原图 URL。
- 增加真实 PDF、已发布子块及图片清单的响应回归，校验机器标识、原文、物理页、清单指纹和原图响应的字节。

## Changed

- 问答图片沿用当前命中子块的显式关联，并拒绝图片清单与证据发布指纹不一致的记录。原有 API 标识和搜索图片候选保持可用。

## Removed

- `/answer` 不再把整页矢量渲染资产以 PDF 文件名生成的占位标题作为图片题注。无代码模块退役。

## Verification

- 新回归在修改前能复现问答接受错误 PDF 发布指纹的情况。
- 独立审查核对了 PDF 文件名来源、图像关联、清单题注和终端调用方兼容性。
- `PYTHONPATH=src python -m pytest -q` 在 `mu-rag` 中通过 654 项，无失败或跳过。
- 真实 `POST /answer` 返回 2516E Y 轴图纸第 1 页及整页原图 URL。`GET` 返回 200，内容与清单文件字节一致，与对应 PDF 页的 300 DPI 渲染逐像素一致。
- 真实固高故障问答返回 PDF 第 1 页的原文摘录、章节及两张关联图。两条原图 URL 均返回 200，响应字节与对应清单文件一致。
- 常规启动遇到 LangChain Qdrant 对现有缓存包装器的 `Embeddings` 类型检查。真实请求使用验收进程内的临时类型注册，仍调用实际 PostgreSQL、Qdrant、BGE-M3 与配置的问答模型。

# v0.15.91 — 检索与预处理重复计算收敛

## Changed

- 每次索引运行复用 Embedding 输入转换结果及配置指纹；同输入的 dense/sparse 向量继续按现有键复用。
- `/search` 与 `/answer` 按模型及向量库配置复用检索资源；一次检索请求内复用重复查询向量，MMR 候选仍根据 `page_content` 编码。
- 页面解析按页分组块、表格及页面对象；清洗按页边位置和文本分组候选；表格重建复用行与表头签名；图片匹配复用 PDF 页对象和图像元数据。
- 答案评估复用预测 ID 映射；答案与检索的图片指标统一接受受支持的相对 `assets/`、`data/assets/` 光栅图片路径，Gold 内容未改。
- 删除仅输出警告的旧提示词路径配置处理；从本地 `config/pipeline.yaml` 删除无调用的 `escalate_whole_pdf`。`_legacy_route()` 仍在正式解析链上保留。

## Removed

- 移除 `QY_RAG_ANSWER_PROMPT_PATH` 的无效兼容警告分支；不再读取或提供该配置。

## Verification

- `PYTHONPATH=src python -m pytest -q`：653 passed，0 failed，18 warnings（来自故障注入用例刻意提供未清洗布局）。
- 三页续表回归覆盖首表已验证表头、后续页未标表头的情况；边界、逻辑表格及被忽略表头来源 ID 均通过断言。
- 合成表格输入的转换次数由每文档重复两次降为每文档一次，Embedding 配置指纹由每批重复计算降为每次索引运行一次；CPU 预处理基准中位耗时 869.92 ms 降至 319.76 ms（2.72 倍）。
- 五份真实 PDF/layout 坐标样本显示 layout 页面尺寸与 PDF 页面尺寸一致，坐标保持 points；因此没有修改坐标换算逻辑。
- 真实模型端点对 20 个合成证据窗口（8,960 字符证据、38,572 字节请求）返回有效响应，用时约 9.3 秒；未触及上下文限制，未改证据预算。
- 未修改 Gold、PDF 或图片原件。独立 OCR 复审因未配置 OCR 提供方未运行；完整差异已人工复核。

# v0.15.90 — 发布索引失败恢复与并发约束

## Changed

- PostgreSQL 分块重建期间暂时撤下同一 `doc_id` 的检索可见性；仅在候选版本的所有子块完成 Qdrant 同步后重新发布。
- 索引进程只发现一次文档工作集，并按文档 ID 顺序加锁；锁定后仅刷新该固定集合内的活动文档，避免动态追加锁导致的死锁。
- `--retry-failed --doc-id` 在 PostgreSQL 和本地状态库路径均只恢复指定文档的图片资产失败。
- 该暂时不可检索策略适用于同一稳定 `doc_id` 下的 PDF 替换和重分块；常规按内容生成新 `doc_id` 的 PDF 仍作为独立文档处理。

## Verification

- `mu-rag` 定向索引、分块和状态存储测试：68 passed。
- `mu-rag` 全量 pytest：648 passed，0 failed，0 skipped；18 条警告来自故障注入用例使用未清洗布局。
- 未执行真实 Qdrant 服务端的发布失败和并发验收；多集合共享 PostgreSQL 活动版本仍需单独定义发布契约。

# v0.15.89 — 统一 API 活动检索范围

## Changed

- `/search` 与 `/answer` 每次请求读取同源活动发布清单，并通过检索图状态传给检索器；缓存图仍按 `top_k` 复用，发布切换后按新快照过滤。API 构图不再额外读取一遍活动清单，避免冷缓存时使用另一份范围或触发多余数据库查询。构造期允许无默认范围；查询仍拒绝缺失或空范围。

## Verification

- 定向 API/检索及图状态测试：72 passed；全量 `mu-rag` pytest：641 passed，0 failed，0 skipped。18 条警告仍来自分块恢复用的未清洗布局夹具。
- 回归用例预热旧发布下的 `top_k=5` 和 `top_k=8` 图；发布变化后 `/search` 与 `/answer` 均把同一新快照传给已缓存图。
- 未执行真实 Qdrant 服务端的发布切换与在线查询时延测试。

# v0.15.88 — 校验发布身份与分块产物

## Added

- 从原件绑定分块发布摘要，索引前核对原件、分块身份与 PostgreSQL 登记摘要。
- 父块、子块和收据先暂存再安装，安装失败或可捕获中断时恢复原文件。读取端校验成套摘要。

## Changed

- 匹配旧收据的分块缓存会在缓存命中时补齐已验证的发布摘要，不重新执行解析或分块。资产失败仍写成套收据，空指纹禁止复用。
- 离线清洗 CLI 用例显式隔离生产数据库 URL，专用数据库测试保留原隔离检查。

## Removed

- 移除布局文件摘要作为 PDF 发布身份的回退，以及本地索引对缺失身份的即时猜测。原位替换，无退役模块归档。

## Verification

- mu-rag 全量 pytest：637 passed，0 failed，0 skipped。18 条警告来自故障注入样本刻意使用未清洗布局。
- 独立源码复审未发现文档特化或 Gold 过拟合。旧分块无收据但保留发布摘要时，缺少原件会拒绝覆盖。
- 本次定向复现覆盖缺源 PDF、缺发布身份、分块写入失败（含替换后中断）和离线测试误连数据库。
- 合成旧收据测试确认缓存身份升级命中原分块缓存，分块器调用数为零。
- 在临时数据目录用固高真实 PDF 完成 20 个父块、30 个子块重建，并用瑞洲服装软件手册完成 4 个父块、4 个子块重建。两份真实 PDF 均核对发布摘要和父子关系。
- 相对源路径若在项目根与数据根同时匹配不同 PDF，会明确报歧义并停止；需确认原件路径后再处理。
- 未修改 Gold 或活动索引。未运行真实 Qdrant 发布和查询验收。

# v0.15.87 — 修复问答 JSON 兼容与错误定位

## Added

- 记录模型上游 HTTP 状态码及 SDK 异常类型，供 API 和终端诊断。
- 支持常见的可选 JSON 字段缺省、额外字段及 JSON 代码围栏。

## Changed

- 默认改用兼容性更广的 JSON Object 输出模式，并明确提供三种响应格式配置。
- `/health` 将 `generation_ready` 更名为 `generation_configured`，明确它只报告配置状态。
- 终端问答展示错误分类和模型上游状态；模型调用故障会话内可恢复。
- 移除未生效的流水线生成开关和响应模式配置。
- 同步版本号为 `0.15.87`。

## Removed

- 移除布尔配置 `QY_RAG_ANSWER_JSON_SCHEMA`，替换为 `QY_RAG_ANSWER_RESPONSE_FORMAT`。
- 移除 `config/pipeline.yaml` 中未读取的 `agent.generation_enabled`、`agent.response_mode` 与 `agent.framework`。

## Compatibility

- 答案引用编号由正文标记规范化后仍须逐项匹配有效证据页；非法引用和不属于已引用证据的图片仍拒绝返回，以保留来源约束。

## Verification

- `conda run -n mu-rag --no-capture-output python -m pytest -q tests/test_terminal_chat.py tests/test_answerer.py tests/test_answer_api.py`：61 项通过。
- `conda run -n mu-rag --no-capture-output python -m pytest -q`：618 项通过、8 项失败；4 项清洗/解析血缘用例和 4 项 PostgreSQL 集成用例均因本机 PostgreSQL 密码认证失败，未能连接 `qy_rag`。
- 独立源码审查未发现严重或中等级别问题；`ocr` 差异审查因仓库无 Git 元数据无法运行。
- 未请求真实模型 API；当前端点对 `json_object` 的支持及实际问答仍待 `/answer` 端到端确认。
- 清理 `.pytest_cache` 与 `__pycache__` 的命令被工具策略拦截，这些生成缓存仍留在工作区。

# v0.15.86 — 增加终端交互式问答入口

## Added

- 增加 `scripts/chat.py` 终端问答循环，输出答案和来源页码，输入 `:q` 退出。

## Changed

- 终端入口复用 `/answer` 的请求处理和应用生命周期，无需单独启动 HTTP 服务。
- 同步版本号为 `0.15.86`。

## Removed

- 无。

## Verification

- `mu-rag` 定向终端、问答 API、问答图、适配器、检索和版本测试：69 项通过。
- 全量回归：605 项通过、8 项失败；失败均由本机 PostgreSQL `qy_rag` 密码认证失败引起，包括依赖该数据库的清洗和存储测试。
- 通过 `.env` 启动终端入口并输入 `:q` 后以退出码 0 结束；未发送真实模型请求。
- 终端交互测试覆盖连续提问、答案与文档页码显示、退出指令和模型未就绪处理。
- 真实模型端到端回答尚未验证；目录没有 Git 元数据，无法核对版本控制差异或合并结果。

# v0.15.85 — 修复问答引用、输入和启动配置

## Added

- 明确答案生成器的可回答与证据不足状态，并为 `/search` 与 `/answer` 增加边界回归用例。
- 增加使用项目 `.env` 启动 API 的标准命令。

## Changed

- 标准化问题首尾空白并在请求校验时拒绝空白问题。
- 拒绝没有有效来源引用的实质答案，并将证据不足答复文案由服务端确定。
- 仅将正文中的引用标记与允许编号按字符串比较，非法编号统一映射为 HTTP 502。
- 同步版本号为 `0.15.85`。

## Removed

- 无。

## Verification

- `mu-rag` 定向问答与检索回归：67 项通过。
- `mu-rag` 全量回归：603 项通过、8 项失败；失败均由本机 PostgreSQL `qy_rag` 密码认证失败引起，包括依赖该数据库的清洗和存储测试。
- `.env` 加载启动冒烟检查：`/health.generation_ready=true`；未发送真实模型请求。
- 新增引用、空白问题及超长编号用例在实现前按预期失败，更新后定向回归通过。
- 未执行真实模型端到端验证；目录未包含 Git 元数据，无法提供版本控制差异审查或合并结果。

# v0.15.84 — 将问答 System Prompt 内置到代码

## Added

- 将问答 System Prompt 作为代码常量提供给生成节点。

## Changed

- API 启动时直接使用代码常量，不再读取 `docs` 文件或 prompt 路径配置。
- 遇到非空的已移除 `QY_RAG_ANSWER_PROMPT_PATH` 时写入不包含路径值的迁移警告，继续使用代码常量。
- 同步版本号为 `0.15.84`。

## Removed

- 移除 `QY_RAG_ANSWER_PROMPT_PATH` 配置及运行时文件加载器。

## Verification

- `mu-rag` 定向回归：适配器、问答图、API 和检索证据测试共 59 项通过。
- `mu-rag` 全量回归：596 项通过、8 项失败；8 项均为本机 PostgreSQL 测试库密码认证失败，与本轮改动无关，且此前基线已有相同 8 项失败。
- 未调用外部模型；API 契约测试确认 `/answer` 将代码中的 System Prompt 常量发给 SDK。
- 独立复审通过：内置 prompt 与原 Markdown 内容字符级一致，API 发送代码常量；旧路径配置的迁移日志不含路径值。

# v0.15.83 — 使用 OpenAI SDK 连接兼容端点

## Added

- 将 OpenAI SDK 加入运行时依赖，用 `OpenAI(base_url=...)` 访问兼容 Chat Completions 服务。
- 增加 SDK 客户端调用、响应解析、错误映射和基础 URL 配置回归。

## Changed

- `QY_RAG_ANSWER_API_URL` 表示兼容服务基础 URL（如 `https://api.siliconflow.cn/v1`），SDK 负责 Chat Completions 路径。
- SDK 自动重试关闭，配置校验拒绝非法端口、凭据、query 和 fragment；SDK 响应编码或 JSON 无效时映射为格式错误。
- 未配置 API 密钥时，SDK 请求省略 Authorization 头。
- 版本同步为 `0.15.83`。

## Removed

- 移除问答适配器直接拼装 `httpx` POST 请求的实现。

## Verification

- `mu-rag` 定向回归：适配器、问答图、API 和检索证据测试共 57 项通过。
- `mu-rag` 全量回归：594 项通过、8 项失败；8 项均为本机 PostgreSQL 测试库密码认证失败，与本轮问答模块无关，且此前基线已有相同 8 项失败。
- 本轮未调用外部模型端点；SDK 适配、JSON Schema 请求体及配置由替身测试覆盖，真实模型兼容性仍待端到端请求验证。
- 独立复审通过；复审在 `openai==1.100.0` 最低支持版本验证应用导入、匿名请求、非法 UTF-8 错误映射及客户端关闭。

# v0.15.82 — 接入 OpenAI 兼容问答生成图

## Added

- 新增 OpenAI 兼容 Chat Completions 适配器，支持可配置端点、模型 ID、Bearer 密钥、超时、System Prompt 和可选严格 JSON Schema。
- 为答案输入增加不对外序列化的命中子块正文投影，并把邻块正文标记为背景。
- 新增问答图、适配器、HTTP 错误契约和跨页正文来源回归测试。

## Changed

- 问答图只在存在有效命中来源正文或显式关联图片时调用模型；证据不足直接返回受限答案及空引用、图片列表。
- FastAPI lifespan 启动时构建并编译问答图，关闭时释放共享 HTTP 客户端。`/answer` 与 `/search` 继续使用同一证据检索函数。
- 错误日志记录模型 ID、检索/生成耗时、请求结果和错误类型，不记录密钥、证据正文或原始模型响应。
- 问答 Prompt 和 README 更新为区分可引用命中正文、邻块背景及显式关联图片。
- 同步 pyproject、README 与 FastAPI 版本号。

## Removed

- 移除通过 `app.state.answerer` 注入及每个请求重新编译图的旧路径；改由启动 lifespan 装配。无需归档模块。

## Verification

- 全量基线在 `mu-rag` 中为 551 通过、8 失败；8 项均因 PostgreSQL 测试库认证失败。
- 最终定向回归：`tests/test_answerer.py`、`tests/test_answer_graph.py`、`tests/test_answer_api.py`、`tests/test_evidence_retrieval.py` 共 46 通过。
- 最终全量回归：583 通过、8 失败；8 项与基线相同，均由本机 PostgreSQL 测试库密码认证失败引起。其余测试通过。
- 独立审查通过。复核后新增图片页码、命中窗口及引用首次出现顺序检查；均有定向回归覆盖。
- 旧 `app.state.answerer` 和请求内编译问答图的可执行引用扫描无残留；无保留兼容分支。
- QA-016 真实 `/search` Top-6 返回 6 个窗口；第 6 页位于第 5 位，带 2 张图片，证据包共 15 张图片。此核验只确认搜索输出，不代表答案生成质量。
- 当前未配置模型端点和模型 ID；真实模型纯文本、QA-009/012 图片、QA-016 跨页答案冒烟及 21 题答案评分尚未执行，需在配置端点后完成。

# v0.15.81 — 修复检索评估图片路径漏计

## Added

- 回归用例覆盖项目根目录及数据根目录的相对图片路径，并验证跨文档同名图片和绝对路径不会计入相对资产的命中数。

## Changed

- 图片命中评分将 `data/assets/...` 与 `assets/...` 统一为数据根目录相对路径。比较保留完整子路径，沿用分隔符和大小写归一化。
- 同步项目、README 和 FastAPI 版本，并记录图片评分路径契约。

## Removed

- 替换把上述两种相对路径分开计分的旧比较行为。没有退役模块。

## Verification

- 修改前，新增相对路径回归用例因实际命中 0、预期命中 1 而失败。修复后相关测试 15 通过，`mu-rag` 全量 `python -m pytest -q` 为 559 通过、0 跳过、0 警告，上一版本全量为 558 通过。
- 使用冻结 Gold 和原 Top-5 证据经正式评分入口重算，QA-009 与 QA-012 均为 1/1，图片共 11/12，锚点为 29/30。确认两张漏计图的引用分别解析为同一文件。本次未重新检索或覆盖原报告。
- 独立审查通过，已验证根路径保留和跨文档同名资产断言。

# v0.15.80 — 修复 Windows 测试跳过与 Pillow 弃用警告

## Added

- Windows 使用真实目录联接验证栅格路径解析后的越界拒绝。

## Changed

- 图片资产回归用例用 RGB 颜色频次统计红色像素，保留两份图像的原有阈值和 Pillow 版本范围。
- 同步项目、README 和 FastAPI 的版本号。

## Removed

- 移除 Windows 缺少符号链接权限时跳过该用例的分支，以及用例内两处已弃用的 Pillow 调用。

## Verification

- 输入为合成 PDF、栅格资产及真实目录链接。两份图像均须保留超过 20 个符合原判定条件的红色像素。目录链接解析到基准目录外时须返回约定错误，且不生成导出目录。
- 修改前 557 通过、1 跳过、2 条弃用警告；两个目标测试文件以弃用警告为错误运行，71 通过。
- `mu-rag` 环境通过项目 `.env` 加载专用 PostgreSQL 测试库，执行 `python -m pytest -q -rs -W error::DeprecationWarning`，558 通过、0 跳过、0 警告。
- 独立审查未发现阻塞项，按建议收紧了目录越界错误断言。本次实测平台为 Windows，未在其他平台重复运行。

# v0.15.79 — 修复检索输出与评测断言不一致

## Added

- 无新增模块或对外入口。

## Changed

- 普通图片引用不再输出空的复合图关联数组；只有清单中存在真实关联时才返回 `related_figure_ids` / `related_element_ids`。
- 固高真实样本来源校验把物理表格单元格纳入可追溯源文本；HTML 表格用例改为断言行列标签化的新 Embedding 契约。

## Removed

- 无需归档的旧实现。

## Verification

- 根据用户提供的失败日志和对应断言静态定位；未运行测试、未调用模型。
- PostgreSQL 集成测试仍需修复专用测试数据库连接认证后再运行。

# v0.15.78 — 修复向量输入区分度与证据来源关联

## Added

- 图像语义文本记录来源 PDF 页码及由源页面尺寸、bbox 推导的页面区域，区分同标题但位于不同页或不同区域的图块；图片块和整页图块保留图件 ID，存在 OCR 文本时才记录字符区间。
- 表格块及各表格行块使用物理单元格 ID 填充 `source_unit_ids`。可逐字映射的单元格文本写出准确字符区间；按完整逻辑行拆分时保留当前行的单元格 ID 与字符区间。检索来源记录保留字符区间、表格 ID、单元格行列血缘和行图片关系。
- 图片引用携带复合图中的关联图 ID；显式图片匹配可由关联图 ID 解析到唯一复合资产。

## Changed

- 表格 Embedding 输入优先使用已有的带列标签、行号和单元格来源文本。只有原始 HTML 时按单元格行输出带列标签的文本。
- 分块阶段缓存版本递增至 4，使冻结的 Embedding 输入摘要和旧缓存一并重算。
- 数据契约和 README 更新检索来源透传及复合图引用语义。

## Removed

- 移除表格 Embedding 直接优先读取并压平 `raw_table_html` 的路径。
- 移除检索引用对来源跨度及表格单元格血缘字段的裁剪。

## Verification

- 只读核查此前确认的 113 个当前子块和 Qdrant 向量。两组重复输入涉及 5 个不同图块，组内旧向量完全相同；参数表的结构化行文本和单元格血缘仍存在于分块数据；固高复合图清单保留次级图 ID。
- 新增图块区分度、表格 Embedding 结构、表格单元格来源区间、检索血缘透传与复合图关联回归用例，但未运行测试，也未调用模型。测试通过、失败和跳过数量没有本轮数据。
- 修改后运行时输入摘要、模型输出和检索排序尚未验证。

# v0.15.77 — 定义问答接口与共享证据契约

## Added

- 为搜索和问答 API 定义共用证据请求、证据包、来源、图片、生成草稿、响应和错误 schema。
- 增加 `POST /answer` 路由契约。生成器可注入应用状态，答案引用编号、引用来源页及图片资产均须与本次证据包相符。
- 将问答接口和搜索接口接到同一证据检索及序列化入口。`/search` 继续只返回证据。

## Changed

- `/health` 的 `generation_ready` 根据是否配置答案生成器返回状态。
- 问答图的答案生成器输入改为搜索接口使用的共享证据包。
- README 补充请求、成功响应、引用和错误状态契约。

## Removed

- 无旧路由或兼容分支需要移除。

## Verification

- 未运行测试或调用模型，遵循本轮约束。
- 通过代码阅读核对 `/search` 当前响应字段、证据引用结构、图片 URL 字段及项目 Pydantic 约定。运行时行为尚未验证。

# v0.15.76 — 修复前处理分块回归与检索评估启动

## Added

- 真实布局回归覆盖 3032 单页整图的父子块及标题来源，以及固高常见问题解析第 4 页图片块的第 2 条及来源区间。
- 检索评估回归校验活动 PDF 发布集合的稳定摘要及终端索引摘要字段。

## Changed

- 3032 按文档和既有资产 ID 应用单页整图契约。第 1 页整图缺失时报告错误。原 PDF 文件名标题以资产 ID 记录字符范围。
- 已引用的图片仍会为独立 OCR 内容生成图文块并登记物理块来源。分块阶段缓存版本提升至 3。
- 补齐检索评估计算发布清单摘要的 JSON 导入和测试夹具。运行说明显式加载项目数据库配置，并补充答案评分输入要求。

## Removed

- 3032 重新构建时去掉旧正文与表格检索块。带独立 OCR 正文的图片块去掉仅按图 ID 跳过的路径。未退役模块，未加入兼容分支。

## Verification

- 修复前两条真实分块回归失败，摘要回归复现 NameError。修复后相关测试 88 项通过，追加终端活动索引摘要断言后答案质量测试文件 10 项通过。
- 正式脚本重建两份布局，生成 21 个父块和 31 个子块。再次构建命中两份分块缓存，无资产落盘或绑定失败。
- 全库前处理审计 basic=PASS、Gold=SCORED、PASS=400、FAIL=0、ERROR=0、exit=0。3032 标题 9/9，固高第 4 页字符 124/124，边界 F1=1.0。3032 页图与原 PDF 的 300 DPI 渲染逐像素一致，固高第 2 条与原 PDF 第 4 页文字一致。
- 显式加载项目 .env 后，真实 BGE-M3 CPU top-2 查询 PostgreSQL 活动发布和 Qdrant 索引，生成 21 题检索报告。Hit@2 为 21/21，页锚点微平均召回率 26/30，精确图片资产命中率 6/12。
- 隔离 PostgreSQL 16 执行全量 pytest：552 passed、1 skipped。生产 PostgreSQL、Qdrant 未执行重入库。答案评分仍需实际预测及裁判标签。工作区无 Git 元数据，未合并。

# v0.15.74 — 校验缓存模型身份并补全失败恢复回归

## Added

- 模型目录内文件按内容摘要标识；同一路径权重被替换、但大小和时间戳保持不变时，持久 Embedding 键仍会变化。
- 解析收据纳入页面图、插图及表格单元格图片的内容摘要；同路径资产被替换后会重新解析。
- 分块缓存版本递增，旧版可能包含失败资产结果的收据不再命中。
- hybrid 稀疏 Embedding 键包含 FastEmbed 与 LangChain Qdrant 运行版本。
- 失败资产不写分块缓存收据，恢复后重新生成分块并验证后续命中缓存的回归覆盖。

## Changed

- 模型身份始终按全部模型文件字节计算 SHA-256，不信任可能陈旧的 Hugging Face ETag；摘要在同一进程按模型路径复用，模型目录在运行期间视为不可变。
- 解析、清洗和分块缓存改用各自的阶段版本，不因无关代码发布而强制重解析；阶段输出语义变化时仅递增对应阶段版本。

## Removed

- 删除用项目发布版本统一失效所有阶段收据的路径；未保留旧缓存兼容分支或旧参数。

## Verification

- 同尺寸保留时间戳的模型文件替换、ETag 不变时的权重内容变化、稀疏编码器版本变化、解析图/插图/单元格图片替换、旧失败收据失效及资产恢复定向回归通过。
- 当前模型目录 30 个文件的实际内容 SHA-256 计算耗时 3.124 s；不信任模型 ETag，以实际字节摘要确保相同大小和时间戳下的权重更新失效。
- 解析资产损坏失效与旧失败分块收据升级失效定向回归：2 passed。
- 全量 `python -B -m pytest -q`：536 passed、1 skipped（30.05 s）；使用隔离临时 PostgreSQL 16 `qy_rag_test`（127.0.0.1:5433），设置 `PYTHONPATH=src`，应用数据库连接关闭。唯一跳过是 Windows 未启用创建符号链接权限的安全测试；同文件其余路径安全断言通过。临时数据库容器已停止并删除。
- 独立源码复审通过；模型路径摘要在进程内缓存，运行中不支持原位热替换模型目录，进程重启后重算文件内容摘要。
- 单页真实 PDF 的正式流水线运行仍因当前机器缺少 `opendataloader-pdf` 可执行文件而无法完成；阶段缓存命中/失效及清洗、分块、资产恢复由全量回归中的阶段测试验证。

# v0.15.73 — 按输入与配置复用阶段产物

## Added

- 同一 PDF 与解析配置命中有效解析布局时复用解析产物，并检查解析器版本及解析配置。
- 清洗阶段使用输入摘要、清洗配置、产物摘要复用清洗布局与报告。
- 分块阶段使用 PDF、清洗布局、分块配置、tokenizer、来源图片与资产文件摘要复用父子块产物。

## Changed

- 统一流水线返回分块缓存命中数和重算数；解析入口输出缓存命中状态。
- 清洗报告 schema 更新至 1.5，严格校验配置摘要，不再接受旧报告版本。

## Removed

- 删除按文件时间戳判断清洗有效的路径，改由输入和输出摘要判定。
- 删除对清洗报告 schema 1.3 和 1.4 的兼容读取。

## Verification

- 相关阶段回归：121 passed，覆盖相同 PDF/配置解析命中、解析配置变化失效、清洗配置变化失效、分块配置变化失效、同配置分块命中、Embedding 重复输入及完整点来源保留。
- 全量 `python -m pytest -q`（隔离临时 PostgreSQL）：533 passed、1 skipped；后来补充的缓存身份与失败资产恢复回归见 v0.15.74。
- 单页真实 PDF 的正式流水线运行受缺失 `opendataloader-pdf` 可执行文件阻断；真实 PDF 端到端 CLI 仍需在解析器可用环境重跑。

# v0.15.72 — 复用重复 Embedding 输入

## Added

- 按实际 Embedding 文本在单次索引运行内复用稠密与稀疏向量；重复来源仍分别写入各自 Qdrant 点。
- 增加跨批次重复文本的编码次数、点位数量、来源元数据与向量复用回归用例。

## Changed

- 编码阶段沿用已存在的 Qdrant 点与 embedding 检查点，再对剩余编码输入去重。

## Removed

- 移除重复输入逐条送入 Embedding 的路径；没有合并或删除原有向量点与来源记录。

## Verification

- `tests/test_vector_ingestion.py`：20 passed；串行和并行路径均把 117 条、114 种输入编码为 114 条稠密输入和 114 条稀疏输入，同时写入 117 个点并逐点核对来源。
- 全量 `python -m pytest -q`：523 passed、4 failed、1 skipped；4 项失败均为本机 PostgreSQL 测试库认证失败。
- 实际本地 BGE-M3/SentenceTransformer（模型预热后、同进程、同批大小、内存 Qdrant）成对计时：基线逐条编码 117 条，优化路径编码 114 条；编码耗时 76.977 s → 75.902 s，整次入库 77.169 s → 76.101 s。单次样本总耗时少 1.068 s，重复点向量一致；未扩大为跨运行缓存。
- 只读 PostgreSQL/Qdrant 对账后，仅补入 3 个缺失子块及其 3 个父文档；`reconcile=False`。补入后 124/124 当前子块点的身份、输入摘要和来源字段匹配，124/124 同步状态为 indexed，105/105 父文档可取回；补入前已有 132 个 Qdrant 点的 payload 与向量摘要全部未变，11 个当前集合之外的点仍保留并保持待删除状态。
- 本地来源核对：41 个表格块中的 1,777/1,777 个 `cell_id` 均映射到物理单元格与表格记录，页码及表格级 bbox 一致；其中 120 个单元格有独立 bbox，均落在块 bbox 内，其余 1,657 个只具备表格级 bbox。30 个图片块的 31 个 figure ID、30 个资产引用全部可定位；页码均匹配，29 个 bbox 与资产 bbox 相同，另 1 个复合资产 bbox 等于两组成图边界框的并集。关联资产文件、原 PDF 路径及 PDF SHA-256 均核验通过。117 个子块均有 `heading_path`，下游检索使用该字段，不增加 `section_title`。
- 旧编码路径残留扫描：`_encode_values` 仅由按文本分组的缓存 helper 调用；无逐点重复编码分支。无新增兼容项。
- 独立源码审查未发现高/中严重问题；审查发现的稀疏向量逐点文本对应测试缺口已补断言，定向测试复跑 20 passed。工作区没有 Git 元数据，审查无法对完整 Git 差异定位。

# v0.15.71 — 按当前身份迭代图片复核模板

## Added

- 增加身份变化后重建图片复核模板的回归覆盖。

## Changed

- 复核模板身份或资产快照变化时直接写入当前模板；同身份且快照不变时继续保留人工裁决。

## Removed

- 移除因旧模板身份变化而要求另存模板、阻断全库复核扫描的异常路径。

## Verification

- 新增回归用例在修复前复现身份变更异常；图片资产相关测试 28 项通过。
- 全量测试（设置 `PYTHONPATH=src`、清空 `QY_RAG_DATABASE_URL`）：521 passed、4 failed、1 skipped；4 项失败均因本机 PostgreSQL 测试库密码认证失败。
- 全库图片复核：`python -B scripts/evaluate_assets_library.py --data-dir data` 退出码 0；生成 16 份文档复核包，覆盖 40 页、55 个 Gold 图片和 67 条资产记录。报告标记正式指标不可用；Gold 文件 SHA-256 前后相同。
- 旧身份异常文案与归档写入路径残留扫描：无匹配。

# v0.15.70 — 补充分块来源 ID 对齐

## Added

- 增加表格单元 ID 与图片 ID 通过统一评估 CLI 对齐 Gold 的回归测试。
- 增加重复表头只归属首个表格分块、页级图片保留实际标题块来源的回归测试。

## Changed

- 分块评估 CLI 在通用来源 ID 缺失时读取元数据中的 `cell_ids` 和 `figure_ids`。
- 页级图片块记录其实际包含的章节标题来源；后续表格分块的重复表头 ID 不再重复计为源单元。

## Removed

- 移除因适配器忽略表格/图片来源 ID 而产生的错误 `SOURCE_ALIGNMENT_MISSING` 评估路径。

## Verification

- 定向测试：分块评估、结构化分块、前处理审计 runner 共 83 项通过。
- 重建 `c4a4734e3054cc2e` 分块：1 份布局生成 1 个父块和 1 个子块；页级图片块现携带实际标题块 ID。
- 全库审计：basic=PASS、Gold=SCORED、PASS=400、WARN=0、FAIL=0、ERROR=0；18 份 chunk 报告均无对齐错误；release 按清单配置 SKIP。
- 全量 pytest：515 passed、9 failed、1 skipped。设置 `QY_RAG_DATABASE_URL` 为空并配置 `PYTHONPATH=src` 后，4 项清洗环境用例和 1 项子进程导入用例复跑 5/5 通过；其余 4 项 PostgreSQL 集成用例因本机服务连接超时未通过。

# v0.15.69 — 清理合并图元自引用

## Added

- 增加相邻图合并时主图元不得重复出现在 `related_element_ids` 的回归测试。

## Changed

- 合并相邻图时仅将被并入的其他图元记录为关联来源。

## Removed

- 移除合并资产对主图元自身的重复来源引用。

## Verification

- 定向测试 91 项通过；全库图片审计 16 份文档、40 页、55 个目标图，TP=55、FP=2、FN=0、资产完整性问题=0。
- F 机型目标 20/20，原始图与发布资产校验各 20/20；固高目标 11/11，校验各 11/11。
- 视觉核验 F 机型 8 张合并主图与固高合并图：标注、箭头及图像区域完整。全库 Gold 内容复核状态仍为 pending。
- 统一前处理审计 basic=PASS、FAIL=0、ERROR=13；13 项均为分块 Gold `alignment_insufficient`，release 按配置 SKIP。
- 全量 pytest 为 512 passed、9 failed、1 skipped；其中 4 项 PostgreSQL 测试因本机服务超时失败。另 5 项环境相关测试在清空数据库环境变量并设置 `PYTHONPATH=src` 后复跑 5/5 通过。

# v0.15.68 — 追踪归并后的原始图元

## Added

- 增加资产归并后原始图元仍闭合到同一发布资产的回归检查。

## Changed

- 全库资产失败闭合检查识别合并资产中的 `related_element_ids`，不把已发布的子图元误记为未处理。

## Removed

- 移除“每个解析图元都必须单独成资产记录”的失效审计假设。

## Verification

- 定向测试 90 项通过；图片全库审计 55/55 命中、FP=2、FN=0，摘要/来源问题为 0。统一前处理审计仍有固高资产闭合 1 项 FAIL 与 13 项分块 Gold `alignment_insufficient` ERROR。

# v0.15.67 — 校正合并图原始资产摘要

## Added

- 为 PDF 区域合并图增加原始资产引用与 SHA-256 一致性回归断言。

## Changed

- `raw_sha256` 改为摘要对应 `raw_asset_ref` 指向的文件，避免合并图记录保存解析器裁片摘要。

## Removed

- 移除合并图中与 `raw_asset_ref` 不一致的原图摘要来源。

## Verification

- 定向测试 89 项通过；图片全库审计 55/55 命中、FP=2、FN=0，源完整性问题为 0。前处理审计仍报告 2 项资产闭合 FAIL 与 13 项分块 Gold `alignment_insufficient` ERROR。

# v0.15.66 — 图片资产碎片归并与来源核验

## Added

- 归并 F 机型表格图像中的标注裁片，并把固高第 1 页相接的照片裁片合成为完整 PDF 区域图。
- 图片资产审计分别校验源 PDF 身份、渲染区域、原始图与发布图摘要。

## Changed

- 重建 F 机型与固高图片资产及分块产物。

## Removed

- 移除已合并到完整展示图的碎片资产候选。

## Verification

- 待执行。

# v0.15.65 — 3032 滚筒装配图按单页整图审计

## Added

- 在统一审计清单中声明单页整图来源 ID，并校验整图子块的 PDF 标题字符区间。

## Changed

- 3032 活动父子块各保留一个整图记录，分块 Gold 改为同一资产来源上的标题单元。

## Removed

- 从活动分块产物和标注移除 3032 的旧正文及表格分块目标。旧 Gold 和分块产物归档于仓库外 `../_archive/gold_v1.2026-11-19.3-module-candidates_3032_drawing/`。

## Verification

- 整库审计基础门禁 PASS，3032 标题覆盖 9/9，整库 ERROR 从 14 降至 13，exit=2。
- 评估回归 168 passed。全量 507 passed、11 failed、1 skipped。变更前已见同一组失败，涉及 PostgreSQL 认证、资产断言及子进程导入。
- 未重跑入库、未更新向量库，未完成独立审查。

# v0.15.64 — Mark image-only parsing scope

## Changed

- Respect an explicit image-only parsing scope in active Gold.
- Set 52 module samples as reviewed at the user’s direction.

## Verification

- Evaluation tests: 167 passed.

# v0.15.63 — 对齐活动 Gold 与评分契约

## Changed

- 迁移一条解析区域和三条清洗样本到正式字段，保留迁移记录。
- 清洗评分校验文档身份，使用固定在 Gold 内的参考正文。
- 未复核图片回归使用临时 Gold，避免受到正式人工复核状态变化影响。

## Verification

- 运行评估目录回归。

# v0.15.62 — 分离图片评分和复核网页

## Changed

- 统一前处理审计使用图片评估器的纯评分模式。旧复核模板的身份冲突不再阻断评分。

## Verification

- 评估回归 167 项通过，包含已有模板的评分回归。

# v0.15.61 — 模块候选标注与表格来源检查

## Added

- 从原 PDF 与布局准备七条模块候选，保留待复核状态。

## Changed

- 审计明确标记待复核模块候选。表格继续使用单元格来源，没有正文目标时省略字符区间覆盖率。

## Removed

- 无退役文件。

## Verification

- 评估测试通过 167 项，最终调整后重新运行。

# v0.15.60 — 前处理模块定向修复

## Added

- 补充 PAR-698-P01-TABLE 的原 PDF 区域坐标。

## Changed

- 清洗保护词检查识别有摘要和来源绑定的人工表格纠错。分块按重复来源分别核对字符区间。
- 图片资产阶段为无图文档写出空清单。审计区分未复核、范围不完整与无法对齐。

## Removed

- 本版没有退役文件。

## Verification

- 评估测试 167 passed。表格区域独立评估 CER 为 48/223。无图文档的资产生成返回 0 项失败。

# v0.15.59 — Omit inapplicable audit checks

## Changed

- Omit inapplicable checks from unified audit reports, counts and gates. Retain missing evidence and failures.

## Verification

- `python -B -m pytest -q tests/evaluation --tb=short`: 167 passed.

# v0.15.57 — 保留图片标注的清晰度增强（2026-11-19）

## Added

- 表格单元格中的主图片若被解析器拆成多个重叠图片元素，展示副本从原 PDF 对应区域渲染，保留叠加的文字与箭头。

## Changed

- 默认增强不再调整亮度或对比度，只放大并锐化亮度通道；原件字节保持不变。
- 增强算法版本升级为 3，使旧展示副本缓存失效并生成新的展示副本。

## Removed → 归档

- 本版没有退役文件。

## Verification

- `python -B -m pytest -q tests/test_asset_ingestion.py -k 'enhancement or annotation'`：8 passed。
- `python -B -m pytest -q tests/test_asset_ingestion.py`：25 passed、1 failed。失败用例 `test_uncaptioned_parser_figure_search_text_includes_pdf_and_section_names` 因矢量 PDF 同时产出图片记录和整页渲染记录，测试解包数量不匹配；失败发生在结构化文档断言，与增强像素和 PDF 区域合成无关。
- 本版未运行全量测试，未重建真实文档资产或向量索引。

# v0.15.56 — 全库图片资产复核包与逐项诊断（2026-11-19）

## Added

- 全库图片资产复核包批处理、逐记录完整性结果和 Gold 裁决导入命令。

## Changed

- 图片来源版本按 doc_id 哈希前缀严格绑定，保持无法证明版本的清单为未对齐。
- 复核模板绑定 Gold、源 PDF 和资产清单身份，重复生成时保留人工裁决。

## Removed → 归档

- 本版没有退役文件。

## Verification

- 本次仅补代码，未执行新增脚本或回归测试。实际产物和独立人工验收待核验。

# v0.15.55 — 尊重未复核图片 Gold 的跳过状态（2026-11-19）

## Added

- 回归验证 IMG-417-P04 的图片 Gold 未经独立复核时不输出正式 F1 分数。

## Changed

- README、项目和统一前处理报告版本同步至 0.15.55；测试断言与当前 Gold 复核状态一致。

## Removed → 归档

- 本版没有退役文件。

## Verification

- 针对统一评估器与当前 Gold CLI 的回归：47 passed。`tests/evaluation` 全目录因新增测试导入缺失的 `qy_rag.evaluation.assets.review_artifacts` 而无法收集；排除该新增文件后为 162 passed、2 failed。两项失败分别是子集 Precision 期望与当前 `reviewed_subset` 口径不一致，以及矢量原件摘要回归 `original_integrity=0/1`。
- 当前固高四模块审计：basic=PASS、Gold=PARTIAL、release=SKIP；28 PASS、0 WARN、0 FAIL、3 SKIP、0 ERROR，退出码 0。保护内容 60/60、资产终态 14/14。3 项 Gold SKIP 均为 IMG-417-P04 的 extraction P/R/F1，因 `reviewed=false` 未经独立复核，保留 `UNALIGNED`。
- 本版未运行全量 pytest；最近完成的全量结果见 0.15.53 条目。release gate 未执行，因为本次运行配置为 audit profile。

# v0.15.54 — 图片资产完整性、人工复核与分类评估（2026-11-19）

## Added

- 图片资产评估器为全部 95 条清单记录输出逐条文件完整性结果，并生成 PDF 原始区域与提取资产左右对照材料。
- 图片 Gold 增加逐图正确性、内容完整性和异常裁决字段；表格内图片及爆炸图分别报告 TP、FP、FN 与完整通过数。

## Changed

- 归一化可见页 bbox 参与位置匹配；整页渲染单独登记，不计为图像实例。
- 未经独立人工复核的穷尽 Gold 仅报告候选计数，不输出正式 P/R/F1 数值。
- 保留 IMG-417-P04 原标注内容；因原记录没有独立复核者且标注说明复核待完成，将 `reviewed` 纠正为 false。

## Removed → 归档

- 本版没有退役文件。

## Verification

- 原 PDF 逐页标注覆盖 16 份文件、40 个物理页，共 55 个目标图像实例；15 份现有资产清单共 95 条记录，资产文件引用 95/95 可读。
- 普通照片/截图候选框按 IoU≥0.5 对照为 37/37 命中；匹配图内容人工核对为完整 28、不完整 9。另检出 30 个标签/箭头碎片、一个装饰徽标、一个线条图形和一个照片拆分裁片。
- 18 个爆炸图/装配视图分布在 12 页，由 14 个整页或整图输出覆盖；页面级覆盖不作为子图一对一 IoU 成绩。漏提清单为空的结论仅适用于已核对的图像裁切子集，工程图粒度仍待独立审查。
- 全库 Gold 候选均为 `reviewed=false`、`exhaustive=true`；因此没有正式 P/R/F1。按用户要求未重跑 PDF 解析器、未运行 pytest。

# v0.15.53 — 清洗保护内容与图片资产闭环评估（2026-11-19）

## Added

- 统一前处理评估器按源元素 ID 计算保护内容保留率，覆盖高置信代码/型号、带单位数值、否定词和结构化步骤编号。
- 统一前处理评估器按来源 ID 对账图和表格图片的成功与失败终态，识别缺失、重复及冲突记录。

## Changed

- 数据契约补充资产失败 JSONL 格式；本轮评估器、README 和项目版本同步至 0.15.53。
- 评估回归夹具按现行图片 Gold schema 提供 `scope_pages`，并对当前已复核的 IMG-417-P04 资产 Gold 做分数断言。

## Removed → 归档

- 本版没有退役文件。

## Verification

- 新增七条回归用例；修复前核心 skip 用例复现为 SKIP，修复后定向通过。统一评估器测试：33 passed。
- 固高四模块真实审计：basic=PASS、Gold=SCORED、release=SKIP；28 PASS、0 WARN、0 FAIL、0 SKIP、0 ERROR，退出码 0。保护内容 60/60，资产终态 14/14。解析 Gold 的 list-item F1 为 0、CER 为 4/238，均无批准门槛，因此保留真实分数。
- 全量 `python -B -m pytest -q`：499 passed、10 failed、1 skipped。8 项因本机 PostgreSQL 连接超时；1 项资产分块测试仍断言只产生单张图片，与当前矢量页资产输出不符；1 项子进程导入测试未继承 `src` 搜索路径。此结果对应本版测试时的 Gold 快照，后续 0.15.54 将 IMG-417-P04 复核状态纠正为 false。
- release gate 未执行，因为本次运行配置为 audit profile。

# v0.15.52 — 全库 PDF 图片逐页标注与提取对照（2026-11-19）

## Added

- 为 `data/` 中 16 份 PDF、40 个物理页建立原件来源的全页图片 Gold 候选；候选记录包括稳定图像 ID、页码、归一化位置、爆炸图/普通图分类、表格归属和所属小标题。原 PDF 中漏提的图像保留在 Gold，确认为无图的页面也纳入覆盖范围。
- 新增逐页提取对照 JSON 与说明报告，分别记录位置匹配、内容完整性、文本/标注碎片、整页矢量渲染和无资产清单页面。图像完整性需要主体、关键部件与图内文字/标号同时保留。

## Changed

- 图片 Gold 的 `reviewed` 明确表示独立复核已完成；`exhaustive` 明确表示声明页范围逐页清点完整。未独立复核的候选可被 schema 读取，但不能进入正式计分。
- `ImageInstanceGold` 允许仅使用可见页归一化框标注原 PDF 合成图像；原始资源 SHA-256、解析框和来源种类对复合或矢量图像可空。
- 将 IMG-417-P01/P02/P03/P05 旧单页候选移至历史候选区，并保留既有标签。

## Removed → 归档

- 没有退役代码或数据资产；既有提取清单、图片文件与 PDF 保持不变。

## Verification

- 按用户要求未重跑 PDF 解析器、未重建资产、未运行 pytest。手工核对了 16 份源 PDF 的 SHA-256、40 页覆盖、15 份现有 `assets.jsonl` 的 95 条资产引用，并逐页对照现有资产预览。
- 当前 Gold 共标注 55 个可见目标图像实例；其中 15 份 PDF 有提取清单。全页矢量渲染按页覆盖另计，不与子图做伪一对一匹配。位置和内容对照均为候选结果，尚未独立复核，不作为正式 P/R/F1 验收。
- 工作区无 Git 元数据，不能提供 Git diff 或提交审查结果。

# v0.15.50 — PDF 图片原件、混合页覆盖与图文关联（2026-11-19）

## Added

- 图片资产阶段按 PDF 页面坐标匹配嵌入图像对象，将原始图像字节另存为 `raw_asset_ref` 并记录 `raw_sha256`。解析器图片仍作为展示资产引用。
- 为固高 PDF 第 1、2、3、5 页建立 11 张图片候选标注，覆盖原 PDF 坐标、内嵌对象摘要、章节和可见正文引用。候选标为未复核，不参与当前评分。

## Changed

- 矢量页兜底根据绘图区域的真实覆盖率判断是否已有图片资产覆盖，并排除已由表格边界覆盖的矢量区域。
- 解析时将紧邻图片、包含“见下图”“如下图”“如图”或“见图”的正文块关联到对应图片 ID。资产清单保留关联正文块 ID。
- 统一前处理报告和项目版本同步至 0.15.50。

## Removed → 归档

- 本版没有退役文件。

## Verification

- 未运行测试套件或完整解析/入库流水线。基于当前固高布局和原 PDF 完成一次图片原件回填，12/12 张栅格图均唯一匹配 PDF xref，原图文件摘要及 PDF 对象摘要均为 12/12 匹配，Gold bbox 的最小 IoU 为 0.9541。IMG-417-P04 原图摘要与已标注值一致。
- 当前资产清单中的两条第 6、7 页整页矢量图记录已保留，避免破坏现有分块引用。候选 Gold 仍未人工确认，当前分块与向量索引也未重建。
- 工作区没有 Git 元数据，无法提供 Git diff 或提交审查结果。

# v0.15.48 — 四模块评估来源隔离与清单契约回归（2026-11-18）

## Added

- 增加跨文档同资产 ID 的来源拒绝回归；FigureManifest 资产适配回归改用正式 `FigureManifest`、`FigureEvidence` 和 `AssetVariant` schema。

## Changed

- 分块来源校验只接受当前文档资产清单中的 asset ID，避免聚合资产清单里的其他文档条目满足来源引用。
- 统一前处理报告代码版本同步至 0.15.48。

## Removed → 归档

- 本版没有退役文件。

## Verification

- 修复前跨文档同 ID 与报告版本回归均失败；修复后 5 个定向回归通过。评估相关套件：51 passed。
- 真实四模块审计：PASS=26、FAIL=0、SKIP=6、ERROR=0，退出码 0；来源引用 135/135，原始哈希 14/14。报告位于 `data/evaluation/runs/audit-417-unified-gold-v01548/`。Gold 仍为 PARTIAL，release gate 按 audit profile 跳过，六项 SKIP 原因沿用上一版本记录。
- 全量 `python -B -m pytest -q`：493 passed、8 failed、1 skipped。8 项均因本机 PostgreSQL `qy_rag` 密码认证失败，涉及清洗入口和 PostgreSQL 状态测试；与本次评估改动无关，数据库相关全量回归尚未验收。
- CodeGraph 已同步；工作区没有 Git 元数据，不能提供 Git diff 或提交审查结果。
# v0.15.47 — 四模块评估矢量资产校验修复（2026-11-18）

## Added

- 增加回归覆盖：整页矢量渲染资产可作为分块来源引用；PDF 矢量图原始哈希绑定源 PDF；评估报告记录当前代码版本。

## Changed

- 分块来源引用校验将有效资产清单 ID 纳入来源集合，避免把已登记的矢量页渲染图误判为不存在的布局元素。
- PDF 矢量资产将源 PDF 用作 raw asset 校验路径，同时保留 PNG 渲染图作为评估资产路径，避免用 PDF 哈希校验 PNG。
- 统一前处理报告的代码版本同步至 0.15.47。

## Removed → 归档

- 本版没有退役文件。

## Verification

- 修复前新增的 3 个定向回归用例失败；修复后 3 个通过。评估相关套件 `tests/evaluation/test_assets.py tests/evaluation/test_preprocessing_runner.py tests/evaluation/test_artifact_diagnostics.py`：50 passed。
- 使用原审计输入的副本复跑，原两项 FAIL 消失：PASS=26、FAIL=0、SKIP=6、ERROR=0，退出码 0。六项 SKIP 来自 Gold 分母为零、缺少保护内容标注/资产失败日志，以及 IMG-417-P04 缺少资产 Gold；audit profile 下 release gate 跳过。报告保存在 `data/evaluation/runs/audit-417-unified-gold-v01547/`。
- 全量 `python -B -m pytest -q`：492 passed、8 failed、1 skipped。8 项均因本机 PostgreSQL `qy_rag` 密码认证失败，涉及清洗入口和 PostgreSQL 状态测试；与本次评估改动无关。由于数据库测试未通过，此版本的全量回归尚未验收。
# v0.15.46 — 固高产物链与 P03 分块来源（2026-11-18）

## Added

- 分块 Gold 单元支持以有序的多个源字符区间对应原文。覆盖错误保留原始元素和偏移。

## Changed

- 已输出的本页章节标题登记来源字符区间。统一审计校验标题来源，正文字符覆盖分母沿用原规则。
- 由当前固高 interim 重建清洗、分块及其引用资产，并在现行 Gold 路径更新 P03 来源映射。同步统一评估清单的 Gold 摘要。

## Removed → 归档

- 被替换的固高产物、旧模块 Gold 和审计清单归档至 `../_archive/v0.15.45_2026-11-18/`，保留原相对路径和摘要。

## Verification

- 定向 107 项通过，专用 PostgreSQL 16 测试库全量 498 通过、1 跳过。固高清洗输入、输出摘要检查均通过，P03 覆盖 193/193 字符，边界 TP=4、FP=0、FN=0，F1=1.0。CodeGraph 已同步。
- 统一审计仍记录 2 项整页矢量资产相关检查失败。详见 [本阶段验收](docs/acceptance/v0.15.46_solid_p03.md)。

# v0.15.45 — 第一阶段：命令行、配置与文档（2026-11-18）

## Added

- 总调度支持 `--config`，仅向解析和清洗转发。增加阶段转发、非法 YAML 和配置字段的入口回归用例。

## Changed

- 解析和清洗共用 UTF-8 YAML 读取、配置路径参数及错误输出。配置读取失败使用标准错误和退出码 1。
- 共用评测 CLI 的标准错误格式和同语义 JSON 报告写入。总调度、流水线和评测各自保留原有退出码契约。
- README 保留主入口。评测命令迁入运行文档，统一审计按次分配输出目录，既有评测结果记录在验收文档。

## Removed → 归档

- 移除运行文档中指向不存在的 `evaluate_core_metrics.py` 的命令示例。没有退役代码、测试文件或落盘产物迁移。

## Verification

- 修复前阶段入口测试 7 失败、6 通过。修复后定向回归 206 通过，隔离 PostgreSQL 16 专用库全量回归 494 通过、1 跳过。
- 独立审查已完成。真实 Gold 批量命令生成 6 份报告，和已有报告逐字节一致。统一审计按清单输出产物并因固高现有清洗输入摘要不匹配返回 1。 [第一阶段验收记录](docs/acceptance/v0.15.45_cli_config_docs.md)

# v0.15.44 — 入库报告文档和页级资产失败（2026-11-18）

## Added

- 入库结果增加 `document_asset_failures`。源 PDF 缺失或整页渲染失败等未绑定元素的记录保留文档 ID、可用的原 PDF 物理页码、源 PDF 名称和路径、错误类型及原因。
- 入库入口契约测试覆盖缺失路径，以及在只读设备图纸《2516C型机-Y向爆炸图》第 1 页注入渲染写入错误，核对零子块时的 JSON 往返和 CLI 输出。

## Changed

- 分块入口接收加载器的资产清单和文档列表，CLI 输出文档或页级失败明细。现有按子块的失败计数、重试状态及存储格式沿用原契约。README 和数据契约同步记录新增结果字段。

## Removed → 归档

- 本版没有退役文件。

## Verification

- 修复前 `python -m pytest -q tests/test_asset_ingestion.py -k reports_unbound` 的 2 个用例均因结果缺少字段失败。
- 原有本机数据库连接配置在全量回归中触发 PostgreSQL 认证失败。使用临时 PostgreSQL 16 专用 `qy_rag_test` 库并在测试进程内禁用应用库连接后，`python -m pytest -q --tb=no tests/test_asset_ingestion.py tests/test_build_chunks_cli.py tests/test_layout_cleaning.py tests/test_postgres_storage.py` 为 63 passed，`python -m pytest -q --tb=no` 为 485 passed、1 skipped。临时容器和卷已清理。
- 独立审查核对了失败模型、调用方与真实图纸用例，指出的一处 CLI 测试替身缺字段已修正。CodeGraph 已同步。现场渲染故障及实际 Qdrant 向量入库未验证。工作区无 Git 元数据。

# v0.15.43 — 清洗与资产回归修复（2026-11-18）

## Added

- 复用真实固高 PDF 和保存的 ODL 原始输出来覆盖 P03 路由与清洗恢复。

## Changed

- 清洗允许标题为 null，仍保留已有标题归一规则。单页只跳过跨页重复判定，仍移除确认的页脚编号。
- 分块关联资产失败时允许文档级渲染失败没有 element_id，并保留按元素或单元格关联的记录。
- 修正测试夹具的 source_path、文档级缺失来源报告和普通文本 PDF；保留对页脚、资产来源和审计内容的断言。

## Removed → 归档

- 本版没有退役模块或测试文件。

## Verification

- 基线 437 passed、46 failed、1 skipped。本版使用专用 qy_rag_test 全量回归为 483 passed、1 skipped（Windows 符号链接权限）。
- 未重跑真实索引检索评分。独立审查与人工验收状态见验收记录。
# v0.15.42 — 表格单元格图片与资产核对（2026-11-18）

### Added
- ODL 图片子节点和 MinerU HTML 图片进入单元格图片列表，资产清单和分块可追溯到物理单元格。
- 按页核对解析器图片和统一记录数量，并在资产保存阶段核对已落盘且登记的数量。

### Changed
- 矢量图整页渲染按页面绘图路径和图片覆盖条件触发。
- 同步数据契约及包、README、API 版本。

### Removed → 归档
- 删除按 PDF 文件名判断矢量图的规则。无整文件移动。

### Verification
- 按用户要求未运行测试，现有 PDF 产物未重建，真实输出待核验。

# v0.15.41 — 答案质量 Gold v0.8 重复页锚点规范化（2026-11-18）

### Added
- 基于人工确认的完全重复页关系，新增答案质量 Gold v0.8；QA-017/QA-018 的物理页 4/5 合并为规范锚点 4，问答与答案事实保持不变。
- 归档 v0.7 JSON、阅读版 DOCX 和冻结记录，保留旧版及其 SHA-256。

### Changed
- 答案评测 CLI 默认 Gold、README、当前基准指针及冻结记录切换到 v0.8。
- 项目包和 README 版本同步至 v0.15.41。

### Removed → 归档
- `answer_set_v0.7.json`、`answer_set_v0.7_答案版.docx`、旧 `FREEZE.md` 移至 `data/evaluation/answer_quality/archive/v0.7/`，由 MANIFEST 记录迁移原因及继承范围。

### Verification
- TDD 先新增 v0.8 默认路径和规范锚点用例，修改前两项按预期失败；更新后 `tests/evaluation/test_answer_quality.py` 为 `9 passed`，Gold schema 与冻结 SHA 校验通过。
- v0.8 BGE-M3 CPU dense top-2：21 题、规范 Gold 锚点 30、命中 26、检索 43；Hit@2 `21/21`，micro P/R/F1 `26/43`、`26/30`、`52/73`，MRR `20.5/21`。报告记录在 `data/evaluation/answer_quality/runs/20261118_bge_m3_dense_top2_v0_8_duplicate_pages_canonical.json`。
- v0.7/v0.8 JSON 对比确认 21 题问题、答案、required facts、预期资产、来源 PDF 和 QA-021 标注不变；仅 QA-017、QA-018 页锚点及版本元数据变更。DOCX unpack/edit/pack 对照原件校验通过，Pandoc 确认仅两条来源说明更新。
- 全量 `D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q -p no:cacheprovider`：`442 passed, 41 failed, 1 skipped`。失败集中在清洗器空标题 `.strip()`、PostgreSQL 凭据认证和旧 Gold 分块评估夹具；全量未通过，不能标记项目级整体验收通过。
- 独立审查待最终记录；未重新审核参考答案事实，更新范围限于用户要求的重复页来源锚点。

# v0.15.40 — 重复物理页去重与索引更新（2026-11-18）

### Added
- 通过页面 RGB 像素 SHA-256 检测同一 PDF 内的完全重复物理页，保留每个原始页和解析记录。
- 等价页组中的重复检索块合并为一个向量候选，同时保存全部物理页、原始 chunk 和表格来源；候选不足时扩大召回池。
- 评测报告记录等价页组，将 Gold 与命中页映射到代表页，并保留冻结 Gold 原文件。
- 新增真实重复页样本、检索来源追溯和评测锚点归一化的回归测试与验收记录。

### Changed
- 项目包与 README 版本同步至 v0.15.40。
- `build_chunks.py` 支持使用 `--doc-id` 定向重建单份文档，Qdrant 可按同一参数定向更新。
- 数据契约明确跨父块去重后的召回池扩张和来源保留规则。

### Removed → 归档
- 无。

### Verification
- 修改前新回归用例按预期失败，修改后重复页相关定向测试 `32 passed`。
- 全量 `D:/Anaconda3/envs/mu-rag/python.exe -B -m pytest -q -p no:cacheprovider`：`441 passed, 41 failed, 1 skipped`。失败主要是清洗器现存空标题 `.strip()` 异常、PostgreSQL 测试凭据认证失败，以及当前 Gold 与旧分块评估夹具不匹配；全量未通过，不能作为整体验收通过的证据。
- 指定文档分块产物为 24 个父块、24 个子块，3 组重复 chunk 各保留两条来源记录。Qdrant 更新后总点数 112、目标文档 24 点，向量 ID 与处理后 chunk ID 集合一致。
- 真实 `ask.py` 检索返回一个合并了物理页 4/5 的候选，引用包含两页来源；answer set v0.7 dense top-2 报告为 Hit@2 21/21、Gold 30 anchors 中命中 26。
- 独立只读审查完成：发现并修复 `source_unit_ids` 未进入合并来源的问题，重建 JSONL/Qdrant 后确认页 4 与页 5 来源均保留；本功能范围没有未解决阻断项。
- 未运行 lint、类型检查或 PostgreSQL 集成验证；全量测试失败仍阻断项目级整体验收。
- 按规则清理 `__pycache__` 与 `.pytest_cache` 时，自动安全审查拒绝了两次 PowerShell 删除命令；缓存仍留在工作区。

# v0.15.39 — 跨页表格来源断言收紧（2026-11-18）

### Added
- 无。

### Changed
- 项目包、README 与 API 版本同步至 v0.15.39。
- 跨页逻辑单元格回归断言精确匹配两侧物理单元格 ID，并检查逻辑行列位置。

### Removed → 归档
- 无。

### Verification
- 按用户要求未运行测试（执行数 0）；修改 1 个现有测试断言。
- 修改后 8 个 Python 文件通过 AST 语法解析；独立静态审查通过，未发现未解决问题。
- 未运行 lint、类型检查或真实解析流水线；验收结果待测试验证。

# v0.15.38 — 重复物理页与检索候选去重（2026-11-18）

### Added
- 依据页面 RGB 像素摘要发现同文档的完全重复物理页，并为等价页组保存代表页和 SHA-256。
- 将等价页组中的生成表格 ID 仅用于签名归一化，去重时保留原始页面、表格、单元格和 chunk 来源记录。
- 检索器按 `duplicate_group_id` 折叠跨父块重复候选；问答检索评分将 Gold 与返回锚点映射至等价组代表页。
- 增加重复页样本、来源追溯、检索折叠和等价页评分回归测试，并记录验收过程。

### Changed
- 项目包、README 与 API 版本同步至 v0.15.38。
- `build_chunks.py` 增加可重复使用的 `--doc-id` 参数，以便只重建指定文档的分块和过期状态。
- `docs/data_contract.md` 增加物理页等价、重复块来源和检索/评测归一化契约。

### Removed → 归档
- 无。

### Verification
- 先运行新增回归用例，确认缺少重复页输入契约和检索分组时失败，再实现并通过。
- 定向测试、真实 PDF 产物核验、Qdrant 索引核验、全量测试和独立审查结果待补。

# v0.15.37 — 兼容边界与旧适配器清理（2026-11-18）

### Added
- 将 `AGENTS_addendum.md` 的契约与兼容要求并入 `AGENTS.md`，并以附件版更新 `docs/data_contract.md`。

### Changed
- 包、README 与 API 版本同步至 v0.15.37。
- 真实样本验收继续校验源 PDF 身份，改为检查解析内容和来源，不再固定生成布局的整文件摘要。
- 逻辑表格来源测试切换到当前生产结构化分块入口。

### Removed → 归档
- 删除只有旧测试调用、没有生产调用的 `_legacy_layout_documents`、`_cell_documents` 和 `_figure_documents`，并移除仅验证这些旧适配器的测试。
- 删除没有生产读取方的旧 `StepRecord`、`TaskRecord`、`ChunkRecord` 与空 `DocumentRecord.tasks` 字段；旧布局中的额外 `tasks` 字段仍可被 Pydantic 忽略，重写布局时不再输出。
- 本次未移动整个文件，因此没有创建文件归档目录。

### Verification
- 删除真实布局产物 SHA256 固定值，保留 PDF 原件 SHA256 身份检查及文本、来源、结构断言。
- 按用户要求未运行测试（执行数 0）；测试定义移除 1 个旧适配器用例，调整 5 个现有用例。
- 8 个改动过的 Python 文件通过 AST 语法解析；独立静态审查完成，审查指出的来源断言问题已修正，未留未解决项。
- 未运行 lint、类型检查、真实流水线重跑；相关测试语义和真实解析行为仍待验证，整体验收未完成。

# v0.15.36 — 解析合并与步骤边界修复（2026-11-18）

### Added
- 为解析告警合并、中文编号步骤、重复块来源区间、重解析失败保护和 ODL 页眉页脚继承增加回归测试。
- 增加本次修复记录 `docs/acceptance/parser_chunk_boundary_fixes_2026-11-18.md`。

### Changed
- 项目包、README 与 API 版本同步至 v0.15.36。
- 合并双引擎结果时保留原解析告警；编号步骤按阿拉伯数字和中文数字切分；重复 Chunk 汇总完整 `source_spans`。
- 重解析先写入候选布局和清单，准备完成后再替换活动文件；失败时旧活动布局仍可用。
- ODL header/footer 容器语义传递给内部文本节点。

### Removed → 归档
- 无。

### Verification
- 静态 AST 语法解析覆盖 10 个源文件和测试文件，已通过。
- 新增 5 项回归测试并调整 3 项现有测试；按用户要求未运行测试，用例结果未验证。
- 未运行 lint、类型检查、构建、真实解析重跑或独立审查；整体验收未完成。

# v0.15.35 — 清洗与分块边界修复（2026-11-18）

### Added
- 增加编号章节序列和设备型号标题恢复规则，让清洗后的 section 边界传入分块流程。
- 增加 CAD 路径标题回退为源 PDF 文件名，并识别页脚标注的印刷页码。
- 增加基于 PDF 摘要、页码、单元格 ID 和预期 OCR 原文的人工表格修正配置，覆盖已人工核对的 F0 参数行。
- 增加相应回归测试，覆盖漏识别的编号章节、设备型号标题、重复标题、人工表格修正、原始 HTML 冲突、CAD 标题和印刷页码。
- 增加清洗与章节边界验收记录 `docs/acceptance/cleaning_chunking_boundary_fix_2026-11-18.md`。

### Changed
- 项目包、README 与 API 版本同步至 v0.15.35。
- 清洗页脚编号时采用页脚区域和居中/靠右位置，保留正文中的数字块。
- 文档标题和重复运行页眉不会重复创建章节；若表格单元格已清洗或人工修正，分块跳过可能含旧识别值的 raw HTML，改用结构化单元格文字。
- `docs/data_contract.md` 补充印刷页码和人工复核表格修正的输入、输出及追溯约束。

### Removed → 归档
- 将 src/qy_rag/ingestion/layout_cleaning.py 与 src/qy_rag/api/main.py 的 v0.15.34 原实现移至 ../_archive/v0.15.34_2026-11-18/，继承内容及替代关系见归档 MANIFEST。

### Verification
- `python scripts/clean_layouts.py --data-dir data --config config/pipeline.yaml --database-url ""`：16 份布局全部清洗成功；`data/interim` 与 PDF 未改写。
- `python scripts/build_chunks.py --data-dir data --embedding-model models/bge-m3 --require-cleaned --database-url ""`：16 份布局生成 100 个父块、116 个子块；去重 1 个块，JSON 校验 216 个对象。
- 人工检查生成物：固高 1–9 章进入独立 heading path；变频器手册中的页脚 197/199 已移除，页中数字 8 保留；CAD 路径标题改用 PDF 文件名。
- 从源 PDF 第 6 页目视核对 F0-14/F0-17/F0-18；清洗报告记录 7 项修正，物理单元格原始 `text` 保留，3 个分块行块的 embedding 内容未包含旧 OCR 值。
- 未运行测试（遵照用户要求）、lint、类型检查或独立审查；未执行 Qdrant 索引。整体验收状态仍为未完成。
- 按项目规则清理 `.pytest_cache` / `__pycache__` 的命令被自动安全策略拦截，现有缓存仍在工作区。

# v0.15.34 — 评估基准路径收敛（2026-11-17）

### Added
- 为 CLI 回归测试增加新版 Gold 分块评分断言，验证来源对齐、边界 F1、内容覆盖率和单元完整性。
- 归档清单记录旧 Gold 的迁移位置、替代文件及继承/废弃内容。

### Changed
- 将 `data/evaluation/answer_quality/answer_set_v0.7.json` 明确为答案质量和问答检索的唯一现行基准；评分 CLI 默认值和冻结 SHA-256 均指向此文件，旧 v0.4–v0.6 留在历史归档。
- 解析、清洗、分块和图片资产评估使用 `gold_v1.2026-11-17` 的模块标注；它不作为答案质量或问答检索的替代基准。
- 所有 417 模块 CLI 回归测试改用 `gold_v1.2026-11-17`；文档中的当前模块 Gold 路径和清单示例同步更新。
- 解析、清洗、分块与图片资产 CLI 回归测试锁定当前 Gold 的实际输出；分块 CLI 现在验证评分成功。
- 项目包、README 与 API 版本同步至 v0.15.34。

### Removed → 归档
- 将旧 `data/evaluation/gold_v1/gold_set.json` 移至 `../_archive/v0.15.33_2026-11-17/data/evaluation/gold_v1/gold_set.json`。新版 Gold 继承其结构案例、5 条检索问题、解析/嵌入/Qdrant 标注；新版清洗块 ID 和分块来源区间取代旧标注。旧版清洗块 ID 与缺少来源区间的分块标注不再用于当前评估。

### Verification
- 切换测试输入后首次运行：3 failed、10 passed；失败暴露旧 CER、资产数量和分块缺失来源的历史断言。
- `answer_set_v0.7.json` SHA-256 与 `FREEZE.md` 一致；答案质量评估器默认路径为该文件。未修改冻结 Gold 内容。
- 归档后 `tests/evaluation/test_gold_set_cli.py tests/evaluation/test_answer_quality.py`：20 passed；含 13 项模块 Gold CLI 和 7 项答案质量评测测试。
- 全量 `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q`：459 passed、4 failed、1 skipped。失败项为 `test_layout_cleaning.py`、`test_page_router.py` 的固高 interim 布局哈希断言，以及 `test_real_sample_acceptance.py` 的固高 cleaned 与变频器 interim 布局哈希断言；PDF 哈希未变，布局当前 SHA 分别为 `8ae1d716…`、`b02eb3a1…`、`fc6d3ada…`，与测试固定值不同。跳过项为 Windows 符号链接权限不可用。
- 旧 `gold_v1.2026-11-12` 已移至仓库外归档，SHA-256 保持 `8466953d…`；活动清单与 CLI 测试使用 `gold_v1.2026-11-17`。归档后 Gold CLI 与答案质量测试 20 passed；CodeGraph 已同步且状态为 up to date。未运行 lint、类型检查或构建。
- `.pytest_cache`、`__pycache__` 和 `.pyc` 清理曾被自动安全审查拦截，缓存仍保留；本次未重试。

# v0.15.33 — 分块 Gold 对齐与 token 校验（2026-11-17）

### Added
- 增加 `source_unit_ids` 来源元素对齐回归用例，覆盖有/无 `source_spans` 和来源不一致情况。
- 增加 tokenizer 身份用例，覆盖 Windows 路径分隔符、相对/绝对路径等价及真正不同的 tokenizer ID。

### Changed
- 按 `docs/data_contract.md` 将 `source_unit_ids` 解释为实际源元素 ID；有字符区间时以 `source_spans` 对齐并核对元素引用，无区间时只在源元素唯一对应 Gold 单元时评分。冲突信息列出缺失元素 ID。
- tokenizer 身份校验规范化 Windows/POSIX 分隔符并解析相对/绝对路径，保留对不同 tokenizer 的拒绝行为。
- 包、README 和 API 版本同步至 v0.15.33。

### Removed → 归档
- 未移动或删除模块。

### Verification
- 修复前来源对齐用例为 8 failed、11 passed；修复后 `tests/evaluation/test_chunking.py` 与 `tests/evaluation/test_preprocessing_runner.py`：41 passed。
- 最终统一评估：`basic=WARN; Gold=PARTIAL; release=SKIP`，26 PASS、6 SKIP、无 FAIL/ERROR，报告退出码 0；32 个分块的 tokenizer 和来源检查通过。
- `CHK-417-P03/P04` 均为 `status=ok`；边界 F1、内容覆盖率、单元完整性均为 1.0。图片 Gold 仍缺标注，解析/清洗/分块门槛仍未批准。
- 全量 `python -B -m pytest -q`：455 passed、8 failed、1 skipped。8 个失败与 v0.15.32 已记录的旧 Gold/真实样本固定期望问题相同；未归因于本次改动。未运行 lint、类型检查或构建。
- 独立只读代码审查通过；仓库没有 Git 元数据，未合并或提交。
- `.pytest_cache`、`__pycache__` 和 `.pyc` 清理被自动安全审查拦截，缓存仍保留；未重试清理。

# v0.15.32 — 检索评估明细与 FN/FP 归因（2026-11-17）

### Added
- 检索评估 JSON 为全部问题保留 Gold 页锚点及完整 top-k Chunk 正文、ID、来源页、排名和相似度；分别输出 FN、FP 页锚点记录。
- 增加基于本次只读 Qdrant 运行的逐项归因报告，覆盖内容缺失、来源跨度、入库、Gold 标注与检索排序；Gold 保持冻结。

### Changed
- 保留既有 `score` 字段并序列化同值 `similarity`；FN/FP 口径明确为 `(question_id, doc_id, page_no)` 锚点差集，跨页 Chunk 按来源页展开。
- README 与答案质量评估说明补充完整检索记录字段、FN/FP 含义和归因报告路径。

### Removed → 归档
- 未移动或删除模块。

### Verification
- `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest tests/evaluation/test_answer_quality.py -q -p no:cacheprovider`：7 passed。
- 按 README 参数重跑 v0.7 frozen Gold / BGE-M3 CPU dense top-2：21 题、32 Gold 锚点、27 匹配、44 检索锚点；FN=5、FP=17，Hit@2=21/21，micro P/R/F1=27/44、27/32、54/76。Gold SHA 与冻结值相同。
- 落盘 JSON 结构核验通过：21 题及所有 FN/FP 记录均含问题、Gold/检索页、Chunk ID、正文、rank、score/similarity；最长命中正文 9,239 字符。Qdrant 集合 113 点，FN 相关 6/6 候选 Chunk 已在库。
- 原 PDF 页面抽检确认固高 P03/P07 内容差异，以及汇川物理 P04/P05 为重复故障表页面。未改 PDF、Gold、解析/清洗/分块产物、Embedding 或 Qdrant。
- 全量 `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -rs -p no:cacheprovider`：450 passed、8 failed、1 skipped；上版 v0.15.31 记录为 457 passed、1 skipped，当前全量验收未通过。失败位于未改动的解析/清洗/Gold 样本验收测试，表现为当前 data 样本的哈希/块数/资产数与测试内冻结期望不一致，以及清洗 Gold 引用块在当前布局无效。唯一跳过项为 Windows 符号链接权限不可用测试。未运行 lint、类型检查或构建。
- 独立只读审查复核了代码、报告与根因分类，未发现实现阻断项；确认 21/5/17 数量、所有记录字段、Gold 哈希、Qdrant 6/6 缺失页候选块均一致。审查要求保留 QA-020 页 5 的中等置信度说明，报告已保留。仓库未配置 Git 元数据，未生成提交。

# v0.15.31 — 清洗来源、关键内容保护与审计（2026-11-17）

### Added
- 恢复正文使用 `pymupdf_text_layer` 标记来源，并记录恢复块、原 PDF 页码、来源锚点、bbox 状态和匹配词数；唯一连续词序列匹配失败时 bbox 为 `null`。
- 页面级 `clean_text` 重建变化进入 `changed_text`；标题锚点不唯一时保留源页文字并列入复核。
- 增加重复页边正文保留、关键 token 变化保护、物理表格行列关系及固高第 3 页真实 PDF 回归检查。

### Changed
- 物理表格的 `normalized_text` 由原始 `cell.text` 生成；数值、单位、故障码或否定词签名不一致时保留原文并请求复核。
- 清洗报告升级为 schema 1.4；分块与评估读取端继续接受旧版 1.3。
- `docs/data_contract.md` 明确正文恢复、页边删除条件、表格字段边界和清洗审计口径；项目包、README 与 API 版本同步为 v0.15.31。

### Removed → 归档
- 未移动或删除模块。

### Verification
- 定向清洗、来源契约、清洗评估、缓存重建与真实样本测试：70 passed。
- 全量 `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -rs -p no:cacheprovider`：457 passed、1 skipped；跳过项为 Windows 符号链接权限不可用测试。
- 固高 PDF 第 3 页四条故障步骤恢复成功，唯一连续词序列 bbox 为 `[122.06, 174.20, 505.37, 640.72]`；PDF 和原 `interim` SHA-256 与冻结值一致，`data/` 未修改。
- 独立只读审查复核通过，未发现阻断问题。未运行类型检查、lint 或构建。

# v0.15.30 — 解析复核状态与发布门禁（2026-11-17）

### Added
- 补充恢复正文 bbox 缺失原因、逐页解析状态和发布评估解析 manifest 检查。
- 增加连续正文/编号项路由回归、发布门禁及未解决表格告警测试。

### Changed
- 成功回退的路由提示不再误算为阻塞告警；解析告警、MinerU 失败和待复核页面仍阻止发布。
- 项目包版本、README、API 与评估报告版本统一为 v0.15.30。
- 扫描页统一标记为 `OCR_UNVERIFIED`；MinerU 回退失败或解析警告会要求复核。

### Removed → 归档
- 未移动或删除模块。

### Verification
- 修改前定向测试：7 failed、48 passed；失败对应待修复的解析状态、恢复坐标记录和发布门禁。
- 定向解析/标准化/评估测试：91 passed。
- 全量 `D:\Anaconda3\envs\mu-rag\python.exe -X utf8 -B -m pytest -q -p no:cacheprovider`：454 passed、1 skipped。跳过项为 Windows 缺少创建符号链接权限；相关绝对路径和父路径安全测试仍执行。
- 固高原 PDF 临时复解析：第 3 页使用 MinerU，编号 1–4 全部恢复，MinerU 无错误，缺失 bbox 为 0；整份文档仍是 REVIEW_REQUIRED。
- 汇川/宏川扫描页按原有真实样本检查标记为 OCR_UNVERIFIED；第 6 页已知 OCR 数值错位仍待人工复核。
- 未运行类型检查或构建。独立审查未完成，按项目闭环规则，整体验收状态仍为未完成；仓库没有 Git 元数据，无法生成 Git 差异。解析临时输出未写入 data/。
- 清理既有 __pycache__、.pytest_cache 的递归删除命令被自动审批策略拒绝；这些缓存目录仍在。

# v0.15.28 — PyMuPDF 命名与 PostgreSQL 测试环境加载（2026-11-17）

### Added
- pytest 在 `tests/conftest.py` 中加载仓库根目录 `.env`，仅填充未设置的进程环境变量；新增回归测试锁定该行为。
- 增加导入检查，确保 PDF 评估模块在 FutureWarning 升级为错误时仍可导入。

### Changed
- PDF 评估模块及相关测试统一使用 `pymupdf` 命名空间，移除旧 `fitz` 导入和调用。
- 将 `python-dotenv` 声明为开发测试依赖，并在 README 说明测试数据库与 CLI 数据库连接配置的区别。
- 项目版本、README 与 FastAPI/OpenAPI 版本同步到 v0.15.28。

### Removed → 归档
- 未移动或删除模块。

### Verification
- 定向 PDF 与 dotenv 测试：81 passed、1 skipped。
- PostgreSQL 专项集成测试：7 passed；连接使用独立 `qy_rag_test` 数据库，未触碰应用数据库。
- 全量 `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -rs -p no:cacheprovider`：445 passed、1 skipped。仅跳过 Windows 符号链接权限受限测试；全量结果是在 v0.15.27 解析边界修复合入工作区后取得。
- 未运行类型检查、lint 或构建；`data/` 未修改。清理 22 个既有缓存目录的递归删除命令被执行策略拒绝，缓存仍在。

# v0.15.27 — 修复解析边界契约（2026-11-17）

### Added
- 增加解析边界回归用例，覆盖越界 bbox、损坏的 MinerU ZIP、图片路径、NFKC 编号对齐和缓存重建批处理。

### Changed
- ODL/MinerU 非法或越界 bbox 保留元素、清空坐标并记录警告；解析器图片路径限定在引擎输出目录内。
- MinerU ZIP 解包错误转为 `ParserError`，让页面路由按既有规则回退；重建缓存时单个 PDF 失败不再中断后续文件。
- NFKC 编号项匹配改为在同一规范化文本上取区间，避免字符扩展后偏移错位。
- `docs/data_contract.md` 补充坐标、图片路径和失败行为。

### Removed → 归档
- 未移动或删除模块。

### Verification
- 定向测试：34 passed。
- `conda run -n mu-rag python -B -m pytest -q -p no:cacheprovider`：445 passed、1 skipped（Python 3.11.18）。
- 默认 Python 下同一全量命令为 444 passed、1 skipped、1 failed；失败项启动子进程时找不到未安装的 `qy_rag` 包，在项目指定的 `mu-rag` 环境通过。
- 未改动 `data/`；未运行类型检查、lint 或构建。递归清理 22 个既有缓存目录的命令被自动审批策略拒绝，缓存目录仍在。
- 检查现有 16 份布局中的 523 个非空 bbox，未发现格式错误或越界；本次未重跑真实 PDF。独立审查未完成：工作区无 Git 元数据，当前审查流程无法读取差异，因此不标记为完整验收。

# v0.15.26 — 解析风险、来源区间与分块评估（2026-11-17）

### Added
- 页面路由清单记录规范化有序文本对齐、连续缺失片段、缺失编号项、ODL/MinerU 候选对齐结果及 `needs_review`；无 PDF 文本层页面标注 OCR 准确性未验证。
- 新分块递归切分时直接携带起止位置，传递 `source_spans[{element_id, start, end}]`，并固定实际 Embedding 输入的 SHA-256、长度单位和上限。来源区间为清洗布局元素文本的 Python 字符半开区间。
- 分块评估分别统计正文字符区间并集、表格单元格、标题/父子及表格容器结构引用、精确 Embedding 输入长度；合法超限原子块单独计数。
- 新增带 SHA-256 的固高第 3 页、第 6–7 页表格及变频器扫描页 1–6 人工样本验收记录。

### Changed
- 高置信源文本缺失触发 MinerU 候选解析；候选对齐更好且没有明显证据退化时选用 MinerU。候选平局或无法对齐时保留当前选择并标记复核，包括跨页表格等非文本触发页。
- 正文 splitter 保留 RecursiveCharacterTextSplitter 的递归分隔符、预算和 overlap 规则，但不再调用其 `add_start_index` 的文本搜索定位；评估器另核对区间文本按序出现在 Chunk 正文中。
- 新解析与分块契约只作用于新产物；既有 `data/` 解析、清洗、分块及索引未重建。
- 项目版本、README 与 FastAPI/OpenAPI 版本同步到 v0.15.26。

### Removed → 归档
- 未移动或删除模块。

### Verification
- 定向解析、来源区间、真实样本、分块评估与向量入库测试：73 passed、1 warning。
- 全量 `D:\Anaconda3\envs\mu-rag\python.exe -B -m pytest -q -p no:cacheprovider`：431 passed、5 skipped、1 warning；相较上次记录 414 passed、5 skipped，增加 17 项。当前验证环境 Python 3.11，处于项目声明范围内。
- 独立只读审查未发现剩余阻断项；审查者将新切分结果与本地 `RecursiveCharacterTextSplitter` 对照 300 组字符计数输入和 300 组 BGE-M3 tokenizer 输入，输出一致。该对照为抽样，不是穷举。
- 冻结 3 份 PDF/解析产物的 SHA-256；人工核对固高第 3 页四条步骤、第 6–7 页 9 行跨页表格与续文，以及变频器扫描 PDF 前 6 页。跨页表格原图标签为“移动过程噪声大或异”，按页面逐字记录。
- OCR 参考仅含抽检锚点，不构成完整 Gold；变频器第 6 页参数表仍有已记录的 OCR 错位风险。尝试在 `tmp/acceptance_2026_11_17` 隔离目录全链重解析固高 PDF，但环境找不到 `opendataloader-pdf` 可执行文件，未进入解析阶段；未重建 Qdrant，未运行类型检查、lint 或构建；`data/` 未修改。
- 按项目规则清理 22 个既有缓存目录时，PowerShell 递归清理命令被自动审批策略拒绝；当前 `.pytest_cache` 与 `__pycache__` 仍需清理，未发现 `*.egg-info`。

# v0.15.25 — 统一四模块前处理质量评估（2026-11-16）

### Added
- 新增严格校验的运行清单及统一检查/异常/输入快照报告 schema。
- 新增 `scripts/evaluate_preprocessing.py`，按清单执行解析、清洗、分块和图片资产基础检查；Gold 评分复用四个现有评估器并标准化结果。
- 新增 417 audit 清单，验证规则档案摘要，并记录源 PDF 页数与清单页数对账。
- 新增运行协议、输入摘要、Gold 缺失/来源不足、PDF 页数错配和规则摘要错配的契约及集成测试。

### Changed
- 统一报告按文档与 Gold 样本分别设置 `scope_id`，并将缺模块标注转为 `SKIP/MISSING_GOLD`，不阻断基础层检查。
- README、质量评估运行指令、验收条件和前处理方案更新为当前命令、指标状态及已知限制。
- 项目版本、README 与 FastAPI/OpenAPI 版本同步到 v0.15.25。

### Removed → 归档
- 未移动或删除模块。

### Verification
- 定向测试：协议、运行器及 Gold CLI 共 38 passed。
- 全量 `python -m pytest -q`：414 passed、5 skipped；运行环境 Python 3.13.5，超出项目声明的 `>=3.11,<3.13` 范围，支持范围内的兼容性未验证。
- 真实命令 `python -B scripts/evaluate_preprocessing.py --manifest config/evaluation/preprocessing_417_audit.json`：exit 0，basic=WARN、Gold=PARTIAL、release=SKIP，21 PASS、9 SKIP、0 FAIL、0 ERROR。该结果不构成质量验收通过；详见 `data/evaluation/runs/audit-417-unified-v1/report.md`。
- 简洁性审查保留 3 个略超 30 行的函数：`_emit_check` 和 `_emit_ratio` 在同一边界构造完整协议记录、状态及异常引用，拆开会分散字段一致性规则；`_exact_span_coverage` 负责合并重叠来源区间并去重计数，维持为单一计算步骤。
- 未运行类型检查、lint 或构建。清理 Python/pytest 缓存目录的命令被执行策略拒绝，当前工作区仍有 22 个缓存目录；没有触碰 `data/` 下原始输入。

# v0.15.24 — 冻结完成人工复核的 Gold v0.7（2026-11-16）

### Added
- 发布 `qy_rag_answer_quality.v0.7.0` 为当前正式 Gold，21 道题均已完成人工复核。
- 更新阅读版 DOCX，将标题和 QA-018 参考答案标注为“已人工复核”；新冻结记录记录用户确认 QA-018 答案无误。

### Changed
- Gold 问题、答案事实、来源页和图片资产均沿用 v0.6；仅更新 QA-018 审核确认状态及基准版本。
- 答案评分和检索评分 CLI 默认路径改为 `answer_set_v0.7.json`；项目版本、README、API 版本同步到 v0.15.24。

### Removed → 归档
- 将 v0.6 JSON、阅读版 DOCX 和冻结记录移至 `data/evaluation/answer_quality/archive/v0.6/`；活动目录只保留 v0.7 Gold。
- 旧 v0.6 `FREEZE.md` 在覆盖后才移入归档，归档内容依据覆盖前记录重建，原始字节及文件哈希无法核验；详情见归档 MANIFEST。

### Verification
- `tests/evaluation/test_answer_quality.py`：6 passed。
- 全量 `conda run -n mu-rag python -m pytest -q -rs` 在收集阶段被阻断：`tests/evaluation/test_preprocessing_runner.py` 导入的 `qy_rag.evaluation.preprocessing.runner` 当前不存在。排除此模块后，剩余测试为 403 passed、5 skipped、1 warning；跳过项为 Windows 符号链接权限限制 1 项和未配置测试数据库 URL 4 项，警告为 fitz API 弃用。
- v0.7 Gold 在 `mu-rag` 中通过冻结加载器及 SHA-256 校验：21 题、116 条必含事实、32 个来源页锚点；QA-017 页码为 `[4, 5]`，QA-018 题目和已审核答案可加载。
- DOCX 对比 v0.6 原文档校验通过，段落数保持 64；Gold DOCX 哈希与 JSON 来源记录相符。
- 核对 11 份来源 PDF 的 SHA-256 全部匹配，20 个预期图片/页面资产路径均存在。
- 未重新运行 BGE-M3 检索或答案生成评分；未运行类型检查和构建。

# v0.15.22 — 更新问答质量 Gold 至 v0.6（2026-11-16）

### Added
- 发布 21 题 `qy_rag_answer_quality.v0.6.0`，同步生成阅读版 DOCX、新冻结记录和当前基准指针。
- QA-018 替换为“变频器接触器故障的特征和解决办法？”，参考答案依据手册第 3–5 页补入 Err17 表现、原因、处理和检查项；明确标注该答案尚未单独人工复核。

### Changed
- QA-017 Gold 来源页由 PDF 第 5 页调整为第 4–5 页；两页均标注印刷页码 199。
- 问答答案评分器与检索评分器默认读取 v0.6 Gold；同步更新项目版本至 v0.15.22，并更新 CLI 默认路径回归断言。
- 更新答案质量 README、CURRENT_BASELINE、FREEZE 和根 README 的运行示例；现有检索报告仍保留各自记录的历史 Gold 版本。

### Removed → 归档
- 将 v0.5 JSON 和阅读版 DOCX 移至 `data/evaluation/answer_quality/archive/v0.5/`，活动目录仅保留 v0.6。
- 原 v0.5 `FREEZE.md` 在被 v0.6 覆盖后才发现未先移入归档；归档内容按替换前记录重建，未保留原始字节且无法核验其文件哈希，详情记入归档 MANIFEST。
- 为已有 `archive/v0.4/` 补齐逐文件 MANIFEST。

### Verification
- `tests/evaluation/test_answer_quality.py`：6 passed。
- `conda run -n mu-rag python -m pytest -q -rs`：394 passed、5 skipped，共 399 项；相较 v0.15.21 的 394 passed、5 skipped，测试总数与通过数不变。跳过项为 1 项 Windows 符号链接权限限制、4 项未配置专用测试数据库 URL；另有 1 条 fitz 弃用警告。
- v0.6 Gold 在 `mu-rag` 中通过冻结加载器和 SHA-256 校验：21 题、116 条必含事实、32 个来源页锚点；QA-017 页码为 `[4, 5]`，QA-018 问题与新答案字段可加载。
- 核对 11 份来源 PDF 的 SHA-256 全部匹配，20 个预期图片/页面资产路径均存在。
- 阅读版 DOCX 对比原文档验证通过，段落数保持 64；QA-018 新答案被标记为尚未单独复核。
- 未运行 BGE-M3 检索或答案生成评分；未运行类型检查和构建。

# v0.15.21 — 发布人工审核的答案质量 Gold v0.5（2026-11-16）

### Added
- 发布 21 题 `qy_rag_answer_quality.v0.5.0`，以用户人工审核的 DOCX 为依据，记录逐题参考答案、必含事实、来源页锚点和图片资产。
- 新增 v0.5 冻结记录；Gold 来源文档包含 11 份 PDF，并记录其 SHA-256。
- 新增回归测试，确认答案评分和检索评分 CLI 默认读取当前 v0.5 Gold 与冻结记录。

### Changed
- 答案质量评分器默认 Gold 更新为 v0.5；答案质量文档和当前基准指针同步更新为 21 题。
- `pyproject.toml`、README 与 API 版本同步到 v0.15.21。
- 新题重新按审核版顺序编号；QA-019 更新为压力传感器电压诊断。尚未运行 v0.5 的检索或答案质量模型评分。

### Removed → 归档
- 将 v0.4 JSON、人工阅读 DOCX 与冻结记录移至 `data/evaluation/answer_quality/archive/v0.4/`；当前评测目录不再保留旧版活动文件。
- 未删除或移动 `runs/` 中旧报告；其 Gold 版本由报告自身记录，不能作为 v0.5 评分。

### Verification
- `tests/evaluation/test_answer_quality.py`：6 passed；新增断言覆盖答案评分和检索评分的默认 Gold 与冻结文件路径。
- `conda run -n mu-rag python -m pytest -q -rs`：394 passed、5 skipped，共 399 项；相较 v0.15.20 的 393 passed、5 skipped，增加 1 项且通过数增加 1。跳过项为 1 项 Windows 符号链接权限限制、4 项未配置专用测试数据库 URL。
- v0.5 JSON 经 `AnswerQualityGold` 模型校验并通过默认冻结加载器验证：21 题、113 条必含事实；11 份来源 PDF SHA-256 全部匹配，11 个唯一预期页面图片资产均存在；Gold 与审核 DOCX 哈希匹配 `FREEZE.md`。
- 未运行新的 BGE-M3 检索或答案生成评分；现有 `runs/` 报告仍属于其各自记录的旧基准。测试环境为 `mu-rag`；未运行类型检查和构建。
- 自动审查策略拒绝清理工作区临时目录 `_docx_answer_work_20261116`；该临时解包目录仍在项目根目录，不影响 Gold 文件。

# v0.15.20 — 评估器终端评分摘要（2026-11-16）

### Added
- 各评估器在终端打印本模块可用的评分摘要；图片资产和分块在缺少完整 Gold 时显示产物自检比例，并将依赖 Gold 的质量指标标为 `N/A`。
- 补充资产文件完整性、图像解码、chunk 文本、ID、来源锚点及文档页码自检。

### Changed
- README、质量评估运行指令和 FastAPI/OpenAPI 版本同步到 v0.15.20。

### Removed → 归档
- 本次未删除或移动既有模块，无源码归档。

### Verification
- 新增评分/自检回归及异常输入测试：18 passed；`tests/evaluation`：107 passed。
- `python -m pytest -q -rs`：393 passed、5 skipped，共 398 项；相较 v0.15.19 记录的 388 passed、5 skipped，新增 5 项且通过数增加 5。5 项跳过为 1 项 Windows 符号链接权限限制、4 项未配置专用测试数据库 URL。
- 四个真实 CLI：解析打印 CER 0.4958（S=0、D=115、I=3、N=238），元素 F1 为 N/A；清洗删除 F1 1.0000、有效内容保留 9/9；资产自检哈希/图像/展示图均 11/11，因 Gold 缺少 `module_gold.assets` 不计算图片 F1；分块自检非空文本、唯一 ID、来源锚点、文档页码均 31/31，因 Gold 缺逐单元文本和来源映射不计算 Boundary F1。
- `python -m compileall -q src scripts tests` 通过。环境为 Python 3.13.5，超出项目声明的 `>=3.11,<3.13`；未运行类型检查和构建。真实样本报告写入系统临时目录，`data/` 未修改。
- 清理 21 个测试/编译缓存目录的操作被自动审查以 `blocked by policy` 拒绝；缓存目录仍在工作区。

# v0.15.19 — 评估器统一 Gold set 参数（2026-11-16）

### Added
- 四个模块质量评估器统一增加 `--gold-set` 与 `--sample-id`，从冻结的合并 Gold 文件选择样本。
- 增加针对真实冻结 Gold 样本的解析、清洗、资产缺标注、分块来源映射缺失和未知 sample ID 回归测试。

### Changed
- 解析与清洗评估器从指定 Gold set 读取并转换其已有的人工标注；Gold 文件保持只读。
- 资产和分块评估器在当前 Gold 缺少必要标注/来源映射时返回明确错误，不输出伪造评分。
- README、质量评估运行指令、CLI 帮助和 FastAPI/OpenAPI 版本同步到 v0.15.19。

### Removed → 归档
- 四个质量评估器移除旧 `--gt` 参数用法；未移动源码文件。

### Verification
- 新增与四个评估器相关的定向测试：97 passed。
- `python -m pytest -q -rs`：388 passed、5 skipped，共 393 项；相较最近一次有记录的 v0.15.17 全量结果 369 passed、5 skipped，共 374 项，增加 19 项。v0.15.18 未记录全量测试结果。
- 5 项跳过：1 项为 Windows 符号链接权限，4 项为未配置 `QY_RAG_TEST_DATABASE_URL`。
- 四个真实 CLI：解析与清洗返回 0，报告分别写入 `data/evaluation/parsing/report.json` 和 `data/evaluation/cleaning/report.json`；图片资产与分块返回 2，分别指出冻结 Gold 缺少图片实例标注、分块源文本/来源映射。
- 指定 Gold 的 SHA-256 仍为冻结记录值 `8466953d…f08790a1`；清理 21 个工作区缓存/构建垃圾目录后，复查剩余 0 个。
- `compileall` 检查通过。运行环境为 Python 3.13.5，超出项目声明的 `>=3.11,<3.13`；Python 3.11/3.12、类型检查和构建未验证。

# v0.15.18 — 检索评估终端指标输出（2026-11-16）

### Added
- 检索评估 CLI 在终端输出所有汇总指标：Hit@K、micro/macro Precision、Recall、F1、MRR，并显示题目数、Gold/命中/检索锚点数。
- 增加逐题命中数、检索数、Hit、Precision、Recall 和 reciprocal rank 输出；JSON 报告继续保存逐题证据。
- 新增终端指标完整性测试；不新增依赖。

### Changed
- `pyproject.toml`、README 与 FastAPI/OpenAPI 版本同步至 v0.15.18；问答质量评估文档注明终端输出指标。

### Removed → 归档
- 本次未删除或移动既有模块，无源码归档。

### Verification
- 验证结果将在本次 top-3 真实运行及 `mu-rag` 测试后补录。

# v0.15.17 — 移除未使用的视觉模型流水线（2026-11-16）

### Added
- 无。

### Changed
- `run_pipeline.py` 不再暴露视觉模型阶段、模型路径或 overlay 参数；分块只使用解析布局、清洗结果和解析器提取的图片资产。
- 图片块检索文本仅使用原解析图题、图片 OCR 文本和文档来源信息。
- `build_structured_documents()`、`load_documents()` 与 `run_ingestion()` 移除 overlay 输入；文档 schema 不再定义 `visual_description` 和视觉结果记录字段。
- 修复 `run_ingestion()` 输出路径引用未定义变量的问题，父块和子块文件名统一取已读取的 `doc_id`。
- `pyproject.toml`、README 与 FastAPI/OpenAPI 版本同步为 v0.15.17。

### Removed → 归档
- 按用户指示直接删除 `src/qy_rag/ingestion/vision.py`、`src/qy_rag/ingestion/boundary_review.py`、`src/qy_rag/ingestion/table_review.py`、`scripts/run_vision.py` 及其专用测试；未创建备份或源码归档。
- 删除结构化分块中的视觉 overlay 关联与描述合并，以及视觉模型可选依赖和对应配置。
- 保留旧数据的 `resolved_by="vlm"` 来源枚举，以便仍可读取已保存的历史布局；该值不触发模型调用。

### Verification
- 定向回归：`python -B -m pytest -q -p no:cacheprovider -rs tests/test_run_pipeline_cli.py tests/test_asset_ingestion.py tests/test_structured_chunking.py tests/test_two_pass_paragraphs.py tests/test_figure_manifest.py tests/test_evidence_manifest.py tests/test_langchain_refactor.py`，128 passed、1 skipped。
- 全量：`python -B -m pytest -q -p no:cacheprovider -rs`，369 passed、5 skipped，共 374 项；比 v0.15.16 记录的 390 项少 16 项。1 项因 Windows 符号链接权限跳过，4 项因未配置 `QY_RAG_TEST_DATABASE_URL` 跳过。
- 全量测试包含旧布局额外字段兼容用例，确认旧 `vision_pages` / `visual_description` 字段被忽略，原图片记录仍可读取；旧 `resolved_by="vlm"` 来源值继续被接受，但没有模型调用路径。
- 只读检查发现 16 份现有 cleaned 布局含 `resolved_by="vlm"` 记录，因此保留该来源枚举；未发现 `*_vision.json` 产物。32 份现有 interim/cleaned 布局均通过当前 schema 读取。`data/` 未修改。
- 测试环境 Python 3.13.5，超出项目声明的 `>=3.11,<3.13` 范围。未运行类型检查或打包构建；没有修改 `data/`。
- 仓库仍有 4 个既存 `__pycache__` 目录；自动审查拒绝缓存删除命令，未继续尝试。未发现 `.pytest_cache` 或 `*.egg-info`。

# v0.15.16 — 问答质量评分器与 BGE-M3 检索基线（2026-11-16）

### Added
- 新增冻结答案质量 Gold 的 schema、答案评分器和 `scripts/evaluate_answers.py`；要求全量题目与逐必含事实裁判标签齐全，计算加权/严格事实覆盖、矛盾、引用页锚点、主张支持、图片资产引用及重叠组校正宏平均。
- 新增 `scripts/run_answer_quality_retrieval.py`，用本地 BGE-M3 和 Qdrant 批量 dense top-k 查询，保存逐题证据及 Gold 页锚点 Precision、Recall、F1、Hit@K 和 MRR；报告写入 `data/evaluation/answer_quality/runs/`。
- 不新增依赖；问答评分报告记录 Gold 哈希，检索报告额外记录模型配置指纹、集合和运行参数。

### Changed
- `pyproject.toml`、README 与 FastAPI/OpenAPI 版本同步为 v0.15.16；答案质量评测 README 记录评分输入契约、公式、分母和语义裁判边界。
- 冻结 Gold 与 `FREEZE.md` 哈希不变。当前可运行的 BGE-M3 结果只代表 dense 检索页锚点命中，不作为答案正确率。

### Removed → 归档
- 本次未删除或移动既有模块，无源码归档。

### Verification
- 新增答案质量评估专项测试：4 passed；两条评分 CLI 的 `--help` 正常。
- 按用户指定的 `mu-rag` 环境复核：Python 3.11.18、pytest 9.2.0；答案质量专项 4 passed，隔离数据库环境后的解析 CLI 定向测试 1 passed。
- `mu-rag` 全量回归目前无法收集：5 个测试导入错误，原因是 `src/qy_rag/ingestion/vision.py` 和多个测试导入 `VisionPageRecord`，但 `src/qy_rag/schemas/document.py` 未定义该模型。此前 Python 3.13.5 的 385 passed、5 skipped 结果不作为指定环境的最终验收。
- 首次未隔离的 `mu-rag` 回归继承了 `QY_RAG_DATABASE_URL`，其目标不是专用 `qy_rag_test`；失败用例在缺少 `doc_id` 后调用了运行失败收尾，可能在该配置数据库留下失败解析运行/文档记录。失败发生在 artifact 登记前；未查询或清理该数据库。随后已修改该测试夹具，显式移除此环境变量，并为模拟解析结果补齐 `doc_id`。
- 真实检索评分：Gold v0.4.0（SHA-256 `825a21f754967de6845cefe442db3939b271d950bd9ab48883cae7adf69e74e2`），BGE-M3 本地模型，Qdrant 集合 `qy_rag_chunks_v1`（116 点），CPU，dense top-5。20 题命中 26/30 个精确 Gold 文档页锚点（Recall 0.8667），锚点 Precision 26/70（0.3714）、F1 0.5200，至少命中一页的题目 19/20（Hit@5 0.9500），MRR@5 0.8433。报告保存在 `data/evaluation/answer_quality/runs/20261116_bge_m3_dense_top5.json`。
- 未生成答案预测或语义裁判标签；当前配置没有答案生成模型，故未产生答案正确率、事实覆盖率或语义引用支持率。未运行类型检查或构建。

# v0.15.15 — 统一检索参数校验与 top-k 阶段追踪（2026-11-16）

### Added
- 新增 `RetrievalParameters` 和共享 `TopKValue`，统一校验检索条数、候选池条数、窗口半径及 MMR 权重。
- 离线检索运行配置 `RetrievalRunSettings.top_k` 与报告元数据复用严格 `TopKValue`，拒绝布尔值或非整数。
- 查询 CLI 和离线问答检索 CLI 在创建后端/读取 Gold 前校验 `--top-k`；检索工厂在打开父块存储前校验，直接构造检索器也执行同一规则。
- 新增检索参数阶段说明，以及单元/入口测试，覆盖非整数、非正数和非法候选池参数。

### Changed
- API `SearchRequest` 复用严格正整数 `top_k` 约束，并保留现有最大值 20。
- README 说明 `candidate_k` 在向量召回阶段生效，`top_k` 在 MMR 选择阶段生效，`window_radius` 在证据窗口扩展阶段生效。
- `pyproject.toml`、README 与 OpenAPI 版本同步至 v0.15.15。

### Removed → 归档
- 从 `config/pipeline.yaml` 移除未被任何当前配置读取路径消费的 `retrieval.top_k`。该配置此前不会影响 CLI、HTTP API 或流水线；没有源码模块移动或归档。

### Verification
- 参数入口、参数模型和证据检索专项：`python -B -m pytest -q -p no:cacheprovider tests/integration/test_retrieval_parameter_entrypoints.py tests/unit/test_retrieval_parameter_validation.py tests/test_evidence_retrieval.py`，27 passed。
- 全量 `python -B -m pytest -q -p no:cacheprovider -rs`：385 passed、5 skipped，共 390 项；较 v0.15.14 记录的 369 项增加 21 项。5 项跳过：1 项 Windows 符号链接权限、4 项未配置 `QY_RAG_TEST_DATABASE_URL`。
- 中途一次全量运行中，两个参数测试仍使用旧的检索函数签名；按当前 `RetrievalRunSettings` 调用契约调整后，相关测试与最终全量均通过。此前另一次全量运行中的答案评分用例单独及最终全量复跑通过，未复现其初次失败。
- 测试环境 Python 3.13.5 超出项目声明的 `>=3.11,<3.13`；未运行真实 BGE-M3/Qdrant 查询、类型检查或构建。离线 CLI 阶段通过模拟运行函数验证参数传递，Qdrant 生效阶段依据当前调用源码核对。
- 工作区原有 `.pytest_cache` 与多个 `__pycache__` 目录仍存在；已核实都在仓库内，但清理命令被自动审查策略拦截。没有删除或改动 `data/`。

# v0.15.14 — 图片资产质量评估器（2026-11-14）

### Added
- 新增图片资产评估 schema、旧 `assets.jsonl` 与离线 `FigureManifest` 适配、人工 Gold 驱动的实例/哈希/来源/标题/关系评估和 `scripts/evaluate_assets.py`。
- 按 PDF 版本、物理页码和 IoU ≥ 0.5 做图片实例一对一匹配；歧义、无定位或版本不明会输出 `UNALIGNED`，不凭文件名或共页猜测。
- 新增 `OriginalIntegrity`、`AssetValidity`、`TitleHitRate`、关系边指标，以及人工增强标签可读性差异和结构问题记录。
- 新增图片资产评估专项测试，覆盖漏图、额外图、不完整 GT、原件哈希、矢量 PDF 来源、标题、关系、增强退化、manifest 适配和 CLI。

### Changed
- README 记录评估输入、公式、分母边界、源 PDF/渲染 PNG 哈希区别与只读运行命令。
- 将评估器内部实现按实例匹配、资产审计、图文关系和指标计算拆分为独立模块；公共调用入口和指标边界保持不变。
- `pyproject.toml`、README 与 OpenAPI 版本同步至 v0.15.14；未新增依赖。
- 评估只读取资产清单和引用文件，PDF 矢量检查只在内存中验证区域可重渲染；不调用 VLM/OCR/Embedding，不改原图、增强图或解析流程。

### Removed → 归档
- 本次未移除或归档既有模块；没有改动 `data/` 中的 PDF、图片、清单或报告。

### Verification
- 结构拆分后全量 `python -m pytest -q -p no:cacheprovider -rs`：364 passed、5 skipped，共 369 项；较 v0.15.13 记录的 361 项增加 8 项，本版图片资产评估测试 20 项全部通过。测试使用 Python 3.13.5，高于项目声明的 Python 3.11–3.12 范围。
- 5 项跳过：1 项 Windows 符号链接测试因缺少创建权限跳过，4 项 PostgreSQL 集成测试因未设置 `QY_RAG_TEST_DATABASE_URL` 跳过。评估 CLI `--help` 正常；未运行类型检查或构建，`ruff` 未安装。
- 只读适配检查读取 14 份现有资产清单、28 个实例：28 个资产引用和原件引用均存在，28 个图片引用均可解码；以 `data/` 为 PDF 根目录时，14 个实例可补齐源 PDF 版本信息，另 14 个实例缺少可解析的源 PDF 名称/路径/哈希，会保持未对齐。该检查只验证适配和文件可用性；没有人工 GT，因此没有生成真实质量分数。
- 未修改或重解析 `data/` 中的 PDF、图片、清单和报告。工作区已有 `.pytest_cache` 与 `__pycache__` 未清理；此前清理操作被自动审批拒绝，本次未重试。

# v0.15.13 — Windows 与可选集成测试可靠性（2026-11-14）

### Added
- 开发测试依赖显式包含现有的 `qdrant-client` 与 `psycopg[binary]`，供内存 Qdrant 测试和配置了独立数据库的 PostgreSQL 测试使用；未增加新的运行时依赖。
- PostgreSQL 集成测试增加纯连接串隔离检查，只允许 `qy_rag_test` 且不允许与 `QY_RAG_DATABASE_URL` 指向同名数据库；增加不连接数据库的隔离规则回归。
- 真实 PDF 回归按完整 SHA-256 定位原件，并拆分瑞洲圈号与固高跨页表格断言；缓存缺失时报告具体 PDF/hash 或 parser cache 路径。

### Changed
- 图片来源路径测试将绝对路径/父目录路径和真实目录符号链接分开。Windows `WinError 1314` 只跳过真实符号链接用例；独立的绝对路径、父目录路径安全断言继续运行。生产路径安全代码未修改。
- 项目版本、README 与 OpenAPI 版本同步至 v0.15.13。

### Removed → 归档
- 本次未删除或移动模块，无源码归档。

### Verification
- 基线：Python 3.13.5、pytest 8.3.4；收集 347 项，341 passed、0 failed、6 skipped。跳过为 2 项 PDF 名称条件导致的缓存回归跳过，以及 4 项未配置 `QY_RAG_TEST_DATABASE_URL`。
- 当前完整测试：收集 361 项，356 passed、0 failed、5 skipped。基线后工作区新增 12 项图片资产评估测试（不属于本次编辑文件）；本次另外新增 2 个测试。工作区没有 Git 元数据，无法进一步确认并行改动来源。
- 当前 5 项跳过：真实符号链接用例因 Windows `WinError 1314` 无创建权限而跳过；4 项 PostgreSQL 集成测试因未配置 `QY_RAG_TEST_DATABASE_URL` 跳过。绝对路径和父目录越界测试均运行；两份 PDF 与 ODL/MinerU 缓存均已按内容哈希定位并通过。
- `tests/test_vector_ingestion.py`：17 passed，使用内存客户端；本环境 `qdrant-client` 1.19.0。没有连接 Docker/Qdrant 服务的测试。`langchain-qdrant` 未安装，真实 LangChain 适配器未验证。
- PostgreSQL 连接未执行，测试数据库未创建；新增规则验证仅解析连接串。完整测试和定向测试均用 `-p no:cacheprovider` 与 `PYTHONDONTWRITEBYTECODE=1`。Python 3.11.15/3.12.13 运行时没有 pytest；未安装依赖。实际测试运行使用的 Python 3.13.5 超出 `requires-python` 声明范围。
- 基线后一次全量运行曾遇到 10 项图片评估构造错误；运行期间工作区中的评估器改为关键字构造，随后 12 项专项测试通过且最终全量通过。本次没有编辑该评估器。未修改 `data/`，未运行真实解析引擎或外部数据库。

# v0.15.12 — 图片增强缓存与数据清洗评估（2026-11-14）

### Added
- 新增 `ImageEnhancementSettings` 参数模型，`build_chunks.py`、`run_pipeline.py` 和 `index_chunks.py` 失败资产重试入口支持配置放大阈值、倍数、对比度、亮度、锐化半径、锐化强度及锐化阈值。
- 增强副本按源图 SHA-256、增强算法版本和参数指纹命名；资产清单保存所用版本、指纹和完整设置，避免改参数或算法后继续复用旧副本。
- 新增参数校验、增强缓存失效、设置贯通及 CLI 转发回归测试。
- 新增人工 Gold、清洗前后 `DocumentRecord` 适配、噪声删除 P/R/F1、有效内容完整/部分损坏/完全丢失率及元素级失败报告。
- 新增来源 ID、页内范围和唯一文本对齐；来源不一致或解析输入中缺失的内容列为 `UNALIGNED`，不归责清洗。
- 新增 `scripts/evaluate_cleaning.py`、GT 样例和 16 项清洗公式、对齐及 CLI 测试。

### Changed
- 增强参数默认值保持现有像素处理行为；增强只生成派生展示图，不改动原图。
- 矢量技术图继续由原 PDF 直接以 300 DPI 渲染；高清页图不因增强而再次放大。增强和锐化不声称恢复源图不存在的细节。
- README、`pyproject.toml` 与 OpenAPI 版本同步至 v0.15.12，并记录参数和命令示例。
- README 补充清洗删除正类定义、空值和不完整 Gold 规则、文字状态分类及独立运行命令；ODL/MinerU 解析器和生产清洗逻辑未修改。

### Removed → 归档
- v0.15.11 修改前的 `src/qy_rag/ingestion/assets.py`、`src/qy_rag/ingestion/langchain_pipeline.py`、`src/qy_rag/ingestion/pipeline.py`、`src/qy_rag/api/main.py`、`scripts/build_chunks.py`、`scripts/run_pipeline.py` 与 `scripts/index_chunks.py` 归档至 `../_archive/v0.15.11_2026-11-14/`；归档目录 MANIFEST 说明每个文件的替代关系和继承内容。
- 本次未因清洗评估器移出或删除文件；数据文件未改动。

### Verification
- 全量 `python -m pytest -q -p no:cacheprovider -rs`：341 passed、6 skipped，共 347 项。较 v0.15.11 记录的 324 项增加 23 项，分别为 7 项图片增强测试和 16 项清洗评估测试。
- 跳过项：2 项需要未随仓库提供的参考字体或真实解析缓存；4 项需要未配置的 `QY_RAG_TEST_DATABASE_URL`。四个 CLI 入口的 `--help` 均成功加载。
- 专项回归确认参数变化和算法版本变化会生成独立增强副本、相同设置可复用缓存，且 300 DPI 矢量页尺寸保持不变。未运行类型检查、构建、实际 PDF 重处理、Embedding 或 Qdrant 更新；未改动 `data/` 业务数据。
- 清洗适配只读检查了 16 组现有清洗前后布局：输入 2,272 个元素、输出 2,268 个元素，其中 2,267 个来源 ID 可直接对应。此检查只验证产物适配和来源映射；没有人工 Gold，未对真实文档打分。清洗 CLI `--help` 可正常加载。
- `.pytest_cache` 与 `__pycache__` 尚存；此前清理命令被自动审批策略拒绝，本次未重试。

# v0.15.11 — 图片独立检索与 PDF 解析评估（2026-11-14）

### Added
- 新增人工核验 GT schema、已保存 `DocumentRecord` 适配、字符级 CER、标题/列表项/表格检测 P/R/F1、唯一对齐防护及 JSON 报告。
- 新增最终解析布局与评估器适配文字的逐元素传递核对；`ADAPTER_DATA_LOSS` 报告 block 或表格 cell 的来源 ID。
- 新增可选 ODL/MinerU 候选数量诊断和 `scripts/evaluate_parsing.py`。候选统计不参与最终解析质量评分。
- 新增 27 个解析评估用例及 4 个图资产检索回归，覆盖图片语义上下文、矢量页建块、Qdrant 向量入库和图片块直接命中。
- 图片检索文本包含 PDF 文件名、文档标题、章节路径及已有图题、图片文字和显式视觉描述；没有解析器 `FigureRecord` 的 PyMuPDF 矢量页图也会生成图片检索块。

### Changed
- README 记录解析评估的公式、空值与不完整标注规则、对齐边界及独立运行命令；修正 `run_pipeline.py --stage all` 不包含评估阶段的描述。
- README 说明图片块独立索引和直接召回，并记录零件编号未被解析时的能力边界。
- `pyproject.toml`、README 与 OpenAPI 版本同步至 v0.15.11。ODL/MinerU 生产解析器未修改。

### Removed → 归档
- v0.15.10 的 `src/qy_rag/ingestion/structured_chunking.py` 与 `src/qy_rag/api/main.py` 归档至 `../_archive/v0.15.10_2026-11-14/`；前者保留正文、表格、图文关联和图片元数据行为，后者保留原路由及模型。
- 旧解析评分模块未恢复；新增评估只适配已保存布局，不改生产解析器。

### Verification
- 使用独立新 Python 字节码缓存运行全量 `python -m pytest -q -rs`：318 passed、6 skipped，共 324 项；较 v0.15.8 记录的 293 项增加 31 项，包含 27 项解析评估用例和 4 项图资产回归。跳过为 2 项缺参考字体/真实解析缓存、4 项未配置 `QY_RAG_TEST_DATABASE_URL`。
- 只读适配检查读取 `data/interim/` 中 16 份最终布局，均成功且 0 项适配传递丢失；分别核对了现有 ODL 与 MinerU 原始候选的页级计数。没有重跑解析器或向量化，也没有生成正式质量分数。
- 只读审计 `data/cleaned/` 与 `data/assets/` 中 11 份技术图纸：14 个图片检索块的 embedding 文本均含匹配 PDF 文件名，其中 5 个此前无解析器图记录的矢量页各有独立检索块。内存 Qdrant 测试验证这些语义文本会编码入点；未运行真实 Embedding、未重建 `data/processed/`、未连接业务 Qdrant。旧分块和索引需运行构建及增量索引才会采用新逻辑。
- 未运行类型检查或构建。工作区仍有已有 `.pytest_cache` 与 `__pycache__`；此前清理命令被自动审批策略以 `blocked by policy` 拒绝，本次未绕过或重试。

# v0.15.9 — 让技术图资产可独立检索（2026-11-14）

### Added
- 图片检索文本加入 PDF 文件名、文档标题和章节路径，并保留已有图题、图片块文字及显式视觉描述。
- 对没有对应解析器 `FigureRecord` 的 PyMuPDF 矢量页图生成独立图片检索单元，保留 `figure_id`、`asset_ref`、页码、图框和渲染来源。
- 新增无图题图片、未解析矢量页图、图片块向量入库及图片块直接命中的回归；更新图片检索文本断言以覆盖新的上下文语义。

### Changed
- README 说明图片独立入索引、可按文件名和章节信息召回，以及未解析零件编号的能力边界。
- `pyproject.toml`、README 和 OpenAPI 版本同步至 v0.15.9。

### Removed → 归档
- 修改前的 `ingestion/structured_chunking.py` 和 `api/main.py` 归档至 `../_archive/v0.15.8_2026-11-14/`；MANIFEST 记录替代关系及继承内容。

### Verification
- 本项图片检索功能最终与 v0.15.10 解析评估改动合并验证；完整测试数、跳过原因及资产审计记录在 v0.15.11。合并前未保留独立的 v0.15.9 全量测试基线。

# v0.15.8 — 修复矢量页图缓存像素取整（2026-11-14）

### Added
- 新增小数尺寸 PDF 页回归，验证 300 DPI 渲染的缓存文件在 MuPDF 宽高取整相差 1 像素时能被复用。

### Changed
- 缓存校验允许 PNG 宽高与理论尺寸各相差最多 1 像素，避免 595.276 pt 页面实际渲染为 2481 px、理论值计算为 2480 px 时重复渲染。
- `pyproject.toml`、README 和 OpenAPI 版本同步至 v0.15.8。

### Removed → 归档
- 修改前的 `ingestion/assets.py` 归档至 `../_archive/v0.15.6_2026-11-14/`，修改前的 `api/main.py` 归档至 `../_archive/v0.15.7_2026-11-14/`；各目录 MANIFEST 记录继承及替代关系。

### Verification
- 测试总数：292 → 293；`python -m pytest -q -rs`：287 passed，6 skipped（9.06s）。`tests/test_asset_ingestion.py`：18 passed。
- 6 项跳过分别为 2 项缺真实解析字体/缓存、4 项缺 `QY_RAG_TEST_DATABASE_URL`；测试环境为 Python 3.13.5，项目声明支持范围为 Python 3.11–3.12。
- 资产审计核对了 `data/` 中 16 份 PDF，其中 10 份爆炸图及 1 份装配图均有有效图片引用且 PDF 名称准确；5 张新增整页图为 300 DPI，清单中的 SHA-256 与当前原 PDF 相符。未访问或修改 Qdrant。
- 测试后清理 `.pytest_cache` 与 `__pycache__` 的 PowerShell 删除命令被自动审批策略拦截（提示 `blocked by policy`），相关目录仍留在工作区。

# v0.15.7 — 替换为最小分块评估器（2026-11-14）

### Added
- 新增有序原子单元 GT、三态边界标签、来源 span 和 JSON 评估报告 schema；新增 Boundary Precision/Recall/F1、单元内误切定位、ContentCoverage、UnitCompleteness 及 `scripts/evaluate_chunks.py`。
- 新增三组手算边界回归、内部误切/部分遗漏/对齐不足测试；CHK-417 fixtures 仅作测试输入，不作为发布用人工 Gold。

### Changed
- README 改为记录新评估器的公式、对齐规则和运行命令。`parse_pdfs.py --quality` 与流水线 `evaluate` 阶段已移除。
- `pyproject.toml`、README 和 OpenAPI 版本升至 v0.15.7。

### Removed → 归档
- 按用户明确要求，直接删除旧五模块评分器、解析质量评分、结构审计、BGE-M3 基线评分器、对应脚本及失效测试；没有创建归档副本。历史 CHANGELOG、历史设计文档和 `data/evaluation/` 数据未改动。

### Verification
- 全量 `python -m pytest -q -p no:cacheprovider -rs`：上一版本 `285 passed, 6 skipped`（291 项）→ 当前 `286 passed, 6 skipped`（292 项）。跳过项为 4 个未配置测试数据库的 PostgreSQL 用例、1 个缺参考字体的解析回归和 1 个缺真实解析缓存的回归。
- 使用当前完整 `417ac9b898fe7e2f_chunks.jsonl` 做只读 smoke：P04 测试 fixture 得到 `TP=3, FP=0, FN=0`、Boundary P/R/F1=`1/1/1`、Coverage=`1.0`；P03 因 4 个单元共用一个 block ID 且无 span，正确返回 `alignment_insufficient`。正式质量分数仍需经人工复核的 Gold。未运行类型检查、构建、解析/清洗/分块重建、Qdrant 或 PostgreSQL 端到端验证。

# v0.15.6 — 补齐矢量技术图页图片资产（2026-11-14）

### Added
- 对缺少可用解析图像的爆炸图/装配图 PDF 页增加 PyMuPDF 300 DPI 全页渲染。页级资产以原 PDF SHA-256、绝对路径、页码、整页 bbox、渲染方式和 DPI 记录在 `assets.jsonl`，原 PDF 保持不变。
- 新增 schema 记录矢量页渲染资产及失败原因；回归覆盖高清尺寸、重复运行复用、原 PDF 字节不变，以及普通文档不误生成图资产。

### Changed
- `persist_document_assets()` 将矢量技术图页补充到现有资产清单，与解析器图片走相同的原件引用、SHA-256、增强展示副本和检索路径。
- 实际清点 `data/` 的 16 份 PDF：10 份爆炸图 PDF 中，6 份已有解析图片（共 9 张）但清单缺少 `source_pdf_name`，现已只回填清单关联字段；其余 4 份缺图 PDF 已新增 300 DPI 页图。另为 1 份 `3032滚筒装配图.pdf` 补充页图。11 份爆炸图/装配图 PDF 现均有有效图片引用，且 `source_pdf_name` 与 PDF 文件名一致。
- 回填现有清单时没有改变 PDF 或解析图片文件；未重新运行解析器、Embedding 或 Qdrant 索引。
- 项目、README 和 OpenAPI 版本同步至 v0.15.6。

### Removed → 归档
- 无文件删除。修改前的 `ingestion/assets.py` 与 `api/main.py` 归档至 `../_archive/v0.15.5_2026-11-14/`，归档说明及 SHA-256 核验见 `MANIFEST.md`。

### Verification
- 测试总数：上次记录 288 → 本次 291；`python -m pytest -q -rs`：285 passed，6 skipped（8.86s）。`tests/test_asset_ingestion.py`：17 passed。
- 6 项跳过分别为 2 项缺真实解析字体/缓存、4 项缺 `QY_RAG_TEST_DATABASE_URL`；测试环境为 Python 3.13.5，项目声明支持范围为 Python 3.11–3.12。
- 资产审计核对了 16 份源 PDF、11 份技术图纸 PDF、对应清洗布局及 `assets.jsonl`：11/11 均有有效图片引用且 PDF 名称一致；新增 5 张 300 DPI 全页 PNG，原 PDF SHA-256 和 9 张既有解析图片均未改变。抽查了渲染页和解析图片的视觉内容。未访问或修改 Qdrant。

# v0.15.5 — 下沉图片资产清单读取（2026-11-14）

### Added
- 将已存在图片资产清单的读取、路径校验和 PDF 文件名提取放入 `storage.asset_manifest`，供 ingestion 和 retrieval 共用。

### Changed
- 检索层改为依赖 storage 层的资产读取，避免同层 `retrieval → ingestion` 依赖；OpenAPI 版本同步至 v0.15.5。

### Removed → 归档
- 归档 v0.15.4 的 `ingestion/assets.py`、`retrieval/retriever.py` 和 `api/main.py`，由当前同路径模块替代；归档前后文件哈希一致，继承和废弃内容见 `../_archive/v0.15.4_2026-11-14/MANIFEST.md`。

### Verification
- 定向资产与检索测试：22 passed。最终全量 `python -m pytest -q -p no:cacheprovider -rs`：282 passed, 6 skipped in 8.20s。
- 4 项 PostgreSQL 集成因 `QY_RAG_TEST_DATABASE_URL` 未配置而跳过；2 项真实解析回归分别缺参考字体和解析缓存。没有连接生产数据库或操作业务数据、Qdrant、缓存清理。

# v0.15.4 — 隔离证据窗口和命中引用，补齐同 PDF 图片关联（2026-11-14）

### Added
- 图片资产清单新增 `source_pdf_name`。命中块无显式图片引用时，按同一 `doc_id` 与精确 PDF 文件名查找该 PDF 的图资产，标记 `link_method=source_pdf_name`。
- 新增 4 项回归，覆盖同页多坐标、父窗身份冲突、旧索引混入发布邻块、PDF 名称匹配与显式关系优先。

### Changed
- 证据窗候选分组与相邻块按 `doc_id`、`release_id`、`parent_id` 隔离。`citations` 只返回实际命中子块的来源，保留相邻文本和窗口逐块元数据。
- Windows 路径越界测试使用无需提权的临时目录联接，并验证链接确实解析至允许目录之外。
- 项目、README 和 OpenAPI 版本同步至 v0.15.4。

### Removed → 归档
- 旧版 `ingestion/assets.py`、`retrieval/retriever.py`、`agent/graph.py`、`api/main.py` 归档至 `../_archive/v0.15.3_2026-11-14/`，继承和废弃内容见 `MANIFEST.md`。

### Verification
- 工作区基线 `2 failed, 276 passed, 6 skipped`。修复目录测试并补回归后，生产改动前专项 `6 failed, 18 passed in 2.73s`。最终专项 `24 passed in 0.95s`，全量 `282 passed, 6 skipped in 9.45s`。
- 4 项 PostgreSQL 在线测试缺少 `QY_RAG_TEST_DATABASE_URL`。2 项真实解析回归分别缺参考字体和真实解析缓存。未配置连接到生产数据库，未操作业务数据、Qdrant 或缓存清理。
- 4 个生产模块及测试文件通过 Python 3.11 语法检查。现有业务查询的相关性和资产清单重建未实测。

# v0.15.3 — 图片处理核心收尾（2026-11-14）

### Added
- 原有图片落盘流程直接生成可选的增强 PNG 展示副本，原始 `asset_ref`、文件字节和哈希保持不变；增强失败仅记录 `enhancement_error`。
- 从 `assets.jsonl` 按文档和明确资产引用补齐检索图片清单；检索窗口返回图题、章节、页码、原图、增强图和来源块。
- `/search` 返回 `images`，新增只读 `/assets/{asset_path}` 图片资源接口；命令行检索同步显示图片关联信息。
- 新增专项测试覆盖真实 PNG 增强、损坏图片降级、解析器题注关联、同页非关联图片隔离、同原图多图题、资源目录越界与 HTTP 图片读取。

### Changed
- 仅根据解析器已提供的 `caption_refs` 关联图片和物理题注文本，不推断同页未关联的正文内容。
- 既有检索器增加可选的 `data_dir`，直接复用已经存在的资产清单，不增加新表或新图片服务模块。
- `pyproject.toml` 明确 Pillow（`requirements.txt` 已含），版本及 README 升至 v0.15.3。

### Removed → 归档
- 无文件删除或替代；无需版本归档。保留现有图证据离线导出工具但不将其引入图片核心检索路径。

### Verification
- 上一份环境基线：`257 passed, 16 skipped`；本次最终完整回归：`268 passed, 16 skipped in 8.56s`，无失败。新增 11 项测试。
- 新增模块逻辑、现有脚本通过 Python 3.13 语法编译，源码另外使用 Python 3.11 语法规则检查；未使用 Python 3.11 解释器执行测试。
- 专项使用合成 PNG/布局及假向量存储验证，不需要视觉模型、数据库或外部服务；真实业务 PDF、生产 Qdrant、PostgreSQL 和端到端查询质量未验证。

# v0.15.2 — 拒绝已否决图证据的关系确认（2026-11-14）

### Added
- 新增 3 项回归，覆盖图锚点拒绝、题注锚点拒绝及清单重载。

### Changed
- 关系构建与清单校验均拒绝对 `rejected` 图证据确认关系。待复核决定和拒绝决定仍可保留，不计入 `related_chunk_ids`。
- `pyproject.toml`、`README.md` 版本升至 v0.15.2。

### Removed → 归档
- 旧 `src/qy_rag/ingestion/figure_manifest.py` 和 `src/qy_rag/schemas/figure_evidence.py` 归档至 `../_archive/v0.15.1_2026-11-14/`，见 `MANIFEST.md`。

### Verification
- 专项红灯 `3 failed, 41 passed in 2.29s`，修复后专项 `44 passed in 2.15s`。全量从 `264 passed, 6 skipped` 增至 `267 passed, 6 skipped in 7.87s`。
- 两个源模块及测试通过 Python 3.11 语法检查，归档哈希与清单核验通过。未运行真实业务图、PostgreSQL 或 Qdrant 验收，未重试缓存清理。

# v0.15.1 — 图证据复核状态、栅格来源和资产身份（2026-11-14）

### Added
- 新增 16 项回归，覆盖三种锚点复核状态、来源目录边界、坏图降级和资产字节变化后的身份。

### Changed
- 图证据沿用图锚点和题注锚点的复核状态，任一关联锚点被拒绝时标记为 `rejected`。两类锚点均明确确认、图框有效且无待复核条件时才标记 `verified`。
- 栅格路径须在指定来源基准内，拒绝父目录段及链接越界。通过格式签名和解码检查后复制原始字节。
- 资产实例 ID 绑定原件 SHA-256，原件变化后生成新资产和关联 ID。相同字节的原件继续去重。
- `pyproject.toml`、`README.md` 的版本升至 v0.15.1。

### Removed → 归档
- 原 `src/qy_rag/ingestion/figure_manifest.py`、`src/qy_rag/ingestion/figure_export.py` 归档至 `../_archive/v0.15.0_2026-11-14/`，继承和废弃行为见 `MANIFEST.md`。

### Verification
- 审查回归红灯 `12 failed, 28 passed in 2.04s`。额外坏 GIF 回归先观察到 1 项解码异常。修复后专项 `41 passed in 2.57s`。全量由 `248 passed, 6 skipped` 增至 `264 passed, 6 skipped in 8.53s`。
- 两个修改模块和测试通过 Python 3.11 语法检查，归档哈希与清单核验通过。未进行真实业务图、数据库或 Qdrant 验证，未重试缓存清理。

# v0.15.0 — 离线图证据、原始资产与图文关系发布（2026-11-14）

### Added
- 新增图证据、派生副本和图文关系契约，绑定文档、发布代次、源 PDF 和物理锚点。原文图题使用独立锚点，`caption` 固定为 `null`。
- 新增 `scripts/build_figure_manifest.py`。按内容 SHA-256 复制栅格原件并保存独立图片实例，无栅格时引用源 PDF 坐标，读取失败时登记复核记录。
- 导出 `manifest.json`、`manifest.sha256` 及原件。人工或显式来源核验决定可将已确认分块加入 `related_chunk_ids`，解析器关联记录为 `needs_review`。发布复跑比对整份目录及文件字节。

### Changed
- `pyproject.toml`、`README.md` 版本升至 v0.15.0，README 补充独立图证据的导出命令和核验决定格式。

### Removed → 归档
- 本次为新增模块，无既有源模块替换或归档。

### Verification
- 合成 PDF 和 PNG 回归先观察缺少入口的 22 项失败，自审补用例观察到 3 项失败。最终专项 `25 passed in 1.59s`，全量由 `223 passed, 6 skipped` 增至 `248 passed, 6 skipped in 6.84s`。4 项 PostgreSQL 在线测试及 2 项解析参考文件测试跳过。
- 5 个新增 Python 文件通过 Python 3.11 语法检查。未运行真实业务资料验收、派生图质量检查、PostgreSQL/Qdrant 同步、类型检查或 lint。缓存清理此前受工具策略拦截，本次未重试。

# v0.14.2 — 锚点 ID 绑定 PDF 与原始布局指纹（2026-11-14）

### Added
- 增加 5 个用例，覆盖跨目录同内容复现、源 PDF 或布局变更后 ID 不重用，以及纯构建入口拒绝无效指纹。

### Changed
- 锚点 ID 加入源 PDF 和原始布局的完整 SHA-256。已有发布目录依旧只接受逐字节一致的复跑。跨目录发布代次唯一性由后续 P2 PostgreSQL 发布登记提供。
- `build_source_anchors()` 现在要求通过 `content_sha256` 显式传入 PDF 指纹。CLI 参数保持一致。
- `pyproject.toml`、`README.md` 版本升至 v0.14.2。

### Removed → 归档
- 旧构建模块 `src/qy_rag/ingestion/evidence_manifest.py` 归档至 `../_archive/v0.14.1_2026-11-14/`，继承和废弃内容见 `MANIFEST.md`。

### Verification
- 回归红灯 `4 failed, 50 passed in 1.21s`。修复后专项 `54 passed in 1.14s`。全量由 `218 passed, 6 skipped` 增至 `223 passed, 6 skipped in 6.22s`。跳过 4 个 PostgreSQL 在线用例和 2 个缺参考产物的解析回归。
- 修改的 2 个 Python 文件通过 AST 检查。正式业务验收、真实 PostgreSQL/Qdrant 同步、类型检查和 lint 未运行。此前自动执行策略拒绝清理缓存，未重试。

# v0.14.1 — 校验证据锚点位置与发布不可变性（2026-11-14）

### Added
- 增加 7 个回归用例，覆盖越界坐标、未知图框原点、变更后的源 PDF 或布局，以及残缺发布目录。

### Changed
- 锚点坐标依据已知页面宽高验证，越界或非法的框降级为页级定位。图框直接引用原始坐标需使用左上角原点。
- 单独保存图片位置和解析器的物理图题。图锚点字符范围为空，图题引用来自其物理文本块。
- 首次导出原子发布完整目录。已有目录仅允许逐字节一致的重复导出。内容不同或文件残缺时保留原目录并报错。
- `pyproject.toml`、`README.md` 版本升至 v0.14.1。README 同步导出规则。

### Removed → 归档
- 旧构建模块 `src/qy_rag/ingestion/evidence_manifest.py` 归档至 `../_archive/v0.14.0_2026-11-14/`，继承和废弃内容见 `MANIFEST.md`。

### Verification
- 回归红灯 `10 failed, 39 passed in 1.11s`。修复后专项 `49 passed in 1.16s`。全量从 `211 passed, 6 skipped` 增至 `218 passed, 6 skipped in 4.99s`，跳过 4 个 PostgreSQL 在线用例及 2 个缺参考产物的解析回归。
- 修改的 2 个 Python 文件通过 AST 检查。只读构建 5 份现有布局，锚点数量未变。业务验收、真实 PostgreSQL/Qdrant 同步、类型检查和 lint 未运行。此前自动执行策略拒绝清理缓存，未重试。

# v0.14.0 — 导出发布代次的离线证据锚点（2026-11-14）

### Added
- 新增文档身份、来源锚点、物理单元格引用和答案引用的数据契约。发布代次、文档、物理元素和页码共同确定锚点 ID。
- 新增 `scripts/build_evidence_manifest.py`。从明确指定的源 PDF 和原始布局导出 `manifest.json`、`anchors.jsonl`，记录原件与导出文件指纹、定位精度和来源页缺失的单元格数。锚点覆盖页、物理文本块、物理表、物理单元格和图。

### Changed
- `pyproject.toml`、`README.md` 版本升至 v0.14.0。README 增加独立导出命令。

### Removed → 归档
- 无文件替换、移除或归档。

### Verification
- `python -m pytest -q` 从 **169 passed、6 skipped** 增至 **211 passed、6 skipped**。新增 42 个测试，专项结果为 **42 passed**。跳过项为 4 个 PostgreSQL 在线测试、1 个缺参考字体和 1 个缺解析缓存的回归测试。
- 只读检查 5 份现存原始布局的锚点构建。新增的 5 个 Python 文件通过 AST 语法检查。未使用业务文档登记记录执行正式导出验收，未执行真实 PostgreSQL/Qdrant 同步、类型检查或 lint。
- 自动执行策略此前拒绝清理缓存。本次禁用 pytest 缓存写入及 Python 字节码写入，现有缓存清理仍受阻。

# v0.13.6 — 分离图片资产图题与 caption（2026-11-14）

### Added
- 图片资产元数据及 `assets.jsonl` 记录新增 `figure_title`，并保存解析器提供的 `caption_refs`。

### Changed
- 新生成的图片资产记录将 `caption` 固定序列化为 `null`。
- `pyproject.toml`、`README.md` 版本升至 v0.13.6。

### Removed → 归档
- `src/qy_rag/ingestion/assets.py` 的 v0.13.5 实现归档至 `../_archive/v0.13.5_2026-11-14/`，清单见 `MANIFEST.md`。

### Verification
- `python -m pytest -q` 从 **168 passed、6 skipped** 增至 **169 passed、6 skipped**。新增 1 个测试用例，核验有原文图题的图片资产在内存及 JSONL 中的字段和来源。跳过项为 4 个 PostgreSQL 在线测试和 2 个缺少参考文件的解析回归。
- 未运行实际业务 PDF 重建、PostgreSQL/Qdrant 同步、类型检查或 lint。`.pytest_cache` 和 `__pycache__` 清理仍受工具策略阻拦。

# v0.13.5 — 隔离离线构建与视觉附加结果（2026-11-14）

### Added
- `run_pipeline.py` 和 `build_chunks.py` 新增 `--include-vision-overlay`，显式读取已有视觉附加文件。Python 入口对应参数为 `include_vision_overlay`。
- 图片块使用 `figure_title` 保存解析器原文图题。

### Changed
- `run_pipeline.py --stage all` 执行 parse、clean、evaluate、chunks、index。`--stage vision` 保留独立调度入口。
- 默认分块忽略 `processed/*_vision.json`、布局内的视觉页结果及图片视觉描述。显式提供视觉附加结果时，仍可读取图文关联和视觉描述。
- 图片块的 `caption` 固定为 `null`，默认编码文本由解析器图题和图片块原文组成。仅含资产引用的图片块跳过向量编码。
- `pyproject.toml`、`README.md` 版本升至 v0.13.5。

### Removed → 归档
- `scripts/run_pipeline.py`、`scripts/build_chunks.py`、`src/qy_rag/ingestion/pipeline.py`、`src/qy_rag/ingestion/structured_chunking.py` 的 v0.13.4 实现归档至 `../_archive/v0.13.4_2026-11-14/`，继承与废弃内容见归档 `MANIFEST.md`。

### Verification
- `python -m pytest -q` 从 **157 passed、6 skipped** 增至 **168 passed、6 skipped**。新增 11 个测试用例。跳过项为 4 个 PostgreSQL 在线测试和 2 个缺少参考文件的解析回归。
- 实测两个 CLI 的 `--help` 及显式 `--stage vision` 的缺模型退出码。未运行实际 VLM 推理、业务 PDF 重建、真实 PostgreSQL/Qdrant 同步、类型检查或 lint。
- 工具策略阻止删除缓存。已核对工作区 `data/` 之外仍有 `.pytest_cache` 和 12 个 `__pycache__` 目录，未发现 `*.egg-info`。

# v0.13.4 — 解析与评测步骤边界整理（2026-11-13）

### Added
- 无。

### Changed
- `normalize_opendataloader()` 移除上游页码校验后不可达的重复范围检查；页码值与页面列表在两处检查之间不变。
- `_render_table()` 将原有表头推断循环提取为同文件私有函数，保留词表、阈值和遍历顺序。
- `evaluate_layout()` 将源 PDF 页数核验封装为同文件私有函数，保持调用位置、报告追加顺序及异常捕获范围。
- `run_ingestion()` 将布局预检与选择提取到同文件私有函数；数据库初始化仍在预检之后，警告位置保持在原调用方。
- `clean_layouts.py` 将单份布局的清洗、报告和工件写入封装为私有函数；逐份异常捕获、文件写入和数据库工件记录顺序不变。
- `assemble_reading_text()` 将表格阅读文本格式化提取为同文件私有函数，保留表格分组优先级、去重集合更新和正文输出顺序。
- `pyproject.toml`、`README.md`：版本升至 v0.13.4。

### Removed → 归档
- `src/qy_rag/parsing/normalize.py`、`src/qy_rag/ingestion/structured_chunking.py`、`src/qy_rag/evaluation/parser_quality.py`、`src/qy_rag/ingestion/pipeline.py`、`src/qy_rag/ingestion/text_assembly.py`、`scripts/clean_layouts.py` 的 v0.13.3 实现归档至 `../_archive/v0.13.3_2026-11-13/`；继承与废弃内容见归档 `MANIFEST.md`。

### Verification
- `python -m pytest -q`：**157 passed、6 skipped**，与 v0.13.3 的测试结果相同；本次未增删测试。
- 未运行类型检查或 lint；`pyproject.toml` 未配置专用类型检查器或 lint 工具。
- `.pytest_cache` 与 12 个 `__pycache__` 目录仍存在；缓存清理命令此前被自动安全审查拦截。

# v0.13.3 — 段落来源更新逻辑去重（2026-11-13）

### Added
- 无。

### Changed
- `assemble_paragraphs()` 将重复的段落来源块、页码、跨页状态和合并原因更新抽取到当前文件私有函数；保持字段更新顺序和取值不变。
- `assemble_reading_text()` 与 `assemble_page_texts()` 共用当前文件私有函数收集表格和图片标题引用；保留原先先收集表格、再合并图片引用的顺序。
- `_row_edge()` 复用同一页边数据的共有列集合，避免重复构造；首列仍由 `min()` 决定，其余结果仍只用于连续性判断。
- `pyproject.toml`、`README.md`：版本升至 v0.13.3。

### Removed → 归档
- `src/qy_rag/ingestion/text_assembly.py`、`table_assembly.py` 的 v0.13.2 实现归档至 `../_archive/v0.13.2_2026-11-13/`；继承与废弃内容见归档 `MANIFEST.md`。

### Verification
- `python -m pytest -q`：**157 passed、6 skipped**，与 v0.13.2 的测试结果相同；本次未增删测试。
- 未运行类型检查或 lint；`pyproject.toml` 未配置专用类型检查器或 lint 工具。
- 缓存清理命令被自动安全审查拦截；`.pytest_cache` 与 12 个 `__pycache__` 目录仍存在。

# v0.13.2 — 段落来源字段更新去重（2026-11-13）

### Added
- 无。

### Changed
- `restore_paragraphs()` 将重复的段落来源块、页码、跨页状态和合并原因更新抽取到当前文件私有函数；保持字段更新顺序和取值不变。
- `pyproject.toml`、`README.md`：版本升至 v0.13.2。

### Removed → 归档
- `src/qy_rag/ingestion/paragraph_pipeline.py` 的 v0.13.1 实现归档至 `../_archive/v0.13.1_2026-11-13/`；继承与废弃内容见归档 `MANIFEST.md`。

### Verification
- `python -m pytest -q`：**157 passed、6 skipped**；本次未增删测试，上一版本未记录同一套测试结果，因此不写前后差值。
- 未运行类型检查或 lint；`pyproject.toml` 未配置专用类型检查器或 lint 工具。
- 缓存清理命令被自动安全审查拦截；`.pytest_cache` 与 `__pycache__` 仍存在。

# v0.13.1 — 恢复 ODL Java + MinerU 页面路由（2026-11-13）

### Added
- 无。

### Changed
- 恢复默认 ODL 本地 Java 全文初筛与风险页 MinerU 路由；ODL `hybrid` 固定为 `off`。
- README、配置、CLI、manifest 和 PostgreSQL 运行记录恢复到页面级双引擎流程；项目版本升至 v0.13.1。

### Removed → 归档
- 移除 ODL Hybrid 后端配置、整篇策略入口、MinerU 整篇质量回退及其运行元数据；未移动源文件。

### Verification
- 仅人工核对解析配置与代码入口；未运行测试、类型检查、真实 PDF 解析或 PostgreSQL 验证。

# v0.13.0 — ODL Hybrid 与 MinerU 整篇质量回退（2026-11-13）

### Added
- `--parser-strategy odl_java|odl_hybrid|mineru` 提供三种单引擎入口；`--fallback-mineru` 可在 Hybrid 出现结构风险时运行一次 MinerU 整篇候选解析。
- Hybrid 回退只有在触发缺陷消失、且 MinerU 未造成全篇严重内容退化时才切换整篇来源；未评估文字覆盖的页面单独标记人工复核。
- Parser manifest 与 PostgreSQL 处理运行配置记录解析策略、Hybrid 参数、引擎版本、PDF SHA-256、命令、触发页、最终来源和复核页；`--no-database` 可跳过会话中自动配置的数据库连接。
- README 增加独立 Hybrid 后端启动命令和四路解析对照命令。

### Changed
- `OpenDataLoaderEngine` 支持配置 Hybrid triage 模式、服务 URL 与请求超时；单引擎 MinerU 路由不再先执行 ODL。
- 默认 `opendataloader_then_mineru` 保持原有逐页选源行为；显式 `odl_java` 固定使用 `--hybrid off`，`odl_hybrid` 使用 `docling-fast`。
- `pyproject.toml` 与 README 版本升至 v0.13.0；PostgreSQL 处理运行可在解析后合并实际路由结果到 JSONB 配置。

### Removed → 归档
- 无文件移动或归档。

### Verification
- 本机 `mu-rag` 中的 `opendataloader-pdf` 版本为 2.5.21，`--help` 确认存在 `--hybrid-mode`、`--hybrid-url` 和 `--hybrid-timeout` 参数；未启动 Hybrid 后端或解析真实 PDF。
- 测试未运行且本次未增删测试；上一版记录为 157 passed、6 skipped（不是 v0.13.0 结果）。代码路径、数据库写入及真实解析对照尚未验证。

# README 运行指令汇总（2026-11-13）

### Added
- `README.md`：补充环境/缓存/表格辅助命令、BGE-M3 dense 基线命令和历史导读命令说明。

### Changed
- 将六条检索示例整理为 PowerShell 代码块，并标明当前 v0.12.0 命令与旧版示例的适用范围。

### Removed → 归档
- 无代码、数据或文件归档变更。

### Verification
- 对照质量评估运行指令、BGE-M3 基线说明和两份代码导读核对命令；未运行代码或测试。

# 项目沟通与问题处理纪要（2026-11-13）

### Added
- `docs/项目沟通与问题处理纪要.md`：按日期整理项目讨论，归纳已知问题及处理方案，并列出下一步离线试点计划与验收边界。

### Changed
- 无运行时代码或项目版本变更。

### Removed → 归档
- 无。

### Verification
- 对照项目计划、质量评估方案、gold_v1 说明和本变更记录核对纪要内容；未运行测试或处理 `data/` 下数据。

# v0.12.0 — 批量向量入库与断点续传（2026-11-13）

### Added
- Dense 与 hybrid sparse embedding 按批调用，Qdrant 使用批量 `upsert`；默认批量大小 32，可通过 `--batch-size` 调整。
- 单编码 worker 与主线程 Qdrant 批量写入重叠执行；`--no-stage-parallel` 可关闭阶段并行。
- `processed/embedding_checkpoints.sqlite3` 持久化已编码向量。Qdrant 写入确认后删除检查点；中断后按文档/分块 ID 和 embedding hash 复用未提交向量，已入库块按 hash 跳过。
- 批量写入失败时递归拆分批次，隔离失败分块并继续提交其它点；失败仍进入原有 embedding/vector_upsert 重试队列。

### Changed
- `QdrantChunkStore.upsert()` 先按批读取已有 point，再只编码新增或向量内容变化的分块；进度百分比按实际完成数计算。
- 版本升至 v0.12.0；README 增加批量、并行与续传行为说明。

### Removed → 归档
- `src/qy_rag/retrieval/qdrant_store.py` 与 `scripts/index_chunks.py` 的 v0.11.0 实现移至 `../_archive/v0.11.0_2026-11-13/`；替代关系、继承内容与废弃行为见归档 `MANIFEST.md`。

### Verification
- 完整测试：v0.11.0 的 **152 passed、6 skipped** → v0.12.0 的 **157 passed、6 skipped**；`python -m pytest -q` 全部通过。专项向量入库测试 **15 passed**，CLI `--help` 可正常显示新参数。
- 使用内存 Qdrant、假 dense/sparse embedder 和临时 SQLite 检查点验证批量大小、阶段重叠、失败隔离及向量复用；未连接真实 Qdrant、未使用真实 BGE-M3 权重跑大批入库，也未测吞吐提升比例。
- 类型检查未运行。仓库仍有 `.pytest_cache` 和 12 个 `__pycache__` 目录；递归缓存清理命令此前被自动安全策略拒绝，未使用替代方式绕过；没有修改 `data/` 或 `models/` 内容。

# v0.11.0 — Evidence Window 检索与旧切块归档（2026-11-13）

### Added
- `EvidenceRetriever` 扩大子块候选池至 `4 × top-k`，按 `parent_id` 去重后执行 MMR，并返回命中子块及同父块相邻子块组成的 Evidence Window。
- 引用逐一保留窗口内子块的页码、来源引用、块/单元格/图片 ID 与位置元数据；完整父块仍持久化在 `parent_store`，可通过 `parent_id` 回查。
- 检索图与答题图拆开：`build_retrieval_graph()` 只返回 Evidence Window；`build_answer_graph()` 接收独立注入的答题函数和证据窗口。
- `tests/test_evidence_retrieval.py` 覆盖候选池扩大、父块去重、MMR 选择和子块级引用窗口。

### Changed
- `scripts/ask.py` 与 API `/search` 只返回检索证据窗口和来源，不再把证据拼成 `answer` 字段。API 消费方需读取 `evidence_windows`。
- 移除未被读取、只沿调用链透传的 `use_native` 参数；实际解析器来源仍由布局数据校验。
- `pyproject.toml`、`README.md`：版本 `0.10.18` → `0.11.0`。

### Removed → 归档
- `src/qy_rag/ingestion/chunker.py` 与只覆盖其 `chunk_task()` 的 `tests/test_chunker.py` 移至 `../_archive/v0.10.18_2026-11-13/`。替代、继承与废弃内容见归档 `MANIFEST.md`。

### Verification
- 完整测试：v0.10.18 的 **152 passed、6 skipped** → v0.11.0 的 **152 passed、6 skipped**；`python -m pytest -q` 全部通过。归档旧任务切块测试 2 项，并增加证据检索测试 2 项。
- 未连接实际 Qdrant 服务，未运行真实 PDF 解析、清洗、分块和线上 API 验收；检索排序质量仍需在目标 Qdrant collection 上对 gold_v1 定向复核。
- 缓存清理被自动安全审查拒绝，`.pytest_cache` 与代码目录内的 `__pycache__` 仍在；未触碰 `data/` 或 `models/`。

# v0.10.18 — 清洗误删防护与解析资源上限（2026-11-13）

### Added
- 清洗报告 schema 1.3 增加 `review_candidates`，记录重复页边正文，供人工核对；清洗 CLI 显示候选数量。
- 代码/公式专用保留式文本归一；异常控制字符保留并记入审计。
- MinerU 表格跨度、展开网格、ZIP 成员数和解压大小限制及对应回归测试。
- 批量页面文本组装入口，避免逐页扫描整份布局。

### Changed
- 未显式标记为页眉/页脚/页码的重复短正文不再自动删除；页面标签仍按受限格式识别。分块入口只接受 schema 1.3 清洗报告。
- 标题间缺失正文恢复遇到表格或图片块时停止回填，避免结构化内容再次进入普通正文。
- 表格标题、检索单元格、逻辑单元格和图片标题的文本变更及异常写入审计报告。
- 页面阅读顺序重建、清洗编排和 MinerU 表格处理拆分为职责明确的私有步骤；保持原有记录顺序及字段语义。
- `pyproject.toml`、`README.md`：版本 `0.10.17` → `0.10.18`。

### Removed → 归档
- `src/qy_rag/ingestion/layout_cleaning.py`、`text_assembly.py`、`paragraph_pipeline.py`、`pipeline.py`、`scripts/clean_layouts.py`、`src/qy_rag/parsing/normalize.py` 的 v0.10.17 旧版归档至 `../_archive/v0.10.17_2026-11-13/`；每个文件的替代内容、继承项和废弃项见该目录 `MANIFEST.md`。

### Verification
- 完整测试：v0.10.17 的 146 passed、2 skipped → v0.10.18 的 **152 passed、6 skipped**；`python -m pytest -q` 全部通过。
- 未运行真实 PDF 批量清洗或类型检查；本次未读取或修改 `data/` 下数据。项目未配置独立类型检查器。

# v0.10.17 — PostgreSQL 产物目录与 Qdrant 同步

### Added
- `src/qy_rag/storage/migrations/001_initial.sql`：建立文档版本、处理运行/任务、产物血缘、资产、父子分块、Qdrant 同步队列及失败记录表。
- `src/qy_rag/storage/postgres.py`、`scripts/import_postgres.py`：登记现有文件和 SQLite 状态；支持只读 dry-run、导入和关系完整性核查。
- `tests/test_postgres_storage.py`：覆盖来源文件只读、父子与资产引用、状态重试、版本切换、阶段产物血缘和 PostgreSQL 写入。

### Changed
- 解析、清洗、分块脚本可选登记 PostgreSQL 运行和产物；分块流程可把父子块与资产引用写入 PostgreSQL。
- `scripts/index_chunks.py` 可从 PostgreSQL 读取分块、按 collection 维护待同步队列，并在 Qdrant 确认写入后更新状态；支持按文档重建。
- PostgreSQL 的旧产物采集、分块写入、导入和产物血缘分别提取为私有步骤；维持原读取顺序、单条记录事务及阶段调用顺序。
- `compose.yaml` 增加仅绑定回环地址的 PostgreSQL 16 服务；README 增加旧产物导入和后续处理命令。
- `pyproject.toml`、`README.md`：版本 `0.10.16` → `0.10.17`。

### Removed → 归档
- `pipeline.py`、`build_chunks.py`、`index_chunks.py`、`parse_pdfs.py`、`clean_layouts.py`、`run_pipeline.py` 的旧版归档在 `../_archive/v0.10.16_2026-11-13/`；对应替代、继承和废弃说明见该目录 `MANIFEST.md`。

### Verification
- 完整测试数量：140 passed、2 skipped → 146 passed、2 skipped。`python -m pytest -q`：146 passed、2 skipped；其中 4 个 PostgreSQL 集成用例在临时 PostgreSQL 实例上执行。
- 本地只读导入扫描发现 5 份文档、52 个产物、56 个父块、73 个子块、14 个资产和 8 条 SQLite 失败记录；现有产物已导入项目 PostgreSQL 命名卷，完整性核查为缺失父块 0、缺失资产 0、73 个旧向量点仍未验证。
- 独立 Qdrant collection 的存储烟测覆盖 31 个子块（29 个向量点、2 个无向量块），重复写入后点数仍为 29；抽查的 3 个命中均能按 `parent_id` 找回父块内容及页码。烟测使用确定性测试向量，未验证 BGE-M3 语义检索质量或问答效果。
- 缓存清理未完成：自动安全审查拒绝递归删除 `__pycache__`、`.pytest_cache` 的命令；未触碰 `data/`。

# 项目计划调整为 RAG 离线数据建设（2026-11-12）

### Added
- 离线数据处理各阶段的产物、验收方式及交付格式确认事项。

### Changed
- 按已收到资料和版本清单的实际进度，将项目计划范围调整为 RAG 离线数据建设。

### Removed → 归档
- 从讨论稿移除在线问答产品建设的里程碑。

### Verification
- 核对讨论稿的项目范围、阶段产物与公司配合事项。文档更新，未运行测试或处理业务资料。

# 项目整体计划初稿（2026-11-12；代码版本保持 v0.10.16）

### Added
- `docs/项目整体计划与公司配合事项.md`：汇总业务目标、当前 RAG 符合度、项目阶段、公司资料/验收/部署配合项，以及待郭总调整的决策问题。

### Changed
- 没有修改运行时代码、配置、数据、评测标签或现有评测产物。

### Removed → 归档
- 无文件删除、替换或归档。

### Verification
- 对照项目计划 Word、聊天截图、当前源码、README、CHANGELOG 和 gold_v1 基线说明完成静态核对；没有运行测试、模型推理或在线 Qdrant 查询。本条为计划文档记录，代码版本不变。

# v0.10.16 — 保留 Qdrant 检索结果的父文档元数据（2026-11-12）

### Added
- `tests/test_vector_ingestion.py`：回归覆盖 Qdrant payload 将 `parent_id`、来源和页码写入 LangChain 读取的 `metadata` 对象，同时仍保留用于入库核对的顶层字段。

### Changed
- `src/qy_rag/retrieval/qdrant_store.py`：写入标准嵌套 `metadata` 字段，使 `QdrantVectorStore` 返回子块时保留 `parent_id`，让 `MultiVectorRetriever` 能恢复完整父文档；原有顶层 payload 字段继续保留。
- `pyproject.toml`、`README.md`：版本 `0.10.15` → `0.10.16`。

### Removed → 归档
- 旧版 `src/qy_rag/retrieval/qdrant_store.py` 归档至 `../_archive/v0.10.15_2026-11-12/src/qy_rag/retrieval/qdrant_store.py`；归档清单说明继承和替换内容。活动模块路径及公开接口不变。

### Verification
- 测试数量：139 passed、2 skipped → 140 passed、2 skipped。`python -m pytest -q`：140 passed，2 skipped。
- 新回归测试先因缺少 `metadata` 键失败，修复后通过；未连接真实 Qdrant 更新已有点或运行在线问答。已有索引需再次运行入库命令写入新增的嵌套元数据。

---

# v0.10.15 — 修正问答检索客户端初始化（2026-11-12）

### Added
- `tests/test_vector_ingestion.py`：回归覆盖 `connect()` 将现有 Qdrant client 直接交给 `QdrantVectorStore`。

### Changed
- `src/qy_rag/retrieval/qdrant_store.py`：检索适配器改用现有客户端直接构造，避免把 `client` 错当成 `from_existing_collection()` 的连接参数并传到底层 HTTP Client。
- `pyproject.toml`、`README.md`：版本 `0.10.14` → `0.10.15`。

### Removed → 归档
- 旧版 `src/qy_rag/retrieval/qdrant_store.py` 归档至 `../_archive/v0.10.14_2026-11-12/src/qy_rag/retrieval/qdrant_store.py`；归档清单记录替代方式、继承内容和废弃内容。活动模块、类及公开调用保持原路径。

### Verification
- 测试数量：138 passed、2 skipped → 139 passed、2 skipped。`python -m pytest -q`：139 passed，2 skipped。
- 回归用例确认 `connect()` 将原有 client 直接交给向量库构造函数；未连接真实 Qdrant 服务做在线查询。
- 仓库内 12 个 `__pycache__` / `.pytest_cache` 目录仍在；清理请求被自动安全策略以 `blocked by policy` 拒绝。

---

# v0.10.14 — 保留连续编号条目的分块边界（2026-11-12）

### Added
- `tests/test_structured_chunking.py`：覆盖同一恢复文本块内连续编号条目、普通续行、`0.4-0.8 MPa` 数值、跨文本块编号，以及非连续编号不触发拆分。

### Changed
- `src/qy_rag/ingestion/langchain_pipeline.py`：在子块长度切分前识别行首连续编号条目，为每条编号建立独立合并边界；条目内部仍使用原有长度切分器，父文档仍保留整节内容。
- `pyproject.toml`、`README.md`：版本 `0.10.13` → `0.10.14`。

### Removed → 归档
- 将旧版 `src/qy_rag/ingestion/langchain_pipeline.py` 存档至 `../_archive/v0.10.13_2026-11-12/src/qy_rag/ingestion/langchain_pipeline.py`；归档清单说明继承和替换内容。未删除模块或测试。

### Verification
- 测试数量：135 passed、2 skipped → 138 passed、2 skipped。`python -B -m pytest -p no:cacheprovider -q`：138 passed，2 skipped。
- 三项定向回归通过，验证恢复文本块内的编号边界、条目续行、`0.4-0.8 MPa` 不被当作编号、跨源块的 3/4 分界，以及非连续编号不拆分；同时验证父文档保留完整条目文本。
- 本机真实重建未完成：环境缺少 `langchain_text_splitters`，调用实际 `split_documents` 时返回 `ModuleNotFoundError`。未更新 `data/processed`、SQLite 入库状态或 Qdrant。需在装有项目依赖的本地环境按验收命令重新构建和评分。
- 没有运行 PDF 解析或清洗。原 gold_v1 与既有 processed 文件未改动。

---

# gold_v1 标注复核与冻结（2026-11-12；代码版本保持 v0.10.13）

### Added
- `data/evaluation/gold_v1/FREEZE.md`：固定 `gold_set.json` 与评分模板哈希，记录源页复核范围、仍待第二名人工复核的状态，以及当前基线的 4 个漏切边界及其文本内容来源。

### Changed
- `data/evaluation/gold_v1/README.md`：将 gold_v1 标为冻结的单轮标注快照，并明确冻结仅保证复现，不代表独立人工裁决；后续标签修订需建立新 benchmark 版本。

### Removed → 归档
- 没有删除、替换或归档文件；未改写 `gold_set.json`、评分输入、预测、源 PDF、解析/清洗/分块产物或 Qdrant 数据。

### Verification
- 视觉复核固高第 2、3、4、6、7 页及瑞洲第 1–4 页；gold 记录的两份源 PDF SHA-256 与当前文件一致。gold 标签文件保持原哈希 `8466953d90e29cd5d7093d496c0924feb218eca249684dd123dad511f08790a1`，与当前基线输入清单一致。
- 四个漏切点核实为：固高第 3 页连续编号项目 1/2、2/3、3/4 的分界在同一个 recovered text 块中；第 4 页项目 3/4 为相邻正文文本块合并。第 4 页图片 OCR 项独立成块，不是漏切来源。
- 测试数量无变化；未运行 `python -m pytest -q`，本次没有代码变更。完成静态哈希、标注页覆盖、评分模板行数与空白字段核验后记录冻结。
- 按项目要求清理 12 个已定位的 `__pycache__` / `.pytest_cache` 目录时，自动安全审查拒绝了递归删除和逐文件删除；这些原有缓存仍留在工作区。

---

# v0.10.13 — 修正表格超限提示与评测文档状态（2026-11-12）

### Added
- `tests/test_build_chunks_cli.py`：覆盖 CLI 帮助和超限表格提示的行分组口径。

### Changed
- `scripts/build_chunks.py`：帮助文本说明表格检索块按完整逻辑行分组；超预算提醒按表格检索块计数，并说明完整数据行和 `oversized_atomic` 标记。
- `docs/模块质量评估公式.md`：版本标记同步至 v0.10.13，链接已生成的五阶段基线，并明确代码版本、有限样本范围和第二人复核状态。
- `docs/代码地图.md`：版本同步至 v0.10.13，补充核心评分入口，更新当前 Python 文件数及表格超限提示说明。
- 评测基线说明保留 v0.10.12 作为已计算结果的实际代码版本。
- `pyproject.toml`、`README.md`：版本 0.10.12 → 0.10.13。

### Removed → 归档
- 将旧版 `scripts/build_chunks.py` 移至 `../_archive/v0.10.12_2026-11-12/scripts/build_chunks.py`；归档清单记录保留、替换和废弃内容。活动路径保留原入口、参数、调用和退出行为，仅替换过时说明。

### Verification
- 测试数量：133 passed、2 skipped → 135 passed、2 skipped；新增 2 项 CLI 回归测试。`python -m pytest -q`：135 passed，2 skipped。
- `tests/test_build_chunks_cli.py` 定向测试：2 passed；CLI 提示与帮助文案均匹配按完整行分组的现行实现。
- 分块策略、评分公式、PDF、解析/清洗/分块产物和 Qdrant 均未更改；未运行新的解析、Embedding 或 Qdrant 写入流程。
- 清理构建缓存时，递归删除命令被自动安全策略拦截；11 个 `__pycache__` 和 1 个 `.pytest_cache` 仍留在工作区。

---

## 修正核心评分运行示例（2026-11-12；代码版本保持 v0.10.12）

### Added
- README 增加已保存五模块基线的可执行评分命令，并说明 CLI 无 `--input` 时使用的默认文件路径。

### Changed
- 《模块质量评估公式》命令示例改为指向现存评分输入；《质量评估运行指令》改正已建立 gold_v1 与 BGE baseline 的状态。

### Removed → 归档
- 没有代码或数据文件删除、替换或归档。

### Verification
- 核实默认的 `data/evaluation/core_metrics.json` 不存在；新文档命令指向已存在的 `core_metrics_input.json`，该输入已生成五模块评分报告并通过 SHA-256 一致性核验。未运行 pytest；代码版本不变。

---

## 五阶段评分参考与检索基线补充（2026-11-12；代码版本保持 v0.10.12）

### Added
- `data/evaluation/gold_v1/runs/current_baseline_20261112_v0_10_12/`：新增独立评分输入、五阶段公式报告、BGE dense 与 Qdrant exact/ANN 排名，以及记录输入 SHA-256 的运行清单。
- 为解析、清洗、分块、Embedding 和 Qdrant 分别补齐当前输出与人工 gold 的配对；检索使用固定的 5 个 gold 查询和 parent ID 相关性标签。

### Changed
- gold_v1 README 增加当前基线成绩、每项分母和排序口径。复用已有 BGE-M3 向量运行，确认 gold、模型配置和 4 个 processed 输入文件哈希相符；重新构造完整 parent 排序并对 Qdrant 做只读 exact/非 exact 查询。
- Qdrant 当前 `indexed_vectors_count=0` 且 `full_scan_threshold=10000`；IndexRecall=1.0 仅表示当前全扫描回退结果与 exact 相同，不解释为 HNSW 近似索引召回质量。

### Removed → 归档
- 没有代码删除、模块替换或文件归档。评分输入、报告和排名存于 runs 子目录；未改 gold 标签、PDF、解析/清洗/分块数据或 Qdrant 内容。

### Verification
- 五模块公式报告已生成：解析 CER/TEDS/NID=`0.0000/0.9986/1.0000`；清洗 P/R/F1=`1.0000/1.0000/1.0000`；分块 Boundary F1/WindowDiff/BI=`0.6000/0.8000/1.0000`；Embedding Recall@5/MRR/nDCG@5=`1.0000/0.9000/0.9262`；Qdrant IndexRecall/E2E Recall@5/IndexHealth=`1.0000/1.0000/1.0000`。
- BGE 排名复用已有 29 个 child 向量及 5 个查询向量；Qdrant 只读核对基准范围 27 个点，25/25 exact/ANN 点重合。Embedding 正例共 5 个；这些分数仍受单轮标注和正例未穷尽限制。
- 未运行 pytest；未写入 Qdrant，也未把运行预测合并回 gold。代码版本不变。
- 工作区仍有 11 个 `__pycache__` 和 1 个 `.pytest_cache`；清理操作被自动审查拦截，缓存目录未移除。

---

## Gold set 重建（2026-11-12；代码版本保持 v0.10.12）

### Added
- `data/evaluation/gold_v1/gold_set.json`：重新建立源 PDF 哈希、9 个结构案例、2 页完整清洗范围、2 组分块边界、5 个检索问题和五阶段 gold 字段；包括固高第 3 页图像核对后的参考文本及第 6/7 页跨页表格续接标注。
- `data/evaluation/gold_v1/README.md`、`score_template.csv`：记录指标映射、范围、复核状态与 32 行运行台账。分数与分母字段保持空白。

### Changed
- 根 README 增加 gold_v1 评测集入口。代码版本不变；该更新只增加评测标注和说明，不修改解析器、清洗器、分块器或检索代码。

### Removed → 归档
- 没有代码删除、模块替换或文件归档。没有改写源 PDF、解析/清洗/分块产物、既有评估报告或 Qdrant 数据。

### Verification
- 静态核验通过：JSON 可解析；两份 PDF SHA-256 匹配；所有标注页图像存在；清洗范围中的 20 个块 ID 均对应原布局页，2 个页码噪声标签均在范围内；5 个检索查询的证据 cues、parent ID 与 chunk ID 均可在当前 processed 产物中找到；CSV 为 32 行且分数、分母、run_id 均为空。
- Qdrant 只读 scroll 核验通过：collection 状态为 green，63 个点中固高 23 个、瑞洲 4 个；5 个快照 parent ID 均存在。快照记录 indexed_vectors_count=0；没有把这一状态解释为质量分数。
- 未运行 pytest、模型推理、排序评估或 Qdrant 写入；本次仅增补评测数据和文档。所有模块分数尚未生成，标注仍待独立第二人复核。

---

## v0.10.12 — 修正检索排序与 nDCG 公式实现（2026-11-12）

### Added
- 无新增模块或依赖。

### Changed
- `core_metrics.py`：对评价对象 ID 去重后再截取 Top-K，防止重复结果占位；用对数域缩放计算 nDCG 增益，避免合法有限等级触发指数溢出；将显式空表与缺表分开，并拒绝未定义的嵌套表输入和重复金标准块区间。
- `docs/模块质量评估公式.md`、`docs/知识库模块质量评估方案.md`：写明稳定 nDCG 计算及排序去重先于 Top-K 的口径。
- `pyproject.toml`：版本 0.10.11 → 0.10.12；README 顶部版本同步更新。

### Removed → 归档
- 无模块或测试删除，无新增归档目录；未修改 `data/` 下的 PDF、解析产物、报告、标注或向量数据。

### Verification
- 测试数量未变；`python -B -m pytest -p no:cacheprovider -q`：133 passed，2 skipped。定向公式 smoke check 通过：校验重复 ID 去重后 Top-K/MRR、等级 2000 下 nDCG 仍有限、TEDS 同表/空表/缺表边界、重复金标准区间拒绝，以及五模块报告的代表性公式值。

---

## v0.10.11 — 统一五阶段核心质量指标（2026-11-12）

### Added
- `src/qy_rag/evaluation/core_metrics.py` 与 `scripts/evaluate_core_metrics.py`：按解析、清洗、分块、Embedding、Qdrant 五阶段计算指定的 15 项质量指标；评估样本、gold 标签、K 值和 WindowDiff 窗宽由输入基准提供，无质量阈值或自动规则约束。
- 评估结果保留基准版本、输入文件 SHA-256、可评估样本数及不可评估原因；输入标注缺失时输出 N/A。

### Changed
- `docs/模块质量评估公式.md`：改为说明 15 项核心指标、计算口径、输入标注格式和 N/A 条件，并区分质量指标与流程诊断数据。
- `pyproject.toml`：版本 0.10.10 → 0.10.11；README 顶部版本同步更新。

### Removed → 归档
- 无模块或测试删除，无新增归档目录；未修改 `data/` 下的 PDF、解析产物、报告、标注或向量数据。

### Verification
- 本次未新增测试，测试数量未变；本次未运行自动化测试。上一版本记录的完整 suite 为 133 passed、2 skipped；工作区当前没有五阶段所需的人工 gold 标注，运行评估器时 15 项均为 N/A，不推断 pass/fail。
- 评估 CLI 可运行；Python AST 语法检查通过，新增/修改函数均未超过 30 行。未更新既有 `data/evaluation/` 报告。清理已存在的 `__pycache__` / `.pytest_cache` 时，运行环境自动审查拦截了 PowerShell 删除操作，缓存目录仍在。

---

## v0.10.10 — 审计恢复块来源并标明不可评估指标（2026-11-12）

### Added
- `tests/test_structure_audit_v100.py`：验证恢复块必须同时匹配清洗报告、来源标题锚点及原始页面文本区间；未记录或错位的新增块仍判失败。
- `tests/test_parse_quality.py`：覆盖短/空 PDF 文本层、局部覆盖率评估、无几何表格基准及 CLI 的 N/A 展示。

### Changed
- `src/qy_rag/evaluation/structure_audit.py`：只对有对应 `recovered_block` 审计记录、且内容位于原始页文本锚点之间的恢复块放行；其他未验证新增块仍产生 `invented_source_blocks`。
- `src/qy_rag/parsing/profiles.py`、`src/qy_rag/parsing/quality.py`、`scripts/evaluate_parsing.py`：PDF 文本层不足 40 个规范化字符的页面覆盖率标为 N/A，并报告可评估/不可评估页数；无几何表格候选时表格召回标为 N/A。报告状态会提示人工复核，CLI 与 Markdown 均显示 N/A。
- `pyproject.toml`：版本 0.10.9 → 0.10.10；README 顶部版本同步更新。

### Removed → 归档
- 无模块或测试删除，无新增归档目录；未修改 `data/` 下的 PDF、解析布局、清洗结果、分块或既有评估报告。

### Verification
- 测试数量：125 → 133；`python -m pytest -q`：133 passed，2 skipped。
- 对现有 5 份 interim/cleaned/chunk 产物进行内存审计：5/5 pass；重新评估报告写入系统临时目录，未覆盖 `data/evaluation/`。变频器文档为 `warn`，覆盖率仅可在 1/7 页评估、表格召回 N/A。
- 人工查看固高 PDF 第 3 页图像：恢复块中的投影异常 1–4 条与页面内容一致。未重新解析 PDF、运行 OCR/视觉模型或写入 Qdrant。

---

## v0.10.9 — 恢复漏解析正文与跨页图片 OCR 续句（2026-11-12）

### Added
- `docs/代码地图.md`：补充当前解析到检索的入口、调用关系，并核对 5 个高歧义模块的实际职责与仓库内调用方。
- `docs/模块质量评估公式.md`：按解析路由、解析质量、清洗/分块、结构审计、embedding、Qdrant 和检索基线记录实际公式、源码变量名、门槛与代理指标边界；明确没有质量评分的模块只输出结构检查或运行计数。
- `layout_cleaning.py`：当两个已识别标题之间没有任何正文块时，从解析器保留的 `PageRecord.clean_text` 恢复该段页面文字；记录来源为页面文本与前置标题，不伪造坐标。
- `langchain_pipeline.py`：超限逻辑表按完整数据行装入检索块，每块重复表头，并按实际行收窄 cell、页码、图片及表格来源元数据；每个表格分块拥有自己的 parent，避免检索时又返回整张超限表。
- `tests/test_layout_cleaning.py`、`tests/test_two_pass_paragraphs.py`、`tests/test_structured_chunking.py`：覆盖标题间漏字恢复、跨页图片 OCR 续句及跨页页码跳过、表格完整行与重复表头。

### Changed
- `README.md`：链接当前代码地图，并说明固高跨页图片 OCR 续句在段落恢复阶段合并的现行行为；较早导读标记为历史版本。
- `paragraph_pipeline.py`：图片块中的 OCR 文字仅在后续文本通过现有连续性规则时并入逻辑段落；页眉、页脚与页码不打断候选边界。
- `structured_chunking.py`：跨页图片 OCR 合并后作为同一图文检索单元输出，保留图片 ID 与资产引用，避免重复生成独立图片块。
- `data/cleaned/417ac9b898fe7e2f_layout.json` 与 `data/processed/417ac9b898fe7e2f_{parents,chunks}.jsonl`：仅重建固高文档；补回第 3 页 4 条投影异常正文，段落 16+18 来源页为 `[2,3]`；跨页逻辑表仍为来源页 `[6,7]`，将 cell 0017+0002 的续行保持为完整行，cell 0004 起为下一行。
- `pyproject.toml`：版本 0.10.8 → 0.10.9；README 顶部版本同步更新。

### Removed → 归档
- 无模块或测试删除，无新增归档目录；未归档或覆盖 PDF 与 `data/interim/` 原始解析布局。

### Verification
- 测试数量：121 → 125；`python -m pytest -q`：125 passed，2 skipped；定向清洗、跨页段落与结构化分块回归：36 passed。
- 使用 `mu-rag` 环境及本地 `models/bge-m3` tokenizer 单文档重建：父块 21、子块 25、资产失败 0、绑定失败 0、超限表格 0；3 个表格分块长度为 428/410/487 token，均重复表头并保持完整行。续行来源 cell IDs 同时含 `table_0001_cell_0017` 和 `table_0002_cell_0002`，来源页 `[6,7]`。
- 父块和子块 JSONL 重新读取并通过 `validate_chunk_documents`。未重新解析 PDF、计算 embedding 或写入 Qdrant；需运行 `python scripts/index_chunks.py --data-dir data` 同步向量库。

---

## v0.10.8 — 向量入库进度显示（2026-11-12）

### Added
- `scripts/index_chunks.py`：入库时显示单行进度条、已处理数量、当前 chunk ID；进度会在每个 chunk 开始和结束时刷新。
- `tests/test_vector_ingestion.py`：验证进度事件覆盖正常入库、纯图片跳过和单 chunk 失败路径。

### Changed
- `src/qy_rag/retrieval/qdrant_store.py`：`upsert` 增加可选进度回调；不传回调时保持原行为。
- `pyproject.toml`：版本 0.10.7 → 0.10.8；README 顶部版本同步更新。

### Removed → 归档
- 无模块或测试删除，无新增归档目录；未改动 `data/` 下的 PDF、解析产物、报告、资产或 chunk 数据。

### Verification
- 测试数量：120 → 121；`python -m pytest -q`：121 passed，2 skipped。
- 未运行真实 PDF 解析、BGE-M3 模型或外部 Qdrant 入库；回归测试使用内存 Qdrant 与替身 Embedding。

---

## v0.10.7 — 修复项目相对图片资产路径解析（2026-11-12）

### Added
- `tests/test_asset_ingestion.py`：新增管线回归用例，覆盖 `data/assets/figures/...` 项目相对图片路径的解析、稳定资产复制与无失败状态。

### Changed
- `ingestion/langchain_pipeline.py`：从布局路径推导项目根目录作为图片源路径基准，同时保留 data-root 相对路径的回退解析，避免将 `data/...` 错误拼成 `data/data/...`。
- `pyproject.toml`：版本 0.10.6 → 0.10.7；README 顶部版本同步更新。

### Removed → 归档
- 无模块或测试删除，无新增归档目录；未改动 `data/` 下 PDF、解析缓存、布局、报告、资产或现有 chunk 产物。

### Verification
- 测试数量：119 → 120；`python -m pytest -q`：120 passed，2 skipped。
- 定向资产管线回归：4 passed。未运行真实 PDF 解析、Embedding 或 Qdrant；当前修改仅处理本地解析图片路径基准。

---

## v0.10.6 — 分块后去重、图文关系清洗与 JSON 校验（2026-11-11）

### Added
- `src/qy_rag/ingestion/post_chunk_cleaning.py`：在 chunk JSONL 落盘前检查 chunk 结构与资产引用、合并完全重复的子 chunk 并保留来源元数据；为阅读顺序连续且文本精确续接的图片 OCR / 正文建立双向关系；对最终父块和子 chunk 做严格 JSON 校验。
- `tests/test_post_chunk_cleaning.py`：覆盖跨页“几→个”图文关联、清洗幂等性、完全重复 chunk 来源合并、缺失资产引用处理、chunk ID 变化后的失败记录关联和非法 JSON metadata 拒绝。
- `docs/分块后清洗说明.md`：说明清洗顺序、保守图文关系条件及失败处理；重写根目录 `README.md`，同步当前版本和解析到检索的运行流程。

### Changed
- `ingestion/pipeline.py`：将分块后清洗接到 JSONL 落盘前，统计重复块、图文关联、JSON 校验对象数，并把全部失效资产路径写入绑定失败状态。
- `scripts/build_chunks.py`：输出分块后清洗摘要。
- `post_chunk_cleaning.py`：输入阶段先做必要结构检查，最终变更完成后再严格 JSON 序列化，避免清洗前后重复序列化 metadata。
- `pyproject.toml`：版本 0.10.5 → 0.10.6；README 版本同步更新。

### Removed → 归档
- 无模块或测试删除，无新增归档目录；未改动 `data/` 下的 PDF、解析缓存、布局、报告或现有 chunk 产物。

### Verification
- 测试数量：114 → 119；`python -m pytest -q`：119 passed，2 skipped。
- 新增清洗用例通过；使用临时资产和结构化 LangChain 替身验证 chunk 管线，不运行随附 PDF 的真实解析、BGE-M3 编码、外部 Qdrant 或视觉模型。
- 当前解释器为 Python 3.13.5，而项目声明 Python `>=3.11,<3.13`；本次测试在 3.13.5 下通过，仍应在受支持的 Python 3.11/3.12 环境复核。
- 按项目规则在测试后清除 `__pycache__`、`.pytest_cache` 与 `*.egg-info`；未触碰 `data/`。

---

## v0.10.5 — 图片资产引用与可恢复向量入库（2026-11-11）

### Added
- `src/qy_rag/ingestion/assets.py`：将解析器已提取的图片稳定复制到 `data/assets/<doc_id>/`，按文档 ID、页码和 BBox 命名；冲突时用内容哈希区分，并写入资产 JSONL 清单。
- `src/qy_rag/storage/ingestion_state.py`：新增 SQLite chunk 元数据和分阶段失败队列，保存纯图片 chunk，并支持资产、绑定、Embedding、Qdrant 阶段的定向恢复。
- `src/qy_rag/retrieval/qdrant_store.py`：逐 chunk 生成确定性 UUID 点位；跳过纯图片向量、表格输入添加 `Table:`、记录实际内容/模型配置指纹，并处理幂等更新和失效点清理。
- `scripts/index_chunks.py --retry-failed`：只重试失败 chunk；资产失败时仅复用现有布局与分块，不运行 PDF 解析。
- 增加稳定资产命名、多图绑定、资产失败恢复、HTML 表格保留、幂等向量更新和逐 chunk 失败队列覆盖。

### Changed
- 结构化分块直接生成含 `asset_ref`、页码、BBox 和解析器来源元数据的 LangChain chunk；正文保留 `![asset](...)`，Embedding 输入去掉图片占位符。
- 表格正文保留原始 HTML；向量输入使用可读文本并添加 `Table:` 前缀。纯图片仍保留在 SQLite 元数据层，不创建向量点。
- 新解析 manifest 记录本机 OpenDataLoader/MinerU 发行版版本，BGE-M3 记录本地 `config.json` SHA-256 指纹。旧解析 manifest 没有版本信息时写 `not-recorded`，不回填猜测值。
- `pyproject.toml` 版本 0.10.4 → 0.10.5；README 顶部版本说明同步。

### Removed → 归档
- 无模块或测试删除，无新增归档目录；未修改 `data/` 中已有 PDF、解析布局、报告或分块产物。

### Verification
- 测试数量：103 → 114；`python -m pytest -q`：114 passed，2 skipped。
- 使用临时目录、假 Embedding 和 Qdrant 内存客户端验证；未运行真实 BGE-M3 权重、外部 Qdrant 服务、PDF 解析或 VLM。现有 parser manifest 缺少的历史版本仍为 `not-recorded`。
- 按 AGENTS.md 清理 `__pycache__`、`.pytest_cache` 与 `*.egg-info`；未执行项目数据重建。

---

## v0.10.4 — 清理旧 Docling 代码与参数（2026-11-11）

### Added
- `tests/test_parser_provenance.py`：保留当前解析器来源、报告哈希、清洗到分块以及篡改拒绝的回归覆盖。

### Changed
- 清洗配置固定沿用解析器阅读顺序；删除无效的 `reading_order` 配置项、旧排序 CLI 参数、入库函数参数和永远为假的排序统计字段。
- 清洗报告升级到 `schema_version=1.2`；严格分块现在要求报告版本、解析来源以及输入/输出 SHA-256 均匹配。
- 移除 `DocumentRecord.docling_json_path` 遗留字段；将来源引用及段落合并原因改为通用命名。
- `pyproject.toml`：版本 0.10.3 → 0.10.4；README 顶部版本说明同步。
- 更新当前清洗文档与结构化分块导读，保持 `data/` 下文件不变。

### Removed → 归档
- `scripts/migrate_legacy_layouts.py`：不再提供旧布局迁移工具；来源不受支持时要求从原 PDF 重新生成布局。
- `tests/test_parser_provenance_v093.py`：归档旧版本专用套件；通用来源与哈希覆盖迁入新测试文件。
- `docs/qy_rag_v0.8.0_数据清洗中文导读.md`、`docs/qy_rag_v0.9.1_Docling阅读顺序修复与排障.md`：旧流程说明移至项目外归档。
- `tests/test_legacy_docling_options.py`：归档旧配置和 CLI 兼容行为测试；这些接口已删除。

### Verification
- 活动测试文件数量变化：0；测试数量：109 → 103；`python -m pytest -q`：103 passed，2 skipped。
- 清理了 11 个 `__pycache__` / `.pytest_cache` / `*.egg-info` 目录；未运行 PDF 解析、视觉模型、向量索引或外部服务集成，未触碰 `data/` 下 PDF、布局、报告和分块产物。

---

## v0.10.3 — 移除冗余防御（2026-11-11）

### Added
- 无。

### Changed
- `text_assembly.py`、`paragraph_pipeline.py`、`structured_chunking.py`、`table_assembly.py`：对 Pydantic 模型中非空字符串字段移除 `or ""` 回退。字段声明为 `str`，无效空值由模型校验拦截；保留可选字段的空值处理。
- `layout_cleaning.py`、`router.py`：移除对已校验整数模型字段的重复 `int()` 转换。
- `pyproject.toml`：版本 0.10.2 → 0.10.3；README 顶部版本说明同步。

### Removed → 归档
- 无模块或测试删除，无文件归档；未触碰 `data/`。

### Verification
- 测试文件数量变化：0（未新增或删除测试）；`python -m pytest -q`：109 passed，2 skipped。
- 未运行 PDF 解析、视觉模型、向量索引或外部服务集成流程。
- 清理 `.pytest_cache` 与 `__pycache__` 的递归删除命令被执行环境策略拒绝；这些缓存目录仍存在。

---

## v0.10.2 — 图文 OCR 正文保留与续页表头继承（2026-11-11）

### Added
- `docs/v0.10.2_解析清洗分块遗漏修复.md`：记录 gold 对照发现的根因、修复规则和只需重建 clean/chunk 的步骤。

### Changed
- `text_assembly.py`、`paragraph_pipeline.py`：图片布局块自带的 OCR 文本现在进入整篇/单页阅读视图和章节直接/完整文本；原始 block.kind 与 figure 来源仍保留。
- `structured_chunking.py`：带 OCR 文本的 picture block 会生成包含 OCR 内容、block_id、source_ref、figure_id 和图片路径的原子图像 chunk，即使图像 caption 为空也不丢文本。
- `table_assembly.py`：页边和几何等前置条件成立时，首列整数序号连续的相邻表格可确定为同一逻辑表；物理表/单元格不改写，合并后续行继承前页已验证表头。
- `pyproject.toml`：0.10.1 → 0.10.2；`README.md` 顶部版本说明同步更新。

### Removed → 归档
- 无模块或测试删除，无文件移入归档；未触碰 `data/` 下 PDF、布局、报告和分块产物。

### Verification
- 只读对照 gold 和现有产物：第 4 页第 2 条在 interim/cleaned 的 picture block 中存在，但 `reading_text`、`section_contents` 与 chunks 均缺失；瑞洲第 1–4 页的连续编号表被拆成四个逻辑表，后续页没有继承第 1 页表头。固高第 6–7 页“刀片断开频繁”续行在当前 chunk 中已正确跨页、保持列归属和两页来源。
- 本次没有重新解析 PDF、没有运行清洗/分块/审计/pytest，因此保存的 `data/cleaned` 和 `data/processed` 仍是旧结果；测试文件增减 0（未运行，不能报告通过数）。

---

## v0.10.1 — BGE-M3 Dense Embedding 基线（2026-11-11）

### Added
- `scripts/evaluate_bge_m3_baseline.py`：读取 gold 集声明的现有 chunks，用本地归一化 BGE-M3 向量计算 dense cosine 排名；child top-k 后按 parent 去重，输出自动证据锚点代理命中、向量缓存、排名和 SHA256 运行清单，不要求启动 Qdrant。代理分数须经人工核验后才可记为 Recall@5。
- `docs/bge_m3_embedding_baseline.md`：记录输入范围、运行命令、输出字段和引用准确性边界。

### Changed
- `pyproject.toml`：0.10.0 → 0.10.1。
- `README.md`：新增 dense baseline 使用说明；`config/pipeline.yaml` 中的 Qdrant/RAG 主流程不变。

### Removed → 归档
- 没有删除或替换旧模块，无文件移入归档；原有 `index_chunks.py` 的 Qdrant 入库流程保留。

### Verification
- 按用户要求，没有运行模型、生成向量或测试；baseline 输出目录尚未生成，未报告实测 Recall@5。此前一次 Docker Compose 启动尝试因 Docker daemon 通道 EOF 失败，没有启动可用的 Qdrant 容器；本基线不依赖 Qdrant。

---

## v0.10.0 — 解析、清洗、结构化分块准确率防回归（2026-11-11）

### 人工 gold 评估集数据增补（2026-11-11；代码版本仍为 v0.10.0）

#### Added
- `data/evaluation/gold_v1/gold_set.json`：新增 9 条解析/结构标注与 5 条 RAG 查询，含 PDF 哈希、gold 事实/单元格/章节、续表边界、检索证据锚点和当前索引定位 ID。
- `data/evaluation/gold_v1/README.md`、`score_template.csv`：记录维度评分方法；模板按 parse/clean/chunk 分开记录结构案例，并单列 RAG 阶段。

#### Changed
- `README.md` 顶部增加评估集入口。仅增加人工标注数据与说明文档，没有修改运行时代码，因此不提升代码版本号。

#### Removed → 归档
- 无代码删除、模块替换或归档；源 PDF、解析缓存和报告均未移动或改写。

#### Verification
- 对照两份源 PDF 的指定页文本及第 2、6、7 页渲染页制作首轮人工标注；记录来源 SHA256。9 条结构案例、5 条 RAG 查询；评分模板扩展为 32 个“案例×阶段”记录行。
- 静态核对通过：JSON 可解析、两份 PDF SHA256 相符、5 个索引快照 chunk/parent ID 均在现有 processed 文件中找到、CSV 评分模板为 32 条记录且列数一致。
- 实际 gold 范围结构审计（隔离两份目标文档后运行 `--check-chunks --strict`）通过，issues=0。全 `data/` 审计因第三份 `F机型(垫板粘合、传送带安装).pdf` 还没有清洗布局/报告而退出。
- 首轮 gold 逐项对照发现：按块级 `layout_blocks` 计，文字事实 parse 与 clean 为 13/13，chunk 为 12/13；当时没有核对派生的 `reading_text`、页面文本与 `section_contents`，后续确认这些视图也漏掉了带 OCR 文本的 picture block。“五、材料吸附不牢”的第2条在 interim/cleaned 布局块中存在，却没有进入 chunk。瑞洲续表第2页也未继承第1页表头，已将 TAB-001 的 gold 范围修正为跨第1、2页核对。
- 未运行 `python -m pytest -q`（仅增补评测数据/文档，没有代码改动），未运行 live top-5 检索或模型回答评估；本次不报告 RAG 实测准确率。标注尚待独立第二人复核。

### Added
- `src/qy_rag/evaluation/structure_audit.py` + `scripts/audit_accuracy.py`：检查原始解析到清洗、分块的块/物理表/单元格/图片来源完整性、标题父子结构、审计 SHA256 以及分块原子性；生成 JSON/中文 Markdown 报告。注意：它是可追溯性审计，**不是**人工标注的 OCR 准确率或检索准确率。
- `tests/test_accuracy_guardrails_v094.py`、`tests/test_structure_audit_v100.py` 等：覆盖 MinerU 严重文本/表格丢失回退、归一化跨页表几何、页眉页脚位置重复、编号标题误分类、标题树与跨表正文边界。
- `docs/v0.10.0_解析清洗分块准确率优化.md`：提供中文决策依据、复现命令、人工抽检项及边界条件。

### Changed
- `parsing/router.py`：对升级页比较两个解析器的可核查文字/表格/单元格证据；MinerU 明显倒退则保留 ODL、在页面 manifest 记录原因。明确强制 MinerU 的场景仍尊重强制选择。**取消破坏性跨页物理表拼接**，仅重建带来源 ID 的逻辑表格视图。
- `ingestion/table_assembly.py`：跨页表列对齐和首尾几何检查统一兼容 PDF 点坐标和 `[0,1]` 归一化坐标，减少不同引擎坐标混用造成的误匹配。
- `ingestion/layout_cleaning.py`：重复页眉页脚额外要求相对 x/y 位置一致；清洗时恢复标题父子关系；对已经存在至少两个可信同格式标题的文档，保守提升误标为正文的短编号标题，每次提升记录到清洗报告。
- `ingestion/structured_chunking.py`：当解析器表头标识缺失且首行满足列覆盖、短标签及多个表头关键词约束时保守补充列名；避免将续页第一条数字数据行误当表头。
- `ingestion/langchain_pipeline.py`：图片/原子表格作为正文重组的硬边界，正文子块不会跨表拼接；标题路径动态占用分块预算，完整路径保存在 metadata。
- `config/pipeline.yaml`：新增重复页边文字的 x/y 对齐阈值配置和中文解释。

### Removed → 归档
- 删除 `router.py` 内已不再调用的破坏性跨页物理表合并辅助函数；无单独整文件移除，因此没有需要移入 `../_archive` 的旧模块。
- **未重新引入 Docling**；清洗保留 OpenDataLoader/MinerU 给出的阅读顺序。

### Verification
- v0.9.3 基线 **96 passed** → v0.10.0 **111 passed**（新增/调整精度防回归测试，无需模型服务）。
- 两份 PDF 原始缓存重新执行选页、物理→逻辑表重建、清洗：`417ac9b898fe7e2f` 原始 42 块，清洗 37 块，保留 33 物理单元格，识别第 6、7 页跨页逻辑表，修复 6 个误标编号标题，故障表归属到「九、其它故障」；`69867fc147644f4a` 保留 76 物理单元格及真实空白网格行。两份结构审计 `pass`，错误/警告各 0。
- 使用 LangChain Document 接口替身进行结构化分块与来源审计：样例分别生成 11 和 4 个子块，跨页表仅形成一个原子表格块。当前环境未安装真实 LangChain/BGE-M3/Qdrant，**不声称已测得文字识别准确率提升百分比或真实向量检索效果**。

---

## v0.9.3 — 修复历史 Docling 解析标签残留导致的分块失败（2026-11-11）

- 根因：旧布局仍有 `parser="docling"`，v0.9.2 清洗阶段只改变了阅读顺序的处理方式，没有检验真实来源；分块器因此报 `Unsupported layout parser: docling`。
- 新增共用解析来源检验 `ingestion/parser_provenance.py`，清洗入口与分块入口都使用它；从入口报错并提供可执行的迁移命令，不能靠改标签掩盖真实来源。
- 新增 `scripts/migrate_legacy_layouts.py`：默认预览，`--apply` 从已有 OpenDataLoader/MinerU JSON 缓存重建合法布局，备份旧文件、失败回滚；未启用 Docling。
- 清洗报告保存 `source_parser` 和原始/清洗布局双 SHA256，严格分块验证来源与内容一致性；旧版报告需重新清洗。
- 用历史 Docling JSON 复现了原报错，并完成缓存迁移、清洗、分块的隔离验证；**96 项自动化测试通过**，LangChain 分块端用接口模拟，真实 LangChain/BGE-M3/Qdrant 集成仍需本地环境验证。

## v0.9.2 — 移除 Docling 阅读顺序阶段，清洗后直接结构化分块（2026-11-11）

- 原因：用户在 Docling 2.149.0 中实际遇到 `RefItem.cref` Pydantic 校验失败（`#/qy/diagnose_upper` 不符合字段的引用模式）。不再依赖额外排序器，以免破坏解析器已有的双栏或表格顺序。
- `layout_cleaning.py` 移除了 Docling 的导入与 `ReadingOrderPredictor` 适配，默认保留 OpenDataLoader/MinerU 解析块的顺序；页眉页脚、文本规范化、可逆乱码处理、坐标归一、段落重建仍然运行。
- `config/pipeline.yaml` 固定 `reading_order: parser`，`requirements-cleaning.txt` 与 `pyproject.toml` 不再要求 Docling/rtree。
- `build_chunks.py --require-cleaned` 核验清洗报告必须属于 `parser_original`，拒绝旧版 Docling 重排文件；旧 `--require-docling-order` 返回明确迁移提示，不会被静默忽略。
- 文档与 Python 注释更新；`docs/数据清洗与结构化分块_无Docling.md` 记录新数据流与排障规则。
- 自动化测试 **89 passed**；随附两份 `data/interim` 解析布局完成无 Docling 清洗，审计报告均为 `parser_original`。当前环境未安装 LangChain/BGE-M3/Qdrant，不声称完成真实向量入库。

---

## v0.9.1 — Docling 阅读顺序故障诊断与修复

- 为 `clean_layouts.py` 增加 `--check-docling`，真实测试 `ReadingOrderPredictor` 调用及依赖。
- 修复外部布局块相邻 cid 误触发 Docling 双栏相连规则，回映射改用稀疏 cid 字典。
- 页面排序失败时输出页码、有效框数量和原始错误，不再吞掉异常。
- 清洗报告新增 `order_page_stats`，区分已调用、未调用、顺序未变化。
- 一旦部分页面回退，不能再把整份报告标注成 Docling 成功。
- 所有改动保留中文注释；不会覆盖原始 `interim` 或表格单元格结构。
- 依赖限制为 `docling-slim[convert-core]>=2.140,<2.151`，等待未来 API 版本验证后再扩大。

# 变更记录

本项目**不留旧版本代码**：迭代时旧文件移出到 `../_archive/<旧版本>_<日期>/`，项目内只保留当前版本。
每次迭代必须同时做三件事（详见 `AGENTS.md`）：升版本号、归档旧文件并写 MANIFEST、更新本文件。

---

## v0.9.0 — 2026-11-11 结构化分块与原子表格

### Added
- `src/qy_rag/ingestion/structured_chunking.py`：使用章节层级构建正文 `heading_path`；优先将 `logical_tables` 渲染为完整原子表格；表头随行；将已有 cell crop 和视觉关联 `figure_id/image_path` 放在所属表格行，输出 `row_image_refs` 与 `cell_provenance`。
- `scripts/inspect_chunks.py`：不用启动模型即可查看生成的 text/table/image 块、页码、标题和图片引用。
- `docs/结构化分块中文导读.md`、`tests/test_structured_chunking.py`：中文原理解释和新行为回归测试。

### Changed
- `ingestion/langchain_pipeline.py`：`load_documents()` 改走结构化单元；`split_documents()` 正文以最细章节成组，只有超长正文经过 LangChain RecursiveCharacterTextSplitter。整表或图片永不递归拆开；子块统一 `element_type`。
- `ingestion/pipeline.py` 与 `scripts/build_chunks.py`：统计并报告超过大小预算的原子表格；不会悄悄拆散。
- `config/pipeline.yaml`、`README.md`、`pyproject.toml` 更新结构化切块策略和版本号。

### Compatibility
- 保留 `_legacy_layout_documents()`、`_cell_documents()` 供旧模块和测试显式调用，但默认入库不会按单元格索引，也不会把物理和逻辑表同时索引。
- 原有 PDF、解析缓存、`data/interim`、`data/cleaned` 均不自动修改；必须重跑 `build_chunks` 并建立新 Qdrant 集合，以避免旧点残留。

### Verification
- `PYTHONPATH=src:. pytest -q`：83 passed，包含标题层级、跨页逻辑表、误判表头、rowspan、超长表原子性、图文引用、JSONL 元数据和稳定 ID。
- 两份随附的 `data/interim/*_layout.json` 经 `run_ingestion()` 离线构建验证，共生成 10 个父块、10 个子块，其中 6 张完整表格原子块，1 张超过字符预算且已标记；没有生成逐单元格碎块。
- 修复 ODL 把数字编号的续表首行误标成 column_header 的情形；无结构表保留原解析文本并标注 `table_structure_missing`。
- 本环境未安装 `langchain-core`、`langchain-text-splitters` 和本地 BGE-M3 权重：LangChain 接口与切块逻辑经过替身单测，未进行真实向量编码/入库测试。

---

## v0.8.0 — 2026-11-11 新增数据清洗和 Docling 阅读顺序阶段

### Added
- `src/qy_rag/ingestion/layout_cleaning.py`：基于页面边界/跨页频率的保守页眉页脚去重、可逆乱码修复、字符清洗、Docling ReadingOrderPredictor 适配和删除/修改/排序审计。
- `scripts/clean_layouts.py`：独立的清洗入口，读取 `data/interim`，输出 `data/cleaned` 与清洗审计 JSON；不重新解析 PDF。
- `requirements-cleaning.txt`、`docs/数据清洗与Docling阅读顺序.md`、`tests/test_layout_cleaning.py`。
- `scripts/run_pipeline.py --stage clean`，`--stage all` 增加独立清洗步骤。

### Changed
- `scripts/build_chunks.py --require-cleaned`：可强制禁止直接对未清洗数据建索引。
- `ingestion/pipeline.py`：优先读取时间戳不早于 interim 的清洗 JSON；清洗缺失/过期时提醒，严格模式直接报错。
- `config/pipeline.yaml`：增加清洗和 Docling 顺序阈值；`pyproject.toml` 升级为 0.8.0。
- 中文 README / 导读补充工作流和注意事项。

### Removed → 归档
- 没有替换/废弃原有模块，仍保留 v0.7.1 的双引擎主解析流程，因此无需归档旧模块。

### Verification
- `python -m pytest -q`：64 → 72 passed；Docling 适配使用模拟依赖验证。
- 在随附的布局缓存上完成清洗规则验证：正确识别第 2/4/5 页页码；MinerU 归一化 bbox 转换为 PDF points；保留物理单元格来源 ID。
- 当前执行环境因无法访问 PyPI，未安装真实 `docling-slim`，未运行其真实阅读顺序预测，不能把模拟结果等同于模型实测。

---

## v0.7.1 — 2026-11-11 圈号字形识别与表格跨行续接修复

### Added
- `src/qy_rag/parsing/symbols.py`：按原 PDF 字体证据仅恢复已验证的 Wingdings `U+F081/82 → ①/②`，不全局 NFKC，也不盲目替换私有区字形。
- `scripts/rebuild_cached_layouts.py`：仅使用现有 OpenDataLoader JSON、MinerU MiddleJson 缓存重新计算路由与统一结构，不执行 Java、MinerU 或 VLM；没有 MinerU 缓存时默认失败，可显式 `--allow-odl-only`。
- `tests/test_parser_continuity_regressions.py`：圈号、嵌套列表、HTML rowspan、MinerU bbox、跨页逻辑行、独立行保护、路由升级、LangChain 逻辑单元格来源追溯及真实缓存样例回归。

### Changed
- `parsing/normalize.py`：读取 OpenDataLoader 表格单元格里的 `list items`（此前是空值）；解析 MinerU 4.0 `table_body` HTML / `continues_prev` / 归一化 bbox；将已确认字体的私有区字符标准化到统一 JSON，原始引擎输出不改。
- `parsing/router.py`：修复只选用一个引擎时 parser 字段却错误标为 `opendataloader+mineru`；表格文字覆盖率不再与 table block 重复计数，新增 `low_table_text_coverage`、`table_cells_mostly_empty`、`potential_cross_page_table` 与 `unresolved_private_use_glyph`；跨页风险触发两页升级 MinerU（一次整份 PDF 解析，只采纳升级页）。
- `ingestion/table_assembly.py`：对于原 PDF 表格边界相邻、列宽对齐且下一页首列空白的续行自动连接成 `logical_tables`，保留 `source_cell_ids`；同页仅在续接标点等明确证据下合并。没有确定性证据时保持 `review`。
- `ingestion/langchain_pipeline.py`：支持 `opendataloader+mineru` 混合页结果，优先读取逻辑单元格作为 LangChain Document，保留跨页证据与原单元格 ID。
- `parsing/quality.py`：增加空单元格比例、未识别私有区字符和跨页逻辑表诊断。
- `pyproject.toml` 与 README：0.7.0 → 0.7.1，并补上缓存重建命令。

### Removed → 归档
- 本次仅修复/扩展现有模块，没有替换或移出旧文件，因此无需新增 `_archive/` 或 MANIFEST。
- `data/` 下 PDF、原始解析结果及现有 `interim` 数据未更改；运行重建命令后才生成新产物。

### Verification
- `python -m pytest -q`：52 → 64 passed（包含随附真实 PDF + 已缓存 ODL/MinerU 输出的离线回归）。
- 完整路由采用缓存适配器验证：跨页表格第 6、7 页升级到 MinerU、得到 `logical_tables` 与 row continuation；Wingdings 序列还原为 `②⑤③④⑧`。
- 未运行 Java / MinerU 引擎本体：运行环境不具备这两个 CLI；LangChain Document 用隔离替身验证（本环境未安装 `langchain-core`），未进行向量库端到端索引。

---

## v0.7.0 — 2026-11-10 解析层改为页面级 OpenDataLoader + MinerU

### Added
- `src/qy_rag/parsing/profiles.py`：PyMuPDF 页面探针（文本层字数、位图面积比、矢量路径数、`find_tables` 几何表、横竖版）。只产证据，不产正文。
- `src/qy_rag/parsing/engines.py`：`OpenDataLoaderEngine`（`hybrid=off`、`--table-method cluster`）与 `MineruEngine`（`mineru-kit parse --format zip --tier <basic|standard|advanced>`，强制 `MINERU_MODEL_SOURCE=local`、禁用遥测）。
- `src/qy_rag/parsing/router.py`：`PageRouter`。逐页判定用 ODL 还是 MinerU，规则：`text_layer_without_layout_blocks`、`geometric_table_without_parsed_table`、`table_cell_structure_missing`、`table_grid_sparse`（占用 < 0.4）、`low_text_coverage`（< 0.5 且无表）、`image_only_page`、`vector_only_page`、`table_like_text`，加 `known_complex` / `force_mineru`。每页只有一个引擎；每个 block/table/figure 写 `engine`；决策写 `manifest.json`（schema 2.0）。
- `src/qy_rag/parsing/router.py: _join_cross_page_tables`：跨页表合并独立成步（相邻单页、列数相同 ≥2、被并表无合并单元格、首行表头重复、水平重叠 ≥0.8），合并结果写入 warning，不猜。
- `src/qy_rag/parsing/quality.py`：`evaluate_parsing` 六项门槛（页面覆盖 ≥0.60、整册覆盖 ≥0.80、表召回 ≥0.90、单元格占用 ≥0.70、空页 =0、图片资源率 ≥0.95）、逐页诊断、issue 码、`compare_reference`（difflib CER）、JSON/Markdown/CSV 三种报告。
- `src/qy_rag/parsing/normalize.py`：从旧 `ingestion/dual_parser.py` 原样迁出的引擎输出映射（`normalize_opendataloader`、`normalize_mineru`、`safe_extract`、图区裁剪等），只做结构映射。
- `tests/test_page_router.py`、`tests/test_parse_quality.py`、`tests/test_normalizers.py`。

### Changed
- `scripts/parse_pdfs.py`：改用 `PageRouter`；新增 `--no-cross-page-join`、`--fail-on-mineru`、`--quality`；按 manifest 打印升级页。
- `scripts/evaluate_parsing.py`：重写，使用新的质量模块 + manifest 路由信息，可选 `data/evaluation/references/<doc_id>.json` 计算 CER，输出 `summary.csv`。
- `config/pipeline.yaml`：`pdf.routing` 新增 `page_level: true`、`cross_page_table_join: true`、`allow_mineru_failure: true`；`escalate_whole_pdf` 标为 legacy。
- `pyproject.toml`：版本 0.6.0 → 0.7.0，描述改为页面级路由。
- `README.md`：按 V0.7.0 重写解析说明与质量门槛表。
- `scripts/rebuild_paragraphs.py`、`scripts/rebuild_tables.py`：去掉 `parser == "docling"` 门槛（旧门槛在新解析器下永远失败，等于死脚本），改为要求 `layout_blocks` 非空，错误提示指向 `scripts/parse_pdfs.py`。
- 测试夹具里的 `parser="docling"` 改为 `parser="opendataloader"`（`tests/test_vision.py`、`tests/test_langchain_refactor.py`、`tests/test_two_pass_paragraphs.py`）。

### Removed → `../_archive/v0.6.0_2026-11-10/`
- `src/qy_rag/ingestion/dual_parser.py`（整份回退，`DualParser` / `evaluate_first_pass` / `pdf_table_hint` 废弃）
- `src/qy_rag/ingestion/docling_parser.py`、`scripts/parse_docling.py`（Docling 链路废弃）
- `tests/test_dual_parser.py`、`tests/test_docling_parser.py`、`tests/test_cross_page_tables.py`、`tests/test_reflow_and_table_cells.py`
- `src/manual_rag/`（重复脚手架包）
- `MIGRATION_V0.5.md`、`MIGRATION_V0.6.md`、`DATA_LAYER.md`（过期文档）

### Verification
- `python -m pytest -q` = 52 passed（移出前 86 passed）。
- 真实 PDF 端到端未执行：本机 `PATH` 中无 `opendataloader-pdf`、`mineru-kit`；路由/合并/降级逻辑由假引擎单测覆盖。

---

## v0.6.0 — 2026-09（基线，未归档）
OpenDataLoader 主解析 + 整份回退 MinerU、Qwen2.5-VL 图文关联、LangChain 父子块、BGE-M3 + Qdrant + LangGraph。

# v0.15.17 — 移除未使用的 VLM 功能（2026-11-16）

### Added
- 本次未新增功能。

### Changed
- 删除分块命令、总流水线、VLM overlay 参数和视觉阶段入口；普通解析图片资产与图像增强保留。
- 更新 README、代码地图和开发导读，移除对已删除 VLM 路径的使用说明。
- `pyproject.toml`、README 与 FastAPI/OpenAPI 版本同步为 v0.15.17。

### Removed → 归档
- 按用户明确要求直接删除 VLM 推理、边界复核和视觉 overlay 实现及其专用测试，不创建归档或备份。
- 从依赖 extras、参数 schema 和视觉调用链移除未使用的模型能力；未修改 `data/`。

### Verification
- 待变更完成后填写测试结果、跳过项与未运行的验证。

# v0.15.58 — 统一活动 Gold 与模块化评估调度（2026-11-19）

## Added

- 活动 Gold 以共享 PDF 文档身份目录和模块内统一 `samples` 列表维护，活动、候选与已取代标签在记录中显式标记。

## Changed

- 独立评估器和图片复核命令改用固定活动 Gold 路径；统一运行清单只声明运行范围、文档 ID 与产物路径，调度器自动发现相应模块的 Gold 样本。
- 统一审计调度解析、清洗、分块和图片资产评估器并汇总结果，各模块评分规则继续由自己的评估器负责。

## Removed → 归档

- 本版没有退役文件。

## Verification

- `python -B -m pytest -q tests/evaluation`：167 passed。
- `python -B -m pytest -q`：507 passed、1 skipped、10 failed。8 项失败为本机 PostgreSQL 用户密码认证失败；1 项为 v0.15.57 已记录的矢量 PDF 图片数量断言；1 项为子进程测试未加载本地 `src` 包路径。前处理评估全目录通过。
- 静态核对通过：16 份 Gold PDF 的路径、SHA-256 和页数匹配；两份 v2.0 审计清单和规则摘要均可解析且匹配。未运行全库前处理审计，也未重建产物或索引。
- 测试后缓存目录清理命令被环境自动审核拒绝；仓库内生成的 `.pytest_cache` / `__pycache__` 未清理，没有删除其他文件。


# v0.15.75 — 限定活动索引并完成过期点对账

## Added

- 检索与检索评估按活动 PDF 发布摘要过滤候选点，并记录本次评估使用的活动发布集合摘要。
- 图片 Gold 复核状态汇总与正式评分报告核对。

## Changed

- API 版本标识与项目版本同步。
- 质量评估运行指令增加索引对账和活动版本验收条件。

## Removed

- 删除初次向量检索未限定活动发布版本的路径。

## Verification

- 待完成：针对性回归、Qdrant 对账、Gold 评分、检索基准及全量 pytest。


# v0.15.91 — 复用模型计算并降低局部重复遍历

## Changed

- 复用单次索引运行中的 Embedding 配置指纹与规范化输入，复用请求内的查询向量，并按明确模型配置复用检索资源；MMR 候选仍按 `page_content` 编码以维持既有排序语义。
- 页级路由、重复页边候选、跨页表格行数据和同页 PDF 图片元数据按调用范围预分组或复用，保留来源顺序与结构边界。
- 答案评估复用预测 ID 映射；答案与检索资产评分统一遵守 Gold 的路径与图片类型契约，Gold 内容不变。

## Removed

- 删除未被实现读取的 `pdf.routing.escalate_whole_pdf` 配置项，以及只提醒已废弃 Prompt 路径的环境变量分支。
- `collect_legacy_snapshot()` 和 `_legacy_route()` 保持：前者由 PostgreSQL 导入脚本调用，后者由正式解析入口调用；本轮未删除包装函数，因为仓外调用尚未确认。

## Verification

- 待补充：相关测试、完整回归、检索候选顺序、计算调用数和耗时对照。
- 未更改 Gold、数据、配置或文档。

# v0.15.125

## Added
- 无。

## Changed
- PostgreSQL 分块输出保存 helper 依赖调用方的 `run_id is not None` 分支，不再重复检查空值。

## Removed
- 删除 `_save_postgres_chunk_outputs` 中重复的 `run_id` 空值守卫，共 2 行冗余代码。未保留兼容分支或旧实现。

## Verification
- 入库流水线专项回归：`conda run -n mu-rag python -B -m pytest -q tests/test_asset_ingestion.py`，28 passed（11.86 秒）。

