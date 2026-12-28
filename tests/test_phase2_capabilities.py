import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit
from urllib.request import url2pathname

import httpx
import pymupdf
import pytest
from docx import Document
from fastapi.testclient import TestClient

from backend.api.main import create_app
from backend.core import clients
from backend.core.bailian import BailianClient, RerankResult
from backend.core.config import Settings, get_settings
from backend.ingestion.indexer import index_knowledge
from backend.ingestion.loader import SEED_PATH, VARCHAR_LIMITS, load_jsonl
from backend.mcp_servers.legal_calc import (
    LEGAL_TOOLS,
    calc_labor_compensation,
    calc_loan_overdue_interest,
    mcp,
)
from backend.parsers.contract_parser import (
    parse_contract,
    split_clauses,
    upload_contract,
)
from backend.retrieval import service
from backend.retrieval.service import RetrievalService, rrf_fuse, search_legal_knowledge
from backend.schemas.protocol import LegalCitation


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for key in Settings.model_fields:
        monkeypatch.delenv(key.upper(), raising=False)
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MOCK_EXTERNAL_SERVICES", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_lan_settings_health_and_optional_tracing(monkeypatch):
    config = Settings(
        mock_external_services=False,
        minio_endpoint="http://192.168.4.6:9000/",
        langfuse_tracing_enabled=True,
        langfuse_public_key="public",
    )
    assert not config.langfuse_enabled
    assert config.minio_endpoint == "192.168.4.6:9000"
    assert "http://192.168.4.6:5173" in config.cors_origins
    milvus = MagicMock()
    milvus.return_value.has_collection = AsyncMock(return_value=False)
    milvus.return_value.close = AsyncMock()
    minio = MagicMock()
    minio.return_value.bucket_exists.side_effect = OSError("secret-key")
    monkeypatch.setattr(clients, "AsyncMilvusClient", milvus)
    monkeypatch.setattr(clients, "Minio", minio)
    monkeypatch.setattr(
        clients.StorageClients, "check_mongodb", AsyncMock(side_effect=TimeoutError)
    )
    app = create_app(config)
    with TestClient(app) as api:
        assert app.state.langfuse is None
        response = api.get("/api/health")
        assert response.status_code == 503
        errors = response.json()["error_details"]
        assert "超时" in errors["mongodb"] and "集合" in errors["milvus"]
        assert "OSError" in errors["minio"] and "secret-key" not in response.text
        assert milvus.call_args.kwargs["grpc_options"]["grpc.enable_http_proxy"] == 0
        assert minio.call_args.args[0] == config.minio_endpoint
        assert minio.call_args.kwargs["secure"] is False


def test_seed_validation_and_context():
    rows = load_jsonl()
    assert len(rows) >= 20
    assert len({c.chunk_id for c in rows}) == len(rows)
    assert sum(c.doc_type == "guiding_case" for c in rows) == 2
    assert sum(c.validity_status == "已废止" for c in rows) == 2
    assert all("来源：https://" in row.parent_context for row in rows)
    line = SEED_PATH.read_text(encoding="utf-8").splitlines()[0]
    with TemporaryDirectory() as directory:
        path = Path(directory) / "input.jsonl"
        path.write_text(f"{line}\n{line}", encoding="utf-8")
        with pytest.raises(ValueError, match="重复"):
            load_jsonl(path)
        for invalid in (
            {"content": " "},
            {"title": "中" * 90},
            {"effective_date": "2025-02-29"},
            {"validity_status": "未知"},
            {"doc_type": "article"},
        ):
            path.write_text(json.dumps(json.loads(line) | invalid), encoding="utf-8")
            with pytest.raises(ValueError, match="第 1 行"):
                load_jsonl(path)


@pytest.mark.asyncio
async def test_dashscope_legacy_embedding_path_and_rerank(monkeypatch):
    paths = []

    async def intercept(self, request):
        assert request.url.host == "dashscope.aliyuncs.com"
        assert request.headers["authorization"] == "Bearer test-key"
        paths.append(request.url.path)
        if request.url.path == "/compatible-api/v1/embeddings":
            return httpx.Response(404)
        if request.url.path.endswith("/reranks"):
            return httpx.Response(
                200, json={"results": [{"index": 0, "relevance_score": 0.9}]}
            )
        assert json.loads(request.content)["encoding_format"] == "float"
        return httpx.Response(
            200, json={"data": [{"index": 0, "embedding": [0.1] * 1024}]}
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    config = Settings(mock_external_services=False, dashscope_api_key="test-key")
    async with BailianClient(config) as client:
        for query in ("维修", "退租"):
            assert len(await client.embeddings.aembed_query(query)) == 1024
        await client.rerank("维修", ["租赁物维修"])
    assert paths == [
        "/compatible-api/v1/embeddings",
        "/compatible-mode/v1/embeddings",
        "/compatible-mode/v1/embeddings",
        "/compatible-api/v1/reranks",
    ]


@pytest.mark.asyncio
async def test_live_indexer_batches_schema_and_retry(monkeypatch):
    storage = MagicMock()
    storage.has_collection = AsyncMock(side_effect=[False, True])
    storage.create_collection = AsyncMock()
    storage.list_indexes = AsyncMock(
        side_effect=[[], [], [], ["vector"], ["type"], ["status"]]
    )
    storage.create_index = AsyncMock()
    storage.load_collection = AsyncMock()
    storage.upsert = AsyncMock(
        side_effect=lambda **kwargs: {"upsert_count": len(kwargs["data"])}
    )
    storage.flush = AsyncMock()
    storage.close = AsyncMock()
    monkeypatch.setattr(clients, "AsyncMilvusClient", MagicMock(return_value=storage))
    models = MagicMock()
    embed = AsyncMock(side_effect=lambda texts: [[0.1] * 1024 for _ in texts])
    models.__aenter__.return_value.embeddings.aembed_documents = embed
    monkeypatch.setattr(
        "backend.ingestion.indexer.BailianClient", lambda config: models
    )
    config = Settings(mock_external_services=False)
    count = await index_knowledge(settings=config)
    assert [len(call.args[0]) for call in embed.await_args_list] == [10, 10, count - 20]
    schema = storage.create_collection.await_args.kwargs["schema"]
    assert {f.name for f in schema.fields} == set(VARCHAR_LIMITS) | {"dense_vector"}
    assert schema.primary_field.name == "chunk_id"
    first = storage.upsert.await_args_list[0].kwargs["data"][0]
    assert len(first["dense_vector"]) == 1024
    assert set(first) == set(VARCHAR_LIMITS) | {"dense_vector"}
    assert await index_knowledge(settings=config) == count
    storage.create_collection.assert_awaited_once()
    storage.create_index.assert_awaited_once()
    assert storage.flush.await_count == 2
    with pytest.raises(ValueError):
        await index_knowledge(batch_size=11)


def test_rrf_uses_rank_and_deduplicates_within_each_list():
    assert rrf_fuse([["a", "b", "c"], ["b", "a"], ["b"]]) == ["b", "a", "c"]
    assert rrf_fuse([["a", "a", "b"], ["b", "c"]]) == ["b", "a", "c"]
    assert rrf_fuse([]) == []


@pytest.mark.asyncio
async def test_offline_retrieval_filter_rerank_and_isolation():
    query = "合同法第二百条 借款的利息不得预先在本金中扣除"
    all_laws = await search_legal_knowledge(query, only_effective=False)
    assert all_laws[0].validity_status == "已废止"
    active = await search_legal_knowledge(query, doc_types=["statute"])
    assert all(
        item.validity_status == "现行有效" and item.doc_type == "statute"
        for item in active
    )
    assert any(item.article_no == "第六百七十条" for item in active)
    exact = await search_legal_knowledge("劳动合同法第四十七条", top_k=1)
    assert exact[0].article_no == "第四十七条"
    cases = await search_legal_knowledge("竞业限制", doc_types=["guiding_case"])
    assert cases[0].article_no == "指导案例190号"
    assert all(
        isinstance(row, LegalCitation) and 0 <= row.rerank_score <= 1 for row in cases
    )
    assert await search_legal_knowledge("押金", doc_types=[]) == []
    with pytest.raises(ValueError):
        await search_legal_knowledge("借款", doc_types=['statute"] or true'])


@pytest.mark.asyncio
async def test_online_three_way_retrieval_with_mocked_dependencies(monkeypatch):
    records = [
        row.record()
        for row in load_jsonl()
        if row.article_no in {"第六百七十条", "第二百条"}
    ]
    current, expired = records
    storage = clients.StorageClients(Settings(mock_external_services=False))
    db = MagicMock()
    iterator = MagicMock()
    iterator.__aiter__.return_value = [[current]]
    iterator.close = AsyncMock()
    db.query_iterator = AsyncMock(return_value=iterator)
    db.search = AsyncMock(
        return_value=[[{"id": expired["chunk_id"]}], [{"id": current["chunk_id"]}]]
    )
    db.query = AsyncMock(return_value=records)
    storage.milvus = db
    manager = MagicMock()
    models = manager.__aenter__.return_value
    models.fast_llm = MagicMock()
    models.fast_llm.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value={
            "rewritten_query": "预扣利息",
            "hyde_text": "借款应按实际金额计息",
        }
    )
    models.embeddings.aembed_documents = AsyncMock(
        return_value=[[0.1] * 1024, [0.2] * 1024]
    )
    models.rerank = AsyncMock(
        return_value=[RerankResult(index=0, relevance_score=0.98)]
    )
    monkeypatch.setattr(service, "BailianClient", lambda config: manager)
    engine = RetrievalService(storage)
    hits = await engine.search("砍头息", doc_types=["statute"])
    assert hits[0].rerank_score == 0.98 and hits[0].chunk_id == current["chunk_id"]
    models.embeddings.aembed_documents.assert_awaited_once_with(
        ["砍头息", "借款应按实际金额计息"]
    )
    for method in (db.search, db.query_iterator, db.query):
        expression = method.await_args.kwargs["filter"]
        assert (
            'validity_status == "现行有效"' in expression
            and 'doc_type in ["statute"]' in expression
        )
    assert len(models.rerank.await_args.args[1]) == 1
    iterator.close.assert_awaited_once()
    await engine.search("借款", doc_types=["statute"])
    db.query_iterator.assert_awaited_once()


@pytest.mark.parametrize(
    "months, factor", [(1, 0.5), (5, 0.5), (6, 1), (11, 1), (12, 1), (17, 1.5), (18, 2)]
)
def test_labor_half_year_boundaries(months, factor):
    result = calc_labor_compensation(months, 5000, 6000)
    assert result["compensation_months"] == factor
    assert result["total_amount"] == 5000 * factor


def test_labor_caps_and_notice_base():
    equal = calc_labor_compensation(156, 30000, 10000, "N")
    assert not equal["salary_capped"] and equal["total_amount"] == 390000
    capped = calc_labor_compensation(156, 30001, 10000, "illegal_2N")
    assert capped["years_capped"] and capped["salary_base"] == 30000
    assert capped["total_amount"] == 720000
    notice = calc_labor_compensation(156, 40000, 10000, "N+1", last_month_salary=45000)
    assert notice["total_amount"] == 405000 and notice["notice_pay"] == 45000
    with pytest.raises(ValueError):
        calc_labor_compensation(-1, 5000, 4000)


def test_pre_deduction_and_segmented_interest():
    simple = calc_loan_overdue_interest(10000, 1000, 0.24, 0.03, 365)
    assert simple["actual_principal"] == 9000
    assert simple["protected_interest"] == simple["excess_interest"] == 1080
    segmented = calc_loan_overdue_interest(
        37500,
        1000,
        0.20,
        0.03,
        300,
        [
            {"days": 100, "annual_rate": 0.06},
            {"days": 200},
        ],
    )
    assert segmented["interest_cap"] == 3600
    assert segmented["protected_interest"] == 3000
    assert segmented["excess_interest"] == 1600
    assert segmented["segments"][1]["protected_rate"] == 0.12
    with pytest.raises(ValueError):
        calc_loan_overdue_interest(500, 500, 0.1, 0.03, 90)
    with pytest.raises(ValueError):
        calc_loan_overdue_interest(500, 0, 0.1, 0.03, 90, [{"days": 91}])


@pytest.mark.asyncio
async def test_mcp_and_langchain_bind_same_functions():
    names = {tool.name for tool in await mcp.list_tools()}
    assert names == {"calc_labor_compensation", "calc_loan_overdue_interest"}
    args = {"work_months": 6, "local_avg_salary": 8000, "avg_monthly_salary": 7000}
    mcp_result = await mcp.call_tool("calc_labor_compensation", args)
    assert mcp_result.structured_content == await LEGAL_TOOLS[0].ainvoke(args)
    async with BailianClient() as models:
        bound = models.reasoning_llm.bind_tools(LEGAL_TOOLS)
        assert {entry["function"]["name"] for entry in bound.kwargs["tools"]} == names


def _docx() -> bytes:
    doc = Document()
    doc.add_paragraph("房屋租赁合同")
    doc.add_paragraph("第一条 租金")
    doc.add_paragraph("（一）按照第二条约定付款。")
    doc.add_table(1, 1).cell(0, 0).text = "月租 5000 元"
    doc.add_paragraph("第2条 支付日期")
    raw = BytesIO()
    doc.save(raw)
    return raw.getvalue()


@pytest.mark.asyncio
async def test_docx_and_mock_object_storage():
    raw = _docx()
    doc = await parse_contract("租约.DOCX", raw)
    assert doc.text.startswith("房屋租赁合同")
    assert len(doc.clauses) == 2
    assert "月租 5000 元" in doc.clauses[0].original_text
    stored = await upload_contract("../租约.docx", raw)
    assert stored.minio_key.startswith("contracts/") and ".." not in stored.minio_key
    assert Path(url2pathname(urlsplit(stored.minio_url).path)).read_bytes() == raw
    with pytest.raises(ValueError):
        await parse_contract("合同.pdf", raw)


@pytest.mark.asyncio
async def test_pdf_chinese_clauses_and_fallback():
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text(
            (50, 50), "第十条 解除\n（一）参照第九条执行", fontname="china-s"
        )
        pdf.new_page().insert_text((50, 50), "第十一条 违约金", fontname="china-s")
        raw = pdf.tobytes()
    result = await parse_contract("合同.pdf", raw)
    assert len(result.clauses) == 2
    assert "第九条" in result.clauses[0].original_text
    assert result.clauses[1].clause_title.startswith("第十一条")
    assert len(split_clauses("甲方负责维修。\n\n---\n乙方支付租金。")) == 2
    with pymupdf.open() as blank:
        blank.new_page()
        with pytest.raises(ValueError, match="OCR"):
            await parse_contract("空白.pdf", blank.tobytes())


@pytest.mark.asyncio
async def test_minio_upload_uses_original_and_presigns():
    storage = clients.StorageClients(Settings(mock_external_services=False))
    storage.minio = MagicMock()
    storage.minio.bucket_exists.return_value = False
    storage.minio.presigned_get_object.return_value = "https://example.org/signed"
    raw = _docx()
    stored = await upload_contract("合同.docx", raw, storage)
    storage.minio.make_bucket.assert_called_once_with(storage.settings.minio_bucket)
    bucket, key, stream, size = storage.minio.put_object.call_args.args
    assert (bucket, key, stream.read(), size) == (
        storage.settings.minio_bucket,
        stored.minio_key,
        raw,
        len(raw),
    )
    assert stored.minio_url == "https://example.org/signed"
