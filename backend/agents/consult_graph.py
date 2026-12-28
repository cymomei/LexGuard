"""带案情记忆、主动追问和检索重试边界的法律咨询图。"""

import json
import re
from typing import Annotated, TypedDict

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt
from pydantic import ValidationError

from backend.agents.checkpointer import memory_saver
from backend.agents.facts import (
    BLOCKED,
    LABOR,
    LABOR_CALC,
    LEASE,
    LOAN,
    LOAN_CALC,
    STOP,
    extract_offline,
    merge_profile,
)
from backend.agents.slot_rules import SLOT_RULES, clarification_questions
from backend.agents.tracing import emit, traced
from backend.core.bailian import BailianClient
from backend.core.config import Settings, get_settings
from backend.mcp_servers.legal_calc import LEGAL_TOOLS
from backend.prompts.templates import (
    HYDE_PROMPT,
    SLOT_EXTRACTION_PROMPT,
    SYLLOGISM_PROMPT,
)
from backend.retrieval.service import HydeQuery, search_legal_knowledge
from backend.schemas.protocol import CaseProfile, LegalCitation

MAX_CLARIFICATIONS = 2
REFUSAL = "未检索到足够的现行有效法律依据，无法给出可靠结论。请补充具体法律争议、发生时间和相关材料。"
TOOLS = {tool.name: tool for tool in LEGAL_TOOLS}


class ConsultState(TypedDict, total=False):
    messages: Annotated[list[BaseMessage], add_messages]
    message: str
    question: str
    supplement: str | dict | None
    case_profile: CaseProfile
    clarification_count: int
    questions: dict[str, str]
    rewritten_query: str
    rewrite_count: int
    citations: list[LegalCitation]
    top_score: float
    avg_score: float
    decision: str
    tool_results: list[dict]
    final_answer: str


def _required(profile: CaseProfile, question: str) -> set[str]:
    category = profile.dispute_category
    if (
        category == LOAN
        and re.search(r"利率.*(?:合法|有效|受保护|上限)", question)
        and not re.search(r"利息多少|算一下|计算|核算", question)
    ):
        return set()
    if re.search(
        r"法条|规定|什么是|如何理解|第.+条|上限|最长|怎么算的", question
    ) and not re.search(r"我|本案|帮忙算|能拿多少|能赔多少", question):
        return set()
    if category == LABOR and LABOR_CALC.search(question):
        return {"work_months", "avg_monthly_salary"}
    if category == LOAN and LOAN_CALC.search(question):
        return {
            "principal_promised",
            "pre_deducted_fee",
            "agreed_annual_rate",
            "lpr_1y",
            "borrow_days",
        }
    return set(SLOT_RULES.get(category, {}))


def _search_terms(question: str, profile: CaseProfile) -> str:
    category = profile.dispute_category
    if re.search(r"第[零一二三四五六七八九十百千万\d]+条|指导案例\d+号", question):
        return question
    if category == LABOR and LABOR_CALC.search(question):
        return "劳动合同法 违法解除 经济补偿 赔偿金 第四十七条 第八十七条"
    if category == LOAN and LOAN_CALC.search(question):
        if "利率" in question and "预扣" not in question and "砍头息" not in question:
            return "民间借贷 借款利率 一年期贷款市场报价利率四倍"
        return "民间借贷 预扣利息 砍头息 实际本金 利率 LPR 四倍"
    return f"{category} {question}".strip()


def _tool_request(
    profile: CaseProfile, question: str
) -> tuple[StructuredTool, dict] | None:
    required = _required(profile, question)
    if profile.missing_critical_slots or not required:
        return None
    numbers = profile.key_numbers
    if profile.dispute_category == LABOR and LABOR_CALC.search(question):
        reason = f"{question} {numbers.get('termination_reason', '')}"
        mode = "N"
        if re.search(r"违法解除|违法辞退|违法开除|2N|赔偿金", reason, re.IGNORECASE):
            mode = "2N"
        elif re.search(r"N\+1|代通知金|未提前通知", reason, re.IGNORECASE):
            mode = "N+1"
        return TOOLS["calc_labor_compensation"], {
            "work_months": numbers["work_months"],
            "avg_monthly_salary": numbers["avg_monthly_salary"],
            "local_avg_salary": numbers.get("local_avg_salary"),
            "last_month_salary": numbers.get("last_month_salary"),
            "termination_type": mode,
        }
    if profile.dispute_category == LOAN and LOAN_CALC.search(question):
        return TOOLS["calc_loan_overdue_interest"], {
            key: numbers[key] for key in required
        }
    return None


async def _calculate(
    state: ConsultState, models: BailianClient | None
) -> tuple[list[dict], list[BaseMessage]]:
    request = _tool_request(state["case_profile"], state["question"])
    if not request:
        return [], []
    tool, args = request
    history = []
    if models:
        bound = models.reasoning_llm.bind_tools(LEGAL_TOOLS, tool_choice=tool.name)
        prompt = HumanMessage(
            content=f"调用 {tool.name} 核算已确认参数，禁止自行补数。\n{json.dumps(args, ensure_ascii=False)}"
        )
        choice = await bound.ainvoke([prompt])
        # 仅执行由已确认槽位组装的参数，模型不可覆盖金额或更换工具。
        if len(choice.tool_calls) == 1 and choice.tool_calls[0]["name"] == tool.name:
            call = {**choice.tool_calls[0], "args": args}
            history = [prompt, AIMessage(content="", tool_calls=[call])]
    try:
        result = await tool.ainvoke(args)
    except ValueError:
        return [
            {
                "tool": tool.name,
                "error": "核算参数无效，请核对工资、工龄、本金、利率或期间。",
            }
        ], []
    if history:
        history.append(
            ToolMessage(
                content=json.dumps(result, ensure_ascii=False),
                tool_call_id=choice.tool_calls[0]["id"],
            )
        )
    return [{"tool": tool.name, **result}], history


def _offline_answer(state: ConsultState, results: list[dict]) -> str:
    profile = state["case_profile"]
    law = "\n".join(
        f"{c.title}{c.article_no}：{c.content}" for c in state["citations"][:2]
    )
    facts = "；".join(profile.confirmed_facts[-3:]) or state["question"]
    detail = ""
    if results:
        result = results[0]
        detail = result.get("error") or "\n".join([*result["rules"], result["formula"]])
        if "mode" in result:
            detail = f"按 {result['mode']} 情形核算，须先确认适用条件。\n{detail}"
    elif profile.missing_critical_slots:
        detail = "信息不足，暂不核算金额。仍需核对：" + " ".join(
            clarification_questions(profile).values()
        )
    advice = {
        LABOR: "核对解除事由和通知时间，保存劳动合同、工资流水、考勤和解除通知。可向劳动争议仲裁机构申请仲裁。",
        LOAN: "核对实际到账本金、利息约定和合同成立日，保留借条、银行流水、还款及催告记录。",
        LEASE: "核对租约与实际履行情况，保留租约、交接记录、付款凭证和书面沟通记录。",
    }.get(profile.dispute_category, "请结合合同原文及履行证据核实上述规则的适用条件。")
    return f"大前提\n{law}\n\n小前提\n{facts}\n{detail}\n\n结论与行动建议\n{advice}"


def _finish(answer: str, results: list[dict]) -> dict:
    return {
        "final_answer": answer,
        "tool_results": results,
        "messages": [AIMessage(content=answer)],
    }


def build_consult_graph(
    checkpointer: BaseCheckpointSaver | None = None,
    *,
    settings: Settings | None = None,
    search=None,
):
    config = settings or get_settings()
    retrieve = search or search_legal_knowledge

    @traced
    async def update_case_profile(state: ConsultState) -> dict:
        supplement = state.get("supplement")
        fresh = supplement is None
        form = supplement if isinstance(supplement, dict) else {}
        if fresh:
            message = state.get("message") or state["messages"][-1].content
            question = message
        else:
            message = json.dumps(form, ensure_ascii=False) if form else str(supplement)
            question = state["question"]
        previous = state.get("case_profile", CaseProfile())
        count = 0 if fresh else state["clarification_count"]
        blocked = bool(BLOCKED.search(question) or BLOCKED.search(message))
        if config.mock_external_services or blocked:
            extracted = extract_offline(message, previous)
        else:
            prompt = SLOT_EXTRACTION_PROMPT.format(
                case_profile=previous.model_dump_json(),
                slot_rules=json.dumps(SLOT_RULES, ensure_ascii=False),
                message=message,
            )
            async with BailianClient(config) as models:
                try:
                    extracted = await models.fast_llm.with_structured_output(
                        CaseProfile, method="json_schema"
                    ).ainvoke(prompt)
                except (ValidationError, OutputParserException):
                    extracted = extract_offline(message, previous)
        profile = merge_profile(previous, extracted, form)
        # 仅更正数字时沿用上一次计算意图，避免重新追问整个领域。
        if (
            fresh
            and state.get("tool_results")
            and extracted.key_numbers
            and profile.dispute_category == previous.dispute_category
            and re.search(r"改为|更正|调整为|算错|重新算", message)
            and not LABOR_CALC.search(message)
            and not LOAN_CALC.search(message)
        ):
            question = state["question"]
        if (
            fresh
            and not profile.dispute_category
            and not re.search(r"合同|违约|法典|法条|法律|仲裁|诉讼|法规|赔偿", question)
        ):
            blocked = True
        missing = clarification_questions(
            profile, relevant=_required(profile, question)
        )
        profile.missing_critical_slots = list(missing)
        stop = (
            STOP.search(message)
            or form.get("no_more_info") is True
            or count >= MAX_CLARIFICATIONS
        )
        decision = "retrieve"
        if blocked:
            decision = "refuse"
            profile = previous
        elif missing and not stop:
            decision = "clarify"
        return {
            "question": question,
            "message": "",
            "supplement": None,
            "case_profile": profile,
            "messages": [HumanMessage(content=message)]
            if not fresh or state.get("message")
            else [],
            "questions": missing,
            "decision": decision,
            "clarification_count": count,
            "rewritten_query": _search_terms(question, profile)
            if config.mock_external_services
            else f"{profile.dispute_category} {question}",
            "rewrite_count": 0,
            "citations": [],
            "top_score": 0.0,
            "avg_score": 0.0,
            "final_answer": "",
            "tool_results": [],
        }

    @traced
    async def ask_clarification(state: ConsultState) -> dict:
        value = interrupt(
            {
                "task_type": "consult",
                "prompt": "请补充以下案情，无法提供时可回复“无更多信息”。",
                "missing_slots": list(state["questions"]),
                "questions": state["questions"],
                "case_profile": state["case_profile"].model_dump(),
            }
        )
        return {
            "supplement": value,
            "clarification_count": state["clarification_count"] + 1,
        }

    @traced
    async def hybrid_retrieve_node(state: ConsultState) -> dict:
        rows = await retrieve(state["rewritten_query"], only_effective=True)
        citations = sorted(
            [c for c in rows if c.validity_status == "现行有效"],
            key=lambda c: c.rerank_score,
            reverse=True,
        )
        emit("citations", "hybrid_retrieve_node", {"citations": citations})
        return {"citations": citations}

    @traced
    async def grade_retrieval_confidence(state: ConsultState) -> dict:
        scores = [c.rerank_score for c in state["citations"]]
        top = max(scores, default=0)
        average = sum(scores) / len(scores) if scores else 0
        if top >= 0.55 or (state["rewrite_count"] and top >= 0.35 and average >= 0.25):
            decision = "generate"
        elif top >= 0.30 and not state["rewrite_count"]:
            decision = "rewrite"
        else:
            decision = "refuse"
        return {"decision": decision, "top_score": top, "avg_score": average}

    @traced
    async def rewrite_query(state: ConsultState) -> dict:
        profile = state["case_profile"]
        if config.mock_external_services:
            query = f"{state['question']} {profile.dispute_category} 法律责任 适用条件"
        else:
            prompt = HYDE_PROMPT.format(
                query=state["question"], case_profile=profile.model_dump_json()
            )
            async with BailianClient(config) as models:
                try:
                    rewrite = await models.fast_llm.with_structured_output(
                        HydeQuery, method="json_schema"
                    ).ainvoke(prompt)
                    query = rewrite.rewritten_query
                except (ValidationError, OutputParserException):
                    query = _search_terms(state["question"], profile)
        return {"rewritten_query": query, "rewrite_count": state["rewrite_count"] + 1}

    @traced
    async def safe_refusal_guard(state: ConsultState) -> dict:
        emit("answer_token", "safe_refusal_guard", {"text": REFUSAL})
        return _finish(REFUSAL, [])

    @traced
    async def generate_syllogism_answer(state: ConsultState) -> dict:
        if config.mock_external_services:
            results, _ = await _calculate(state, None)
            answer = _offline_answer(state, results)
            for start in range(0, len(answer), 48):
                emit(
                    "answer_token",
                    "generate_syllogism_answer",
                    {"text": answer[start : start + 48]},
                )
        else:
            async with BailianClient(config) as models:
                results, history = await _calculate(state, models)
                prompt = SYLLOGISM_PROMPT.format(
                    query=state["question"],
                    case_profile=state["case_profile"].model_dump_json(),
                    citations=json.dumps(
                        [c.model_dump() for c in state["citations"]], ensure_ascii=False
                    ),
                    tool_results=json.dumps(results, ensure_ascii=False),
                )
                chunks = []
                async for chunk in models.reasoning_llm.astream(
                    [*history, HumanMessage(content=prompt)]
                ):
                    if chunk.text:
                        chunks.append(chunk.text)
                        emit(
                            "answer_token",
                            "generate_syllogism_answer",
                            {"text": chunk.text},
                        )
                answer = "".join(chunks)
                if not answer.strip():
                    answer = REFUSAL
                    emit("answer_token", "generate_syllogism_answer", {"text": answer})
        return _finish(answer, results)

    graph = StateGraph(ConsultState)
    for node in (
        update_case_profile,
        ask_clarification,
        hybrid_retrieve_node,
        grade_retrieval_confidence,
        rewrite_query,
        safe_refusal_guard,
        generate_syllogism_answer,
    ):
        graph.add_node(node)
    graph.add_edge(START, "update_case_profile")
    graph.add_conditional_edges(
        "update_case_profile",
        lambda s: s["decision"],
        {
            "clarify": "ask_clarification",
            "retrieve": "hybrid_retrieve_node",
            "refuse": "safe_refusal_guard",
        },
    )
    graph.add_edge("ask_clarification", "update_case_profile")
    graph.add_edge("hybrid_retrieve_node", "grade_retrieval_confidence")
    graph.add_conditional_edges(
        "grade_retrieval_confidence",
        lambda s: s["decision"],
        {
            "rewrite": "rewrite_query",
            "generate": "generate_syllogism_answer",
            "refuse": "safe_refusal_guard",
        },
    )
    graph.add_edge("rewrite_query", "hybrid_retrieve_node")
    graph.add_edge("generate_syllogism_answer", END)
    graph.add_edge("safe_refusal_guard", END)
    return graph.compile(checkpointer=checkpointer or memory_saver())
