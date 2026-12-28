# 律盾智审第四阶段开发与验收指南

基线为 `master@0f20d9d`。本文记录开发前核查与拟实施方案，验收结果以实际运行记录为准。

## 1. 交付目标与边界

让用户在同一工作台完成一次咨询追问与恢复、一次合同立场确认与审查，并能追溯每次回答的节点耗时和依据。提供可重复执行的离线评测、两份虚构合同与启动指南。

- 沿用现有 React、TypeScript、Lucide、Tailwind v4 及 Vite 工具链。已发现本机安装的依赖，不运行 npm install，不引入第三方 SSE、Markdown 或状态管理包。
- 保留 `scripts/rebuild.py` 和 `data/corpus/` 全部原文件，提交前对比文件散列及 Git 差异。不读取或修改本地密钥文件。开始前 `frontend/package-lock.json` 已有未提交改动，原样保留并排除在本次提交之外。
- 延用现有 API 与两张 LangGraph 图。仅在实际必要时调整后端加载路径，保留原种子与 LIVE 的行为。此次不执行真实服务入库。

## 2. 已核对的接口与数据

以 `backend/schemas/protocol.py`、`backend/api/routes/agents.py` 及实际节点事件为准。设计稿中的旧版路由不作为客户端地址。

| 请求 | 前端处理 |
| --- | --- |
| GET `/api/health` | 区分在线、降级和断网。读取服务端的 `mock_external_services`，503 仍解析状态 |
| POST `/api/consult/stream` | JSON 传 `thread_id`、`message`。每轮独立记录节点、增量文本与引用 |
| POST `/api/agent/resume` | 回传 `thread_id`、`task_type`、`interrupt_id`、`resume_value`，支持表单与自然语言。保留 0 和 false |
| POST `/api/contract/upload` | FormData 传 `file` 及 `thread_id`。不预选立场。解析甲乙方身份、角色、合同 ID 与条数 |
| POST `/api/contract/review/stream` | 提交 `thread_id`、`contract_id`、`party_stance`。按 `clause_id` 合并逐条批注和最终报告 |
| GET `/api/threads/{thread_id}/state` | 切换会话时恢复断点、案情、最近答案、引文及已完成的合同报告。新会话第一次请求才创建服务端记录 |

**会话限制**　后端没有会话目录和完整历史消息接口。建议浏览器仅保存本机线程 ID、更新时间及模式，提供手动按 ID 恢复。聊天正文与合同只保留在当前页内存。刷新后按真实快照恢复，不补造历史消息和耗时。MOCK 服务重启后断点可能失效。每个线程只接收一份合同，新合同使用新线程。

**语料核查**　项目加载器已成功读取种子 24 条、样本 200 条、全量 3,309 条。三份数据逐行均为同一套 11 个字段，无须别名映射。

| 用途 | 实际字段 |
| --- | --- |
| 标识与类别 | `chunk_id`、`doc_type`、`title`、`article_no`、`category`、`law_level` |
| 版本与内容 | `validity_status`、`effective_date`、`content`、`parent_context`、`source_url` |

检索抽查集为 10 个对象的 JSON 数组，`query` 和 `expected` 均为字符串，后者是单个目标 ID。种子不含 `case_guiding_237` 及 `statute_law_89a38482_0019`。200 条样本和全量均覆盖 10 个目标。建议应用默认保留种子，允许显式选择 MOCK 语料，评测默认指定全量。检索缓存按语料路径隔离，避免不同数据集混用。

## 3. 开发顺序与验收节点

| 节点 | 交付与验证 |
| --- | --- |
| M1 协议与流 | Vite 接入 Tailwind 和本机 8000 端口代理。实现类型及 POST-SSE 客户端。覆盖 UTF-8 中文跨字节分包、CRLF 跨块、多帧同块、多行 data、心跳、取消、断流与业务错误 |
| M2 双栏工作台 | 左侧咨询与合同两种模式，右侧时间轴、案情和依据。桌面约 62/38 分栏，小屏可切换追踪视图。支持切换线程、追问恢复、合同甲乙方确认、复制修订建议和错误重试 |
| M3 评测和演示 | 运行两组数据集，检查限制条数和报告。生成劳动与租赁两份 DOCX，用项目解析器复读，并验证上传、立场确认、风险批注及报告 |
| M4 文档与发布 | 更新根 README 和新增测试。依次执行下方三项检查，复核受保护文件及暂存清单，成功后提交并正常推送 master，核对本地和远端提交号 |

### 流式事件与恢复

- `node_start`、`node_end` 按执行次数配对，显示 `duration_ms` 和节点状态。重试保留各次耗时。
- `hitl_interrupt` 是本次流的暂停点。按 `task_type` 展示追问或立场，使用最新断点 ID，防止重复提交。
- `answer_token` 追加 `payload.text`，`citations` 读取 `payload.citations`，`clause_risk` 读取 `payload.item`。效力与分数来自真实记录。
- `done` 用最终答案或合同报告校正增量内容，避免重复。遇到 `error`、没有终态的断流或失效断点时提供重新读取状态。切换线程取消旧请求并隔离迟到事件。

### 评测口径

`scripts/run_eval.py` 支持 `--dataset`、`--limit`，兼容原抽查集。另提交 `data/eval/end_to_end_sample.json`，覆盖法条问答、缺要素追问、旧法诱导、赔偿和利息计算。每题独立线程，复用项目检索和咨询图。使用明确的模拟配置，报告标注语料、模式、题数、逐题结果、错误和耗时。

| 指标 | 计算约定 |
| --- | --- |
| Hit@5、MRR | 对有预期引文的题，前五任一命中记 1。首个命中排名取倒数，未命中记 0。报告明确 MRR 的前五截断 |
| 追问触发率 | 应追问题中真实触发中断的比例，记录缺失键。完整题误触发单列 |
| 旧法拦截率 | 对已确认含废止对照的题，验证过滤前后候选。过滤后仍须有正确现行依据。空结果、异常或未触发对照不计成功 |
| 金额与耗时 | 核查工具名、输出字段和金额到分。利息和本息分列。记录单题、平均和总耗时。无适用题显示不适用 |

测试文件为 `tests/test_phase4_eval_and_demos.py`。生成器为 `scripts/generate_demo_contracts.py`，生成文件放在 `data/demo_contracts/`。合同使用虚构主体，标明测试用途，包含高风险条款与正常对照，按“第X条”分段。

## 4. 验收与发布

```powershell
uv run ruff check backend tests scripts
uv run pytest -q
npm --prefix frontend run build
```

另在本地 MOCK 下验证浏览器关键路径、异常状态及窄屏布局。若有失败，修复后按顺序重跑。只暂存本阶段交付文件，不覆盖既有改动，不强制推送。交付记录列明测试结果、评测口径、已知限制与远端提交。
