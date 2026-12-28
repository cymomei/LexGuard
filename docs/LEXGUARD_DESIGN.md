# 律盾智审（LexGuard）系统架构与详细设计文档

> **项目定位**：面向民商事法律咨询与长合同合规审查的多智能体协同系统（Multi-Agent & Corrective RAG System）  
> **技术栈基座**：Python 3.12 · LangGraph · FastAPI (SSE) · Milvus · MongoDB · MinIO · 阿里云百炼 · FastMCP · React

---

## 1. 项目概述

### 1.1 立项背景与核心痛点
通用大语言模型在垂直法律咨询与合同审核场景中面临五类典型工程痛点：
1. **时效与旧法幻觉**：预训练语料混杂历史失效条文，模型常引用已废止法规（如引用旧《合同法》《婚姻法》而非现行《民法典》）或编造不存在的条文编号。
2. **口语提问与法言法语的语义鸿沟**：普通用户习惯日常口语表述（如“老板不交五险一金我自己走人能要赔偿吗”“借钱砍头息”），单一稠密向量检索难以精准匹配严谨的法条术语。
3. **关键定案要素缺失下的盲目作答**：法律定性高度依赖前置事实要件（如入职年限、月薪基数、是否签订书面合同），传统单向线性 RAG 在信息不全时倾向于输出冗长模糊的“如果……则……”套话，缺乏主动追问与状态挂起能力。
4. **法定金额核算失准**：涉及社平工资三倍封顶、跨期分段 LPR 逾期计息等确定性算术规则时，纯生成式大模型极易出现算数幻觉。
5. **长合同审查注意力稀释与引文失真**：将数千至上万字合同一次性塞入单一 Prompt 时，模型指令遵循度明显下降，易漏检中后段隐蔽风险条款，且难以保障所引法条与原文完全一致。

### 1.2 业务范围界定
为兼顾答辩演示深度与检索精度，首期聚焦三大高频民商事核心领域：
* **劳动人事争议**：劳动合同解除/终止、经济补偿与违法解除赔偿金（$N$ / $N+1$ / $2N$）、试用期合规、竞业限制、社保公积金争议。
* **房屋租赁与生活消费**：押金退还纠纷、单方解约违约金过高调整、房屋维修责任划分、免责格式条款（“霸王条款”）无效认定。
* **民间借贷与债权债务**：借贷利率司法保护上限（4 倍 LPR）、预先在本金中扣除利息（“砍头息”）本金认定、逾期利息核算与诉讼时效。

### 1.3 核心架构亮点
* **“法规 + 指导案例”双擎权威底座**：采用“编-章-条-款”父子块层级切分与 `validity_status == "现行有效"` 标量前置硬过滤，从源头阻断旧法干扰。
* **有状态人机协同（Human-in-the-Loop, HITL）**：基于 `LangGraph` 的 `interrupt` 与 `MongoDBSaver` 状态断点持久化，实现咨询缺失要素动态追问、合同甲/乙方审查立场确认。
* **自纠错混合检索闭环（Corrective RAG）**：融合口语概念对齐、HyDE 假设法条生成、稠密向量 + BM25 稀疏检索 RRF 倒数排序融合与 `qwen3-rerank` 二阶段精排；低置信度时自动触发重写重搜、联网补全或安全拒答。
* **主从并行与反思核验（Map-Reduce & Reflection）**：长合同经轻量模型剔除纯格式条款后，采用限流异步并发排雷，并引入独立的 Reflection 引文核查节点拦截张冠李戴的法条引用。
* **MCP 确定性工具解耦**：通过 `FastMCP` 标准协议封装劳动补偿金计算器、逾期利息计算器与权威新规联网检索服务。
* **白盒化链路透视工作台**：前端双栏设计，右侧实时流式展示状态图当前节点、节点耗时、HyDE 改写对比及重排置信度得分。

---

## 2. 总体架构与技术选型

### 2.1 系统分层架构图

```text
┌───────────────────────────────────────────────────────────────────────────────┐
│                      律盾智审前端双栏白盒工作台 (React + TS + Tailwind)         │
│  ┌────────────────────────────────────┐  ┌─────────────────────────────────┐  │
│  │ 左栏：业务交互主视图                │  │ 右栏：白盒链路实时透视面板        │  │
│  │ • 多轮法律咨询对话 + HITL 追问表单  │  │ • 状态图节点执行时间轴与耗时(ms) │  │
│  │ • 合同原文高亮预览 + 风险批注卡片   │  │ • HyDE改写对比 / Rerank得分进度条│  │
│  └─────────────────┬──────────────────┘  └────────────────▲────────────────┘  │
└────────────────────┼──────────────────────────────────────┼───────────────────┘
                     │ HTTP REST / Multipart                │ SSE (SSETraceEvent)
┌────────────────────▼──────────────────────────────────────┼───────────────────┐
│                      API 网关与流式服务层 (FastAPI + Async SSE)               │
│          会话路由 / 断点恢复控制 (Command) / 文件解析校验 / Langfuse 追踪埋点   │
└────────────────────┬──────────────────────────────────────┬───────────────────┘
                     │                                      │
        ┌────────────▼─────────────┐           ┌────────────▼─────────────┐
        │ 咨询智能体图 ConsultGraph │           │ 合同智审图 ContractGraph │
        │ • 结构化案情槽位记忆更新  │           │ • 文档解析与合同主体识别  │
        │ • 缺失要素 interrupt 追问 │           │ • 甲乙方立场 interrupt   │
        │ • Corrective RAG 循环路由 │           │ • 格式条款轻量初筛漏斗    │
        │ • 法律三段论生成 + 拒答   │           │ • Semaphore 并行子智能体 │
        └────────────┬─────────────┘           │ • Reflection 引文防幻觉   │
                     │                         └────────────┬─────────────┘
                     └──────────────────┬───────────────────┘
                                        ▼
┌───────────────────────────────────────────────────────────────────────────────┐
│                     共享能力层：混合检索引擎 & FastMCP 工具服务                 │
│  ┌────────────────────────────────────┐  ┌─────────────────────────────────┐  │
│  │ 混合检索与二阶段精排引擎             │  │ FastMCP 确定性工具集             │  │
│  │ • 术语对齐 + HyDE 假设法条生成      │  │ • 劳动经济补偿/赔偿金计算器      │  │
│  │ • 稠密向量 + BM25 稀疏双路召回      │  │ • 民间借贷 LPR 逾期利息计算器    │  │
│  │ • RRF 融合 + qwen3-rerank 精排     │  │ • 官方白名单新规联网检索兜底     │  │
│  └─────────────────┬──────────────────┘  └─────────────────────────────────┘  │
└────────────────────┼──────────────────────────────────────────────────────────┘
                     ▼
┌───────────────────────────────────────────────────────────────────────────────┐
│                           数据存储与云端模型底座                               │
│   [Milvus 向量库]    [MongoDB 状态/会话库]    [MinIO 合同对象库]    [阿里云百炼] │
└───────────────────────────────────────────────────────────────────────────────┘
```

### 2.2 技术栈与百炼模型分级选型

| 层级 | 核心组件 | 版本 / 模型规格 | 关键工程约束与职责分工 |
| :--- | :--- | :--- | :--- |
| **包管理与运行时** | Python + `uv` | Python 3.12 | 全链路原生 `async/await` 异步 I/O，Pydantic v2 强类型校验 |
| **智能体编排框架** | `LangGraph` | `>=0.3` | 统一基于 `StateGraph`、`interrupt`、`Command` 编排；禁用旧版 `Chain` |
| **高速轻量模型** | 百炼 `qwen-flash` | OpenAI 兼容端点 | 显式传参 `enable_thinking=False`，负责槽位提取、格式条款初筛、HyDE 改写 |
| **主力推理模型** | 百炼 `qwen-plus` | OpenAI 兼容端点 | 负责法律三段论推理、MCP 工具调用、合同风险定性与 Reflection 引文核查 |
| **向量化模型** | 百炼 `text-embedding-v4` | `1024` 维 | 单次请求严格控制 `chunk_size=10`，设置 `check_embedding_ctx_length=False` |
| **精排模型** | 百炼 `qwen3-rerank` | `/compatible-api/v1/reranks` | 支持英文 `instruct` 排序指令增强问答匹配，单次支持最多 500 条候选精排 |
| **向量数据库** | Milvus | 2.3+ / 2.5+ | 存储法条与指导案例向量，执行效力状态与文书类型标量前置过滤 |
| **状态与会话库** | MongoDB | 6.0+ | 承载 `MongoDBSaver` 状态断点持久化、多轮会话记录与合同审查报告归档 |
| **对象存储** | MinIO | S3 兼容存储 | 存储用户上传的 `.docx` / `.pdf` 合同原件并签发临时预签名预览 URL |
| **可观测与评测** | `Langfuse` + 自定义脚本 | Cloud / 本地版 | 追踪全链路节点耗时、Token 成本与轨迹收敛步数；输出检索与工具调用评测指标 |

---

## 3. 数据工程与存储 Schema 设计

### 3.1 知识源与层级切分策略
* **权威数据来源**：基于开源结构化法律语料库 `chinese-law-corpus` 与 `LawRefBook/Laws`，首期精选民商事与劳动领域核心法规（《民法典》《劳动法》《劳动合同法》及配套司法解释约 3,000+ 核心条文）与最高人民法院指导性案例（120+ 件典型民商事案例），后期可扩展至全量 5.6 万条现行法规。
* **父子块（Parent-Child）切分策略**：
  * **法规条文**：以**单条法条（“第X条”）**作为检索子块（`content`）用于向量化与精准定位；以该条文所属的**“编 - 章 - 节”标题路径及相邻关联条文摘要**作为父块上下文（`parent_context`），生成阶段一并注入 Prompt 防止断章取义。
  * **最高法指导案例**：以**“关键词 + 裁判要点”**作为高信息密度检索子块（`content`）；以**“基本案情 + 裁判理由核心摘要 + 关联法条”**作为父块上下文（`parent_context`）。

### 3.2 Milvus 向量集合 Schema（`lexguard_knowledge`）

| 字段名 | 数据类型 | 长度/维度 | 索引/属性 | 字段说明 |
| :--- | :--- | :--- | :--- | :--- |
| `chunk_id` | `VARCHAR` | 64 | Primary Key | 唯一主键（如 `statute_labor_047`、`case_guiding_018`） |
| `dense_vector` | `FLOAT_VECTOR` | 1024 | HNSW (COSINE) | `text-embedding-v4` 生成的 1024 维稠密语义向量 |
| `doc_type` | `VARCHAR` | 32 | Scalar Index | 文书类型：`statute`（法规条文）/ `guiding_case`（指导案例） |
| `title` | `VARCHAR` | 256 | Scalar | 法规全称（含书名号）或指导案例完整标题 |
| `article_no` | `VARCHAR` | 64 | Scalar | 条文编号（如 `第四十七条`）或案例编号（如 `指导案例18号`） |
| `category` | `VARCHAR` | 64 | Scalar | 业务分类标签：`劳动争议` / `合同编` / `房屋租赁` / `民间借贷` 等 |
| `validity_status` | `VARCHAR` | 32 | Scalar Index | 效力状态：`现行有效` / `已修改` / `已废止`（默认前置硬过滤） |
| `law_level` | `VARCHAR` | 64 | Scalar | 效力层级：`法律` / `行政法规` / `司法解释` / `指导性案例` |
| `effective_date` | `VARCHAR` | 32 | Scalar | 施行日期（格式 `YYYY-MM-DD`） |
| `content` | `VARCHAR` | 4096 | Scalar | 检索命中的核心条文正文或案例裁判要点 |
| `parent_context` | `VARCHAR` | 8192 | Scalar | 父级章节路径或基本案情上下文摘要 |

> **混合检索兼容机制**：若环境中的 Milvus 服务端为 `2.5+`，可在同一集合内启用内置中文分词 `FunctionType.BM25` 稀疏向量字段直接执行单库双路召回；若为 `2.3.x / 2.4.x`，则由 Milvus 执行标量过滤 + 稠密向量召回，配合应用层常驻内存的轻量 `BM25Okapi` 倒排索引完成双路召回与 RRF 融合。

### 3.3 MongoDB 集合设计（库名：`lexguard_db`）
1. **`checkpoints` & `checkpoint_writes`**：由 `langgraph-checkpoint-mongodb` 自动维护，按 `thread_id` 存储状态图执行快照、工作记忆与 `interrupt` 挂起现场。
2. **`sessions`**：存储用户会话元数据（`session_id`、会话标题、模式类型 `consult | contract`、创建时间、最新案情摘要快照 `case_profile`）。
3. **`contract_reports`**：存储合同审查任务记录（`task_id`、MinIO 对象键 `minio_key`、甲乙方审查立场 `stance`、总条款数、高中低风险统计及结构化风险批注数组 `risk_items`）。

---

## 4. 核心多智能体与检索详细设计

### 4.1 混合检索与二阶段精排引擎（`retrieval/`）
统一对外暴露单一异步检索契约函数，供咨询智能体与合同智审智能体共同调用：

```python
async def search_legal_knowledge(
    query: str,
    hyde_passage: str | None = None,
    top_k: int = 5,
    doc_types: list[str] | None = None,
    only_effective: bool = True,
) -> list[LegalCitation]:
    ...
```

**执行流水线与数学模型：**
1. **前置元数据过滤表达式**：默认构造 `validity_status == "现行有效"` 过滤条件，确保任何已废止旧法不会进入候选池。
2. **三路并行候选召回（各自取 `Top-15`）**：
   * **路 1（原始语义稠密检索）**：使用用户问题（或经术语标准化后的查询）检索 Milvus `dense_vector`。
   * **路 2（HyDE 假设法条稠密检索）**：在口语咨询场景下，由 `qwen-flash` 快速生成一段“假设性的标准法条表述或裁判规则”，向量化后检索 Milvus，弥合日常白话与法言法语的表达差异。
   * **路 3（BM25 关键词精确检索）**：捕捉精确法条编号（如“第四十七条”）、特定专有名词（如“竞业限制”“定金罚则”）。
3. **RRF（倒数排序融合）去重合并**：对多路召回文档按 `chunk_id` 去重并计算融合得分（平滑常数取 $k = 60$），截取融合得分最高的 `Top-20` 候选集：
   $$\text{RRF\_Score}(d) = \sum_{m \in \mathcal{M}} \frac{1}{k + \text{rank}_m(d)}$$
4. **二阶段语义精排**：将 `Top-20` 候选文本连同英文任务引导指令 `instruct` 发送至百炼 `qwen3-rerank`，按精排相关性得分 `rerank_score` 降序返回最终 `Top-K`（通常为 5 条法条 + 1~2 件指导案例）。

---

### 4.2 多轮法律咨询智能体（`agents/consult_graph.py`）

#### 状态定义（`ConsultState`）
```python
class ConsultState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    case_profile: CaseProfile          # 结构化案情工作记忆（独立于消息历史，防长对话遗忘）
    rewritten_query: str               # 标准化法律检索词
    hyde_text: str                     # HyDE 假设法条文本
    citations: list[LegalCitation]     # 当前轮次精排后的法条与案例依据
    top_score: float                   # 最高精排置信度分数
    retry_count: int                   # Corrective RAG 自纠错重试计数（上限 1 次）
    final_answer: str                  # 最终生成的结构化法律意见
```

#### 状态图节点流转逻辑
```text
[START] ──► [update_case_profile]
                   │
                   ├── (存在影响定性/计算的缺失核心要素，且尚未追问过)
                   │        ▼
                   │   [ask_clarification] ──► interrupt() 挂起等待用户补充 ──► Command(resume) 回到 update_case_profile
                   │
                   ▼ (核心要素齐备，或属于一般法理法规查询)
            [prepare_hyde_and_query] (qwen-flash 口语转法言法语 + 生成 HyDE 假设条文)
                   │
                   ▼
            [hybrid_retrieve_node] (双库召回 + RRF + qwen3-rerank 精排)
                   │
                   ▼
            [grade_retrieval_confidence] (置信度路由评估)
                   ├── top_score >= 0.55 ─────────────────────────────► [generate_syllogism_answer]
                   ├── 0.30 <= top_score < 0.55 且 retry_count < 1 ───► [rewrite_and_web_mcp] ──► 回到 hybrid_retrieve_node
                   └── 重试后仍 < 0.35 (或明显属于非法律超纲问题) ────► [safe_refusal_guard]
                                                                               │
[END] ◄────────────────────────────── 汇总流式输出与引用卡片 ◄──────────────────┘
```

* **分层记忆机制**：每轮用户输入后，`update_case_profile` 节点通过 `qwen-flash.with_structured_output(CaseProfile)` 增量提取当事人角色、已确认事实列表与关键数值槽位（月薪、入职日期、借款本金、约定利率等），后续工具调用与推理直接读取结构化槽位。
* **法律三段论输出与工具协同**：在 `generate_syllogism_answer` 节点中，`qwen-plus` 按需绑定并调用 **FastMCP 计算工具**获取精确核算金额，严格遵循**“大前提（现行有效法条与指导案例裁判要点）→ 小前提（结合用户案情槽位事实匹配）→ 结论与行动建议（明确金额明细与维权证据清单）”**三段式结构输出。

---

### 4.3 长合同多智能体合规审查图（`agents/contract_graph.py`）

#### 状态定义（`ContractState`）
```python
class ContractState(TypedDict):
    task_id: str
    minio_url: str
    contract_type: str                 # 识别出的合同类型（如：全日制劳动合同 / 房屋租赁合同）
    party_a_name: str                  # 识别出的甲方名称/角色
    party_b_name: str                  # 识别出的乙方名称/角色
    review_stance: Literal["party_a", "party_b", "neutral", ""] # 用户确认的审查立场
    raw_clauses: list[dict]            # 按“第X条”切分出的原始条款数组
    substantive_clauses: list[dict]    # 剔除纯格式条款后的核心权利义务条款
    risk_items: list[ClauseRiskItem]   # 经审查与 Reflection 校验后的风险批注结果
    summary_markdown: str              # 整体合规评分与核心风险综述
```

#### 状态图节点流转与多智能体协作
1. **`parse_and_detect_parties`（文档解析与主体探测）**：使用 `python-docx` / `PyMuPDF` 提取文本，按中文条款序号正则（`第[一二三四五六七八九十百\d]+条` 或层级编号）切分为独立条款块；调用 `qwen-flash` 识别合同类型及甲乙双方主体身份。
2. **`confirm_stance_hitl`（审查立场断点确认）**：调用 `interrupt()` 向前端推送立场选择卡片（例如：“识别到本文件为《房屋租赁合同》，甲方为出租人，乙方为承租人。请选择您的审查保护立场”）。用户点击确认后通过 `Command(resume="party_b")` 恢复执行。
3. **`triage_boilerplate_clauses`（轻量漏斗初筛）**：由 `qwen-flash` 批量扫描条款，快速剔除无实质法律风险的纯格式/礼仪性条款（如文件份数、签字盖章样式、常规通讯地址栏），仅将涉及权利义务、费用押金、解除条件、违约责任、争议管辖的核心条款送入深度审查，通常可减少 40%~50% 的无效检索开销。
4. **`parallel_clause_workers`（限流并发审查子智能体）**：通过 `asyncio.Semaphore(5)` 控制并发度，为每条核心条款启动上下文相互隔离的审查任务——并发调用 `search_legal_knowledge` 获取现行法条，由 `qwen-plus` 站在用户选定立场判定风险等级（`high | medium | low | pass`）、撰写权益影响分析与可直接替换的修订示范条款。
5. **`verify_citations_reflector`（Reflection 引文真实性核查节点）**：
   * **代码级硬校验 + 模型复核**：检查每个 `high / medium` 风险项所引用的法规名称和 `article_no` 是否真实存在于该条款本轮召回的候选列表中，且文字表述未发生实质歪曲。
   * **局部打回重生成**：若发现模型凭记忆编造了未召回的条文号，将该条款连同校验错误提示打回局部重生成（最多重试 1 次）；若重试仍无法匹配可靠法条，则自动剥离存疑条文号并降级标注为“一般商业条款谈判建议”，确保前端展示的每一条法定违规批注 100% 有据可查。
6. **`compile_contract_report`（报告聚合持久化）**：汇总高/中/低风险统计分布，写入 MongoDB `contract_reports` 并流式推送完结事件。

---

### 4.4 FastMCP 确定性工具集设计（`mcp_servers/legal_tools.py`）
将大模型容易算错或存在知识截止限制的任务独立封装为标准 MCP 工具：

1. **`calc_labor_compensation`（劳动经济补偿与赔偿金核算器）**
   * **输入参数**：`work_months: int`（总工作月数）、`avg_monthly_salary: float`（离职前 12 个月平均应发工资）、`local_avg_salary: float`（当地上年度职工月平均工资，默认内置一二线城市基准值并支持覆盖）、`termination_type: Literal["economic_N", "no_notice_N_plus_1", "illegal_2N"]`。
   * **内置法定规则**：
     * 工龄折算：6 个月以上不满 1 年按 1 年计；不满 6 个月按 $0.5$ 个月计。
     * 高薪封顶规则（《劳动合同法》第四十七条第二款）：若 `avg_monthly_salary > 3 * local_avg_salary`，计算基数强制锁定为 `3 * local_avg_salary`，且折算补偿年限最高不超过 **12 年**。
     * 返回包含精确总金额、折算月数、是否触发三倍封顶及详细计算公式字符串的 JSON，杜绝算数错误。
2. **`calc_loan_overdue_interest`（民间借贷利率上限与逾期利息核算器）**
   * **输入参数**：`principal_promised: float`（合同载明本金）、`pre_deducted_fee: float`（预先扣除的“砍头息”金额）、`agreed_annual_rate: float`（约定年利率）、`lpr_1y: float`（合同成立时一年期 LPR，如 `0.031`）、`borrow_days: int`。
   * **内置法定规则**：依据《民法典》第六百七十条自动以 `principal_promised - pre_deducted_fee` 认定实际出借本金；自动比对约定利率与 `4 * lpr_1y` 司法保护上限，输出受法律保护的利息上限及超出部分无效金额提示。
3. **`search_latest_regulation_web`（官方新规白名单联网检索）**
   * **职责**：当本地知识库重排最高分处于模糊区间且问题涉及最新政策（如最新延迟退休细则、最新地方社平工资标准、新出台司法解释）时调用，优先检索 `gov.cn`、`court.gov.cn`、`npc.gov.cn` 等权威域名摘要。

---

## 5. 双人共享契约与 API / SSE 接口规范

### 5.1 核心 Pydantic 数据契约（`backend/schemas/protocol.py`）
双人开发期间以此文件作为唯一共享接口边界，前后端及双智能体图严格对齐：

```python
from typing import Any, Literal
from pydantic import BaseModel, Field


class LegalCitation(BaseModel):
    """检索与重排后统一返回的法条/指导案例卡片"""
    chunk_id: str
    doc_type: Literal["statute", "guiding_case"]
    title: str
    article_no: str
    content: str
    parent_context: str = ""
    validity_status: Literal["现行有效", "已修改", "已废止"] = "现行有效"
    effective_date: str = ""
    rerank_score: float = 0.0


class CaseProfile(BaseModel):
    """咨询智能体维护的结构化案情工作记忆"""
    dispute_category: str = ""
    user_role: str = ""
    confirmed_facts: list[str] = Field(default_factory=list)
    key_numbers: dict[str, Any] = Field(default_factory=dict)
    missing_critical_slots: list[str] = Field(default_factory=list)


class ClauseRiskItem(BaseModel):
    """合同审查输出的单个条款风险批注"""
    clause_id: str
    clause_title: str
    original_text: str
    risk_level: Literal["high", "medium", "low", "pass"]
    stance_impact: str
    citations: list[LegalCitation] = Field(default_factory=list)
    suggested_revision: str = ""
    citation_verified: bool = False


class SSETraceEvent(BaseModel):
    """推送给前端主视图与右侧白盒追踪面板的统一 SSE 事件协议"""
    event_type: Literal[
        "node_start",      # 节点开始执行
        "node_end",        # 节点执行完毕（含耗时 ms 与关键摘要）
        "hitl_interrupt",  # 触发要素追问或甲乙方立场确认中断
        "answer_token",    # 咨询回复流式文本增量
        "citations",       # 本轮命中的法条与指导案例列表（带重排分）
        "clause_risk",     # 合同审查完成单条校验后即时流式推出的风险卡片
        "done",            # 本轮图执行结束
        "error",           # 异常兜底提示
    ]
    node_name: str = ""
    duration_ms: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
```

### 5.2 后端核心 REST & SSE 接口清单

| 方法 | 路由路径 | 请求体 / 参数 | 响应形式 | 接口用途说明 |
| :--- | :--- | :--- | :--- | :--- |
| `POST` | `/api/v1/consult/stream` | `{ "thread_id": str, "message": str }` | `text/event-stream` | 发起多轮法律咨询，实时推送白盒节点状态与流式回答 |
| `POST` | `/api/v1/consult/resume` | `{ "thread_id": str, "resume_value": Any }` | `text/event-stream` | 用户填写追问要素后，通过 `Command(resume=...)` 从断点恢复咨询图 |
| `POST` | `/api/v1/contract/upload` | `MultipartFile` (`.docx` / `.pdf`) | `application/json` | 校验并上传合同至 MinIO，启动 `ContractGraph` 直至立场确认断点 |
| `POST` | `/api/v1/contract/review/stream` | `{ "thread_id": str, "stance": "party_a" \| "party_b" }` | `text/event-stream` | 传入选定的甲/乙方立场恢复执行，逐条流式返回风险批注与白盒耗时 |
| `GET` | `/api/v1/sessions/{thread_id}` | Path 参数 `thread_id` | `application/json` | 获取指定会话的历史消息、当前结构化 `CaseProfile` 或历史合同报告 |

---

## 6. 前端双栏白盒交互界面设计

前端采用极简深浅对比的专业法律科技配色（深石板蓝导航 + 纯白阅读区 + 语义化风险高亮），分为左右双栏布局：

1. **顶部模式切换栏**：支持一键切换 **「智能法律咨询」** 与 **「合同合规智审」** 两大工作台，右上角展示当前会话 `thread_id` 与总耗时统计。
2. **左栏（占宽 62% — 核心业务交互区）**：
   * **咨询模式下**：展示多轮对话流；当收到 `hitl_interrupt` 事件时，内嵌渲染交互式**“关键案情要素补充卡片”**（支持快捷输入或点选后一键继续推演）；正文中的法条编号支持悬浮/点击联动高亮右侧原文。
   * **合同智审模式下**：上传后弹出**“甲方 / 乙方审查立场选择面板”**；审查进行中顶部显示实时进度条，下方按合同条款顺序展示原文与红（高危违法）、橙（权利失衡）、蓝（提示注意）、绿（合规通过）批注卡片，每张风险卡片提供**「一键复制修订示范条款」**按钮。
3. **右栏（占宽 38% — Agent 白盒链路透视面板，答辩核心展示区）**：
   * **动态状态机时间轴**：随 `node_start` / `node_end` 事件实时点亮当前执行节点（如 `案情记忆提取 380ms` → `HyDE 改写与双路召回 520ms` → `qwen3-rerank 精排 210ms` → `赔偿金 MCP 工具调用 15ms`）。
   * **检索增强透视Tab**：直观对比“用户原始口语问题”与“HyDE 假设法条改写文本”，并以可视化分值进度条展示 `Top-5` 法规/指导案例的 `rerank_score`、施行日期及“现行有效”绿色徽章。

---

## 7. 工程目录结构与双人并行分工

### 7.1 物理隔离工程目录树
```text
lexguard/
├── CLAUDE.md                        # Vibe Coding 全局代码规范与反模式约束
├── .env                             # 百炼 API Key 与 Milvus/Mongo/MinIO 连接配置
├── pyproject.toml                   # uv 依赖声明
├── docs/
│   └── LEXGUARD_DESIGN.md           # 本系统架构与详细设计文档
├── backend/
│   ├── core/                        # 【共建】配置管理 (config.py)、百炼封装 (bailian.py)、存储连接池
│   ├── schemas/
│   │   └── protocol.py              # 【唯一共享契约】双人只读对齐的数据模型
│   │
│   ├── ingestion/                   # [成员 A] 法规/指导案例结构化清洗、父子切分与 Milvus 批量入库
│   ├── retrieval/                   # [成员 A] 稠密+BM25 双路召回、RRF 融合与 qwen3-rerank 精排封装
│   ├── mcp_servers/                 # [成员 A] FastMCP 劳动补偿计算器、借贷计息器与官方新规检索工具
│   ├── agents/
│   │   ├── consult_graph.py         # [成员 A] 多轮追问 (HITL) + 分层记忆 + Corrective RAG 咨询状态图
│   │   └── contract_graph.py        # [成员 B] 立场确认 + 初筛漏斗 + 并行排雷 + Reflection 核验状态图
│   │
│   ├── parsers/                     # [成员 B] Docx/文字版 PDF 条款正则切分器与 MinIO 上传管理
│   └── api/                         # [成员 B] FastAPI 路由入口、SSE 事件流生成器与 Langfuse 回调
│
├── frontend/                        # [成员 B] Vite + React + TypeScript + Tailwind 双栏白盒工作台
└── scripts/
    └── evaluate.py                  # [成员 A] 检索消融实验与 Agent 轨迹/工具调用自动化评测脚本
```

### 7.2 7 天双人冲刺里程碑与职责分工

| 时间节点 | 成员 A（检索底座 · MCP 工具 · 多轮咨询 Agent · 量化评测） | 成员 B（文档解析 · 合同多智能体图 · SSE 网关 · 白盒前端） |
| :--- | :--- | :--- |
| **Day 1** | 共同锁定 `protocol.py` 与 `bailian.py`；清洗核心民商事法条与指导案例灌入 Milvus | 共同锁定契约；搭建 FastAPI SSE 流式骨架与 React 左右分栏工作台（Mock 数据联调） |
| **Day 2** | 封装带效力硬过滤的混合检索 + RRF + `qwen3-rerank`；完成两个法定计算 FastMCP 工具 | 完成 `.docx/.pdf` 合同条款切分器与 MinIO 上传；实现前端双模式切换与右侧白盒追踪时间轴 |
| **Day 3** | 搭建 `ConsultGraph`：实现 `CaseProfile` 工作记忆增量提取与 `interrupt` 动态追问恢复 | 搭建 `ContractGraph` 前半段：实现合同主体识别、甲乙方立场 `interrupt` 确认与格式条款初筛 |
| **Day 4** | 完成 `ConsultGraph` 置信度路由（重写自纠错 + 安全拒答）与赔偿计算工具绑定 | 完成 `ContractGraph` 后半段：`Semaphore` 限流并发审查 + `Reflection` 引文真实性核查节点 |
| **Day 5** | 前后端与双图全链路联调；补充 JSON 解析异常重试与超时降级兜底；接入 Langfuse 追踪 | 完成前端合同风险高亮卡片、一键复制修订建议、引文联动弹窗及高频通用条款缓存优化 |
| **Day 6** | 构建 60 题测试集跑通 `evaluate.py`，产出消融实验与工具调用准确率图表（用于 PPT 与简历） | 制作 2 份高戏剧性埋坑测试合同（劳动+租房），全流程压测端到端审查耗时与 Token 降幅 |
| **Day 7** | 冻结核心代码；整理检索与自纠错模块答辩讲稿及高频评委提问应答卡 | 冻结核心代码；录制高清一镜到底备用演示视频嵌入 PPT，开展双人 10 分钟模拟答辩彩排 |

---

## 8. 量化评测体系与异常可靠性保障

### 8.1 三维量化评测指标（支撑答辩看板与求职简历）
构建包含 60~100 条样本的专项评测集（涵盖口语维权题、缺失条件追问题、废止旧法诱导题及超纲干扰题），从三个维度采集真实实验数据：

1. **知识检索层（消融实验对比）**：
   * 对比 `Baseline（纯稠密向量检索）` → `+效力硬过滤 & BM25 RRF` → `+HyDE 假设法条改写` → `+qwen3-rerank 二阶段精排` 四个阶段的 **Hit@5（前 5 命中率）**、**MRR（平均倒数排名）** 与 **已废止旧法拦截率**。
2. **Agent 决策轨迹与工具层**：
   * **追问触发准确率（HITL Precision/Recall）**：面对缺失工龄或月薪的测试样本，准确触发 `interrupt` 追问而非盲目作答的比率。
   * **MCP 工具调用与参数提取准确率**：工具路由选择准确率、JSON 数值参数提取准确率及最终法定赔偿金额核算正确率。
   * **Reflection 幻觉拦截率**：合同审查中虚构或错引条文编号被 Reflection 节点成功识别并修正的比率。
3. **系统工程性能层（由 Langfuse 统计）**：
   * 多轮咨询接口的 **首字响应延迟（TTFT）**；
   * 合同智审引入“轻量格式条款初筛 + 5 路异步并发”前后，单份标准合同（约 30~40 条款）的 **端到端总耗时对比（秒）** 与 **单次任务 Token 消耗降幅（%）**。

### 8.2 生产级鲁棒性与安全护栏设计
* **防死循环硬边界**：所有自纠错循环边（Query 重写重搜、Reflection 打回重生成）均在 State 中绑定显式计数器（上限 `1~2` 次），并在图执行入口设置全局 `recursion_limit=15`。
* **结构化输出校验与自修复**：所有中间节点使用 Pydantic v2 `with_structured_output(method="json_schema")`；若偶发格式异常，捕获 `ValidationError` 后执行一次轻量修正或平滑回退至默认安全结构，杜绝 SSE 流中断。
* **百炼接口速率与批处理保护**：`text-embedding-v4` 严格按每批 `<=10` 条分块异步请求；合同并发审查统一通过 `asyncio.Semaphore(5)` 限流并配指数退避重试，避免触发云端 API 并发限流（HTTP 429）。
* **合规免责声明与安全拒答**：当重排最高分低于安全底线（如 `< 0.35`）且联网工具未命中权威信源时，确定性触发安全拒答模板，并在前端底部固定展示“本系统输出仅供法律信息检索与合规参考，不构成正式律师执业法律意见”的合规标识。