"""法条与指导案例检索。三路召回按主键融合，精排仅接触通过效力过滤的材料。"""

import asyncio
import json
import logging
import re
from collections import defaultdict
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from time import monotonic
from weakref import WeakValueDictionary

import httpx
from langchain_core.exceptions import OutputParserException
from openai import APIError
from pydantic import BaseModel, Field, ValidationError
from rank_bm25 import BM25Okapi

from backend.core.bailian import BailianClient, RerankResult, transient_failure
from backend.core.clients import StorageClients
from backend.core.config import get_settings
from backend.ingestion.loader import SEED_PATH, load_jsonl
from backend.prompts.templates import HYDE_PROMPT
from backend.schemas.protocol import LegalCitation

logger = logging.getLogger(__name__)
OUTPUT_FIELDS = [
    field for field in LegalCitation.model_fields if field != "rerank_score"
]


def rrf_fuse(rankings: list[list[str]], k: int = 60) -> list[str]:
    """从 1 开始计位。每路同一主键只计一次，同分按首次出现的次序排列。"""
    if k <= 0:
        raise ValueError("RRF 平滑常数必须为正")
    scores = defaultdict(float)
    for ranking in rankings:
        for rank, key in enumerate(dict.fromkeys(ranking), start=1):
            scores[key] += 1 / (k + rank)
    return sorted(scores, key=scores.get, reverse=True)


def _tokens(text: str) -> list[str]:
    """保留完整条号、英文缩写和数字，对中文采用重叠双字词。"""
    tokens = re.findall(r"第[零一二三四五六七八九十百千万\d]+条|指导案例\d+号", text)
    for word in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", text.lower()):
        if word.isascii() or len(word) == 1:
            tokens.append(word)
        else:
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1))
    return tokens


def _text(row: LegalCitation) -> str:
    context = row.parent_context.partition("\n来源：")[0]
    return f"{row.title} {row.article_no}\n{row.content}\n{context}"


class SparseIndex:
    def __init__(self, rows: list[LegalCitation]):
        self.rows = rows
        self.bm25 = BM25Okapi([_tokens(_text(row)) for row in rows]) if rows else None

    def ranked_ids(self, query: str, limit: int) -> list[str]:
        if not self.bm25:
            return []
        tokens = set(_tokens(query))
        scores = self.bm25.get_scores(list(tokens))
        # 只有一两件指导案例时 IDF 可能为零，保留确实命中词项的记录。
        matches = [
            i
            for i, words in enumerate(self.bm25.doc_freqs)
            if not tokens.isdisjoint(words)
        ]
        matches.sort(
            key=lambda i: (scores[i], len(tokens.intersection(self.bm25.doc_freqs[i]))),
            reverse=True,
        )
        return [self.rows[i].chunk_id for i in matches[:limit]]


class _Uploads:
    def __init__(self):
        self.rows: dict[str, LegalCitation] = {}


# 同一语料的应用与独立 search_legal_knowledge 调用共享模拟库，随应用释放。
_uploads: WeakValueDictionary[Path, _Uploads] = WeakValueDictionary()


@lru_cache(maxsize=8)
def _offline_index(
    types: tuple[str, ...], effective: bool, path: Path = SEED_PATH
) -> SparseIndex:
    return SparseIndex(
        [
            LegalCitation.model_validate(chunk.record())
            for chunk in load_jsonl(path)
            if chunk.doc_type in types
            and (not effective or chunk.validity_status == "现行有效")
        ]
    )


class HydeQuery(BaseModel):
    rewritten_query: str = Field(min_length=1)
    hyde_text: str = Field(min_length=1)


async def _rewrite(query: str, models: BailianClient) -> HydeQuery:
    prompt = HYDE_PROMPT.format(query=query, case_profile="{}")
    model = models.fast_llm.with_structured_output(HydeQuery, method="json_schema")
    for _ in range(2):
        try:
            return HydeQuery.model_validate(await model.ainvoke(prompt))
        except (ValidationError, OutputParserException):
            prompt += "\n请按要求返回完整 JSON，两个字段都必须是非空字符串。"
    return HydeQuery(rewritten_query=query, hyde_text=query)


async def bailian_rerank(
    models: BailianClient, query: str, candidates: list[LegalCitation], limit: int
) -> list[RerankResult]:
    return await models.rerank(query, [_text(row) for row in candidates], top_n=limit)


class RetrievalService:
    """应用内共享稀疏索引，按过滤条件隔离。外部写入后最多一分钟刷新词频。"""

    def __init__(self, storage: StorageClients):
        self.storage = storage
        self.collection = storage.settings.milvus_collection
        self._indexes: dict[str, tuple[float, SparseIndex]] = {}
        self._lock = asyncio.Lock()
        self._path = (storage.settings.mock_corpus_path or SEED_PATH).resolve()
        if storage.settings.mock_external_services:
            self._uploads = _uploads.setdefault(self._path, _Uploads())

    async def sync_knowledge(
        self, *, added: Sequence[LegalCitation] = (), removed: Sequence[str] = ()
    ) -> None:
        """写入或删除后立即失效所有过滤组合，下次 LIVE 检索强一致重建。"""
        async with self._lock:
            if self.storage.settings.mock_external_services:
                rows = self._uploads.rows
                for key in removed:
                    rows.pop(key, None)
                rows.update((row.chunk_id, row) for row in added)
            self._indexes.clear()

    async def refresh_sources(
        self, sources: list[LegalCitation]
    ) -> list[LegalCitation]:
        """续聊前按主键回查。已删除、失效或正文变更的历史命中不能沿用旧精排分。"""
        if self.storage.settings.mock_external_services:
            return [
                c
                for c in sources
                if c.validity_status == "现行有效"
                and (
                    not c.chunk_id.startswith("kb_") or c.chunk_id in self._uploads.rows
                )
            ]
        ids = json.dumps([c.chunk_id for c in sources], ensure_ascii=False)
        rows = await self.storage.milvus.query(
            collection_name=self.collection,
            filter=f'validity_status == "现行有效" and chunk_id in {ids}',
            output_fields=OUTPUT_FIELDS,
            consistency_level="Strong",
        )
        current = {r["chunk_id"]: LegalCitation.model_validate(r) for r in rows}
        return [
            c
            for c in sources
            if c.model_copy(update={"rerank_score": 0.0}) == current.get(c.chunk_id)
        ]

    async def _live_index(self, expression: str) -> SparseIndex:
        async with self._lock:
            cached = self._indexes.get(expression)
            if cached and monotonic() < cached[0]:
                return cached[1]
            iterator = await self.storage.milvus.query_iterator(
                collection_name=self.collection,
                filter=expression,
                output_fields=OUTPUT_FIELDS,
                batch_size=512,
                consistency_level="Strong",
            )
            rows = []
            try:
                async for batch in iterator:
                    rows.extend(LegalCitation.model_validate(row) for row in batch)
            finally:
                await iterator.close()
            index = await asyncio.to_thread(SparseIndex, rows)
            self._indexes[expression] = (monotonic() + 60, index)
            return index

    async def _dense(
        self, models: BailianClient, query: str, expression: str, limit: int
    ) -> tuple[list[list[str]], str]:
        timeout = min(self.storage.settings.dashscope_timeout_seconds, 20)
        try:
            async with asyncio.timeout(timeout):
                rewritten = await _rewrite(query, models)
        except (APIError, httpx.HTTPError, TimeoutError) as exc:
            if not transient_failure(exc):
                raise
            logger.warning("HyDE 暂不可用，使用原查询 (%s)", type(exc).__name__)
            rewritten = HydeQuery(rewritten_query=query, hyde_text=query)
        try:
            async with asyncio.timeout(timeout):
                vectors = await models.embeddings.aembed_documents(
                    list(dict.fromkeys([query, rewritten.hyde_text]))
                )
        except (APIError, httpx.HTTPError, TimeoutError) as exc:
            if not transient_failure(exc):
                raise
            logger.warning("向量化暂不可用，保留 BM25 召回 (%s)", type(exc).__name__)
            return [], rewritten.rewritten_query
        results = await self.storage.milvus.search(
            collection_name=self.collection,
            data=vectors,
            anns_field="dense_vector",
            filter=expression,
            limit=limit,
            consistency_level="Strong",
            search_params={"metric_type": "COSINE", "params": {"ef": max(limit, 64)}},
        )
        rankings = []
        for hits in results:
            ids = []
            for hit in hits:
                key = hit.get("chunk_id") or hit.get("id")
                if not isinstance(key, str) or not key:
                    raise ValueError("Milvus 返回的知识主键无效")
                ids.append(key)
            rankings.append(ids)
        return rankings, rewritten.rewritten_query

    async def search(
        self,
        query: str,
        top_k: int = 5,
        doc_types: list[str] | None = None,
        only_effective: bool = True,
    ) -> list[LegalCitation]:
        query = query.strip()
        if not query or not 1 <= top_k <= 500:
            raise ValueError("查询不能为空，top_k 应在 1 到 500 之间")
        allowed = {"statute", "guiding_case"}
        types = tuple(sorted(allowed if doc_types is None else set(doc_types)))
        if not types:
            return []
        if not allowed.issuperset(types):
            raise ValueError("未知文书类型")
        expression = f"doc_type in {json.dumps(types)}"
        if only_effective:
            expression += ' and validity_status == "现行有效"'

        limit = max(15, top_k)
        config = self.storage.settings
        async with BailianClient(config) as models:
            if config.mock_external_services:
                index = await asyncio.to_thread(
                    _offline_index, types, only_effective, self._path
                )
                added = [
                    row
                    for row in self._uploads.rows.values()
                    if row.doc_type in types
                    and (not only_effective or row.validity_status == "现行有效")
                ]
                if added:
                    index = await asyncio.to_thread(SparseIndex, index.rows + added)
                rankings, keywords = [], query
            else:
                async with asyncio.TaskGroup() as group:
                    sparse = group.create_task(self._live_index(expression))
                    dense = group.create_task(
                        self._dense(models, query, expression, limit)
                    )
                index = sparse.result()
                rankings, rewrite = dense.result()
                keywords = f"{query} {rewrite}"
            rankings.append(await asyncio.to_thread(index.ranked_ids, keywords, limit))
            ids = rrf_fuse(rankings)[: max(20, top_k)]
            if not ids:
                return []
            if config.mock_external_services:
                lookup = {row.chunk_id: row for row in index.rows}
            else:
                # 再查一次当前版本，防止常驻 BM25 快照中的已删除、失效条文进入精排。
                records = await self.storage.milvus.query(
                    collection_name=self.collection,
                    filter=f"{expression} and chunk_id in {json.dumps(ids, ensure_ascii=False)}",
                    output_fields=OUTPUT_FIELDS,
                    consistency_level="Strong",
                )
                lookup = {
                    r["chunk_id"]: LegalCitation.model_validate(r) for r in records
                }
            candidates = [
                lookup[key]
                for key in ids
                if key in lookup
                and lookup[key].doc_type in types
                and (not only_effective or lookup[key].validity_status == "现行有效")
            ]
            try:
                async with asyncio.timeout(min(config.dashscope_timeout_seconds, 20)):
                    ranked = await bailian_rerank(models, query, candidates, top_k)
            except (httpx.HTTPError, TimeoutError) as exc:
                if not transient_failure(exc):
                    raise
                # 保留 RRF 顺序，禁止把融合分数冒充精排置信度。
                logger.warning("精排暂不可用，保留融合顺序 (%s)", type(exc).__name__)
                return [
                    c.model_copy(update={"rerank_score": 0.0})
                    for c in candidates[:top_k]
                ]
            return [
                candidates[hit.index].model_copy(
                    update={"rerank_score": hit.relevance_score}
                )
                for hit in ranked
            ]


async def search_legal_knowledge(
    query: str,
    top_k: int = 5,
    doc_types: list[str] | None = None,
    only_effective: bool = True,
) -> list[LegalCitation]:
    storage = StorageClients(get_settings())
    try:
        return await RetrievalService(storage).search(
            query, top_k, doc_types, only_effective
        )
    finally:
        await storage.close()
