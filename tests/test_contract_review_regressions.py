import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from backend.agents import contract_graph as graph
from backend.api.main import create_app
from backend.core.clients import StorageClients
from backend.core.config import Settings
from backend.ingestion.loader import load_jsonl
from backend.retrieval.service import RetrievalService, SparseIndex
from backend.schemas.protocol import ClauseRiskItem, LegalCitation


def test_legacy_settings_and_precedence(monkeypatch):
    for key in ("MONGODB_URI", "MONGODB_DB", "DASHSCOPE_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MONGO_DB_NAME", "legacy")
    monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27018")
    monkeypatch.setenv("BAILIAN_COMPAT_BASE_URL", "https://example.org/v1")
    settings = Settings()
    assert settings.mongodb_db == "legacy"
    assert settings.mongodb_uri.get_secret_value() == "mongodb://localhost:27018"
    assert settings.dashscope_base_url == "https://example.org/v1"
    monkeypatch.setenv("MONGODB_DB", "current")
    monkeypatch.setenv("DASHSCOPE_BASE_URL", "https://example.org/v2")
    assert Settings().mongodb_db == "current"
    assert Settings().dashscope_base_url == "https://example.org/v2"


@pytest.fixture
def law():
    row = next(c for c in load_jsonl() if c.article_no == "第十九条")
    return LegalCitation.model_validate(row.record())


CLAUSE = {
    "clause_id": "probation",
    "clause_title": "第二条 试用期",
    "original_text": "第二条 约定六个月试用期。",
}


@pytest.mark.parametrize(
    ("impact", "revision", "valid"),
    [
        (
            "参照《劳动合同法》第19条。",
            "第二条 试用期两个月，按本合同第九条结算。",
            True,
        ),
        ("依据中华人民共和国劳动合同法第十九条。", "第2条 试用期两个月。", True),
        ("《劳动合同法》第九千条", "第二条 试用期两个月。", False),
        ("《虚构劳动法》第十九条", "改为两个月。", False),
        ("参照劳动法第十九条。", "改为两个月。", False),
        ("存在试用期风险。", "第二条 参照《劳动合同法》第九千条。", False),
        ("存在试用期风险。", "第二条 参照指导案例9999号。", False),
        ("依据《劳动合同法》第十九条、第二十条。", "改为两个月。", False),
    ],
)
def test_contract_number_and_legal_reference(law, impact, revision, valid):
    item = ClauseRiskItem(
        **CLAUSE,
        risk_level="high",
        stance_impact=impact,
        suggested_revision=revision,
        citations=[law],
    )
    assert (graph._match_sources(item, [law]) == [law]) is valid


@pytest.mark.asyncio
async def test_draft_rehydration_and_independent_review(law):
    models = MagicMock()
    models.settings = Settings(mock_external_services=False)
    models.llm_semaphore = asyncio.Semaphore(1)
    invoke = AsyncMock()
    models.reasoning_llm.with_structured_output.return_value.ainvoke = invoke
    state = {
        "contract_type": "劳动合同",
        "review_stance": "party_b",
        "party_a_name": "甲",
        "party_b_name": "乙",
        "raw_clauses": [
            {"clause_id": "term", "original_text": "第一条 期限一年。"},
            CLAUSE,
        ],
    }
    draft = graph.ReviewDraft(
        risk_level="high",
        stance_impact="超过试用期上限",
        suggested_revision="第二条 试用期两个月。",
        cited_chunk_ids=[law.chunk_id, law.chunk_id],
    )
    expired = law.model_copy(
        update={"chunk_id": "expired", "validity_status": "已废止"}
    )
    invoke.side_effect = [
        draft.model_copy(update={"cited_chunk_ids": ["expired"]}),
        draft.model_copy(update={"cited_chunk_ids": [law.chunk_id, "unknown"]}),
        draft,
        graph.Verification(citation_verified=True),
    ]
    for _ in range(2):
        with pytest.raises(graph.UnknownCitation):
            await graph.review_clause(state, CLAUSE, [law, expired], models)
    item = await graph.review_clause(state, CLAUSE, [law], models)
    assert item.citations == [law] and item.original_text == CLAUSE["original_text"]
    assert not item.citation_verified
    verified, retries = await graph._verify(state, CLAUSE, item, [law], models)
    assert verified.citation_verified and retries == 0
    assert all("期限一年" in c.args[0] for c in invoke.await_args_list)
    assert "$defs" not in graph.ReviewDraft.model_json_schema()
    assert "expired" not in invoke.await_args_list[0].args[0]


@pytest.mark.asyncio
async def test_partial_retrieval_outage_keeps_filtered_candidates(monkeypatch, law):
    storage = StorageClients(Settings(mock_external_services=False))
    db = MagicMock()
    db.search = AsyncMock(return_value=[[{"chunk_id": law.chunk_id}, {"id": "other"}]])
    db.query = AsyncMock(return_value=[law.model_dump()])
    storage.milvus = db
    engine = RetrievalService(storage)
    models = MagicMock()
    models.fast_llm.with_structured_output.return_value.ainvoke = AsyncMock(
        side_effect=httpx.ReadTimeout("hyde")
    )
    models.embeddings.aembed_documents = AsyncMock(return_value=[[0.1]])
    rankings, query = await engine._dense(models, "试用期", "", 5)
    assert rankings == [[law.chunk_id, "other"]] and query == "试用期"
    models.embeddings.aembed_documents.side_effect = TimeoutError()
    models.rerank = AsyncMock(side_effect=httpx.ReadTimeout("rerank"))
    manager = MagicMock()
    manager.__aenter__.return_value = models
    monkeypatch.setattr("backend.retrieval.service.BailianClient", lambda s: manager)
    monkeypatch.setattr(
        engine, "_live_index", AsyncMock(return_value=SparseIndex([law]))
    )
    hits = await engine.search("试用期")
    assert hits == [law] and hits[0].rerank_score == 0
    assert 'validity_status == "现行有效"' in db.query.await_args.kwargs["filter"]


@pytest.mark.asyncio
async def test_same_stance_stream_retry_after_worker_failure(monkeypatch, caplog):
    original = graph.review_clause
    fail = True
    private_message = "private-test-credential"

    async def flaky(*args, **kwargs):
        nonlocal fail
        if fail:
            fail = False
            raise RuntimeError(private_message)
        return await original(*args, **kwargs)

    monkeypatch.setattr(graph, "review_clause", flaky)
    caplog.set_level(logging.ERROR, logger="backend.api.routes.agents")
    app = create_app(Settings(mock_external_services=True))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as api,
    ):
        path = Path("data/demo_contracts/全日制劳动合同（风险审查测试）.docx")
        upload = await api.post(
            "/api/contract/upload", files={"file": (path.name, path.read_bytes())}
        )
        tid = upload.json()["thread_id"]

        async def stream(stance):
            response = await api.post(
                "/api/contract/review/stream",
                json={"thread_id": tid, "party_stance": stance},
            )
            return [
                json.loads(line[5:])
                for line in response.text.splitlines()
                if line.startswith("data:")
            ]

        failed = await stream("party_b")
        assert failed[-1]["event_type"] == "error"
        assert private_message not in json.dumps(failed) + caplog.text
        assert "Traceback" in caplog.text and "flaky" in caplog.text
        conflict = await stream("party_a")
        assert "沿用" in conflict[-1]["payload"]["message"]
        retry = await stream("party_b")
        assert (
            retry[-1]["event_type"] == "done"
            and retry[-1]["payload"]["stance"] == "party_b"
        )
        assert retry[0]["node_name"] == "parallel_clause_workers"
        assert await stream("party_b") == [retry[-1]]
