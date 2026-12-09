# QY-RAG 运行手册

**当前版本：v0.17.40**

以下命令在同一个 PowerShell 窗口中按顺序执行。先把原始资料放进项目的 `data/source_documents` 目录；当前流水线支持 **PDF（`.pdf`）、Word（`.docx`/`.doc`，系统自动转 PDF 后解析）、图片（`.png`/`.jpg`/`.jpeg`/`.svg`/`.bmp`/`.webp`/`.tif`/`.tiff`，系统自动转 PDF 后走 MinerU 解析）、Excel（`.xlsx`/`.xls`，直接结构化读取工作表、合并单元格与多行复合表头）以及 Markdown Wiki（`data/source_documents/wiki/*.md`，直接纳入解析与入库）**。
- 若为纯矢量 CAD 图或复杂电路图，可在 `data/source_documents/` 放置同名 `<stem>.notes.txt`（UTF-8）补充人工说明，清洗阶段会自动注入检索上下文。
- 删改源文档后可运行 `python -B scripts/sync_active_documents.py --data-dir data --apply` 一键清理过期磁盘缓存、PostgreSQL 发布指针与 Qdrant 向量点。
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

按文件后缀自动分发：PDF 走 ODL/MinerU 路由，Word（`.docx`/`.doc`）与图片（`.png`/`.jpg`/`.svg` 等）自动转存为 `data/converted_pdfs/<stem>_<ext>.pdf` 后按标准 PDF 路径解析，Excel（`.xlsx`/`.xls`）直接结构化提取工作表、合并单元格与多行表头。

Windows PowerShell 一键串联执行（任一步失败自动中止）：

```powershell
python -B scripts/parse_pdfs.py --data-dir data; if ($?) { python -B scripts/clean_layouts.py --data-dir data }; if ($?) { python -B scripts/build_chunks.py --data-dir data --require-cleaned --embedding-model models/bge-m3 --collection qy_rag_chunks_v1 }; if ($?) { python -B scripts/index_chunks.py --data-dir data --embedding-model models/bge-m3 --collection qy_rag_chunks_v1 }
```

若删除或替换了 `data/source_documents/` 中的旧文档，可执行一键清理过期缓存、PostgreSQL 发布指针与 Qdrant 向量点：

```powershell
python -B scripts/sync_active_documents.py --data-dir data --apply
```

分步执行命令如下：

```powershell
python -B scripts/parse_pdfs.py --data-dir data --config config/pipeline.yaml
```

## 4. 清洗解析结果

```powershell
python -B scripts/clean_layouts.py --data-dir data --config config/pipeline.yaml
```

## 5. 分块并写入 PostgreSQL

```powershell

python -B scripts/build_chunks.py --data-dir data --embedding-model models/bge-m3 --collection qy_rag_chunks_v1 --require-cleaned

```

## 6. 用 GPU 生成向量并写入 Qdrant

入库按 PostgreSQL 登记的原始文件路径核对 SHA-256，不按 PDF 后缀过滤 Word、图片等来源。源文件移动时，先确认字节摘要一致再修正登记路径；已被替代的来源须退役其活动版本及当前块，不能把不同内容绑定到旧摘要。

先确认当前环境能使用 CUDA。第一行输出应为 `True`，第二行是显卡名称。

```powershell
python -c "import torch; print(torch.cuda.is_available()); print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CUDA unavailable')"
```

```powershell
python -B scripts/index_chunks.py --data-dir data --embedding-model models/bge-m3 --device cuda --qdrant-url http://127.0.0.1:6333 --collection qy_rag_chunks_v1
```

索引成功后再启动问答。若当前环境只能用 CPU，将 `--device cuda` 改成 `--device cpu`，并在下一步将 `EMBEDDING_DEVICE` 设为 `cpu`。

## 7. 启动 Web / HTTP 问答服务

确认项目 `.env` 已填写获准使用的 `QY_RAG_ANSWER_API_URL` 和 `QY_RAG_ANSWER_MODEL_ID`，需要认证时也填写 `QY_RAG_ANSWER_API_KEY`。远程模型端点必须使用 HTTPS；仅 localhost/loopback 允许 HTTP。问答请求会将问题和命中文档证据发送给该端点。

python -m dotenv -f .env run --override -- python -m uvicorn qy_rag.api.main:app --host 127.0.0.1 --port 8000

### 检索评估（GPU）

索引完成后运行，评估生产检索图的混合检索与本地重排。

混合检索默认召回 Dense Top-20 和 Sparse Top-20，两路合计最多 40 条候选；融合与分组后交给精排，最终默认最多返回 8 条证据。

```powershell

python -m dotenv -f .env run --override -- python -B scripts/run_answer_quality_retrieval.py --gold data/evaluation/answer_quality/answer_set.json --freeze data/evaluation/answer_quality/FREEZE.md --embedding-model models/bge-m3 --qdrant-url http://127.0.0.1:6333 --collection qy_rag_chunks_v1 --device cuda --mode hybrid --top-k 8 --data-dir data --out data/evaluation/answer_quality/runs/hybrid_rrf_rerank_top6.json
```

报告 `metadata` 记录实际使用的 `reranker_model_path`、`dense_weight`、`sparse_weight`、`min_rerank_score` 和 `rerank_relative_ratio`；未启用的参数为 `null`。重排始终保留第一名，其余候选须满足 `score >= max(min_rerank_score, top1_score * rerank_relative_ratio)`。

### Web运行指令
```powershell
python -m dotenv -f .env run --override -- python -m uvicorn qy_rag.api.main:app --host 127.0.0.1 --port 8000
```
- 问答生成超时由 `.env` 中的 `QY_RAG_ANSWER_TIMEOUT_SECONDS`（默认 `60`）控制；`GET /health` 同步返回 `answer_timeout_seconds` 与 `client_timeout_seconds`（模型超时 + 15 秒网络余量），Web 前端自动对齐该超时阈值。


## v0.16.0 图文关联更新

图片关系由解析来源、表格行、显式图号和唯一几何候选建立，父块汇总，子块按来源及字符范围筛选。答案引用经过校验后，程序返回全部关联图片；同一图关联多个引用时返回 `evidence_ranks`，前端默认折叠完整图片列表。

模型草稿现在只有 `status`、`answer`、`citation_numbers` 三字段，不接受旧 `image_refs`。检索评测已删除 `--max-window-images`，Dense 与 Hybrid 共用关系解析逻辑。

升级需要按第 5、6 节生成新分块并索引发布，再重启 Web 服务。新分块阶段缓存版本会使旧缓存失效；PDF、原图、Gold 和有效旧代次不删除。无需数据库表结构迁移。未重建索引及重启的进程仍使用旧产物/代码，不能视为新版验收。

详细字段见 [数据契约](docs/data_contract.md)。


## 8. 售后工单脱敏与结构化 Wiki 草稿生成

纯本地执行（不联网），自动删除工单编号/时间/师傅等敏感列、过滤非故障工单（培训、装机、看场地、垫板更换；命中明确故障信号词时自动豁免）、按基础型号合并并参照 `docs/wiki_template.md` 导出“故障现象 → 可能原因 → 处理方法”结构化 Wiki 草稿：

```powershell
python -B scripts/process_work_orders.py "data\raw_work_orders\售后服务工单.xlsx" --split-by-model data/source_documents/wiki --top-models 10
```

人工抽检核验无误后，可将对应 Wiki 草稿 Frontmatter 中的 `status: draft` 改为 `verified`，再按第 3 节流水线同步入库。
