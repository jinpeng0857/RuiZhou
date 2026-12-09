# QY-RAG

**当前版本：v0.17.45**

本地化多格式文档解析、混合检索（Dense + Sparse + Rerank）与带证据引用的 RAG 问答系统。

支持源文档格式：
- **PDF**（`.pdf`）：OpenDataLoader + MinerU 页面级路由解析
- **Word**（`.docx` / `.doc`）与**图片**（`.png` / `.jpg` / `.jpeg` / `.svg` / `.bmp` / `.webp` / `.tif` / `.tiff`）：自动转 PDF 后进入标准解析管线
- **Excel**（`.xlsx` / `.xls`）：直接结构化提取工作表、合并单元格与多行复合表头
- **Markdown Wiki**（`data/source_documents/wiki/*.md`）：基于 AST 直接解析（Frontmatter 需包含 `status: verified` 才会纳入解析）

---

## 环境要求

- **Python**：`3.11` 或 `3.12`（不支持 3.13+）
- **Docker & Docker Compose**：用于启动 PostgreSQL 16 与 Qdrant
- **Java >= 11**：`opendataloader-pdf` 解析 PDF 时需要 `java` 在 `PATH` 中
- **可选 — GPU（CUDA）**：向量编码与重排推荐 NVIDIA GPU；无 GPU 可使用 `--device cpu`
- **可选 — LibreOffice**：Linux / Docker 环境下解析 `.docx` / `.doc` / `.xls` 时需安装 `libreoffice-writer` 与 `libreoffice-calc`（确保 `soffice` 在 `PATH` 中）
- **可选 — OpenAI 兼容大模型接口**：用于 `POST /answer` 问答生成（远程端点必须使用 HTTPS，仅 `localhost` / `127.0.0.1` 允许 HTTP）

---

## 从零跑通指南

### 1. 克隆仓库并安装依赖

```bash
git clone https://github.com/jinpeng0857/RuiZhou.git qy_rag
cd qy_rag
```

创建并激活 Python 3.11 环境（以 Conda 为例，也可用 `venv`）：

```bash
conda create -n qy-rag python=3.11 -y
conda activate qy-rag
```

安装依赖（如需 GPU 加速，请先按本机 CUDA 版本安装 PyTorch，再执行下面命令）：

```bash
pip install -e ".[api,postgresql,retrieval,cleaning]"
pip install -r requirements.txt
```

> **提示**：如仅先跑通 Markdown / Excel 或简单 PDF，可不单独配置 MinerU；如需 MinerU 复杂表格兜底，建议在独立环境中安装 `mineru` 并通过 `--mineru-executable` 或环境变量 `MINERU_EXECUTABLE` 指定路径。

---

### 2. 准备本地向量与重排模型

流水线默认使用本地 BGE 模型，请将以下两个模型下载到仓库的 `models/` 目录下：

- `models/bge-m3`（对应 `BAAI/bge-m3`）
- `models/bge-reranker-v2-m3`（对应 `BAAI/bge-reranker-v2-m3`）

确保目录结构如下：

```text
models/
├── bge-m3/
│   ├── config.json
│   └── ...
└── bge-reranker-v2-m3/
    ├── config.json
    └── ...
```

---

### 3. 配置环境变量

复制模板并编辑 `.env`：

```bash
cp .env.example .env
```

至少填写以下必填项：

```dotenv
# PostgreSQL 密码（Compose 与 Python 共用）
QY_RAG_PG_PASSWORD=your_local_pg_password

# 问答生成模型（OpenAI 兼容接口）
QY_RAG_ANSWER_API_URL=https://your-llm-endpoint.example/v1
QY_RAG_ANSWER_MODEL_ID=your-model-id
QY_RAG_ANSWER_API_KEY=your-api-key
```

> 如需对纯矢量 CAD 爆炸图启用 VLM 提取，可再补充 `.env` 中的 `VLM_API_URL`、`VLM_API_KEY` 与 `VLM_MODEL_ID`。

---

### 4. 启动 PostgreSQL 和 Qdrant

```bash
docker compose --env-file .env up -d postgres qdrant
docker compose --env-file .env ps postgres qdrant
```

等待 `postgres` 状态变为 `healthy`，`qdrant` 正常监听 `127.0.0.1:6333`。

---

### 5. 放入待入库的源文档

创建源文档目录并放入至少一份文档：

```bash
mkdir -p data/source_documents/wiki
```

- PDF / Word / Excel / 图片直接放到 `data/source_documents/`。
- Markdown 文档放到 `data/source_documents/wiki/`，并在文件顶部声明 `status: verified`，例如 `data/source_documents/wiki/demo.md`：

```markdown
---
status: verified
models: ["DEMO-100"]
---

# 常见故障排查

## 无法开机
1. 检查电源线是否插紧。
2. 检查急停按钮是否已复位。
```

---

### 6. 运行完整入库流水线

按顺序执行 **解析 → 清洗 → 分块 → 向量入库**（无 GPU 时将第 4 步的 `--device cuda` 改为 `--device cpu`）：

```bash
# 1) 解析源文档
python -B scripts/parse_pdfs.py --data-dir data --config config/pipeline.yaml

# 2) 清洗解析结果
python -B scripts/clean_layouts.py --data-dir data --config config/pipeline.yaml

# 3) 分块并写入 PostgreSQL
python -B scripts/build_chunks.py --data-dir data --embedding-model models/bge-m3 --collection qy_rag_chunks_v1 --require-cleaned

# 4) 生成向量并写入 Qdrant
python -B scripts/index_chunks.py --data-dir data --embedding-model models/bge-m3 --device cuda --qdrant-url http://127.0.0.1:6333 --collection qy_rag_chunks_v1
```

---

### 7. 启动问答服务并验证

**可选 — 启动本地常驻模型服务（消除冷启动）**：如需避免每次重启服务或运行脚本时重复加载 BGE-M3 与 BGE-Reranker，可在独立终端启动常驻模型服务（无 GPU 时将 `--device cuda` 改为 `--device cpu`），并在 `.env` 中设置 `QY_RAG_MODEL_SERVER_URL=http://127.0.0.1:8001`：

```bash
python -B scripts/run_model_server.py --embedding-model models/bge-m3 --reranker-model models/bge-reranker-v2-m3 --device cuda --host 127.0.0.1 --port 8001
```

启动 HTTP / Web 服务：

```bash
python -m dotenv -f .env run --override -- python -m uvicorn qy_rag.api.main:app --host 127.0.0.1 --port 8000
```

验证服务：
- 浏览器访问 `http://127.0.0.1:8000` 打开 Web 问答页面。
- 健康与就绪检查：`curl http://127.0.0.1:8000/health`、`curl http://127.0.0.1:8000/ready`。

---

## 日常维护

- **删改源文档后同步清理**：若删除或替换了 `data/source_documents/` 中的文档，运行以下命令清理过期缓存、PostgreSQL 发布指针与 Qdrant 向量点：
  ```bash
  python -B scripts/sync_active_documents.py --data-dir data --apply
  ```
- **Wiki 草稿校验与转正**：
  ```bash
  python -B scripts/validate_wiki.py data/source_documents/wiki/<file>.md --data-dir data --promote --verified-by "<核验人>"
  ```
