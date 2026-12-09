# Changelog

## v0.17.41
- **依赖补齐**：在 `pyproject.toml` 与 `requirements.txt` 中补齐 `markdown-it-py`、`openpyxl`、`fastembed` 与 `psycopg[binary]`；从 `requirements.txt` 移除默认安装的 `mineru` 及失效的 `requirements-mineru.txt` 注释引用。
- **Wiki 入库门禁**：`src/qy_rag/ingestion/pdf_discovery.py` 的 `discover_documents()` 增加 `is_verified_markdown()` 校验，仅允许 Frontmatter 声明 `status: verified` 的 Markdown Wiki 纳入解析与入库，自动过滤 `draft` 草稿。
- **公开仓库清理**：移除 `docs/` 目录及 README 中的断链，更新 README 安装命令并同步版本号至 `0.17.41`。

## v0.17.40
- **非 PDF 资产处理修复**：`src/qy_rag/ingestion/assets.py` 中对非 `.pdf` 源文件（如 `.md`、`.xlsx`）跳过 `pymupdf.open` 内嵌图片检查与矢量页渲染，修复 Markdown 入库时误报 `Unable to inspect embedded PDF images` 导致索引未发布的问题。

## v0.17.39
- **Wiki 治理脚本**：新增 `scripts/export_top_wiki_models.py`、`scripts/suggest_wiki_diagram_links.py`、`scripts/validate_wiki.py`，支持高频机型清单导出、图件候选提取与 Wiki 转正门控校验。

## v0.17.38
- **机型匹配与隔离**：新增 `src/qy_rag/retrieval/model_matching.py`，在检索层接入 Wiki `models` 双轨提取与 5 档机型加权/隔离逻辑，补齐 `DocumentRecord.applicable_models` 与 chunk 元数据透传。

## v0.17.37
- **资产路径解析修复与巡检**：修复 `src/qy_rag/ingestion/assets.py` 相对路径双重拼接问题，新增 `scripts/check_manual_assets.py` 只读巡检脚本。

## v0.17.36
- 公开仓库初始脱敏发布版本。
