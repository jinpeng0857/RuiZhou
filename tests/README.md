# 测试目录约定

`tests/` 保存数据契约、单元、集成和真实问题回归测试。新增测试按主要验证目标放入对应子目录；一个测试只保留一份，不因同时覆盖多个阶段而复制。

## 分类

| 目录 | 用途 | 当前已有测试示例 |
|---|---|---|
| [`contract/`](contract/README.md) | 验证跨模块字段含义、类型、坐标/编号、缺失值、序列化及来源关系。跨模块数据修改必须增加或更新契约断言。 | `test_evidence_schema.py`、`test_evidence_manifest.py`、`test_figure_manifest.py`、`test_parser_provenance.py` |
| [`unit/`](unit/README.md) | 隔离验证单个解析、清洗、分块、资产或评估函数的输入输出和边界。 | `test_normalizers.py`、`test_page_router.py`、`test_layout_cleaning.py`、`test_structured_chunking.py`、`test_asset_ingestion.py`、[`test_retrieval_parameter_validation.py`](unit/test_retrieval_parameter_validation.py) |
| [`integration/`](integration/README.md) | 验证多个阶段、存储适配器、CLI/API 或文件产物之间的交互。 | `test_run_pipeline_cli.py`、`test_build_chunks_cli.py`、`test_vector_ingestion.py`、`test_postgres_storage.py`、`test_evidence_retrieval.py`、`test_image_api.py`、[`test_retrieval_parameter_entrypoints.py`](integration/test_retrieval_parameter_entrypoints.py) |
| [`regression/`](regression/README.md) | 固定已确认的真实问题，验证原问题可被复现，且修复后输出内容满足预期。 | `test_parser_continuity_regressions.py`、`test_accuracy_guardrails_v094.py`、`test_two_pass_paragraphs.py` |
| [`evaluation/`](evaluation/) | 验证解析、清洗、分块、图片资产评估器及其公式、对齐和异常边界。 | `test_parsing.py`、`test_cleaning.py`、`test_chunking.py`、`test_assets.py` |

目前不少测试仍位于 `tests/` 根目录。这里的分类表用于发现和新测试放置，不表示现有文件已经搬入子目录。不得复制现有测试来填充新目录；逐步迁移需单独检查 pytest 发现、导入、夹具路径和运行结果。

## 编写要求

- 修复 Bug 时，先添加能复现问题的断言，再修改实现；正常输入和相关异常输入都要覆盖。
- 断言实际输出字段、内容、来源和异常结果；仅确认函数没有抛错不算充分验证。
- 真实问题回归测试记录输入来源、文档版本或 SHA-256、相关页/元素、旧故障表现及修复后的预期输出。测试报告不得把 `skip` 计为通过。
- 测试只使用与当前问题相关的边界条件，不为假设中的未来功能增加用例。
- 真实 PDF 和业务资料属于 `data/` 数据，不复制到测试目录。需要真实样本时按 SHA-256 从既有数据定位；样本缺失时说明并跳过该真实样本回归，不能换成假样本后声称真实问题已验证。
- 外部数据库、向量服务、模型或网络依赖必须说明测试范围和隔离方式；离线单元测试不可冒充真实服务集成验收。

默认测试发现目录仍是整个 `tests/`，定义见 `pyproject.toml`。本次新增分类说明不改变 pytest 配置或测试执行方式。
