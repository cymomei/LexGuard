"""一次上传一个图实例。断点只记录摘要，避免将原件和大批切片写入 Mongo 单个 BSON。"""

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from backend.agents.tracing import traced
from backend.ingestion.chunking import Options, chunk_blocks
from backend.ingestion.store import KnowledgeStore
from backend.parsers.knowledge import InvalidDocument, parse_blocks
from backend.schemas.protocol import SSETraceEvent

logger = logging.getLogger(__name__)


class IngestState(TypedDict, total=False):
    doc_id: str
    format: str
    total_chars: int
    block_count: int
    chunk_strategy: str
    chunk_count: int
    avg_chunk_chars: float
    upsert_count: int


class IngestionGraph:
    def __init__(
        self,
        store: KnowledgeStore,
        saver: BaseCheckpointSaver,
        filename: str,
        data: bytes,
        options: Options,
    ):
        self.doc_id = uuid4().hex
        self.thread_id = "ingest:" + self.doc_id
        self.fmt = Path(filename).suffix.lower().lstrip(".")
        self.store = store
        self.saver = saver
        self.ready = asyncio.Event()
        self.queue: asyncio.Queue[SSETraceEvent] = asyncio.Queue()
        self.invalid = None
        self.archiving = False
        self.ids = []
        self.document = {}

        @traced
        async def parse_document(state: IngestState):
            self.blocks = await asyncio.to_thread(parse_blocks, filename, data)
            self.ready.set()
            self.archiving = True
            await store.archive(f"kb/{state['doc_id']}.{self.fmt}", data)
            return {
                "format": self.fmt,
                "total_chars": sum(len(b.text) for b in self.blocks),
                "block_count": len(self.blocks),
            }

        @traced
        async def chunk_document(state: IngestState):
            self.limits = await store.limits()
            strategy, self.rows = await asyncio.to_thread(
                chunk_blocks, state["doc_id"], self.blocks, options, self.limits
            )
            return {
                "chunk_strategy": strategy,
                "chunk_count": len(self.rows),
                "avg_chunk_chars": round(
                    sum(len(r.content) for r in self.rows) / len(self.rows), 1
                ),
            }

        @traced
        async def embed_and_upsert(state: IngestState):
            self.ids = [row.chunk_id for row in self.rows]
            self.document = {
                **options.model_dump(mode="json"),
                **state,
                "filename": filename,
                "title": self.rows[0].title,
                "created_at": datetime.now(UTC).isoformat(),
            }
            await store.write(
                {**self.document, "chunk_ids": self.ids}, self.rows, self.limits
            )
            return {"doc_id": state["doc_id"], "upsert_count": len(self.rows)}

        graph = StateGraph(IngestState)
        graph.add_sequence([parse_document, chunk_document, embed_and_upsert])
        graph.add_edge(START, "parse_document")
        graph.add_edge("embed_and_upsert", END)
        self.graph = graph.compile(checkpointer=saver)

    async def run(self):
        config = {"configurable": {"thread_id": self.thread_id}}
        try:
            async for frame in self.graph.astream(
                {"doc_id": self.doc_id}, config, stream_mode="custom"
            ):
                self.queue.put_nowait(SSETraceEvent.model_validate(frame))
            terminal = SSETraceEvent(
                event_type="done", payload={"task_type": "ingest", **self.document}
            )
        except InvalidDocument as exc:
            self.invalid = str(exc)
            return
        except Exception as exc:  # noqa: BLE001 - SDK 异常统一脱敏并补偿
            logger.warning("入库失败 %s (%s)", self.doc_id, type(exc).__name__)
            message = "入库失败，请检查文件及存储、模型服务后重试。"
            if self.archiving:
                try:
                    await self.store.remove(self.doc_id, self.fmt, self.ids)
                except Exception as cleanup:  # noqa: BLE001 - SSE 只暴露文档号
                    logger.error(
                        "入库回滚失败 %s (%s)", self.doc_id, type(cleanup).__name__
                    )
                    message = f"入库失败，回滚未完成，请核查文档 {self.doc_id}。"
            terminal = SSETraceEvent(event_type="error", payload={"message": message})
        finally:
            try:
                await self.saver.adelete_thread(self.thread_id)
            except Exception as exc:  # noqa: BLE001 - 断点清理不改变已提交结果
                logger.warning(
                    "清理入库断点失败 %s (%s)", self.doc_id, type(exc).__name__
                )
            self.ready.set()
        self.queue.put_nowait(terminal)

    async def events(self):
        while True:
            event = await self.queue.get()
            yield event
            if event.event_type in {"done", "error"}:
                break
