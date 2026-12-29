"""管理员台账、切片清单及独立于主法规库的回滚边界。"""

import asyncio
import math
import re
from io import BytesIO
from itertools import batched

from pymilvus import DataType

from backend.core.bailian import EMBEDDING_DIMENSIONS, BailianClient
from backend.ingestion.loader import VARCHAR_LIMITS
from backend.retrieval.service import RetrievalService
from backend.schemas.protocol import LegalCitation


class KnowledgeStore:
    def __init__(self, retrieval: RetrievalService):
        self.retrieval = retrieval
        self.storage = retrieval.storage
        self.config = self.storage.settings
        self.mock = self.config.mock_external_services
        self._documents = {}
        self._chunks = {}
        self._files = {}

    @property
    def db(self):
        return self.storage.mongodb[self.config.mongodb_db]

    async def limits(self) -> dict[str, int]:
        if self.mock:
            return VARCHAR_LIMITS
        schema = await self.storage.milvus.describe_collection(
            collection_name=self.config.milvus_collection
        )
        fields = {f["name"]: f for f in schema["fields"]}
        vector = fields["dense_vector"]
        if (
            schema.get("auto_id")
            or not fields["chunk_id"].get("is_primary")
            or vector["type"] != DataType.FLOAT_VECTOR
            or int(vector["params"]["dim"]) != EMBEDDING_DIMENSIONS
        ):
            raise RuntimeError("知识库主键或向量字段不兼容")
        limits = {}
        for name in VARCHAR_LIMITS:
            if fields[name]["type"] != DataType.VARCHAR:
                raise RuntimeError("知识库字段不兼容")
            limits[name] = int(fields[name]["params"]["max_length"])
        return limits

    async def archive(self, key: str, data: bytes):
        if self.mock:
            self._files[key] = data
        else:
            await asyncio.to_thread(
                self.storage.minio.put_object,
                self.config.minio_bucket,
                key,
                BytesIO(data),
                len(data),
            )

    async def write(
        self, document: dict, rows: list[LegalCitation], limits: dict[str, int]
    ):
        doc_id = document["doc_id"]
        chunks = []
        async with BailianClient(self.config) as client:
            for batch in batched(rows, 10):
                vectors = await client.embeddings.aembed_documents(
                    [row.content for row in batch]
                )
                records = []
                for row, vector in zip(batch, vectors, strict=True):
                    if len(vector) != EMBEDDING_DIMENSIONS or not all(
                        map(math.isfinite, vector)
                    ):
                        raise ValueError("向量维度或数值异常")
                    record = row.model_dump(exclude={"rerank_score"})
                    record.update(
                        category="管理员上传",
                        law_level="指导性案例"
                        if row.doc_type == "guiding_case"
                        else "未指定",
                    )
                    if any(
                        len(record[k].encode()) > limit for k, limit in limits.items()
                    ):
                        raise ValueError("知识库字段长度不足")
                    records.append({**record, "dense_vector": vector})
                    chunks.append(
                        {
                            "_id": row.chunk_id,
                            "doc_id": doc_id,
                            "chunk_id": row.chunk_id,
                            "article_no": row.article_no,
                            "parent_context": row.parent_context,
                            "content": row.content,
                            "char_count": len(row.content),
                        }
                    )
                if not self.mock:
                    result = await self.storage.milvus.upsert(
                        collection_name=self.config.milvus_collection, data=records
                    )
                    if result["upsert_count"] != len(records):
                        raise RuntimeError("向量未完整写入")
        if self.mock:
            self._chunks[doc_id] = chunks
            self._documents[doc_id] = document
        else:
            await self.db.kb_chunks.insert_many(chunks)
            await self.db.kb_documents.insert_one({"_id": doc_id, **document})
        await self.retrieval.sync_knowledge(added=rows)

    async def documents(self):
        if self.mock:
            records = reversed(self._documents.values())
        else:
            records = (
                await self.db.kb_documents.find({}, {"_id": 0, "chunk_ids": 0})
                .sort("created_at", -1)
                .to_list()
            )
        return [{k: v for k, v in doc.items() if k != "chunk_ids"} for doc in records]

    async def find(self, doc_id):
        if self.mock:
            return self._documents.get(doc_id)
        return await self.db.kb_documents.find_one({"_id": doc_id})

    async def chunks(self, doc_id):
        if self.mock:
            return [
                {k: v for k, v in item.items() if k != "_id"}
                for item in self._chunks[doc_id]
            ]
        return (
            await self.db.kb_chunks.find({"doc_id": doc_id}, {"_id": 0})
            .sort("chunk_id", 1)
            .to_list()
        )

    async def remove(self, doc_id: str, fmt: str, ids: list[str]):
        if (
            not re.fullmatch("[a-f0-9]{32}", doc_id)
            or not fmt.isalnum()
            or any(not re.fullmatch(rf"kb_{doc_id}_\d{{6}}", key) for key in ids)
        ):
            raise ValueError("拒绝删除台账范围以外的记录")
        key = f"kb/{doc_id}.{fmt}"
        if self.mock:
            self._chunks.pop(doc_id, None)
            self._files.pop(key, None)
            self._documents.pop(doc_id, None)
        else:
            for batch in batched(ids, 512):
                await self.storage.milvus.delete(
                    collection_name=self.config.milvus_collection, ids=list(batch)
                )
            await asyncio.to_thread(
                self.storage.minio.remove_object, self.config.minio_bucket, key
            )
            await self.db.kb_chunks.delete_many({"doc_id": doc_id})
            # 最后才删台账，外部服务异常时可按同一组主键重试。
            await self.db.kb_documents.delete_one({"_id": doc_id})
        await self.retrieval.sync_knowledge(removed=ids)
