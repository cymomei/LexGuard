"""百炼兼容接口。用 async with BailianClient() 共享并释放连接池。"""

import asyncio
import json
import re
from functools import cached_property
from typing import Self

import httpx
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from openai import APIConnectionError, APIStatusError
from pydantic import BaseModel, Field

from backend.core.config import Settings, get_settings

EMBEDDING_DIMENSIONS = 1024
RERANK_INSTRUCT = (
    "Rank Chinese statutes and guiding cases by how directly they address "
    "the legal issue and facts in the query."
)


def transient_failure(exc: Exception) -> bool:
    """只有连接、限流和服务端暂时故障可以重试或降级。"""
    if isinstance(exc, (TimeoutError, APIConnectionError, httpx.TransportError)):
        return True
    if isinstance(exc, (APIStatusError, httpx.HTTPStatusError)):
        status = exc.response.status_code
        return status in {408, 429} or status >= 500
    return False


class RerankResult(BaseModel):
    index: int = Field(ge=0)
    relevance_score: float = Field(ge=0, le=1)


class _RerankResponse(BaseModel):
    results: list[RerankResult]


def _mock_response(request: httpx.Request) -> httpx.Response:
    """离线联调固定返回模拟回答、字符频次向量和按字符重合度排序的候选。"""
    body = json.loads(request.content)
    if request.url.path.endswith("/chat/completions"):
        message = {"role": "assistant", "content": "【模拟模式】已收到请求。"}
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            },
        )
    if request.url.path.endswith("/embeddings"):
        data = []
        for index, text in enumerate(body["input"]):
            vector = [0.0] * EMBEDDING_DIMENSIONS
            for char in text:
                vector[ord(char) % EMBEDDING_DIMENSIONS] += 1
            data.append({"index": index, "embedding": vector, "object": "embedding"})
        return httpx.Response(200, json={"data": data, "model": body["model"]})
    if request.url.path.endswith("/reranks"):
        terms = set(body["query"])
        reference = re.search(
            r"第[零一二三四五六七八九十百千万\d]+条|指导案例\d+号", body["query"]
        )
        results = []
        for i, text in enumerate(body["documents"]):
            score = len(terms.intersection(text)) / len(terms)
            if reference:
                # 精确条号应优先于正文或上下文中交叉引用同一条号的候选。
                header = text.partition("\n")[0]
                score = 0.6 * score + 0.4 * (reference.group() in header)
            results.append({"index": i, "relevance_score": score})
        results.sort(key=lambda item: item["relevance_score"], reverse=True)
        return httpx.Response(200, json={"results": results[: body["top_n"]]})
    return httpx.Response(404)


class _DashScopeHTTP(httpx.AsyncClient):
    """旧版共用地址在模型路由返回 404 时，同源切换到百炼的对话与向量接口。"""

    _use_model_path = False

    async def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        url = request.url
        if (
            url.scheme != "https"
            or url.host != "dashscope.aliyuncs.com"
            or url.path
            not in {
                "/compatible-api/v1/embeddings",
                "/compatible-api/v1/chat/completions",
            }
        ):
            return await super().send(request, **kwargs)
        if not self._use_model_path:
            response = await super().send(request, **kwargs)
            if response.status_code != 404:
                return response
            await response.aclose()
            self._use_model_path = True
        request.url = url.copy_with(
            path=url.path.replace("compatible-api", "compatible-mode")
        )
        return await super().send(request, **kwargs)


class BailianClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        mock = self.settings.mock_external_services
        self._key = (
            "mock" if mock else self.settings.dashscope_api_key.get_secret_value()
        )
        if not self._key.strip():
            raise ValueError("调用百炼需要配置 DASHSCOPE_API_KEY")
        self._base_url = self.settings.dashscope_base_url.rstrip("/")
        self._rerank_base = self._base_url.replace(
            "/compatible-mode/v1", "/compatible-api/v1"
        )
        transport = httpx.MockTransport(_mock_response) if mock else None
        self._http = _DashScopeHTTP(
            transport=transport, timeout=self.settings.dashscope_timeout_seconds
        )
        # LangChain 同时创建同步和异步入口，离线模式下两者都必须隔离网络。
        self._sync_mock = httpx.Client(transport=transport) if mock else None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._http.aclose()
        if self._sync_mock:
            self._sync_mock.close()

    def _model_options(self) -> dict:
        return {
            "api_key": self._key,
            "base_url": self._base_url,
            "timeout": self.settings.dashscope_timeout_seconds,
            "max_retries": 1,
            "http_async_client": self._http,
            "http_client": self._sync_mock,
        }

    @cached_property
    def llm_semaphore(self) -> asyncio.Semaphore:
        return asyncio.Semaphore(3)

    @cached_property
    def fast_llm(self) -> ChatOpenAI:
        return ChatOpenAI(
            model=self.settings.fast_llm,
            extra_body={"enable_thinking": False},
            **self._model_options(),
        )

    @cached_property
    def reasoning_llm(self) -> ChatOpenAI:
        """用于法律三段论、工具调用、风险定性和引文核验。"""
        return ChatOpenAI(
            model=self.settings.reasoning_llm,
            extra_body={"enable_thinking": False},
            **self._model_options(),
        )

    @cached_property
    def embeddings(self) -> OpenAIEmbeddings:
        return OpenAIEmbeddings(
            model=self.settings.embedding_model,
            dimensions=EMBEDDING_DIMENSIONS,
            model_kwargs={"encoding_format": "float"},
            chunk_size=10,
            check_embedding_ctx_length=False,
            **self._model_options(),
        )

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int = 5,
        instruct: str = RERANK_INSTRUCT,
    ) -> list[RerankResult]:
        """按得分降序返回原候选下标，便于回填 LegalCitation.rerank_score。"""
        if not documents:
            return []
        if len(documents) > 500 or top_n < 1:
            raise ValueError("候选文档最多 500 条，top_n 必须为正数")
        if not query.strip() or any(not text.strip() for text in documents):
            raise ValueError("查询和候选文档不能为空")
        limit = min(top_n, len(documents))
        response = await self._http.post(
            f"{self._rerank_base}/reranks",
            headers={"Authorization": f"Bearer {self._key}"},
            json={
                "model": self.settings.rerank_model,
                "query": query,
                "documents": documents,
                "top_n": limit,
                "instruct": instruct,
            },
        )
        response.raise_for_status()
        results = _RerankResponse.model_validate(response.json()).results
        indices = {result.index for result in results}
        if len(indices) != len(results) or any(i >= len(documents) for i in indices):
            raise ValueError("百炼返回了重复或越界的候选文档下标")
        return sorted(results, key=lambda item: item.relevance_score, reverse=True)[
            :limit
        ]
