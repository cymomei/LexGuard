# 律盾智审 LexGuard

法律咨询与合同审查工作台。左侧处理提问、案情补充、合同上传和修订建议，右侧同步显示执行节点、耗时、案情记忆与法律依据。模型输出供检索及合规参考，正式使用前请人工核对原文、版本和适用条件。

## 本地启动

从仓库根目录执行下列 PowerShell 命令。需要 Python 3.12+、uv、Node.js 和 npm，前端验证环境为 Node.js 24。首次运行前安装依赖，离线演示时可复用已准备好的虚拟环境和 `frontend/node_modules`。

```powershell
uv sync --locked
npm --prefix frontend ci
```

**终端一 · MOCK 后端**

```powershell
$env:MOCK_EXTERNAL_SERVICES = "true"
$env:MOCK_CORPUS_PATH = "data/corpus/legal_knowledge.jsonl"
uv run --offline uvicorn backend.api.main:app --host 127.0.0.1 --port 8000
```

**终端二 · 前端**

```powershell
npm --prefix frontend run dev -- --host 127.0.0.1 --port 5173
```

打开 [工作台](http://127.0.0.1:5173/)。Vite 将 `/api` 代理到 `http://127.0.0.1:8000`。顶栏显示服务状态和 MOCK 或 LIVE。可直接检查 [健康接口](http://127.0.0.1:8000/api/health)，HTTP 503 表示服务降级。

- 咨询时可直接输入培训退费、装修违约、网购纠纷等问题，也可点击首页的劳动争议、房屋租赁或民间借贷示例。按 Enter 发送，Shift + Enter 换行。
- 合同模式可上传 [劳动合同](data/demo_contracts/全日制劳动合同（风险审查测试）.docx) 或 [租赁合同](data/demo_contracts/房屋租赁合同（风险审查测试）.docx)，选择甲方或乙方并开始审查。按风险筛选，展开法律依据并复制修订建议。演示文件含故意设置的风险，不可签署。
- 支持不超过 32 MiB 的 DOCX 和文字版 PDF，扫描件需先 OCR。每个线程只能上传一份合同。审查另一份合同或切换已审完合同的立场时新建会话。
- 浏览器仅持久保存最近 30 个会话的编号、模式和时间。通过「切换会话」选取或输入编号，服务器返回最近回答、引用、案情、断点和最终报告。完整历史对话与时间轴仅在当前页面内存中。MOCK 后端重启会清空断点，遇到 404 时请新建会话。请勿公开会话编号或上传未脱敏的真实合同。

## 多轮咨询演示

### 培训退费 · 在同一会话连续发送三条消息

**第一轮，先问怎么办。**

> 在培训机构合同上写有66天没就业就退款，但现在机构不愿意退了怎么办

查看右侧案由和左侧回答。系统按教育培训合同纠纷处理，直接给出争议解决条款排查、证据清单、投诉与立案步骤。用户已经说明承诺写在合同里，文末会引导补充其他细节。

**第二轮，把下面的模拟合同节选整段粘贴到咨询框。**

```text
第 五 条 培 训 流 程 及 就 业 保 障
1. 培 训 考 核 通 过 后 进 入 项 目 实 训。
2. 乙 方 在 就 业准 备 周 结 束 后 正 式 进 入 就 业推 荐 期。
4. 就 业推 荐 时 间累 计 超 过 66 个 工作 日（ 不含 就 业准 备 周）仍 未 就 业 则 全 额 退 还 学 费。
5. 若 乙 方 拒 绝接 受 offer 两 次及 以 上，则 视 为 放 弃 第 4 款 退 费 权 益。
7. 试 用 期 被 辞 退 后 1 个 工作 日 内 联 系 甲 方，30 天 内 返 校。
若 乙方 超 过 60 天 方 才返 校，甲 方 不 再 承 担 退 费 责 任。
Copyright © 示例培训有限公司
```

系统会合并从 PDF 或 OCR 结果复制出来的中文断字空格，保留换行和英文单词边界。此时可核对两处变化。

- **案情记忆**分别记录推荐期累计超过 **66 个工作日**、解聘后 **1 个工作日**内联系和超过 **60 天**返校的失权条件。材料署名供核对签约主体。
- **回答与依据**转向推荐期起算、拒收两次 offer 的认定、格式条款的提示义务和效力。查看新增的《民法典》相关候选及需要补强的推荐记录。

**第三轮，补充实际履行情况。**

> 我已经结束就业准备周满70个工作日了，期间只推过1个外地低薪岗我没去，学费交了15800元，合同最后写争议由甲方所在地法院管辖

回答会将实际经过的 70 个工作日与约定期限对照，区分岗位推荐和正式录用通知，解释仅推荐一次为何尚未达到两次拒收门槛，并结合管辖约定和实付金额说明如何提出 15,800 元退费请求。

### 劳动赔偿 · 体验中断与恢复

新建会话，发送「我在公司工作两年半被无故辞退，能拿多少赔偿？」。在「补充案情」卡片填入 `8000`，或直接回复「月薪8000元」。示例中工龄已知，只需补充月薪。若按违法解除成立、工资未触发封顶估算，计算工具返回 `2 × 3 × 8,000 = 48,000` 元。

## 数据流与接口

React + TypeScript 工作台通过 FastAPI 调用两个 LangGraph StateGraph。架构见[设计稿](docs/LEXGUARD_DESIGN.md)和[第四阶段指南](docs/PHASE4_GUIDE.md)。

- [咨询图](backend/agents/consult_graph.py)逐轮更新 `CaseProfile`。开放民商事纠纷、程序指南和一般法理查询可直接回答。劳动争议、房屋租赁、民间借贷中，核算或权利判断缺少必要事实时才触发 `interrupt()`，最多追问两轮。劳动补偿与赔偿、借贷本息由[计算工具](backend/mcp_servers/legal_calc.py)核算。
- 续聊时按新增争点并行检索，回查历史高相关依据，按 `chunk_id` 合并去重。仅本轮主检索参与置信度判断，最多改写一次，依据仍不足时安全拒答。LIVE 模式由 `qwen-plus` 按本轮意图撰写回答，[引文核验](backend/agents/citation_check.py)将法规名称、条号和指导案例编号与本轮现行有效候选比对。
- [合同图](backend/agents/contract_graph.py)识别主体、确认审查立场、筛除纯格式内容，并发审查实质条款，核验引文后按风险等级汇总报告。

### [API 路由](backend/api/routes/agents.py)

| 方法与路径 | 内容 |
| --- | --- |
| GET `/api/health` | 服务探测与模拟模式 |
| POST `/api/consult/stream` | `thread_id`、`message` |
| POST `/api/agent/resume` | `thread_id`、`task_type`、`interrupt_id`、`resume_value`，恢复当前追问或立场确认 |
| POST `/api/contract/upload` | multipart 文件字段 `file`，可附 `thread_id` 和 `party_stance` |
| POST `/api/contract/review/stream` | `thread_id`、`contract_id`、可选的 `party_stance`，取 `party_a` 或 `party_b` |
| GET `/api/threads/{thread_id}/state` | 查询咨询和合同快照，包括未完成的断点 |

[流式客户端](frontend/src/api/client.ts) 使用 fetch、ReadableStream 和增量 UTF-8 解码。每个 SSE 的 data 为完整事件 JSON。节点事件 `node_start`、`node_end` 按执行次数配对，`answer_token` 追加文本，`citations` 更新引文，`clause_risk` 按条款 ID 合并。客户端以 `hitl_interrupt`、`done` 或 `error` 结束本轮流。连接提前中断时应读取状态再继续，避免重复提交。

收到 **`done`** 后，沿用 `thread_id` 向 `POST /api/consult/stream` 发送下一条消息。回答末尾的建议性问题也走这个接口。上面的培训退费示例共调用三次，每次替换 `message`。

```json
{
  "thread_id": "demo-training",
  "message": "在培训机构合同上写有66天没就业就退款，但现在机构不愿意退了怎么办"
}
```

收到 **`hitl_interrupt`** 后，向 `POST /api/agent/resume` 发送原会话编号和补充内容。以下示例假设劳动咨询使用 `demo-labor`，请将 `interrupt_id` 替换为本次事件的 `payload.interrupt_id`。恢复后继续读取 SSE，直到收到本轮结束事件。

```json
{
  "thread_id": "demo-labor",
  "task_type": "consult",
  "interrupt_id": "<本次断点编号>",
  "resume_value": "月薪8000元"
}
```

## 管理后台

点击顶栏「管理后台」，使用部署环境的 `ADMIN_TOKEN` 验证。上线前请覆盖示例口令。认证信息仅保存在当前标签页的 `sessionStorage`，点击「退出管理」清除。所有 `/api/admin` 接口均校验 `X-Admin-Token`。

支持文字版 PDF、DOCX、XLSX、PPTX、TXT、HTML、HTM 和 Markdown（.md），单文件最大 32 MiB。扫描件请先做 OCR。上传后可在右侧核对三个节点的耗时，在左侧展开切片。默认仅检索现行有效的材料。删除操作同时清理该文档的向量、切片、台账和原件。断开页面后入库任务仍可继续，请先刷新列表确认结果再重试。

| 方法与路径 | 用法 |
| --- | --- |
| POST `/api/admin/auth/verify` | 验证请求头中的管理口令 |
| POST `/api/admin/kb/ingest/stream` | multipart 上传 `file`，可指定 `title`、`doc_type`、`validity_status`、`effective_date` 和切片参数 |
| GET `/api/admin/kb/documents` | 查看后台上传的文档台账及 `doc_id` |
| GET `/api/admin/kb/documents/{doc_id}/chunks` | 按文档预览条号、正文与上级上下文 |
| DELETE `/api/admin/kb/documents/{doc_id}` | 按台账删除该文档，返回 `deleted_count` |

`chunk_strategy` 默认 `auto`，也可指定 `legal_article` 或 `sliding_window`。`chunk_size` 取 1 至 16,384，默认 800。`chunk_overlap` 默认 0，须小于切片长度。MOCK 上传材料保存在进程内，重启后清空。LIVE 上传前应确保 Milvus 集合与 MinIO 存储桶已就绪。

## 语料与入库

默认 24 条种子、200 条混合样本与 3,711 条全量语料使用同一加载器。三者有重合，选择其中一份即可。全量已包含民事诉讼法、仲裁法的 402 条增量，无需再拼接。参见[来源、效力与主键说明](data/README.md)。

- **MOCK** 使用指定 JSONL 构建内存 BM25 索引并模拟精排。未设置 `MOCK_CORPUS_PATH` 时沿用种子。也可指向 `data/corpus/sample_200.jsonl`。按路径、类型和效力条件缓存，替换同路径语料后重启后端。MOCK 使用内存断点、本地临时合同和规则回答，不需要云端密钥。
- **LIVE** 调用百炼作向量化、HyDE 改写与精排，使用 Milvus、BM25 和 RRF 检索，MongoDBSaver 保存断点，MinIO 保存原件。MongoDB 连接失败时可能回退到内存，请检查启动日志。工具函数供 FastMCP 和 LangChain 共用。

精排默认使用 `qwen3.7-text-rerank`。若启动环境已设置 `RERANK_MODEL`，请改为 `qwen3.7-text-rerank` 或移除该覆盖并重启后端。需要回退时可显式设置 `RERANK_MODEL=qwen3-rerank`。仅切换精排模型无需重建向量库。

先在 MOCK 模式执行离线校验及模拟向量化。它不写入数据库，也不改变 API 当前使用的语料。

```powershell
$env:MOCK_EXTERNAL_SERVICES = "true"
uv run python -m backend.ingestion.indexer --input data/corpus/legal_knowledge.jsonl --batch-size 10
```

**真实入库会调用计费服务并写入 Milvus。** 在单独终端参考 `.env.example` 注入进程变量，先确认 `DASHSCOPE_API_KEY`、`MILVUS_URI`、`MILVUS_DB` 及所需认证。使用独立的空集合避免旧 ID 残留。LIVE 工作台需在相同配置下另外配置 MongoDB 和 MinIO 后重启。

```powershell
$env:MOCK_EXTERNAL_SERVICES = "false"
$env:MILVUS_COLLECTION = "lexguard_knowledge_phase4"
uv run python -m backend.ingestion.indexer --input data/corpus/legal_knowledge.jsonl --batch-size 10
```

已有索引时可跳过入库。在独立终端按 [`.env.example`](.env.example) 准备本地 `.env`，确保 `MILVUS_DB`、`MILVUS_COLLECTION` 与入库配置一致。停止 MOCK 后端后启动 LIVE 服务。

```powershell
$env:MOCK_EXTERNAL_SERVICES = "false"
uv run --env-file .env uvicorn backend.api.main:app --host 127.0.0.1 --port 8000
```

检查 `/api/health` 的 `mock_external_services` 为 `false`，并查看 `services` 各项状态。服务降级时可查看 `error_details`。需要 Langfuse 追踪时同时配置 `LANGFUSE_PUBLIC_KEY` 和 `LANGFUSE_SECRET_KEY`。

## 评测与演示数据

用[60 题评测集](data/eval_set.json)检查口语检索、追问、工具核算、旧法过滤与超范围拒答。下面的命令把逐题预测和分组指标写入独立目录，便于和[历史报告](reports/eval_set.md)对照。比较前检查提交版本、题集和语料摘要，分组通过数只反映相应判定条件。

```powershell
uv run python -X utf8 scripts/evaluate.py --output-dir reports/local
```

`scripts/evaluate.py` 默认使用 MOCK。加 `--live` 后从运行环境加载百炼和内网服务配置，按题顺序执行。`--ids` 在两种模式下均可用，按输入顺序去重，报告按实际抽测题数统计。

```powershell
uv run --env-file .env python -X utf8 scripts/evaluate.py --live --ids A02,A03,A17,A20,A21,D04 --output-dir reports/live_debug
uv run --env-file .env python -X utf8 scripts/evaluate.py --live --output-dir reports/live
```

LIVE 启动时检查存储服务。Milvus 知识集合或 MongoDB 检查点不可用会中止评测。MinIO 状态单独记录，60 题只涉及检索和咨询。A 组直接检索，B/C/D 组使用独立的 `eval-live:` 会话，逐题清理检查点。`--corpus` 在 LIVE 下仅用于校验题集引用，实际检索使用 Milvus 中的知识。

每次运行写入 `eval_set.md` 和 `eval_set_predictions.jsonl`，同名文件会更新。默认目录为 `reports/`，LIVE 使用 `reports/live/`，指定 `--ids` 时再追加 `subset/`。显式传入 `--output-dir` 可直接指定目录。分组 Hit@5 只统计有目标依据的题，B 组没有目标，C 组仅观察依据命中，D 组只统计旧法对照题。

快速抽查和演示合同生成可分别运行以下命令。

```powershell
uv run python scripts/run_eval.py --dataset data/eval/retrieval_smoke.json
uv run python scripts/run_eval.py --dataset data/eval/end_to_end_sample.json
uv run python scripts/run_eval.py --dataset data/eval/retrieval_smoke.json --limit 3 --corpus data/corpus/sample_200.jsonl --output reports/quick.md
uv run python scripts/generate_demo_contracts.py
```

`scripts/run_eval.py` 固定使用 MOCK，默认载入全量语料，不要求启动 API。每题独立线程，检索题调用 RetrievalService，其余题运行咨询图。默认输出 `reports/<数据集名称>.md`，同名报告会更新。演示生成器会重新生成两份虚构合同。

- [检索抽查集](data/eval/retrieval_smoke.json) 使用字符串 `query` 和 `expected`（目标 chunk_id）。默认种子缺两个目标，建议使用全量或 200 条样本。
- [扩展模板](data/eval/end_to_end_sample.json) 包含 8 题。用 `kind` 区分 qa、clarify、obsolete 和 calculate。追问题填写 `missing_slots`，可用 `resume` 验证补充后的结果。旧法题给出 `obsolete_id` 和目标现行依据。计算题用 `tool` 和 `amounts` 标注预期工具及金额，区分利息、本息和超出部分。
- Hit@5 和 MRR@5 只统计指定目标 ID 的题。未命中计零。追问触发率按应追问题统计，槽位是否一致另影响通过率。旧法拦截要求未过滤时出现指定旧法，过滤后全部引文有效且命中目标。无适用样本显示“不适用”。工具检查比较结构化金额，不评判法律结论。
- 查看[检索报告](reports/retrieval_smoke.md)与[咨询图报告](reports/end_to_end_sample.md)。这些是离线小样本联调结果，不能推断真实模型准确率。耗时含首次建索引及旧法对照查询。

## 验证

在未设置 `MOCK_CORPUS_PATH` 的独立终端运行，保证种子基线测试使用默认数据。Node.js 原生流测试使用支持直接读取 TypeScript 的 Node.js 24。

```powershell
uv run ruff check
uv run ruff format --check
uv run pytest -q
npm --prefix frontend test
npm --prefix frontend run build
npm --prefix frontend run lint
```

Windows 默认临时目录被占用时，可改用 `uv run pytest -q --basetemp .pytest_tmp`。多轮咨询、引文核验和断点恢复用例见[后端回归测试](tests/test_phase3_agents_api.py)。前端测试覆盖[案情字段展示](frontend/tests/facts.test.mjs)和[SSE 流解析](frontend/tests/stream.test.mjs)。
