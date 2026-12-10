# QY-RAG — 工业设备手册与售后知识库多模态 RAG 系统

**当前版本：v0.17.53**

QY-RAG 是一套面向工业设备技术手册、图纸与售后工单的本地化 RAG 问答系统，支持 **PDF / Word / Excel / 图片 / Markdown Wiki** 多格式解析、版面清洗、父子结构化分块、Qdrant 混合检索（Dense + Sparse + Rerank）、带精确出处与关联图纸的 Web 问答，以及多轮上下文改写。

---

## 一、环境准备

| 组件 | 要求 | 说明 |
| :--- | :--- | :--- |
| **Python** | `3.11` 或 `3.12` | 推荐使用 Conda 或 `venv` 隔离环境 |
| **Docker & Docker Compose** | 任意现代版本 | 用于一键启动 PostgreSQL 与 Qdrant |
| **Java（JRE 17+）** | 解析 PDF 时需要 | OpenDataLoader 本地 PDF 解析依赖 |
| **LibreOffice**（可选） | 解析 `.doc`/`.docx`/`.xls` 时需要 | 确保 `soffice` 在系统 `PATH` 中 |
| **GPU（可选）** | NVIDIA CUDA | 无 GPU 时全部命令改为 `--device cpu` 即可运行 |

---

## 二、从零部署与运行（7 步跑通）

### 第 1 步：克隆仓库并安装依赖

```bash
git clone https://github.com/jinpeng0857/RuiZhou.git
cd RuiZhou

# 创建并激活 Python 虚拟环境（以 Conda 为例，也可用 python -m venv .venv）
conda create -n qy-rag python=3.11 -y
conda activate qy-rag

# 安装核心依赖 + API / 清洗 / 检索 / PostgreSQL 扩展
pip install -e ".[api,cleaning,retrieval,postgresql]"
# 如需本地 MinerU 深度解析复杂 PDF / 扫描件，再额外安装：
# pip install -e ".[mineru]"
```

### 第 2 步：下载本地向量与重排模型

将以下两个开源模型下载到项目根目录的 `models/` 下（可使用 HuggingFace 或 ModelScope）：

- `models/bge-m3/`（`BAAI/bge-m3`，用于 Dense 向量与分块 Token 计数）
- `models/bge-reranker-v2-m3/`（`BAAI/bge-reranker-v2-m3`，用于检索结果精排）

### 第 3 步：配置 `.env` 环境变量

复制模板并按实际环境填写：

```bash
cp .env.example .env
```

打开 `.env`，至少填写以下两类必填项：

1. **PostgreSQL 凭据**（Docker Compose 与 Python 共用同一组配置）：
   ```env
   QY_RAG_PG_HOST=127.0.0.1
   QY_RAG_PG_PORT=5432
   QY_RAG_PG_DB=qy_rag
   QY_RAG_PG_USER=qy_rag
   QY_RAG_PG_PASSWORD=请设置一个本地密码
   ```
2. **回答生成大模型**（任意 OpenAI 兼容接口，远程端点须使用 `https://`，本地回环允许 `http://`）：
   ```env
   QY_RAG_ANSWER_API_URL=https://你的模型服务地址/v1
   QY_RAG_ANSWER_MODEL_ID=你的模型名称
   QY_RAG_ANSWER_API_KEY=你的API_KEY
   QY_RAG_ANSWER_TIMEOUT_SECONDS=120
   ```

### 第 4 步：启动 PostgreSQL 和 Qdrant

```bash
docker compose --env-file .env up -d postgres qdrant
docker compose --env-file .env ps postgres qdrant
```

等待 `postgres` 与 `qdrant` 状态变为 `healthy` / `running`。

### 第 5 步：放入知识库文档

将你的原始文档放入 `data/source_documents/` 目录：

- **PDF**：`data/source_documents/*.pdf`
- **Word / 图片**：`data/source_documents/*.{docx,doc,png,jpg,jpeg,svg,bmp,webp,tif,tiff}`
- **Excel**：`data/source_documents/*.{xlsx,xls}`
- **Markdown Wiki**：`data/source_documents/wiki/*.md`（文件头 Frontmatter 中需包含 `status: verified` 才会纳入入库）
- **可选人工说明**：纯矢量 CAD 图或复杂电路图可在同目录放同名 `<文件名>.notes.txt`（UTF-8），清洗阶段会自动注入检索上下文。

### 第 6 步：一键执行入库流水线（解析 → 清洗 → 分块 → 向量入库）

```bash
# 使用 GPU（无 GPU 请将 --device cuda 改为 --device cpu）
python -B scripts/run_pipeline.py --stage all --data-dir data --embedding-model models/bge-m3 --device cuda
```

> 也可以按阶段单独执行：`--stage parse` / `clean` / `chunks` / `index`。  
> 后续如果删除或替换了 `data/source_documents/` 中的文档，运行以下命令即可同步清理过期缓存、PostgreSQL 发布指针与 Qdrant 历史向量点：
> ```bash
> python -B scripts/sync_active_documents.py --data-dir data --apply
> ```

### 第 7 步：启动 Web 问答服务

```bash
python -m dotenv -f .env run --override -- python -m uvicorn qy_rag.api.main:app --host 127.0.0.1 --port 8000
```

启动成功后：
- **打开 Web 问答界面**：浏览器访问 `http://127.0.0.1:8000/`
- **健康检查**：`GET http://127.0.0.1:8000/health`（返回 `200 OK` 及超时预算）
- **依赖探活**：`GET http://127.0.0.1:8000/ready`（检查 PostgreSQL 与 Qdrant 连通性）

---

## 三、可选进阶功能

### 1. 常驻本地模型服务（消除冷启动）

如果频繁重启 Web 服务或执行检索脚本，可单独启动常驻模型服务，避免每次重新加载 BGE-M3 与 Reranker：

```bash
python -B scripts/run_model_server.py --embedding-model models/bge-m3 --reranker-model models/bge-reranker-v2-m3 --device cuda --host 127.0.0.1 --port 8001
```

然后在 `.env` 中设置 `QY_RAG_MODEL_SERVER_URL=http://127.0.0.1:8001` 即可自动复用。

### 2. 售后工单脱敏与结构化 Wiki 生成

支持将 Excel 售后工单脱敏并按机型导出为“故障现象 → 可能原因 → 处理方法”结构化 Wiki：

```bash
python -B scripts/process_work_orders.py <工单.xlsx> --split-by-model-dir data/source_documents/wiki --top-models 10
```

生成的 Wiki 默认状态为 `status: unverified`，人工复核无误后改为 `status: verified`，再运行第 6 步入库即可。只读结构检查：

```bash
python -B scripts/validate_wiki.py data/source_documents/wiki/<file>.md --data-dir data
```

---

## 四、目录结构

```text
.
├── config/          # 流水线配置（pipeline.yaml 等）
├── docs/            # 架构说明、数据契约与 Wiki 模板
├── models/          # 本地 Embedding / Reranker 模型目录（需自行下载）
├── scripts/         # 解析、清洗、分块、索引、清理与模型服务 CLI
├── src/qy_rag/      # 生产核心代码（parsing / ingestion / retrieval / agent / api / storage）
├── compose.yaml     # PostgreSQL + Qdrant 容器编排
├── pyproject.toml   # 项目元数据与依赖声明
└── .env.example     # 环境变量配置模板
```

详细数据结构与接口约定见 [docs/data_contract.md](docs/data_contract.md) 与 [docs/技术架构与实现说明.md](docs/技术架构与实现说明.md)。
