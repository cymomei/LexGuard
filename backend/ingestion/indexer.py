"""批量校验、向量化和幂等写入法律知识。"""

import argparse
import asyncio
import math
from itertools import batched
from pathlib import Path

from pymilvus import AsyncMilvusClient, DataType

from backend.core.bailian import EMBEDDING_DIMENSIONS, BailianClient
from backend.core.clients import StorageClients
from backend.core.config import Settings, get_settings
from backend.ingestion.loader import SEED_PATH, VARCHAR_LIMITS, load_jsonl


async def ensure_collection(client: AsyncMilvusClient, name: str) -> None:
    if not await client.has_collection(collection_name=name):
        schema = AsyncMilvusClient.create_schema(
            auto_id=False, enable_dynamic_field=False
        )
        for field, size in VARCHAR_LIMITS.items():
            schema.add_field(
                field_name=field,
                datatype=DataType.VARCHAR,
                max_length=size,
                is_primary=field == "chunk_id",
            )
        schema.add_field(
            "dense_vector", DataType.FLOAT_VECTOR, dim=EMBEDDING_DIMENSIONS
        )
        await client.create_collection(collection_name=name, schema=schema)

    # 单独补建缺少的索引，允许建表后异常中断的任务重跑。
    params = AsyncMilvusClient.prepare_index_params()
    for field in ("dense_vector", "doc_type", "validity_status"):
        if await client.list_indexes(collection_name=name, field_name=field):
            continue
        if field == "dense_vector":
            params.add_index(
                field_name=field,
                index_type="HNSW",
                metric_type="COSINE",
                params={"M": 16, "efConstruction": 200},
            )
        else:
            params.add_index(field_name=field, index_type="TRIE")
    if len(params):
        await client.create_index(collection_name=name, index_params=params)
    await client.load_collection(collection_name=name)


async def index_knowledge(
    path: str | Path = SEED_PATH,
    batch_size: int = 10,
    *,
    settings: Settings | None = None,
) -> int:
    if not 1 <= batch_size <= 10:
        raise ValueError("batch_size 必须在 1 到 10 之间")
    config = settings or get_settings()
    chunks = await asyncio.to_thread(load_jsonl, path)
    name = config.milvus_collection
    storage = StorageClients(config)
    try:
        async with BailianClient(config) as models:
            if not config.mock_external_services:
                await ensure_collection(storage.milvus, name)
            for batch in batched(chunks, batch_size):
                vectors = await models.embeddings.aembed_documents(
                    [chunk.content for chunk in batch]
                )
                records = []
                for chunk, vector in zip(batch, vectors, strict=True):
                    if len(vector) != EMBEDDING_DIMENSIONS or not all(
                        map(math.isfinite, vector)
                    ):
                        raise ValueError(f"{chunk.chunk_id} 向量维度或数值异常")
                    records.append({**chunk.record(), "dense_vector": vector})
                if not config.mock_external_services:
                    result = await storage.milvus.upsert(
                        collection_name=name, data=records
                    )
                    if result["upsert_count"] != len(records):
                        raise RuntimeError(
                            f"写入不完整，请重试批次 {batch[0].chunk_id}"
                        )
            if not config.mock_external_services:
                await storage.milvus.flush(collection_name=name)
    finally:
        await storage.close()
    return len(chunks)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=SEED_PATH)
    parser.add_argument("--batch-size", type=int, default=10)
    args = parser.parse_args()
    config = get_settings()
    count = asyncio.run(index_knowledge(args.input, args.batch_size, settings=config))
    action = (
        "模拟校验及向量化"
        if config.mock_external_services
        else f"写入 {config.milvus_collection}"
    )
    print(f"{action}完成，共 {count} 条")


if __name__ == "__main__":
    main()
