import asyncio
import json
from collections import Counter
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import httpx
import pymupdf
import pytest
import pytest_asyncio
from docx import Document
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pymongo.errors import ServerSelectionTimeoutError

from backend.agents import checkpointer, contract_graph
from backend.agents.consult_graph import MAX_CLARIFICATIONS, build_consult_graph
from backend.agents.contract_graph import build_contract_graph
from backend.api.main import create_app
from backend.core.config import Settings, get_settings
from backend.ingestion.loader import load_jsonl
from backend.parsers.contract_parser import split_clauses
from backend.schemas.protocol import ClauseRiskItem, LegalCitation, SSETraceEvent

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("MOCK_EXTERNAL_SERVICES", "true")
    get_settings.cache_clear()

    async def unexpected_request(*args, **kwargs):
        pytest.fail("离线模式触发了外部网络请求")

    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", unexpected_request
    )
    yield
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def api():
    app = create_app(Settings(mock_external_services=True))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        yield client


def config(thread="t"):
    return {"configurable": {"thread_id": thread}, "recursion_limit": 15}


def citation(score=0.9):
    row = next(c for c in load_jsonl() if c.article_no == "第五百八十五条")
    return LegalCitation.model_validate({**row.record(), "rerank_score": score})


async def test_saver_fallback_and_cleanup(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    settings = Settings(mock_external_services=False)
    client = MagicMock()
    client.admin.command.side_effect = ServerSelectionTimeoutError("offline")
    monkeypatch.setattr(checkpointer, "MongoClient", MagicMock(return_value=client))
    async with checkpointer.open_checkpointer(settings) as saver:
        assert isinstance(saver, InMemorySaver)
    client.close.assert_called_once()
    live = MagicMock()
    monkeypatch.setattr(checkpointer, "_open_mongo", lambda settings: live)
    async with checkpointer.open_checkpointer(settings) as saver:
        assert saver is live
    live.close.assert_called_once()


async def test_consult_interrupt_calculation_and_correction():
    graph = build_consult_graph()
    first = await graph.ainvoke(
        {"message": "公司辞退了我，经济补偿金是多少？"}, config()
    )
    missing = first["__interrupt__"][0].value
    assert set(missing["missing_slots"]) == {"work_months", "avg_monthly_salary"}
    assert missing["questions"]["work_months"]
    resumed = await graph.ainvoke(
        Command(resume="工龄三年半，月薪8000，社平工资6000。"), config()
    )
    assert resumed["case_profile"].key_numbers["work_months"] == 42
    tool = resumed["tool_results"][0]
    assert tool["tool"] == "calc_labor_compensation"
    assert tool["total_amount"] == 32000 and not tool["estimate"]
    answer = resumed["final_answer"]
    assert (
        answer.index("大前提") < answer.index("小前提") < answer.index("结论与行动建议")
    )
    assert "32000" in answer
    assert resumed["citations"][0].article_no in answer
    corrected = await graph.ainvoke(
        {"message": "月薪改为9000，经济补偿金呢？"}, config()
    )
    assert corrected["tool_results"][0]["total_amount"] == 36000
    updated = await graph.ainvoke(
        {"message": "离职前12个月平均工资更正为10000。"}, config()
    )
    assert updated["case_profile"].key_numbers["work_months"] == 42
    assert updated["tool_results"][0]["total_amount"] == 40000
    assert not (await graph.aget_state(config())).interrupts


async def test_general_question_needs_no_calculation():
    graph = build_consult_graph()
    result = await graph.ainvoke(
        {"message": "劳动合同法对经济补偿金有什么规定？"}, config()
    )
    assert not result.get("__interrupt__")
    assert result["citations"] and not result["tool_results"]
    assert "大前提" in result["final_answer"]
    loan = await graph.ainvoke({"message": "借款年利率24%是否合法？"}, config("rate"))
    assert loan["citations"][0].article_no == "第二十五条"
    assert not loan.get("__interrupt__") and not loan["tool_results"]


async def test_live_model_protocol_with_intercepted_http(monkeypatch):
    requests = []
    parts = ["大前提\n经济补偿", "\n小前提\n合计 7000 元", "\n结论与行动建议\n核对工资"]

    async def intercept(self, request):
        body = json.loads(request.content)
        requests.append(body)
        model = body["model"]
        if body.get("stream"):
            frames = []
            for part in parts:
                delta = {"role": "assistant", "content": part}
                chunk = {"model": model, "choices": [{"index": 0, "delta": delta}]}
                frames.append(f"data: {json.dumps(chunk)}\n\n")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join(frames) + "data: [DONE]\n\n",
            )
        message = {"role": "assistant"}
        if model == "qwen-flash":
            message["content"] = json.dumps(
                {
                    "dispute_category": "劳动争议",
                    "key_numbers": {"work_months": 12, "avg_monthly_salary": 7000},
                }
            )
        else:
            # 模型擅自改动的数字不能替换用户确认的数据。
            message["tool_calls"] = [
                {
                    "id": "calc-1",
                    "type": "function",
                    "function": {
                        "name": "calc_labor_compensation",
                        "arguments": '{"work_months": 120}',
                    },
                }
            ]
        return httpx.Response(
            200,
            json={
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    settings = Settings(mock_external_services=False, dashscope_api_key="unit-test")
    row = next(c for c in load_jsonl() if c.article_no == "第四十七条")
    source = LegalCitation.model_validate({**row.record(), "rerank_score": 0.9})
    graph = build_consult_graph(
        settings=settings, search=AsyncMock(return_value=[source])
    )
    events = [
        e
        async for e in graph.astream(
            {"message": "工龄一年，月薪7000，经济补偿金多少？"},
            config(),
            stream_mode="custom",
        )
    ]
    assert [r["model"] for r in requests] == ["qwen-flash", "qwen-plus", "qwen-plus"]
    assert requests[0]["enable_thinking"] is False
    assert requests[0]["response_format"]["type"] == "json_schema"
    assert requests[1]["tool_choice"]["function"]["name"] == "calc_labor_compensation"
    choice = requests[-1]["messages"][1]["tool_calls"][0]
    assert json.loads(choice["function"]["arguments"])["work_months"] == 12
    tool = next(m for m in requests[-1]["messages"] if m["role"] == "tool")
    assert json.loads(tool["content"])["total_amount"] == 7000
    assert [
        e["payload"]["text"] for e in events if e["event_type"] == "answer_token"
    ] == parts


async def test_loan_and_no_more_information():
    graph = build_consult_graph()
    result = await graph.ainvoke(
        {"message": "借款本金10000元，预扣1000，年利率24%，LPR3%，365天利息多少？"},
        config(),
    )
    tool = result["tool_results"][0]
    assert tool["tool"] == "calc_loan_overdue_interest"
    assert tool["actual_principal"] == 9000 and tool["protected_interest"] == 1080
    await graph.ainvoke({"message": "我被辞退，经济补偿金有多少？"}, config("other"))
    result = await graph.ainvoke(Command(resume="无更多信息"), config("other"))
    assert not result.get("__interrupt__") and not result["tool_results"]
    assert "暂不核算" in result["final_answer"]


async def test_clarification_bound_and_isolation():
    graph = build_consult_graph()
    await graph.ainvoke({"message": "公司辞退了我，补偿金是多少？"}, config())
    for _ in range(MAX_CLARIFICATIONS):
        result = await graph.ainvoke(Command(resume="稍后再说"), config())
    assert (
        not result.get("__interrupt__")
        and result["clarification_count"] == MAX_CLARIFICATIONS
    )
    assert not (await graph.aget_state(config("separate"))).values


@pytest.mark.parametrize(
    ("scores", "expected"),
    [
        ([0.42, 0.12], "refuse"),
        ([0.45, 0.9], "generate"),
        ([0.02], "refuse"),
        ([0.85], "generate"),
    ],
)
async def test_corrective_retrieval_bounded(scores, expected):
    search = AsyncMock(side_effect=[[citation(score)] for score in scores])
    graph = build_consult_graph(search=search)
    result = await graph.ainvoke({"message": "民法典如何规定违约金？"}, config())
    assert result["decision"] == expected
    assert search.await_count == len(scores)
    assert all(call.kwargs["only_effective"] for call in search.await_args_list)
    assert result["rewrite_count"] == len(scores) - 1
    if len(scores) > 1:
        assert search.await_args_list[0].args != search.await_args_list[1].args
    if expected == "refuse":
        assert (
            "未检索到足够" in result["final_answer"]
            and "第五百八十五条" not in result["final_answer"]
        )


async def test_out_of_scope_never_retrieves():
    search = AsyncMock()
    graph = build_consult_graph(search=search)
    for message in ("天气如何？", "怎么伪造劳动合同骗取赔偿？"):
        result = await graph.ainvoke({"message": message}, config())
        assert result["decision"] == "refuse"
    search.assert_not_awaited()


def contract_input():
    text = "\n".join(f"第{i}条 逾期违约金为租金的百分之十。" for i in range(1, 10))
    clauses = split_clauses(text + "\n第十条 甲方签字：________")
    return {
        "task_id": "review",
        "header": "房屋租赁合同\n甲方（出租人）：张三\n乙方（承租人）：李四",
        "raw_clauses": [c.model_dump() for c in clauses],
    }


async def test_parallel_review_and_reflection(monkeypatch):
    active = peak = 0
    source = citation()
    attempts = Counter()

    async def search(query, only_effective):
        nonlocal active, peak
        assert only_effective
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0.01)
        active -= 1
        return [source]

    async def fabricated(state, clause, candidates, models, feedback=""):
        key = clause["clause_id"]
        attempts[key] += 1
        fake = key == "clause_0002" or (key == "clause_0001" and not feedback)
        cited = source.model_copy(update={"article_no": "第九千条"}) if fake else source
        return ClauseRiskItem(
            **clause,
            risk_level="high" if key == "clause_0003" else "medium",
            stance_impact=f"乙方责任过重，见{cited.title}{cited.article_no}",
            citations=[cited],
            suggested_revision="违约方赔偿实际损失。",
            citation_verified=True,
        )

    monkeypatch.setattr(contract_graph, "review_clause", fabricated)
    archive = AsyncMock()
    graph = build_contract_graph(search=search, save_report=archive)
    start = await graph.ainvoke(
        {**contract_input(), "minio_key": "contracts/example.docx"}, config()
    )
    archive.assert_not_awaited()
    assert start["__interrupt__"][0].value["party_a_name"] == "张三"
    assert start["party_b_role"] == "承租人" and peak == 0
    result = await graph.ainvoke(Command(resume="party_b"), config())
    assert peak == 5 and result["review_stance"] == "party_b"
    assert len(result["substantive_clauses"]) == 9
    assert result["regenerated_count"] == 2
    assert attempts["clause_0001"] == attempts["clause_0002"] == 2
    assert sum(attempts.values()) == 11
    assert result["risk_counts"] == {"high": 1, "medium": 7, "low": 1, "pass": 0}
    items = result["risk_items"]
    assert items[0].clause_id == "clause_0003" and items[-1].clause_id == "clause_0002"
    assert not items[-1].citations and not items[-1].citation_verified
    assert "一般商业条款谈判建议" in items[-1].stance_impact
    assert all(i.citation_verified and i.citations == [source] for i in items[:-1])
    assert all("第九千条" not in i.model_dump_json() for i in items)
    archive.assert_awaited_once()
    report = archive.await_args.args[0]
    assert report["minio_key"] == "contracts/example.docx"
    assert report["risk_counts"] == result["risk_counts"]
    assert report["risk_items"] == [i.model_dump(mode="json") for i in items]


async def events(api, route, body):
    async with api.stream("POST", f"/api/{route}", json=body) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        items = []
        async for line in response.aiter_lines():
            if line.startswith("event:"):
                name = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                event = SSETraceEvent.model_validate_json(line.removeprefix("data:"))
                assert event.event_type == name
                items.append(event)
    assert items
    assert Counter(
        e.node_name for e in items if e.event_type == "node_start"
    ) == Counter(e.node_name for e in items if e.event_type == "node_end")
    assert all(
        e.duration_ms is not None and e.duration_ms >= 0
        for e in items
        if e.event_type == "node_end"
    )
    return items


async def test_consult_sse_state_and_stale_resume(api):
    assert (await api.get("/api/threads/a/state")).status_code == 404
    initial = await events(
        api,
        "consult/stream",
        {"thread_id": "a", "message": "公司违法解除劳动合同赔偿金怎么算？"},
    )
    assert initial[-1].event_type == "hitl_interrupt"
    snapshot = (await api.get("/api/threads/a/state")).json()
    assert (
        snapshot["interrupted"]
        and snapshot["case_profile"]["dispute_category"] == "劳动争议"
    )
    assert any(
        "case_profile" in e.payload for e in initial if e.event_type == "node_end"
    )
    data = {
        "thread_id": "a",
        "task_type": "consult",
        "interrupt_id": initial[-1].payload["interrupt_id"],
        "resume_value": {"work_months": 18, "avg_monthly_salary": 6000},
    }
    resumed = await events(api, "agent/resume", data)
    assert resumed[-1].event_type == "done"
    answer = "".join(
        e.payload["text"] for e in resumed if e.event_type == "answer_token"
    )
    assert "24000" in answer and answer == resumed[-1].payload["final_answer"]
    assert resumed[-1].payload["tool_results"][0]["estimate"] and "估算" in answer
    assert any(e.payload["citations"] for e in resumed if e.event_type == "citations")
    assert not (await api.get("/api/threads/a/state")).json()["interrupted"]
    assert (await events(api, "agent/resume", data))[-1].event_type == "error"


async def test_contract_upload_stance_resume_and_report(api):
    file = BytesIO()
    doc = Document()
    doc.add_paragraph("房屋租赁合同\n甲方：王某\n乙方：陈某")
    doc.add_paragraph("第一条 违约金为月租金的三倍。")
    doc.add_paragraph("第二条 维修费用由乙方全部承担。")
    doc.add_paragraph("第三条 双方签章")
    doc.save(file)
    response = await api.post(
        "/api/contract/upload", files={"file": ("合同.docx", file.getvalue())}
    )
    assert response.status_code == 200
    uploaded = response.json()
    assert uploaded["party_b_name"] == "陈某" and uploaded["total_clauses"] == 3
    thread = uploaded["thread_id"]
    state_url = f"/api/threads/{thread}/state"
    assert (await api.get(state_url)).json()["interrupted"]
    initial = await events(
        api, "contract/review/stream", {"contract_id": uploaded["contract_id"]}
    )
    assert initial[-1].event_type == "hitl_interrupt"
    assert initial[-1].payload["options"] == {"party_a": "甲方", "party_b": "乙方"}
    assert (await api.get(state_url)).json()["interrupted"]
    resumed = await events(
        api,
        "agent/resume",
        {
            "thread_id": thread,
            "task_type": "contract",
            "resume_value": {"party_stance": "party_b"},
        },
    )
    assert len([e for e in resumed if e.event_type == "clause_risk"]) == 2
    assert (
        resumed[-1].event_type == "done" and resumed[-1].payload["stance"] == "party_b"
    )
    state = (await api.get(state_url)).json()
    assert not state["interrupted"] and state["summary_markdown"]
    assert state["contract_report"]["risk_items"] == resumed[-1].payload["risk_items"]
    items = state["contract_report"]["risk_items"]
    assert all(item["citation_verified"] for item in items)
    assert {item["citations"][0]["article_no"] for item in items} == {
        "第五百八十五条",
        "第七百一十三条",
    }


@pytest.mark.parametrize("preselect_on_upload", [True, False])
async def test_pdf_review_preselected_stance(api, preselect_on_upload):
    with pymupdf.open() as doc:
        doc.new_page().insert_text(
            (40, 40), "劳动合同\n第一条 试用期十二个月。", fontname="china-s"
        )
        raw = doc.tobytes()
    stance = {"party_stance": "party_a"}
    upload = await api.post(
        "/api/contract/upload",
        files={"file": ("合同.pdf", raw)},
        data={"thread_id": "pdf", **(stance if preselect_on_upload else {})},
    )
    assert upload.status_code == 200
    result = await events(
        api,
        "contract/review/stream",
        {
            "contract_id": upload.json()["contract_id"],
            **({} if preselect_on_upload else stance),
        },
    )
    assert result[-1].event_type == "done" and result[-1].payload["stance"] == "party_a"
    assert result[-1].payload["thread_id"] == "pdf"
    assert not any(e.event_type == "hitl_interrupt" for e in result)
    assert (
        await api.post("/api/contract/upload", files={"file": ("x.pdf", b"bad")})
    ).status_code == 422
