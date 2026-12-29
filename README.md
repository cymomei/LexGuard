# 律盾智审 LexGuard

法律咨询与合同审查工作台。左侧处理提问、案情补充、合同上传和修订建议，右侧同步显示执行节点、耗时、案情记忆与法律依据。模型输出供检索及合规参考，正式使用前请人工核对原文、版本和适用条件。

## 本地启动

从仓库根目录执行下列 PowerShell 命令。需要 Python 3.12+、uv、Node.js 和 npm。本阶段使用已有前端依赖，验证环境为 Node.js 24。首次准备 Python 环境可执行 `uv sync --locked`。完全离线运行需事先备好虚拟环境和 `frontend/node_modules`。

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

- 咨询时选择「劳动争议」，填写工龄 42 个月、平均月工资 8000 元并提交。查看追问恢复、金额说明和引文。条件不足时，示例核算可能是估算。
- 合同模式可上传 [劳动合同](data/demo_contracts/全日制劳动合同（风险审查测试）.docx) 或 [租赁合同](data/demo_contracts/房屋租赁合同（风险审查测试）.docx)，选择甲方或乙方并开始审查。按风险筛选，展开法律依据并复制修订建议。演示文件含故意设置的风险，不可签署。
- 支持不超过 32 MiB 的 DOCX 和文字版 PDF，扫描件需先 OCR。每个线程只能上传一份合同。审查另一份合同或切换已审完合同的立场时新建会话。
- 浏览器仅持久保存最近 30 个会话的编号、模式和时间。通过「切换会话」选取或输入编号，服务器返回最近回答、引用、案情、断点和最终报告。完整历史对话与时间轴仅在当前页面内存中。MOCK 后端重启会清空断点，遇到 404 时请新建会话。请勿公开会话编号或上传未脱敏的真实合同。

## 数据流与接口

React + TypeScript 工作台通过 FastAPI 调用 LangGraph StateGraph。咨询图提取案情，缺少关键条件时用 interrupt 暂停，请求恢复后经 Command 继续。检索完成后进行置信度判断、有限重试、工具计算和回答生成。合同图提取主体和条款、确认立场、筛选格式条款、并发审查、核验引文并汇总报告。详情见 [设计稿](docs/LEXGUARD_DESIGN.md) 和 [第四阶段指南](docs/PHASE4_GUIDE.md)。下表以 [实际路由](backend/api/routes/agents.py) 为准。

| 方法与路径 | 内容 |
| --- | --- |
| GET `/api/health` | 服务探测与模拟模式 |
| POST `/api/consult/stream` | `thread_id`、`message` |
| POST `/api/agent/resume` | `thread_id`、`task_type`、`interrupt_id`、`resume_value`，恢复当前追问或立场确认 |
| POST `/api/contract/upload` | multipart 文件字段 `file`，可附 `thread_id` 和 `party_stance` |
| POST `/api/contract/review/stream` | `thread_id`、`contract_id`、可选的 `party_stance`，取 `party_a` 或 `party_b` |
| GET `/api/threads/{thread_id}/state` | 查询咨询和合同快照，包括未完成的断点 |

[流式客户端](frontend/src/api/client.ts) 使用 fetch、ReadableStream 和增量 UTF-8 解码。每个 SSE 的 data 为完整事件 JSON。节点事件 `node_start`、`node_end` 按执行次数配对，`answer_token` 追加文本，`citations` 更新引文，`clause_risk` 按条款 ID 合并。客户端以 `hitl_interrupt`、`done` 或 `error` 结束本轮流。连接提前中断时应读取状态再继续，避免重复提交。

## 管理后台

点击顶栏「管理后台」，使用部署环境的 `ADMIN_TOKEN` 验证。上线前请覆盖示例口令。认证信息仅保存在当前标签页的 `sessionStorage`，点击「退出管理」清除。所有 `/api/admin` 接口均校验 `X-Admin-Token`。

支持文字版 PDF、DOCX、XLSX、PPTX、TXT、HTML、HTM 和 Markdown（.md），单文件最大 32 MiB。扫描件请先做 OCR。上传后可在右侧核对三个节点的耗时，在左侧展开切片。默认仅检索现行有效的材料。删除操作同时清理该文档的向量、切片、台账和原件。断开页面后入库任务仍可继续，请先刷新列表确认结果再重试。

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

## 评测与演示数据

```powershell
uv run python scripts/run_eval.py --dataset data/eval/retrieval_smoke.json
uv run python scripts/run_eval.py --dataset data/eval/end_to_end_sample.json
uv run python scripts/run_eval.py --dataset data/eval/retrieval_smoke.json --limit 3 --corpus data/corpus/sample_200.jsonl --output reports/quick.md
uv run python scripts/generate_demo_contracts.py
```

评测固定使用 MOCK，默认载入全量语料，不要求启动 API。每题独立线程，检索题调用 RetrievalService，其余题运行咨询图。默认输出 `reports/<数据集名称>.md`，同名报告会更新。演示生成器会重新生成两份虚构合同。

- [检索抽查集](data/eval/retrieval_smoke.json) 使用字符串 `query` 和 `expected`（目标 chunk_id）。默认种子缺两个目标，建议使用全量或 200 条样本。
- [扩展模板](data/eval/end_to_end_sample.json) 包含 8 题。用 `kind` 区分 qa、clarify、obsolete 和 calculate。追问题填写 `missing_slots`，可用 `resume` 验证补充后的结果。旧法题给出 `obsolete_id` 和目标现行依据。计算题用 `tool` 和 `amounts` 标注预期工具及金额，区分利息、本息和超出部分。
- Hit@5 和 MRR@5 只统计指定目标 ID 的题。未命中计零。追问触发率按应追问题统计，槽位是否一致另影响通过率。旧法拦截要求未过滤时出现指定旧法，过滤后全部引文有效且命中目标。无适用样本显示“不适用”。工具检查比较结构化金额，不评判法律结论。
- 查看[检索报告](reports/retrieval_smoke.md)与[咨询图报告](reports/end_to_end_sample.md)。这些是离线小样本联调结果，不能推断真实模型准确率。耗时含首次建索引及旧法对照查询。

## 验证

在未设置 `MOCK_CORPUS_PATH` 的独立终端运行，保证种子基线测试使用默认数据。Node.js 原生流测试使用支持直接读取 TypeScript 的 Node.js 24。

```powershell
uv run ruff check backend tests scripts
uv run pytest -q
npm --prefix frontend run build
node --test frontend/tests/stream.test.mjs
npm --prefix frontend run lint
```
