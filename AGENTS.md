# AGENTS.md - LexGuard (律盾智审)

## Blueprint Reference
- Read `docs/LEXGUARD_DESIGN.md` for full architecture, schemas, Milvus fields, and LangGraph topologies before scaffolding modules.

## Verification Commands
- Python lint check: `uv run ruff check backend tests`
- Unit tests: `uv run pytest -q`
- Frontend build check: `npm --prefix frontend run build`
- Run relevant verification commands and fix syntax/import/type errors before completing each task.

## Hard Technical Constraints
- **Python 3.12+ Async First:** Use native `async/await` across FastAPI, httpx, LangGraph nodes, and storage wrappers. Use Pydantic v2 (`BaseModel`, `model_validate`, `model_dump`).
- **LangGraph StateGraph Only:** Strictly use `langgraph.graph.StateGraph`, `langgraph.types.interrupt`, and `langgraph.types.Command` with `MongoDBSaver` (`langgraph.checkpoint.mongodb`, falling back to `MemorySaver` in unit tests). Do NOT use legacy `LLMChain`, `RetrievalQA`, or `AgentExecutor`.
- **Alibaba Bailian (DashScope) Rules:**
  - `qwen-flash` (`FAST_LLM`): Pass `extra_body={"enable_thinking": False}`.
  - `qwen-plus` (`REASONING_LLM`): Use for legal syllogism, tool calls, and citation reflection.
  - `text-embedding-v4`: Set `chunk_size=10` and `check_embedding_ctx_length=False` on `OpenAIEmbeddings`.
  - Default to `qwen3.7-text-rerank` (`RERANK_MODEL`). Allow `qwen3-rerank` only as an explicit override. Call `https://dashscope.aliyuncs.com/compatible-api/v1/reranks` via `httpx.AsyncClient` with flat JSON (`model`, `query`, `documents`, `top_n`, `instruct`). Do NOT use deprecated `gte-rerank`.
- **Frontend Stack:** Vite + React + TypeScript + Tailwind CSS v4 (`@tailwindcss/vite` plugin in `vite.config.ts` and `@import "tailwindcss";` in `src/index.css`; do NOT run legacy `npx tailwindcss init`).
- **Safety:** Do NOT read or overwrite `.env`; create/update `.env.example` instead.