# QY-RAG 运行手册

**当前版本：v0.17.81**

### 流式回答的性能日志

刷新 Web API 进程后，正式回答的流式请求会发送 `stream_options.include_usage=true`。上游需接受此参数。保持原有 SSE 结构，返回的 `token_usage` 可能包含改写用量。单独分析正式生成时，在 INFO 日志中查看 `qy_rag.agent.answerer` 的 `generation_metrics`。

- `prompt_tokens`、`completion_tokens`、`reasoning_tokens` 取自上游，未提供为 null。`finish_reason` 只记录标准值，length 表示触及长度限制。
- `ttft_ms` 为请求开始至首个正文分片的毫秒数，`total_ms` 包含首字等待和回答校验。`output_tokens_per_s` 用输出 Token 数除以总秒数，不能当作纯解码速率。
- `delta_count` 统计非空正文分片。`max_gap_ms` 统计服务端读取相邻正文分片的最大间隔，少于两片时为 null，包含网络和转发等待。证据不足直接返回时不产生生成记录。

以下命令在同一个 PowerShell 窗口中按顺序执行。先把原始资料放进项目的 `data/source_documents` 目录；当前流水线支持 **PDF（`.pdf`）、Word（`.docx`/`.doc`，系统自动转 PDF 后解析）、图片（`.png`/`.jpg`/`.jpeg`/`.svg`/`.bmp`/`.webp`/`.tif`/`.tiff`，系统自动转 PDF 后走 MinerU 解析）、Excel（`.xlsx`/`.xls`，直接结构化读取工作表、合并单元格与多行复合表头）以及 Markdown Wiki（`data/source_documents/wiki/*.md`，直接纳入解析与入库）**。
- 若为纯矢量 CAD 图或复杂电路图，可在 `data/source_documents/` 放置同名 `<stem>.notes.txt`（UTF-8）补充人工说明，清洗阶段会自动注入检索上下文。
- 删改源文档后可运行 `python -B scripts/sync_active_documents.py --data-dir data --apply` 一键清理过期磁盘缓存、PostgreSQL 发布指针与 Qdrant 向量点。
- 历史向量清理会保留当前发布、待发布/重试代次及身份不明确的点，并单列 `protected` 数量。清理与 API、索引、检索评估通过集合锁协调；部署本次更新后须重启相关进程，本地模式使用同一 `DATA_DIR`。
- 评测代码已独立至仓库顶层 `evaluation/` 目录，与 `src/qy_rag/` 生产代码解耦。
- Linux / Docker 服务器部署如需转换 Word 或 `.xls`，请安装 `libreoffice-writer` 与 `libreoffice-calc`（确保 `soffice` 在 `PATH` 中）。

## 1. 激活 Conda 环境并进入项目

```powershell
conda activate mu-rag
Set-Location 'C:\Users\33502\Desktop\AI问答系统\qy_rag'
```

## 2. 启动 PostgreSQL 和 Qdrant

```powershell
docker compose --env-file .env up -d postgres qdrant
docker compose --env-file .env ps postgres qdrant
```

Compose 保留现有 PostgreSQL 服务和数据卷。等 PostgreSQL 显示 `healthy` 后，首次运行测试前显式初始化测试库。该命令可重复执行，已有 `qy_rag_test` 时只报告其存在。测试连接只会指向 `qy_rag_test`，测试库缺失时会提示重新运行初始化命令。

```powershell
python -B scripts/init_test_database.py
python -B -m pytest -q tests/test_postgres_storage.py
```

## 3. 一键执行：解析 → 清洗 → 分块 → 入库

按文件后缀自动分发：PDF 走 ODL/MinerU 路由，Word（`.docx`/`.doc`）与图片（`.png`/`.jpg`/`.svg` 等）自动转存为 `data/converted_pdfs/<stem>_<ext>.pdf` 后按标准 PDF 路径解析，Excel（`.xlsx`/`.xls`）直接结构化提取工作表、合并单元格与多行复合表头。

确认 CUDA 可用（无 GPU 时将后续命令中的 `--device cuda` 改为 `--device cpu`）：

```powershell
python -c "import torch; print(torch.cuda.is_available()); print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CUDA unavailable')"
```

Windows PowerShell 一键串联执行（任一步失败自动中止）：

```powershell
python -B scripts/parse_pdfs.py --data-dir data; if ($?) { python -B scripts/clean_layouts.py --data-dir data }; if ($?) { python -B scripts/build_chunks.py --data-dir data --require-cleaned --embedding-model models/bge-m3 --collection qy_rag_chunks_v1 }; if ($?) { python -B scripts/index_chunks.py --data-dir data --embedding-model models/bge-m3 --device cuda --qdrant-url http://127.0.0.1:6333 --collection qy_rag_chunks_v1 }
```

若删除或替换了 `data/source_documents/` 中的旧文档，可执行一键清理过期缓存、PostgreSQL 发布指针与 Qdrant 向量点：

```powershell
python -B scripts/sync_active_documents.py --data-dir data --apply
```

## 4. 启动服务（建议分两个终端运行）

### 终端 1：启动本地常驻模型服务（Embedding + Reranker 预热）

单独启动本地常驻模型服务，启动时一次性预热加载 BGE-M3 与 BGE-Reranker，消除 Web 服务重启或评测时的冷启动耗时（默认监听 `127.0.0.1:8001`，无 GPU 时改为 `--device cpu`）：

```powershell
python -B scripts/run_model_server.py --embedding-model models/bge-m3 --reranker-model models/bge-reranker-v2-m3 --device cuda --host 127.0.0.1 --port 8001
```

在 `.env` 中配置 `QY_RAG_MODEL_SERVER_URL=http://127.0.0.1:8001` 后，Web 服务与索引/检索脚本将自动复用该常驻模型服务（健康检查：`http://127.0.0.1:8001/health`）。

### 终端 2：启动 Web / HTTP 问答服务

确认 `.env` 已配置 `QY_RAG_ANSWER_API_URL`、`QY_RAG_ANSWER_MODEL_ID`（及所需的 `QY_RAG_ANSWER_API_KEY`）。远程模型端点必须使用 HTTPS；仅 localhost/loopback 允许 HTTP。

```powershell
python -m dotenv -f .env run --override -- python -m uvicorn qy_rag.api.main:app --host 127.0.0.1 --port 8000
```

- 问答生成超时由 `.env` 中的 `QY_RAG_ANSWER_TIMEOUT_SECONDS`（默认 `60`）控制；`GET /health` 同步返回 `answer_timeout_seconds` 与 `client_timeout_seconds`（模型超时 + 15 秒网络余量），Web 前端自动对齐该超时阈值。
- 详细字段与图文关联契约见 [数据契约](docs/data_contract.md)。

## 5. 批量问答采集与自动评测

### 批量采集 Web 问答结果（60 题）

在 Web 服务运行状态下，调用 `/answer/stream` 批量跑完 60 题并落盘 JSON / Markdown（自动处理 `[接上一轮 Qxx]` 多轮追问；加 `--resume` 可断点续跑）：

```powershell
python -B scripts/run_web_qa_batch.py --base-url http://127.0.0.1:8000
```

### 运行 Judge 自动评审打分（C/M/F/A/R）

按 C/M/F/A/R 维度对批量预测结果打分并输出评审报告（加 `--resume` 可断点续跑）：

```powershell
python -B scripts/evaluate_rag.py --gold data/evaluation/answer_quality/gold_set.json --predictions data/evaluation/answer_quality/web_qa_60_results.json --output-dir data/evaluation/judge --workers 4
```

## 6. 售后工单脱敏与结构化 Wiki 生成

将售后 Excel 或 CSV 全量按故障主题导出到独立待审目录。每个案例保留机型、故障现象、现场检查、处理方式、配件和出现次数。检修保养单独归类，未匹配的故障进入其他故障排查。

```powershell
python -B scripts/process_work_orders.py "data\raw_work_orders\售后服务工单-20261110102224.xlsx" -o data/orders/cases.csv --split-by-topic-dir data/orders/topics
```

旧的按机型拆分与数量限制参数已移除。每批使用空的待审目录，审核后只发布本批生成的文件，避免上次的空缺主题残留。替换旧版前备份和核对人工补充，发布后核对新文档再停用旧发布。清洗表与过滤表可能含业务信息，仅限受控本地审计，勿作为知识库源文件。以来源行号核对有效行、过滤行及重复次数，案例编号为本批第一条来源行号。

生成的 Wiki 初始状态为 `unverified`。人工核验后将文件头改为 `status: verified` 即可按第 3 节流程入库。如需只读检查文件结构、关联图片或零件标号：

```powershell
python -B scripts/validate_wiki.py data/source_documents/wiki/<file>.md --data-dir data
```
