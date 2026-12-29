"""通过 LangGraph custom 流发布经过筛选的事件，避免把内部状态或未核验批注发给前端。"""

from collections.abc import Awaitable, Callable
from functools import wraps
from time import perf_counter

from langgraph.config import get_stream_writer
from langgraph.errors import GraphInterrupt

from backend.schemas.protocol import SSETraceEvent


def emit(
    event_type: str, node: str, payload: dict, duration_ms: int | None = None
) -> None:
    event = SSETraceEvent(
        event_type=event_type, node_name=node, payload=payload, duration_ms=duration_ms
    )
    get_stream_writer()(event.model_dump(mode="json"))


def traced(node: Callable[..., Awaitable[dict]]):
    @wraps(node)
    async def run(state):
        name = node.__name__
        start = perf_counter()
        emit("node_start", name, {})
        summary = {"status": "error"}
        try:
            update = await node(state)
            summary = {"status": "completed"}
            for key in (
                "case_profile",
                "rewritten_query",
                "rewrite_count",
                "top_score",
                "avg_score",
                "decision",
                "contract_type",
                "party_a_name",
                "party_b_name",
                "review_stance",
                "risk_counts",
                "summary_markdown",
                "tool_results",
                "regenerated_count",
                "format",
                "total_chars",
                "block_count",
                "chunk_strategy",
                "chunk_count",
                "avg_chunk_chars",
                "doc_id",
                "upsert_count",
            ):
                if key in update:
                    summary[key] = update[key]
            for key in ("substantive_clauses", "risk_items", "citations", "drafts"):
                if key in update:
                    summary[f"{key}_count"] = len(update[key])
            return update
        except GraphInterrupt:
            summary = {"status": "interrupted"}
            raise
        finally:
            emit("node_end", name, summary, round((perf_counter() - start) * 1000))

    return run
