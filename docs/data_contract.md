# QY-RAG 数据契约与兼容范围（v1.0，待实施与验收）

> 适用：解析 → 清洗 → 逻辑恢复 → 父子分块 → 图片资产 → Embedding/入库 → 证据引用。
>
> 本文件规定**跨模块必须保持的事实与接口**，不固定解析算法、阈值或旧产物内容。此规范参照当前项目 `src/qy_rag/schemas/document.py`、`schemas/evidence.py`、`ingestion/langchain_pipeline.py` 等编写；**它是目标契约，不代表全部已由代码实现或通过测试**。

## 1. 规则优先级和边界

1. **事实正确性和来源可追溯** > 当前正式生产接口稳定性 > 实现细节与性能 > 历史测试快照。
2. 任何阶段不得把异常、未识别内容、缺失来源伪装成正常空结果；无法确认时应记录失败或待复核。
3. **固定数据语义，不固定算法**。阈值、切分长度、路由策略、模型、缓存策略可以调整；页码、坐标、来源关系等语义不可擅自改变。
4. `schemas/` 的正式模型和本文件是契约源；若两者不一致，先明确差异、更新契约与模型并补测试，禁止默默让一方“兼容”另一方。
5. 仅对当前任务实际经过的边界实施验证，不因可能的未来需求添加模型、抽象层或兼容分支。

## 2. 当前主要载体和字段

| 数据边界 | 当前主要载体 | 必须保留的关键字段 / 语义 |
|---|---|---|
| PDF → 统一解析 | `DocumentRecord` / JSON | `doc_id`、`source_path`、`pages`、`layout_blocks`、`tables`、`figures`、`warnings`；每页准确映射到原 PDF |
| 原始资料目录 | `data/source_documents/` 中的 PDF、Word 和独立图片 | `data_dir` 仍是数据根目录；PDF 发现只读取 `source_documents` 当前层，不扫描旧根目录或生成产物。原件移动保持字节摘要及文档身份不变，现有布局、资产、父子块、Gold 定位及持久化来源路径同步更新；历史运行报告保留当时记录。 |
| 解析 → 清洗 | `DocumentRecord` / JSON | 原始物理块 ID、来源页码、顺序、坐标、表格单元格与图片来源 |
| 清洗 → 逻辑恢复 | `DocumentRecord` / JSON | 物理记录仍可回溯；`paragraphs`/`logical_tables` 等逻辑视图指向原始块或单元格 |
| 逻辑恢复 → 分块 | LangChain `Document` / 父子 JSONL | `page_content: str`、`metadata`；文档身份、元素类型、所属章节与来源信息 |
| 分块 Token 计量 | `run_ingestion(model_path=...)` | 入库使用指定的本地 tokenizer 目录；目录缺失时抛出 `FileNotFoundError`，不回退到字符计数 |
| 分块 → 检索 | 子块 `metadata` | `doc_id`、`chunk_id`、`parent_id`、`element_type`、`page_numbers`、存在时的 `section_id`、`heading_path`、`source_unit_ids`、`source_spans`；表格保留 `table_id`、`source_table_ids`、`cell_ids`、`cell_provenance`；图片保留 `figure_ids` 与资产引用 |
| 分块产物提交 | UTF-8 父块 JSONL、子块 JSONL 与分块收据 | 收据最后安装，并记录两份 JSONL 的 SHA-256。读取端核对两份摘要后才接收同批产物。资产失败时仍写成套收据，空缓存指纹禁止复用。PostgreSQL 缓存命中仅在同一 PDF 发布摘要、分块内容与元数据一致且现有向量发布已同步时复用；否则开启新代次。 |
| 发布身份 | 分块 metadata、PostgreSQL 版本、Qdrant payload | 发布使用源 PDF 字节摘要。有解析清单时须核对登记摘要。索引阶段核对原件，缺摘要的可向量化子块记录失败，摘要冲突拒绝写入。 |
| Qdrant 发布过滤 | 点 payload | `release_id` 是源 PDF 字节的 64 位小写 SHA-256，`index_generation` 区分同一 PDF 的索引代次。首轮查询按发布快照中的文档、摘要和代次配对过滤，邻块还须同父块。升级前的活动点以缺失的代次字段区分。 |
| 重复页识别 | `PageEquivalenceGroup` | 同一 `doc_id` 内页面 RGB 像素 SHA-256 完全相同的物理页组；最小物理页码为代表页 |
| 重复块合并 | 子块 `metadata` | `duplicate_group_id` 标识唯一向量组；`duplicate_sources` 保存原 chunk、父块、页码和结构来源 |
| 图片资产 → 分块/引用 | 文件 + `asset_ref` + 资产清单 | 图片文件可解析、来源位置可回溯；原图独立保留，增强图不可取代原图 |
| 检索 → 图片命中评分 | Gold 的 `expected_assets[].path` 与检索的 `asset_references[]`，均为字符串路径 | 图片路径比较以数据根目录相对路径 `assets/...` 为准，项目根目录相对路径 `data/assets/...` 归到同一形式；保留完整目录和文件名，非图片资产不计入分母 |
| 检索评测 → 报告 | UTF-8 JSON 的 `metadata` | `reranker_model_path`（本次实际重排模型绝对路径）、`dense_weight` / `sparse_weight`（实际 RRF 权重）、`min_rerank_score` / `rerank_relative_ratio`（实际绝对及相对阈值）均为必填字段；路径为字符串或 `null`，数值为 JSON number 或 `null`。无重排器时模型及阈值为 `null`，稠密模式下融合权重为 `null`。重排保留第一名，其余候选分数须不低于 `max(min_rerank_score, top1_score * rerank_relative_ratio)`。 |
| 图片资产 → 入库结果 | `run_ingestion()` 返回的可 JSON 序列化字典 | `status` 无资产失败时为 `succeeded`，有资产或绑定失败时为 `partial`；异常仍抛出并由 CLI 以失败状态退出。`document_asset_failures` 为必填数组，无失败时为空。每条复用 `VectorPageRenderFailure`，必填非空字符串 `doc_id`、`source_pdf_name`、`source_pdf_path`、`error_type`、`failure_reason`，始终输出 `page_no`（从 1 开始的原 PDF 物理页码或 JSON `null`） |
| 图片资产 → 前处理评估 | `asset_failures` 绑定的 UTF-8 JSONL | 每条失败记录含 `doc_id`、`error_type`、`failure_reason`，并以 `element_id`、`figure_id`、`asset_id`、`source_id` 之一定位源图；整页矢量失败可用 `page_no` 定位。若同一来源也有成功清单记录，须提供 `final_status`（`success/succeeded/failure/failed`）消除冲突 |
| 证据引用 | `SourceAnchor` / `Citation` | `doc_key`、`release_id`、`anchor_id`、`page_no`，以及实际存在的 bbox/charspan；引用不能指向错误版本或来源 |

**注意：字段不强行全局同名。** 当前 `LayoutBlockRecord.page_number`、`PageRecord.page_number`、`SourceAnchor.page_no` 和 Chunk `metadata.page_numbers` 属于不同模型。转换处显式映射，禁止 AI 因“统一命名”在所有模块直接批量替换。`doc_id` 和证据登记用 `doc_key` 也不可无条件视作同一个身份。

### 入库来源身份核验

- PostgreSQL 入库输入为当前分块行及登记版本：`source_path` 为非空路径字符串，`source_sha256` 为登记原件字节的 SHA-256，分块 `content` 和 `metadata` 保持原值。入库身份核验不使用 PDF 资产定位的后缀限制；Word、图片、Excel、Markdown 等原件均核对登记摘要，既有 `source_pdf_sha256` / `release_id` 字段名保持不变。
- 绝对路径直接定位；相对路径按数据目录及其父目录解析。缺文件、多个不同候选或摘要不一致必须拒绝；不搜索同名文件自动替换来源。同一批、同一解析路径只计算一次摘要，分块顺序、正文、页码和来源 ID 不变。
- 本次定点修复：Excel `2c4dac1c00cac973` 在验证原件摘要后修正 PostgreSQL 版本登记路径；用户确认已被替代的 Markdown `60a4ebaffe726b09` 退出活动版本、当前块和当前集合发布范围。历史记录及向量保留，修改前值备份到 `data/processed/index_source_repair.json`。

### 售后 Wiki 审核状态

- 售后工单 CSV 或 XLSX 可导出带 YAML Frontmatter 的 UTF-8 Markdown。生成文件包含非空的 `wiki_id`、`title`、`category`、字符串机型列表 `models` 和初始状态 `status: unverified`，按主题生成时使用固定英文文件名 wiki_<topic>.md。
- 工单表头前十行内须有设备型号、客户描述及要求、现场检查、处理方式，更换配件可选。空机型和无值的序列号标签归入未标注机型。表格来源行号从 1 起算，CSV 按逻辑记录计数。按保留字段去除多余空白后的完整元组合并，清洗表记录逗号分隔的来源行号和出现次数，过滤表保留行号与原因。
- case_catalog 为 true 时，models 仅表示整篇覆盖的基础机型集合，不插入跨机型元数据段。每个案例为一个独立段落，以案例编号、机型、主题、故障现象、现场检查、处理方式、更换配件、出现次数的固定顺序输出。每个检索子块只绑定该案例的机型，超长案例按原子块保留。现场检查不等于已确认根因。
- 人工确认后将 `status` 改为 `verified` 即可被生产入库发现。元数据、关联图片和正文标号可通过 `scripts/validate_wiki.py` 独立检查。生成器拒绝覆盖标记为 `verified` 的现有 Wiki。

### 模型问答草稿

问答模型通过 Chat Completions 的 `message.content` 返回 JSON 对象。v0.16.0 起对象仅含三个必填且不可为 null 的字段。`status` 为 `answered` 或 `insufficient_evidence`。`answer` 为含非空白字符的字符串。`citation_numbers` 为正整数数组。不再接受 `image_refs`。证据不足时，`citation_numbers` 必须为空，正文也不得带数字引用标记。

服务先校验原始字段，再按正文中正整数引用标记的首次出现顺序去重并重建候选编号。模型数组中的重复或顺序差异由正文归一。HTTP 层核对正文中的全部数字引用标记、可用证据、图片来源关系。图片由已校验正文引用对应的可引用来源确定性收集，不由模型选择路径。草稿契约失败返回 HTTP 502 `invalid_answer_response`。正文引用无效返回 HTTP 502 `invalid_answer_citations`。

### 跨阶段不变量（必须）

- **页码**：原始 PDF 物理页码从 **1** 开始；数组 `page_numbers` 存放正整数，来源页码不因删除页眉、跨页拼接、重复页或分块而重新编号。
- **坐标**：统一物理 `bbox` 为 `[left, top, right, bottom]`，PDF point 单位、左上角原点，须满足 `left <= right`、`top <= bottom`；记录坐标不可用时用 `None`，不可构造虚假 `[0,0,0,0]`。证据 `bbox_norm` 为 0–1 归一化坐标，不能与 PDF point 混用。第三方解析器原生坐标只在适配器中转换。
- **索引与范围**：表格 `row_index`、`column_index` 从 **0** 开始，跨行/列跨度从 **1** 开始；`charspan` 如存在，使用原始文本的 **0-based 半开区间** `[start, end)`，`start < end`。不能先改文本而沿用旧偏移。
- **顺序**：保留被选中解析器的页内阅读顺序；跨页正文与跨页表格只建立逻辑关联，不合并、删除或重编号原始物理页。
- **身份**：物理块、表格、单元格、图片的 ID 在同一来源发布代次中应唯一、稳定且可回查。跨版本改变生成规则时须显式重建下游引用，不能沿用可能冲突的旧 ID。
- **文本完整性**：清洗和切分不得静默丢失故障代码、数值、单位、否定词、编号步骤；删除页眉页脚等装饰内容须有规则证据和报告。`text` 允许为空的物理图片元素不应被误判为可用于文本 Embedding。
- **表格**：原始 `TableRecord`、`TableCellRecord` 不因跨页拼接而覆盖；逻辑表格通过 `source_table_ids` / `source_cell_ids` 追溯。重复表头只在有依据的逻辑视图中处理，不能删除物理证据。超限表格可按**完整逻辑行**拆成检索块，但不能无依据截断单元格。
- **表格来源区间**：表格及行块的 `source_unit_ids` 指向其实际包含的物理单元格 ID。仅当物理单元格的非空原文逐字出现在对应逻辑单元格文本中，才写 `source_spans`；区间按 `TableCellRecord.text` 的 Python 字符半开区间计算。无法逐字映射的单元格保留 ID 与 `cell_provenance`，不构造区间。
- **图片来源身份**：图片块的 `source_unit_ids` 至少包含来源 `figure_id`；存在版面图片块时同时记录块 ID。只有块中实际存在 OCR/图片文字时，才按该版面块原文记录 `source_spans`。纯图像资产只记图件身份，不伪造字符区间。
- **父子分块**：正文不得跨无关章节任意拼接；子块必须有有效 `parent_id`，父块能覆盖其所代表的原文；`page_numbers`、`source_unit_ids`、`source_spans` 仅指向该子块真实包含的来源。
- **检索来源透传**：证据窗口的子块来源记录保留输入中已存在的 `source_spans`、表格和单元格身份及单元格行列关系。没有准确字符偏移的来源不得构造 `source_spans`。
- **章节标题来源**：正文输出实际包含最末级章节标题且能逐字映射到同一物理页的标题块时，父块及该节首个满足条件的正文子块在 `source_spans` 和 `source_unit_ids` 中登记标题。跨页重复上下文、被预算省略的前缀及无法逐字匹配的标题不登记该字符区间。
- **重复物理页**：只有同一文档保存页面图像的 RGB 尺寸与像素 SHA-256 完全相同才归为等价页组；不可读取的页面图像不参与分组。物理 PDF 页、解析记录和清洗记录始终分别保留。评测用组内最小页码作规范锚点，检索证据仍保留实际页码。
- **去重**：允许对**同一文档、同一语义上下文、正文和资产引用完全一致**的 Chunk 精确去重。对已验证的等价页组，表格签名可把正文中的文档内生成表格 ID 归一化；故障码、数值、单位、单元格文字和行结构仍须完全一致，正文实际写出的代表 chunk 不改写。去重后合并全部来源页码、`source_unit_ids`、`source_spans` 等证据，并用 `duplicate_sources` 保留原始 chunk/父块/表格来源。不得按向量相似度自动删除候选。
- **检索候选去重**：先按当前同父块规则保留代表，再按同 `doc_id`、`release_id` 与 `duplicate_group_id` 合并跨父块副本；每组取最高向量分数候选，之后进行 MMR 和 `top-k` 选择。若去重后候选不足 `top-k`，按需扩大向量召回数量，直至候选充足或向量库返回不足请求数的结果。来源坐标及合并来源继续随代表证据返回。
- **重复页评分**：检索 Gold 与返回页锚点按同一 `PageEquivalenceGroup` 归一到代表物理页，冻结 Gold 文件本身不改写。报告记录使用的页面像素摘要和等价关系。
- **阶段缓存**：解析、清洗、分块分别使用自己的阶段算法版本。缓存指纹包含该阶段实际输入字节和影响输出的配置；不包含项目整体发布版本。修改某阶段输出语义时只递增该阶段版本，源 PDF、布局、资产、解析器/模型文件或相关配置变化仍会使对应缓存失效。缓存命中还须核对收据与全部输出摘要。
- **父块权威来源**：PostgreSQL 模式从关系表维护父块、版本和资产血缘。索引脚本不为 PostgreSQL 模式生成第二份磁盘父块库。无 PostgreSQL 的本地索引仍支持磁盘父块库。
- **检索评估**：Dense 基线与生产 Hybrid 评估均按 `(doc_id, release_id)` 限定活动范围。生产 Hybrid 报告使用命中子块的物理页及符合引用规则的关联图片，融合分数与最终顺序分别保留。
- **活动索引**：PostgreSQL 以每集合、每文档的发布指针为在线权威状态，本地模式以 SQLite 保存指针。候选点与旧已发布点并存，完整同步和资产核验后原子切换指针。PG 候选 chunk 和 parent ID 带运行代次，本地 JSONL 保留逻辑 ID，Qdrant 点 ID 带代次。原 PDF 摘要及物理来源语义保持一致。历史点和代次资产清单保留，避免中断已读取旧快照的请求。
- **图片**：`asset_ref` 是清单或 Chunk 元数据中的资产引用，落盘后必须可从数据根目录解析；不得引用不存在的文件或逃逸目录。没有有效 caption 的图片不作为凭空生成的文本证据；显示和引用仍可基于有来源的关联关系。展示增强只改善清晰度，不得去除图片中的红色文字、箭头或其它人工标注；当解析器把主图范围内的叠加图元拆成独立图片时，主图展示副本应从同页 PDF 原区域渲染以保留标注。
- **复合图**：一个复合原图可以对应多个 `figure_id`。清单保留主图及关联图 ID，检索任一明确关联 ID 时返回同一个原图资产并保留关联关系，不复制成多个图像资产。
- **前处理 Gold**：唯一活动文件为 `data/evaluation/preprocessing_gold/gold_set.json`。顶层 `documents` 以 `doc_id` 维护源 PDF 相对路径、SHA-256、物理页数和标题；解析、清洗、分块、图片资产分别在 `module_gold.<模块>.samples` 中维护样本身份与模块标注。样本以 `doc_id` 关联共享 PDF 身份；运行清单只选模块、文档和预测产物，不复制 Gold 路径、摘要或样本 ID。图片标注以原始 PDF 页面为证据，包含图像实例页码、可见页面归一化框、`image_category`（`ordinary_image`、`exploded_view` 或 `unknown`）、表格归属和所属小标题。旧 `image_type` 保留既有细分类兼容值。漏提图片也必须标注；没有目标图的页由页范围显式覆盖。`annotation_status=active` 表示当前正式标注，`candidate` 表示待确认标注，`superseded` 保留历史标注且不会自动调度。候选图片标注保持 `reviewed=false`，不可用于正式 P/R/F1；独立复核通过后转为 `active`。`reviewed=true` 只表示独立复核者已逐项确认当前标注；`exhaustive=true` 表示声明页范围已逐页清点并包含无图页，两者含义独立。只有两者均为 true 的样本可进入正式计分。
- **图片内容完整性**：先按同一 PDF 版本、物理页和坐标框做一对一 IoU 位置匹配，再人工检查主体、关键部件、图内文字/标号、截断和无关区域。位置命中不等于内容完整；整页渲染、拆分片段和嵌入资源分别记录，不能把整页渲染重复计成独立图像实例。归一化框以 PDF 可见页面左上角为原点，四边值范围为 `[0,1]`。
- **失败语义**：缺文件、非法坐标、引用失效、ID 冲突、重要结构丢失等应报告明确错误或待复核状态；不能默默用空字符串、空列表或 `None` 掩盖失败。确实合法的缺失值遵从 schema 的可空定义。
- **问答展示**：`/answer` 必须返回 `status`，值为 `answered` 或 `insufficient_evidence`，并返回引用序号、已登记源路径 basename `source_pdf_name`、原 PDF 物理页码 `page_numbers` 和章节 `section_path`，不暴露分块 ID、来源块列表或分块摘录。问答图片仅返回图题、源 PDF 文件名、物理页码、原图 URL 和展示图 URL，不返回单独的文档 ID、图件 ID 或资产引用字段。图片的必填 `evidence_rank` 是首次引用的正整数编号，必填 `evidence_ranks` 按答案正文引用顺序保存该图片实例关联的全部编号；不重编号，终端和前端均展示这些编号。图片沿用清单原图和题注，以正式 `image_bindings` 及可引用来源单元匹配；允许显式跨页关系，图片 `page_no` 始终是图片物理页，文字引用 `page_numbers` 始终是文字来源页，不强制相等。父块汇总关系；命中子块及同身份同页可引用邻块按真实来源 ID、图号字符锚点半开区间筛选，其他邻块仅作背景。figure/cell/asset 仅作为入库绑定依据；在线只消费正式关系，不再由这些旧字段回退推断。旧产物缺少正式关系时必须重建。模型不再输出或选择图片路径，正文引用校验通过后程序返回全部有效关联图片，按图片实例去重并保留多个引用编号。不再使用单窗口图片预算或零件号“只许同页整图”过滤；零件号仍要求可引用文字或正式图片原生文字精确匹配。未预期的答案响应组装异常返回 HTTP 500，错误体为 `{"detail":{"error":"internal_error","message":"The answer response could not be prepared"}}`。
- **终端检索参数**：`scripts/chat.py --top-k` 设置检索证据窗口数量，取值范围为 1–20；省略时仍使用共享默认值 5，与 `/answer` 的请求契约一致。
- **搜索 API 来源字段**：`/search` 的 citation `source` 与 `source_pdf_name` 仅返回源 PDF 文件名，不返回路径。`source_chunks` 只允许 `chunk_id`、`chunk_index`、`doc_id`、`page_numbers`、`source_refs`、`source_spans`、`source_table_ids`、`table_id`、`cell_provenance`、`table_row_indices`、`table_part_index`、`row_image_refs`、`block_ids`、`cell_ids`、`figure_ids`、`asset_ref`、`bboxes`、`source_unit_ids`、`heading_path`、`figure_title`、`source_pdf_name`、`element_type`、`image_text`、`duplicate_group_id`、`duplicate_sources` 和 `page_equivalence_groups`。`source_path`、底层 `source` 路径和未列入的上游字段不得序列化到响应。搜索图片只返回 `evidence_rank`、`doc_id`、`asset_ref`、`display_ref`、`original_url`、`display_url`、`page_no`、`figure_id`、`figure_title` 和 `source_pdf_name`；引用和图片都不得带出未声明的额外字段。
- **搜索证据**：`/search` 和检索 CLI 返回证据窗口和来源血缘。用于展示的图片要求可引用子块有正式图文关系，且清单上已登记的源 PDF 摘要与活动发布一致。正式跨页关系不受同页限制；明确绑定的资产缺失或发布身份冲突必须报错。
- **HTTP 访问控制**：`/`、`/search`、`/answer`、`/answer/stream` 和 `/assets` 可直接访问，不要求应用层访问令牌；`/health` 仅报告进程和生成器配置状态，不返回文档内容。
- **问答模型外发**：`/answer` 会将问题和命中文本发送到 `QY_RAG_ANSWER_API_URL`。远程端点必须使用 HTTPS；仅 localhost/loopback 允许 HTTP。引用仅包含引用号和物理页码；证据文本只带正文和页码，背景只带正文；图片只带引用编号、相对资产引用、物理页码和图题，不包含本机路径或原始来源元数据。
- **存储连接**：Compose 要求显式设置 `POSTGRES_PASSWORD`，不提供默认密码。远程 PostgreSQL 连接会拒绝未使用 `sslmode=require` 或更强模式的 DSN；远程 Qdrant 使用 HTTPS 和 `QDRANT_API_KEY`。本机回环连接仍可使用 HTTP。
- **失败诊断**：解析器 stdout/stderr、数据库错误文本和向量服务异常原文不得写入常规日志或失败记录；失败记录保留阶段、异常类型和安全计数，不保存错误文本中的路径、内容或连接信息。

## 3. 允许改变的策略（不属于兼容承诺）

- OpenDataLoader / MinerU 路由阈值、OCR 触发条件、页眉页脚识别阈值、分块长度与重叠、父块组合算法。
- Embedding 模型、候选数 `top_k` / `candidate_k`、Hybrid 与 Rerank 方案；变化后按影响范围重建缓存或索引并重新评估。
- 函数私有实现、模块拆分、内部临时字段、缓存命名，只要对当前正式接口和数据契约没有未声明的破坏。
- Gold 评估阈值可随测试设计修订，但不能为了让代码通过而悄悄修改 Gold 正确答案。

## 4. 兼容范围（明确承诺）

| 对象 | 当前规则 | 变更方式 |
|---|---|---|
| 原始 PDF、原图、人工标注 Gold | **必须保留**，原件只读 | 禁止静默覆盖、删除或为通过测试而改写 |
| 当前版本正式公开的 API/CLI 与持久化数据模型 | **版本内保持兼容** | 如需破坏性修改，列出调用方并同步升级，附回归测试 |
| 当前使用中的 PostgreSQL 数据与迁移历史 | **不能随意破坏** | 涉及表结构时提供受测迁移，执行前备份；禁止默认清库 |
| 当前 Qdrant 集合与有效向量 | **保证可识别版本/可重建** | Embedding 或 chunk 契约变化时使用明确重建策略，不能混写不兼容数据 |
| 同一版本、指纹匹配且校验通过的中间缓存 | **允许复用**，不是必需 | 缺少、过期或无效则按正确上游重建；失败不得破坏上次有效产物 |
| 旧版本布局 JSON、旧报告、旧 JSONL 产物 | **不承诺长期直接兼容** | 明确标记失效并重算；确需迁移才写一次性迁移脚本 |
| 已废弃内部函数、旧配置项、历史分支 | **不兼容、不保留** | 确认无正式生产调用后移除；旧配置不能静默被忽略 |
| 固定旧版产物 SHA256、整文件快照的测试 | **不作为业务正确性的长期门槛** | 改验收内容、结构、顺序、来源；仅当需要校验原件身份时保留原文件哈希 |

**重点：兼容性保护的是“仍在使用的正式接口和数据”，不是“任何曾经写过的函数、旧 JSON 和旧测试”。** 旧缓存有利于性能，但不允许成为继续处理新 PDF 的必要条件。

## 5. 数据或接口变更的唯一流程

1. **定位实际边界**：写清输入文件/模型/版本、输出文件/模型/版本、调用方、存储位置；用真实样本确认字段含义。
2. **判定变更类型**：仅算法变化；兼容性增加字段；破坏性字段/语义变化；持久化数据库变化。
3. **明确迁移要求**：只影响可重建缓存则失效重算；影响活跃 API/数据库时写迁移与同步调用方；没有真实使用者的旧分支直接删除。
4. **修改契约、schema、生产读写端和契约测试**：必须同时覆盖序列化写出、读取、字段含义与来源追踪；不可只改模型或测试。
5. **验证并交付**：最小复现 → 目标测试 → 相关回归 → 有条件时真实 PDF/数据库集成测试；报告实际通过/失败/跳过和未验证项。

**冲突处理**：`AGENTS.md` 中“等价重构不得改变外部行为”适用于*纯重构*；如果任务本身是修正错误契约或删除已确认的废弃接口，可以有**明确声明、覆盖调用方并经过测试的行为变更**，不允许为保护历史输出而保留错误行为。

## 6. 最小契约测试（第一版只需 6 类）

1. **解析坐标与页码**：一页 ODL 原始 bbox 转换后顺序、单位、原始页码都正确；错误 bbox 有明确处理。
2. **清洗保真**：数值、单位、否定词、编号步骤不丢；已删装饰文字可追溯。
3. **跨页逻辑关联**：跨页正文/表格恢复后的 `source_block_ids`/`source_cell_ids` 完整，物理记录不变。
4. **父子分块**：同一章节归属、表格逻辑行边界、`parent_id` 和子块来源区间准确。
5. **精确去重**：完全一致的 Chunk 合并后全部来源保留；关键参数不同的相似 Chunk 必须共存。
6. **资产与序列化往返**：`asset_ref` 能实际读取；`DocumentRecord` JSON 和 Chunk JSONL 写出后重新读回，重要字段类型与值不变。

**验收规则**：新增/修改契约测试必须真正运行。缺失真实 PDF、模型或数据库时如实标注未验证，不凭合成测试宣称真实场景通过；不把 `skip`/`N/A` 计作通过。

## 7. AI 每次改代码必须填写的简短清单

- **当前输入与输出**：真实数据从哪里来？使用哪个 schema？字段类型、坐标和页码含义是什么？
- **影响面**：谁调用这个接口？会影响哪些 JSON/JSONL、数据库表、索引、资产引用？
- **兼容判定**：保留当前接口 / 缓存失效重建 / 受控迁移 / 删除无调用旧逻辑；选择一种并说明理由。
- **不变量**：本次修改至少不能破坏哪几项来源、顺序、内容、表格、图片约束？
- **验证证据**：修复前复现结果、修复后实际测试、尚未覆盖的真实场景。

> 禁止：为通过旧产物快照添加新兼容分支；推断第三方未知字段；无依据把 `page_number` 和 `page_no` 混用；修改 Gold 迎合输出；修局部 Bug 顺便重写整个流水线。


### 表格图片与覆盖核对

- 物理单元格的 images 列表按解析器顺序保留每张图片的来源引用、文件路径和可用的图片坐标。MinerU HTML 没有提供图片坐标时保留空值。路径无法解析时保留来源记录并告警。
- 每张单元格图片在资产清单中有独立的 element_id，并保留 cell_id。逻辑行及其分块引用所属物理单元格的图片资产。
- 已选解析器的图片节点数按物理页记录。统一记录、资产清单分别与上游核对，差异明确告警。整页矢量渲染资产独立统计。
- 矢量图兜底由页面绘图信息和现有图片覆盖条件触发。路径数、覆盖阈值和渲染分辨率属于可调整策略。

### 分块和解析评测范围

- 分块 Gold 单元可继续使用一个 `source_span`。一个单元涉及多份源文本时，使用有序的 `source_spans` 数组，数组与 `source_span`、`source_element_id` 互斥。区间长度合计等于 Gold 文本长度，区间对应文字按数组顺序组成原单元。覆盖错误回报各源元素的实际字符偏移，完整性仍以原单元是否由同一子块覆盖计算。
- 解析 Gold 的区域样本使用 `scope: region` 和 `region_bbox`（原 PDF point、左上角原点）。区域 CER 对齐该范围的参考文字与参与评分的解析文本。
- 入库读取已选中的 UTF-8 布局 JSON（`DocumentRecord`），资产阶段按其 `source_path` 定位源 PDF。缺失 PDF、打开失败或整页渲染失败等没有 `element_id` 的资产失败，按布局处理顺序和资产层记录顺序追加到 `document_asset_failures`，即使该文档没有子块也照常返回。文档级失败使用 `page_no: null`。本次调用返回当次明细，CLI 同时输出文档或页位置和原因。已有按子块统计的 `asset_failures`、重试状态、资产清单和分块 JSONL 契约继续沿用。
- 前处理评估把选定布局中的 figure 与表格 cell 图片作为预期来源，并与成功资产清单及可选 `asset_failures` JSONL 对账。每个来源须恰有一个终态；缺失、重复或冲突未消解均为闭环失败。没有绑定失败日志时，只有所有预期来源都在成功清单中才可闭环；没有图片来源且没有资产记录时记零分母。

- 活动解析区域样本使用 `page_no`、`scope` 和 `region_bbox`。活动清洗样本固定记录 `items[].source_id/text/action`，评估时校验样本与布局的 `doc_id`，预期正文直接取自 Gold。

### 单页整图专项分块审计

评估清单可选字段 `chunking_image_page_source_id` 仅用于显式标注“整页图是唯一原子单元”的评估样本。审计检查第 1 页图片子块、父子块来源 ID、源 PDF 标题及精确文本区间；单原子单元无相邻边界，边界 F1 无定义。此字段只声明评估预期，不改变生产分块。生产分块统一保留解析出的正文、表格、图片，并补入未被现有图片代表的整页矢量图。

### v0.16.0 确定性图片关联与重建

- 新关系模型 `ImageBinding`：`source_unit_ids`（非空来源 ID 数组）、`asset_ref`（非空数据根相对路径）、`figure_id`（可空）、`page_no`（正整数物理页）、`relation_type`（parser/table_row/figure_reference/geometric）、`evidence`（绑定依据对象）。关系存入父子 metadata 的 `image_bindings`；`image_binding_reviews` 保存未解析图号或歧义。PG 沿现有 metadata JSON 保存，无新增表结构。
- `image_bindings` 为在线唯一图文关联来源，不再由 `figure_ids/cell_ids/asset_ref` 回退推断；父块宽泛字段不能补回子块已剔除的图片。图号关系有 `evidence.source_spans` 时必须与子块真实区间相交，缺少区间不得继承。图注几何候选必须同页、横向重叠、距离范围内、正反唯一且无正文阻隔；不确定则待复核。
- 资产保存 `figure_no`、原生 `image_text` 和提取状态。图内文字仅来自现有 PDF 文本层，独立于正文字符来源；不制造 OCR/VLM 内容或正文 span。有效关系的图内文字进入 embedding 补充输入，不改变可引用正文。
- PG 在线按请求快照的 doc/release/generation/parent 批读父块；不使用最新发布指针替换请求代次。原图、历史代次资产清单、活动向量保留，重建成功后按既有发布协议切换。
- 分块阶段版本已递增，旧分块缓存须失效重建。部署顺序：生成新版资产与父子块 → 索引新代次 → 检查发布成功 → 重启新代码服务。不得把旧报告当作新规则的验收结果。
- 删除模型草稿 `image_refs` 和评测 `--max-window-images`，调用方必须同步更新；不保留废弃参数兼容分支。
