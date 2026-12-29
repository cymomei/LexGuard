import asyncio
import json
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.agents.slot_rules import SLOT_RULES, clarification_questions
from backend.api.main import create_app
from backend.core import clients
from backend.core.bailian import BailianClient
from backend.core.config import Settings
from backend.prompts import templates
from backend.schemas.protocol import (
    CaseProfile,
    ClauseRiskItem,
    ConsultRequest,
    ConsultResponse,
    ConsultResumeRequest,
    ContractReviewRequest,
    ContractReviewResponse,
    ContractUploadRequest,
    ContractUploadResponse,
    LegalCitation,
    SessionResponse,
    SSETraceEvent,
)


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch):
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
        monkeypatch.delenv(field, raising=False)


def test_example_matches_service_defaults():
    example = Path(__file__).resolve().parents[1] / ".env.example"
    defaults = Settings()
    assert Settings(_env_file=example) == defaults
    assert defaults.mock_external_services is True
    assert defaults.rerank_model == "qwen3.7-text-rerank"
    assert defaults.mongodb_uri.get_secret_value() == "mongodb://192.168.91.222:27017"
    assert defaults.milvus_uri == "http://192.168.91.222:19530"
    assert defaults.minio_endpoint == "192.168.91.222:9000"
    assert defaults.langfuse_base_url == "http://192.168.91.222:3000"


def test_settings_parse_environment(monkeypatch):
    monkeypatch.setenv("MOCK_EXTERNAL_SERVICES", "false")
    monkeypatch.setenv("MINIO_SECURE", "1")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-secret")
    monkeypatch.setenv("HEALTH_TIMEOUT_SECONDS", "1.5")
    monkeypatch.setenv("CORS_ORIGINS", '["https://example.org"]')
    config = Settings()
    assert not config.mock_external_services
    assert config.minio_secure
    assert config.health_timeout_seconds == 1.5
    assert config.cors_origins == ["https://example.org"]
    assert config.dashscope_api_key.get_secret_value() == "test-secret"
    assert "test-secret" not in config.model_dump_json()
    monkeypatch.setenv("HEALTH_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValidationError):
        Settings()


def test_protocol_round_trip():
    citation = LegalCitation.model_validate(
        {
            "chunk_id": "statute_labor_047",
            "doc_type": "statute",
            "title": "《劳动合同法》",
            "article_no": "第四十七条",
            "content": "测试条文",
            "rerank_score": 0.9,
        }
    )
    assert citation.validity_status == "现行有效"
    item = ClauseRiskItem(
        clause_id="1",
        clause_title="解除",
        original_text="第一条\n解除约定",
        risk_level="medium",
        stance_impact="需补充约定",
        citations=[citation],
    )
    assert not item.citation_verified
    review = ContractReviewResponse(
        thread_id="t", task_id="r", stance="party_a", total_clauses=3, risk_items=[item]
    )
    session = SessionResponse(thread_id="t", mode="contract", contract_report=review)
    data = session.model_dump(mode="json")
    assert data["contract_report"]["risk_counts"]["medium"] == 1
    assert SessionResponse.model_validate(data) == session
    event = SSETraceEvent(event_type="clause_risk", payload={"item": item.model_dump()})
    frame = event.to_sse()
    assert frame.startswith("event: clause_risk\ndata: ") and frame.endswith("\n\n")
    assert SSETraceEvent.model_validate_json(frame.splitlines()[1][6:]) == event
    with pytest.raises(ValidationError):
        SSETraceEvent(event_type="unknown")


def test_consult_models():
    request = ConsultRequest(thread_id=" t ", message=" 押金怎么退？ ")
    assert request.model_dump() == {"thread_id": "t", "message": "押金怎么退？"}
    resume = ConsultResumeRequest(thread_id="t", resume_value={"deposit": 0})
    profile = CaseProfile(dispute_category="房屋租赁", key_numbers=resume.resume_value)
    result = ConsultResponse(thread_id="t", final_answer="测试", case_profile=profile)
    assert ConsultResponse.model_validate_json(result.model_dump_json()) == result
    assert CaseProfile().key_numbers == {}
    with pytest.raises(ValidationError):
        ConsultRequest(thread_id="t", message="  ")


def test_contract_requests():
    for name in ("合同.docx", "租赁.PDF"):
        upload = UploadFile(BytesIO(b"test"), filename=name)
        assert ContractUploadRequest(file=upload).file is upload
    with pytest.raises(ValidationError):
        ContractUploadRequest(file=UploadFile(BytesIO(), filename="合同.pdf.exe"))
    parties = ContractUploadResponse(
        thread_id="t",
        task_id="r",
        contract_type="租赁",
        party_a_name="甲",
        party_b_name="乙",
    )
    assert (
        ContractReviewRequest(thread_id=parties.thread_id, stance="party_b").stance
        == "party_b"
    )
    with pytest.raises(ValidationError):
        ContractReviewRequest(thread_id="t", stance="neutral")


@pytest.mark.asyncio
async def test_bailian_wire_requests(monkeypatch):
    requests = []

    async def intercept(self, request):
        body = json.loads(request.content)
        requests.append((str(request.url), request.headers["authorization"], body))
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": i, "embedding": [0.2]}
                        for i in range(len(body["input"]))
                    ]
                },
            )
        if request.url.path.endswith("/reranks"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 0, "relevance_score": 0.3},
                        {"index": 1, "relevance_score": 0.9},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "ok"}}
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    settings = Settings(mock_external_services=False, dashscope_api_key="unit-test")
    documents = [f"条文{i}" for i in range(21)]
    async with BailianClient(settings) as client:
        assert client.fast_llm.extra_body == {"enable_thinking": False}
        await client.fast_llm.ainvoke("提取案情")
        await client.reasoning_llm.ainvoke("核验引用")
        assert client.embeddings.chunk_size == 10
        assert client.embeddings.check_embedding_ctx_length is False
        assert len(await client.embeddings.aembed_documents(documents)) == 21
        results = await client.rerank(
            "押金", ["利息", "退押金"], top_n=5, instruct="Rank by relevance."
        )

    base = "https://dashscope.aliyuncs.com/compatible-api/v1"
    assert all(auth == "Bearer unit-test" for _, auth, _ in requests)
    assert requests[0][0] == f"{base}/chat/completions"
    assert requests[0][2]["model"] == "qwen-flash"
    assert requests[0][2]["enable_thinking"] is False
    assert requests[1][2]["model"] == "qwen-plus"
    batches = [body for url, _, body in requests if url == f"{base}/embeddings"]
    assert [len(body["input"]) for body in batches] == [10, 10, 1]
    assert [text for body in batches for text in body["input"]] == documents
    assert all(
        body["model"] == "text-embedding-v4" and body["dimensions"] == 1024
        for body in batches
    )
    assert requests[-1][0] == f"{base}/reranks"
    assert requests[-1][2] == {
        "model": "qwen3.7-text-rerank",
        "query": "押金",
        "documents": ["利息", "退押金"],
        "top_n": 2,
        "instruct": "Rank by relevance.",
    }
    assert [item.index for item in results] == [1, 0]


@pytest.mark.asyncio
async def test_rerank_explicit_legacy_override(monkeypatch):
    monkeypatch.setenv("RERANK_MODEL", "qwen3-rerank")

    async def intercept(self, request):
        assert json.loads(request.content)["model"] == "qwen3-rerank"
        return httpx.Response(
            200, json={"results": [{"index": 0, "relevance_score": 0.8}]}
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    async with BailianClient(
        Settings(mock_external_services=False, dashscope_api_key="unit-test")
    ) as client:
        results = await client.rerank("押金", ["退还押金"])
        assert results[0].relevance_score == 0.8

    monkeypatch.setenv("RERANK_MODEL", "gte-rerank")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.asyncio
async def test_bailian_offline_and_limits():
    with pytest.raises(ValueError, match="DASHSCOPE_API_KEY"):
        BailianClient(Settings(mock_external_services=False))
    async with BailianClient(Settings()) as client:
        assert "模拟" in (await client.fast_llm.ainvoke("请求")).content
        assert len(await client.embeddings.aembed_query("测试")) == 1024
        assert await client.rerank("借款", []) == []
        assert (await client.rerank("借款", ["租赁", "借款合同"], top_n=1))[
            0
        ].index == 1
        with pytest.raises(ValueError):
            await client.rerank("借款", ["合同"] * 501)


def test_health_offline_and_cors(monkeypatch):
    for name in ("AsyncMongoClient", "AsyncMilvusClient", "Minio"):
        monkeypatch.setattr(clients, name, pytest.fail)
    origin = "http://192.168.91.222:5173"
    with TestClient(create_app(Settings())) as api:
        response = api.get("/api/health", headers={"Origin": origin})
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == origin
        assert response.json() == {
            "status": "ok",
            "mock_external_services": True,
            "services": {"mongodb": "mock", "milvus": "mock", "minio": "mock"},
        }


def test_live_health_reuses_and_closes_clients(monkeypatch):
    mongo = MagicMock()
    mongo.return_value.__getitem__.return_value.command = AsyncMock(
        return_value={"ok": 1}
    )
    mongo.return_value.close = AsyncMock()
    milvus = MagicMock()
    milvus.return_value.has_collection = AsyncMock(return_value=True)
    milvus.return_value.close = AsyncMock()
    minio = MagicMock()
    minio.return_value.bucket_exists.side_effect = [True, OSError("private details")]
    monkeypatch.setattr(clients, "AsyncMongoClient", mongo)
    monkeypatch.setattr(clients, "AsyncMilvusClient", milvus)
    monkeypatch.setattr(clients, "Minio", minio)
    with TestClient(create_app(Settings(mock_external_services=False))) as api:
        assert api.get("/api/health").status_code == 200
        response = api.get("/api/health")
        assert response.status_code == 503
        assert response.json()["services"] == {
            "mongodb": "ok",
            "milvus": "ok",
            "minio": "error",
        }
        assert "private details" not in response.text
    for factory in (mongo, milvus, minio):
        factory.assert_called_once()
    mongo.return_value.close.assert_awaited_once()
    milvus.return_value.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_health_bounds_slow_probes(monkeypatch):
    storage = clients.StorageClients(
        Settings(mock_external_services=False, health_timeout_seconds=0.05)
    )
    monkeypatch.setattr(storage, "check_mongodb", asyncio.Event().wait)
    monkeypatch.setattr(storage, "check_milvus", AsyncMock(return_value=False))
    monkeypatch.setattr(storage, "check_minio", AsyncMock(return_value=True))
    assert await storage.health() == {
        "mongodb": "error",
        "milvus": "error",
        "minio": "ok",
    }


def test_clarifications_and_templates():
    assert set(SLOT_RULES) == {"劳动争议", "房屋租赁", "民间借贷"}
    assert clarification_questions(CaseProfile()) == {}
    profile = CaseProfile(
        dispute_category="劳动争议",
        user_role="劳动者",
        key_numbers={"work_months": 0, "has_written_contract": False},
    )
    questions = clarification_questions(profile, asked_slots={"termination_reason"})
    assert list(questions) == ["avg_monthly_salary"]
    prompt = templates.SLOT_EXTRACTION_PROMPT.format(
        case_profile=profile.model_dump_json(),
        slot_rules=json.dumps(SLOT_RULES, ensure_ascii=False),
        message="月薪八千",
    )
    assert questions["avg_monthly_salary"] in prompt
    assert "hyde_text" in templates.HYDE_PROMPT.format(query="押金", case_profile="{}")
    assert "大前提" in templates.SYLLOGISM_PROMPT.format(
        query="押金", case_profile="{}", citations="[]", tool_results="[]"
    )
    assert "出租方" in templates.CONTRACT_REVIEW_PROMPT.format(
        contract_type="租赁",
        party_a_name="出租方",
        party_b_name="承租方",
        stance="party_b",
        clause="{}",
        citations="[]",
        feedback="",
    )
    assert "citation_verified" in templates.REFLECTION_PROMPT.format(
        risk_item="{}", citations="[]"
    )
