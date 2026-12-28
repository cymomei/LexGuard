"""应用级断点存储与图执行配置。"""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from backend.core.config import Settings

logger = logging.getLogger(__name__)


def _serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(
        allowed_msgpack_modules=[
            ("backend.schemas.protocol", name)
            for name in ("CaseProfile", "LegalCitation", "ClauseRiskItem")
        ]
    )


def memory_saver() -> InMemorySaver:
    return InMemorySaver(serde=_serializer())


def _open_mongo(settings: Settings) -> MongoDBSaver:
    # 当前安装的 MongoDBSaver 用 executor 实现 aget_tuple/aput，构造时同步建索引。
    timeout = max(1, int(settings.health_timeout_seconds * 1000))
    client = MongoClient(
        settings.mongodb_uri.get_secret_value(),
        serverSelectionTimeoutMS=timeout,
        connectTimeoutMS=timeout,
        timeoutMS=timeout,
    )
    try:
        client.admin.command("ping")
        return MongoDBSaver(client, db_name=settings.mongodb_db, serde=_serializer())
    except BaseException:
        client.close()
        raise


@asynccontextmanager
async def open_checkpointer(settings: Settings) -> AsyncIterator[BaseCheckpointSaver]:
    if settings.mock_external_services or "PYTEST_CURRENT_TEST" in os.environ:
        yield memory_saver()
        return
    try:
        saver = await asyncio.to_thread(_open_mongo, settings)
    except (PyMongoError, OSError, ValueError) as exc:
        logger.warning("MongoDB 断点存储不可用，使用进程内存 (%s)", type(exc).__name__)
        yield memory_saver()
        return
    try:
        yield saver
    finally:
        await asyncio.to_thread(saver.close)


def graph_config(settings: Settings, task_type: str, thread_id: str) -> RunnableConfig:
    config: RunnableConfig = {
        "configurable": {"thread_id": f"{task_type}:{thread_id}"},
        "recursion_limit": 15,
    }
    if settings.langfuse_enabled:
        from langfuse.langchain import CallbackHandler

        config["callbacks"] = [CallbackHandler(public_key=settings.langfuse_public_key)]
    return config
