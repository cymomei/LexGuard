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
from langchain_core.messages import AIMessageChunk
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pymongo.errors import ServerSelectionTimeoutError

from backend.agents import checkpointer, contract_graph
from backend.agents.consult_answer import action_basis, known_topics, verified_chunks
from backend.agents.consult_graph import MAX_CLARIFICATIONS, build_consult_graph
from backend.agents.contract_graph import build_contract_graph
from backend.agents.facts import extract_offline, merge_profile, normalize_pasted_text
from backend.api.main import create_app
from backend.core.config import Settings, get_settings
from backend.ingestion.loader import load_jsonl
from backend.parsers.contract_parser import split_clauses
from backend.schemas.protocol import (
    CaseProfile,
    ClauseRiskItem,
    LegalCitation,
    SSETraceEvent,
)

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


async def test_training_refund_follow_up_is_an_ordinary_message(api):
    async def send(message):
        stream = await events(
            api, "consult/stream", {"thread_id": "training", "message": message}
        )
        assert stream[-1].event_type == "done"
        data = stream[-1].payload
        assert not data["case_profile"]["missing_critical_slots"]
        assert data["case_profile"]["dispute_category"] == "教育培训合同纠纷"
        assert data["citations"] and all(
            c["validity_status"] == "现行有效" for c in data["citations"]
        )
        assert data["final_answer"] == "".join(
            event.payload["text"]
            for event in stream
            if event.event_type == "answer_token"
        )
        return data["final_answer"]

    first = await send(
        "培训机构明明说66天还无法就业就退款，但现在不肯退，我该怎么起诉他"
    )
    for term in (
        "商事仲裁",
        "合同履行地",
        "缴费",
        "求职",
        "12315",
        "线上立案",
        "诉状",
        "？",
    ):
        assert term in first
    second = await send(
        "写进正式合同补充协议里了，学费一共16800元，刚才看了一下合同最后一条写的是凡因本合同引起的争议提交北京仲裁委员会仲裁"
    )
    assert "法院通常不予受理" in second and "向北京仲裁委员会申请仲裁" in second
    assert "16800" in second and "66天" in second
    snapshot = (await api.get("/api/threads/training/state")).json()
    profile = snapshot["case_profile"]
    assert not snapshot["interrupted"] and len(profile["confirmed_facts"]) == 2
    assert profile["key_numbers"] == {
        "tuition_fee": 16800,
        "refund_days": 66,
        "arbitration_institution": "北京仲裁委员会",
    }


TRAINING_START = "在培训机构合同上写有66天没就业就退款，但现在机构不愿意退了怎么办"
TRAINING_EXCERPT = """第 五 条 培 训 流 程 及 就 业 保 障
1. 培 训 考 核 通 过 后 进 入 项 目 实 训。
2. 乙 方 在 就 业准 备 周 结 束 后 正 式 进 入 就 业推 荐 期。
3. 乙 方 需 取 得 大 专 及 以 上 毕 业 证。
4. 就 业推 荐 时 间累 计 超 过 66 个 工作 日（ 不含 就 业准 备 周）仍 未 就 业 则 全 额 退 还 学 费。
Copyright © 成都蜗牛创想科技有限公司
5. 若 乙 方 拒 绝接 受 offer 两 次及 以 上，则 视 为 放 弃 第 4 款 退 费 权 益。
6. 自主 就 业 后 3 个 月 内 返 校。
7. 试 用 期 被 辞 退 后 1 个 工作 日 内 联 系 甲 方，30 天 内 返 校。
若 乙方 超 过 60 天 方 才返 校 ，甲 方 不 再 承 担 退 费 责 任。
8. 乙 方 因 个 人 原 因 离 职 不 退 费。"""
TRAINING_PROGRESS = "我已经结束就业准备周满70个工作日了，期间只推过1个外地低薪岗我没去，学费交了15800元，合同最后写争议由甲方所在地法院管辖"


async def test_pdf_contract_deadlines_and_model_overwrite():
    text = normalize_pasted_text(
        "超\t过 66　个 工作\u00a0日（ 不 含 ）\n拒 绝 offer 两 次"
    )
    assert text == "超过66个工作日（不含）\n拒绝 offer 两次"
    first = extract_offline(TRAINING_START, CaseProfile())
    wrong = CaseProfile(
        dispute_category=first.dispute_category,
        key_numbers={"refund_days": 60, "refund_day_unit": "天"},
        confirmed_facts=["60天未就业退款"],
    )
    profile = merge_profile(first, extract_offline(TRAINING_EXCERPT, first, wrong), {})
    for extra in (
        "若 乙方 超 过 60 天 方 才返 校，不 再 承 担 退 费 责 任",
        "我进入就业推荐期满70个工作日",
    ):
        profile = merge_profile(profile, extract_offline(extra, profile, wrong), {})
    assert profile.key_numbers == {
        "refund_days": 66,
        "refund_day_unit": "工作日",
        "document_company": "成都蜗牛创想科技有限公司",
        "report_workdays": 1,
        "return_limit_days": 60,
        "refusal_limit": 2,
        "elapsed_workdays": 70,
    }
    assert "60天未就业退款" not in profile.confirmed_facts


async def test_training_progress_changes_mode_and_preserves_contract():
    graph = build_consult_graph()
    first = await graph.ainvoke({"message": TRAINING_START}, config())
    assert first["answer_mode"] == "action" and "线上立案" in first["final_answer"]
    assert "写在合同里" not in first["final_answer"]
    second = await graph.ainvoke({"message": TRAINING_EXCERPT}, config())
    assert second["answer_mode"] == "clause"
    answer = second["final_answer"]
    for term in (
        "累计超过66个工作日",
        "拒收 offer",
        "格式条款",
        "成都蜗牛创想科技有限公司",
        "民法典",
    ):
        assert term in answer
    assert "线上立案" not in answer and "60天未就业" not in answer
    assert "格式条款" in second["rewritten_query"]
    assert any("条件成就" in q for q in second["additional_queries"])
    third = await graph.ainvoke({"message": TRAINING_PROGRESS}, config())
    assert third["answer_mode"] == "followup"
    assert third["case_profile"].key_numbers["refund_days"] == 66
    for term in ("70个工作日", "未达到2次", "15800元", "甲方所在地法院"):
        assert term in third["final_answer"]
    assert "线上立案" not in third["final_answer"]
    assert len({c.chunk_id for c in third["citations"]}) == len(third["citations"])


async def test_stream_preserves_workday_units_and_does_not_guess_court():
    profile = extract_offline(TRAINING_EXCERPT, CaseProfile())
    profile = merge_profile(profile, extract_offline(TRAINING_PROGRESS, profile), {})

    async def stream():
        yield AIMessageChunk(content="合同第4条以累计超过66")
        yield AIMessageChunk(content="天为条件，评估后重算66日，超过60天返校另论。")
        yield AIMessageChunk(content="1日内报备。可向某某区人民法院起诉。")
        yield AIMessageChunk(content="请向成都蜗牛创想科技有限公司返还学费15800元。")
        yield AIMessageChunk(content="成都蜗牛创想科技有限公司向你返还学费15800元。")
        yield AIMessageChunk(
            content="若管辖条款有效，向甲方所在地基层法院起诉[依据1]。"
        )

    answer = "".join(
        [
            chunk
            async for chunk in verified_chunks(stream(), [citation()], profile=profile)
        ]
    )
    assert "合同第五条第4款" in answer
    assert answer.count("66个工作日") == 2
    assert "60天返校" in answer and "1个工作日内报备" in answer
    assert "某某区" not in answer and "甲方所在地法院" in answer
    assert "判令被告向本人返还培训费人民币15800元" in answer
    assert answer.count("15800元") == 1
    assert "第五百八十五条" not in answer


async def test_short_confirmation_and_arbitration_followup():
    graph = build_consult_graph()
    await graph.ainvoke({"message": TRAINING_START}, config())
    updated = await graph.ainvoke({"message": "退款承诺写在合同里"}, config())
    assert updated["answer_mode"] == "followup"
    assert (
        "举证" in updated["final_answer"] and "线上立案" not in updated["final_answer"]
    )
    updated = await graph.ainvoke({"message": "学费16800元，北京仲裁委"}, config())
    assert "向北京仲裁委员会申请仲裁" in updated["final_answer"]
    assert "16800元" in updated["final_answer"]


async def test_stream_removes_answered_questions_and_repairs_only_bad_reference():
    async def stream():
        yield AIMessageChunk(content="核实合同第五条约定，参照《虚构法》第")
        yield AIMessageChunk(content="九千条，保存起算通知。回应起算争议。\n")
        yield AIMessageChunk(
            content="退款承诺写在合同里还是只在宣传页？\n学费多少元？\n"
        )
        yield AIMessageChunk(content="合同有仲裁条款吗？\n有推荐岗位记录吗？\n")
        yield AIMessageChunk(content="对照[依据1]。")

    nested = citation().model_copy(
        update={
            "title": "《最高人民法院关于适用《中华人民共和国民法典》合同编通则若干问题的解释》",
            "article_no": "第十条",
        }
    )
    topics = known_topics(
        CaseProfile(key_numbers={"tuition_fee": 16800}),
        [TRAINING_START, "约定提交北京仲裁委员会"],
    )
    answer = "".join(
        [c async for c in verified_chunks(stream(), [nested], known=topics)]
    )
    assert "合同第五条" in answer and "保存起算通知" in answer
    assert nested.title + "第十条" in answer
    assert answer.count("？") == 1 and "有推荐岗位记录吗" in answer
    assert "虚构" not in answer and "九千" not in answer


async def test_current_low_confidence_cannot_borrow_historical_score():
    search = AsyncMock(return_value=[citation()])
    graph = build_consult_graph(search=search)
    await graph.ainvoke({"message": TRAINING_START}, config())
    search.return_value = [citation(0.01)]
    second = await graph.ainvoke({"message": TRAINING_EXCERPT}, config())
    assert second["decision"] == "refuse" and second["top_score"] == 0.01


async def test_live_mode_uses_new_issues_and_revalidates_prior_sources(monkeypatch):
    requests = []
    drafts = iter(
        [
            "先核对服务约定[依据1]。\n退款承诺写在合同里吗？\n实付学费多少元？",
            "核对正式推荐期的通知。格式条款能否排除退费权，见[依据1]。\n你拒收的两次offer是否匹配？\n何时进入推荐期？",
            "如果计时有效，已过约定期限[依据1]。\n你实付学费是多少？\n合同有仲裁条款吗？",
        ]
    )

    async def intercept(self, request):
        body = json.loads(request.content)
        requests.append(body)
        if body.get("stream"):
            delta = {"role": "assistant", "content": next(drafts)}
            chunk = {"model": body["model"], "choices": [{"index": 0, "delta": delta}]}
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )
        message = {
            "role": "assistant",
            "content": json.dumps(
                {
                    "dispute_category": "教育培训合同纠纷",
                    "key_numbers": {"refund_days": 60},
                }
            ),
        }
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    source = next(c for c in load_jsonl() if c.article_no == "第四百九十七条")
    current = LegalCitation.model_validate({**source.record(), "rerank_score": 0.9})
    search = AsyncMock(return_value=[citation()])
    refresh = AsyncMock(return_value=[])
    graph = build_consult_graph(
        settings=Settings(mock_external_services=False, dashscope_api_key="unit-test"),
        search=search,
        refresh_sources=refresh,
    )
    first = await graph.ainvoke({"message": TRAINING_START}, config())
    assert (
        "合同里吗" not in first["final_answer"] and "实付学费" in first["final_answer"]
    )
    search.return_value = [current]
    second = await graph.ainvoke({"message": TRAINING_EXCERPT}, config())
    refresh.assert_awaited_once_with(first["citations"])
    assert second["citations"] == [current]
    assert "超过66个工作日" in requests[2]["messages"][-1]["content"]
    assert (
        "拒收的两次" not in second["final_answer"]
        and "何时进入" in second["final_answer"]
    )
    third = await graph.ainvoke({"message": TRAINING_PROGRESS}, config())
    assert "？" not in third["final_answer"]
    assert third["case_profile"].key_numbers["refund_days"] == 66
    assert all("线上立案" not in r["final_answer"] for r in (second, third))
    assert all("第五条" not in call.args[0] for call in search.await_args_list)


async def test_change_to_renovation_drops_previous_labor_facts():
    graph = build_consult_graph()
    await graph.ainvoke({"message": "工龄3年，月薪8000，被辞退怎么维权？"}, config())
    result = await graph.ainvoke(
        {"message": "装修公司拖延工期两个月还临时加价，不交钱就停工，我该怎么维权索赔"},
        config(),
    )
    profile = result["case_profile"]
    assert profile.dispute_category == "装饰装修合同纠纷"
    assert (
        "work_months" not in profile.key_numbers and len(profile.confirmed_facts) == 1
    )
    assert not result.get("__interrupt__") and not result["tool_results"]
    assert "复工" in result["final_answer"] and "违约金" in result["final_answer"]


@pytest.mark.parametrize(
    ("message", "category"),
    [
        ("考证班说包就业，找不到工作不退款怎么起诉", "教育培训合同纠纷"),
        ("预付健身卡商家退款违约，我该怎么维权", "消费者权益纠纷"),
        ("委托中介找工作，收了服务费却没安排上班，怎么起诉", "委托合同纠纷"),
        ("公司不支付劳务承揽报酬怎么维权", "承揽合同纠纷"),
        ("网购假货怎么索赔", "消费者权益纠纷"),
        ("买卖合同没按时交货怎么办", "买卖合同纠纷"),
        ("肖像权侵权如何起诉", "侵权责任纠纷"),
        ("我是培训机构员工，遭辞退怎么申请仲裁", "劳动争议"),
        ("房东不退押金，起诉需要什么证据", "房屋租赁"),
        ("借款逾期怎么立案讨回本息", "民间借贷"),
        ("公司开除我，我要准备什么证据索赔", "劳动争议"),
        ("劳动合同法如何规定违法解除赔偿金计算标准", "劳动争议"),
        ("劳动合同法允许公司单方调岗降薪吗", "劳动争议"),
    ],
)
async def test_direct_answer_boundary(message, category):
    search = AsyncMock(return_value=[citation()])
    graph = build_consult_graph(search=search)
    result = await graph.ainvoke({"message": message}, config())
    assert result["case_profile"].dispute_category == category
    assert not result["case_profile"].missing_critical_slots
    assert result["decision"] == "generate" and not result["tool_results"]


@pytest.mark.parametrize(
    ("question", "slot"),
    [
        ("公司辞退我合法吗", "termination_reason"),
        ("房东可以扣押金吗", "disputed_clause"),
        ("我出借的钱能否要求提前还款", "due_date"),
    ],
)
async def test_only_decisive_fact_is_requested(question, slot):
    graph = build_consult_graph(search=AsyncMock(return_value=[citation()]))
    result = await graph.ainvoke({"message": question}, config())
    assert result["__interrupt__"][0].value["missing_slots"] == [slot]
    reply = {
        "termination_reason": "公司说绩效不合格",
        "disputed_clause": "只扣实际损失",
        "due_date": "下周三",
    }[slot]
    resumed = await graph.ainvoke(Command(resume=reply), config())
    assert resumed["case_profile"].key_numbers[slot] == reply
    assert resumed["decision"] == "generate" and not resumed["tool_results"]


async def test_mixed_action_and_calculation_requires_only_salary():
    graph = build_consult_graph()
    result = await graph.ainvoke(
        {"message": "我工作两年被辞退，怎么维权，还能拿多少经济补偿？"}, config()
    )
    assert result["__interrupt__"][0].value["missing_slots"] == ["avg_monthly_salary"]
    prediction = CaseProfile(
        dispute_category="劳动争议",
        key_numbers={"has_written_contract": False, "avg_monthly_salary": 0},
    )
    profile = extract_offline("我工作两年被辞退", CaseProfile(), prediction)
    assert profile.key_numbers == {"work_months": 24}


async def test_unexplained_dismissal_only_missing_salary():
    graph = build_consult_graph()
    first = await graph.ainvoke(
        {"message": "我在公司工作两年半被无故辞退，能拿多少赔偿？"}, config()
    )
    assert first["__interrupt__"][0].value["missing_slots"] == ["avg_monthly_salary"]
    result = await graph.ainvoke(Command(resume="8000"), config())
    assert result["case_profile"].key_numbers["work_months"] == 30
    tool = result["tool_results"][0]
    assert tool["mode"] == "2N" and tool["total_amount"] == 48000 and tool["estimate"]
    assert "若违法解除成立" in result["final_answer"]


@pytest.mark.parametrize("reply", ["8600元", "上月工资8600元"])
async def test_notice_pay_requires_last_salary_even_with_statute_number(reply):
    graph = build_consult_graph(search=AsyncMock(return_value=[citation()]))
    question = (
        "我工作11个月，平均月工资7200元，当地社平工资6500元，"
        "符合劳动合同法第四十条，选择额外支付一个月工资，按N+1计算总额。"
    )
    state = await graph.ainvoke({"message": question}, config())
    assert state["questions"].keys() == {"last_month_salary"}
    result = await graph.ainvoke(Command(resume=reply), config())
    assert result["tool_results"][0]["total_amount"] == 15800
    assert not result["tool_results"][0]["estimate"]


async def test_unknown_deduction_is_not_one_yuan():
    graph = build_consult_graph(search=AsyncMock(return_value=[citation()]))
    question = (
        "借款本金12000元，预扣了一笔利息，年利率9%，LPR为3%，借期60天，算借期内利息。"
    )
    state = await graph.ainvoke({"message": question}, config())
    assert state["questions"].keys() == {"pre_deducted_fee"}
    result = await graph.ainvoke(Command(resume="500元"), config())
    assert result["tool_results"][0]["actual_principal"] == 11500


async def test_lease_rent_is_not_evidence_of_deposit():
    question = "我是承租人，月租金3000元，合同约定到期退还全部押金，应退我多少钱？"
    prediction = CaseProfile(
        dispute_category="房屋租赁",
        confirmed_facts=["押金3000元"],
        key_numbers={"monthly_rent": 3000, "deposit": 3000},
    )
    profile = extract_offline(question, CaseProfile(), prediction)
    assert profile.key_numbers["monthly_rent"] == 3000
    assert "deposit" not in profile.key_numbers
    assert profile.confirmed_facts == [question]
    graph = build_consult_graph(search=AsyncMock(return_value=[citation()]))
    first = await graph.ainvoke({"message": question}, config())
    assert first["__interrupt__"][0].value["missing_slots"] == ["deposit"]
    resumed = await graph.ainvoke(Command(resume="押二付一"), config())
    assert resumed["case_profile"].key_numbers["deposit"] == 6000
    assert not resumed.get("__interrupt__")


@pytest.mark.parametrize(
    ("message", "amount"),
    [
        ("房租3000，要求退押金", None),
        ("房租3000，押金一直没退", None),
        ("月租金3000元，押金两个月后退", None),
        ("房东要求押金为一个月租金", None),
        ("押一付三，月租3000", 3000),
        ("月租金3000元，押二付一", 6000),
        ("月租3000，押金为一个月租金", 3000),
        ("押金6000", 6000),
        ("交了3000押金", 3000),
        ("房租3000，交了6000元的押金", 6000),
        ("月租3000，押一付三，实际押金4500", 4500),
        ("房租3000元，押金0元", 0),
    ],
)
async def test_deposit_requires_amount_or_explicit_multiplier(message, amount):
    prediction = CaseProfile(dispute_category="房屋租赁", key_numbers={"deposit": 9999})
    profile = extract_offline(message, CaseProfile(), prediction)
    assert profile.key_numbers.get("deposit") == amount
    offline = extract_offline(message, CaseProfile())
    assert offline.key_numbers.get("deposit") == amount


@pytest.mark.parametrize(
    ("question", "slot"),
    [
        ("房东约定全退押金，到期应退我多少钱？", "deposit"),
        (
            "借款本金5000元，没有预扣，LPR3%，借期90天，算借期内利息。",
            "agreed_annual_rate",
        ),
    ],
)
async def test_amount_request_only_asks_for_unknown_input(question, slot):
    state = await build_consult_graph().ainvoke({"message": question}, config())
    assert state["questions"].keys() == {slot}


async def test_replacement_law_search_drops_only_historical_number():
    graph = build_consult_graph(search=AsyncMock(return_value=[citation()]))
    for question, number in [
        ("旧合同法第一百一十四条的违约金约定现在民法典如何规定？", ""),
        ("现行劳动合同法第四十条怎么理解？", "第四十条"),
    ]:
        state = await graph.ainvoke({"message": question}, config(question))
        assert "第一百一十四条" not in state["rewritten_query"]
        if number:
            assert number in state["rewritten_query"]


async def test_civil_case_overrides_incorrect_model_and_checks_streamed_citations():
    prediction = CaseProfile(
        dispute_category="民间借贷", user_role="借款人", key_numbers={"borrow_days": 66}
    )
    profile = extract_offline("培训班承诺66天未就业退款", CaseProfile(), prediction)
    assert profile.dispute_category == "教育培训合同纠纷"
    assert profile.key_numbers == {"refund_days": 66} and not profile.user_role

    async def stream():
        for text in (
            "保存《仲裁申请书》。",
            "约定违约金[依",
            "据1]。\n",
            "依据《虚构法》第",
            "五百八十五条。[依据99]",
        ):
            yield AIMessageChunk(content=text)

    answer = "".join([part async for part in verified_chunks(stream(), [citation()])])
    assert "仲裁申请书" in answer and "《中华人民共和国民法典》第五百八十五条" in answer
    assert "虚构" not in answer and "依据99" not in answer


async def test_action_references_require_current_matching_source():
    async def evidence():
        yield AIMessageChunk(content="核对是否投递5次，参加至少")
        yield AIMessageChunk(content="3次面试。")

    text = "".join(
        [
            part
            async for part in verified_chunks(
                evidence(), [], evidence_facts="约定投递5次"
            )
        ]
    )
    assert "5次" in text and "3次" not in text
    source = next(c for c in load_jsonl() if c.article_no == "第五百七十七条")
    law = LegalCitation.model_validate(source.record())
    obsolete = law.model_copy(update={"validity_status": "已废止"})
    assert not action_basis("装饰装修合同纠纷", [obsolete, citation()])
    result = action_basis("装饰装修合同纠纷", [law])
    assert law.article_no in result and "继续履行" in result
    assert not action_basis("教育培训合同纠纷", [law])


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
