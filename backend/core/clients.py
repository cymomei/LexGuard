"""按应用生命周期复用存储客户端。所有网络探测均异步执行。"""

import asyncio
import logging
from contextlib import AsyncExitStack
from functools import cached_property
from typing import Literal
from urllib.parse import urlsplit

from minio import Minio
from pymilvus import AsyncMilvusClient
from pymongo import AsyncMongoClient
from urllib3 import PoolManager, Timeout

from backend.core.config import Settings

logger = logging.getLogger(__name__)


class StorageClients:
    """每个 FastAPI 实例持有一份，首次使用时才创建对应连接池。"""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._resources = AsyncExitStack()

    def _require_live_mode(self) -> None:
        if self.settings.mock_external_services:
            raise RuntimeError("模拟模式已禁用外部存储连接")

    @cached_property
    def mongodb(self) -> AsyncMongoClient:
        self._require_live_mode()
        client = AsyncMongoClient(
            self.settings.mongodb_uri.get_secret_value(),
            serverSelectionTimeoutMS=max(
                1, int(self.settings.health_timeout_seconds * 1000)
            ),
        )
        self._resources.push_async_callback(client.close)
        return client

    @cached_property
    def milvus(self) -> AsyncMilvusClient:
        self._require_live_mode()
        uri = self.settings.milvus_uri
        host = urlsplit(uri if "://" in uri else f"//{uri}").hostname or ""
        local = host in {"localhost", "127.0.0.1", "::1"} or host.startswith("192.168.")
        client = AsyncMilvusClient(
            uri=uri,
            grpc_options={"grpc.enable_http_proxy": 0} if local else {},
            token=self.settings.milvus_token.get_secret_value(),
            db_name=self.settings.milvus_db,
            timeout=self.settings.health_timeout_seconds,
        )
        self._resources.push_async_callback(client.close)
        return client

    @cached_property
    def minio(self) -> Minio:
        self._require_live_mode()
        access = self.settings.minio_access_key.get_secret_value()
        secret = self.settings.minio_secret_key.get_secret_value()
        if bool(access) != bool(secret):
            raise ValueError("MinIO 访问密钥与私钥需成对配置")
        # 直接连接的 PoolManager 不读取宿主机 HTTP 代理。
        pool = PoolManager(
            timeout=Timeout(connect=self.settings.health_timeout_seconds, read=30),
            retries=False,
        )
        client = Minio(
            self.settings.minio_endpoint,
            access_key=access or None,
            secret_key=secret or None,
            secure=self.settings.minio_secure,
            http_client=pool,
        )
        self._resources.callback(pool.clear)
        return client

    async def check_mongodb(self) -> bool:
        result = await self.mongodb[self.settings.mongodb_db].command("ping")
        return result.get("ok") == 1

    async def check_milvus(self) -> bool:
        return await self.milvus.has_collection(
            collection_name=self.settings.milvus_collection,
            timeout=self.settings.health_timeout_seconds,
        )

    async def check_minio(self) -> bool:
        return await asyncio.to_thread(
            self.minio.bucket_exists, self.settings.minio_bucket
        )

    async def health(
        self, *, error_details: dict[str, str] | None = None
    ) -> dict[str, Literal["ok", "mock", "error"]]:
        checks = {
            "mongodb": self.check_mongodb,
            "milvus": self.check_milvus,
            "minio": self.check_minio,
        }
        if self.settings.mock_external_services:
            return dict.fromkeys(checks, "mock")
        probes = [
            asyncio.wait_for(check(), timeout=self.settings.health_timeout_seconds)
            for check in checks.values()
        ]
        results = await asyncio.gather(*probes, return_exceptions=True)
        services: dict[str, Literal["ok", "mock", "error"]] = {}
        for name, result in zip(checks, results, strict=True):
            services[name] = "ok" if result is True else "error"
            if result is True:
                continue
            reason = {
                "mongodb": "数据库 ping 失败",
                "milvus": "知识集合不存在",
                "minio": "合同存储桶不存在",
            }[name]
            if isinstance(result, BaseException):
                # SDK 异常文本可能包含连接串，仅记录服务和异常类型。
                logger.warning("%s 健康检查失败 (%s)", name, type(result).__name__)
                reason = (
                    "连接超时"
                    if isinstance(result, TimeoutError)
                    else f"探测失败 ({type(result).__name__})"
                )
            if error_details is not None:
                error_details[name] = reason
        return services

    async def close(self) -> None:
        try:
            await self._resources.aclose()
        finally:
            # 应用重新启动时按需建立新连接，避免复用已关闭的池。
            for name in ("mongodb", "milvus", "minio"):
                self.__dict__.pop(name, None)
