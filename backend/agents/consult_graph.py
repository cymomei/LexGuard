"""带案情记忆、主动追问和检索重试边界的法律咨询图。"""

import asyncio
import json
import re
from typing import Annotated, TypedDict

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt
from pydantic import ValidationError

from backend.agents.checkpointer import memory_saver
from backend.agents.citation_check import supported_references
from backend.agents.consult_answer import (
    answer_instructions,
    known_topics,
    offline_answer,
    verified_chunks,
)
from backend.agents.facts import (
    BLOCKED,
    CONSUMER,
    LABOR,
    LOAN,
    RENOVATION,
    STOP,
    TRAINING,
    extract_offline,
    is_contract_excerpt,
    merge_profile,
    normalize_pasted_text,
)
from backend.agents.slot_rules import (
    CALC_SLOTS,
    SLOT_RULES,
    clarification_questions,
    consultation_intent,
    relevant_slots,
)
from backend.agents.tracing import emit, traced
from backend.core.bailian import BailianClient
from backend.core.config import Settings, get_settings
from backend.mcp_servers.legal_calc import LEGAL_TOOLS
from backend.prompts.templates import (
    CITATION_PROMPT,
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
    latest_input: str
    answer_mode: str
    case_start: int
    prior_citations: list[LegalCitation]
    supplement: str | dict | None
    case_profile: CaseProfile
    clarification_count: int
    questions: dict[str, str]
    rewritten_query: str
    additional_queries: list[str]
    rewrite_count: int
    citations: list[LegalCitation]
    top_score: float
    avg_score: float
    decision: str
    tool_results: list[dict]
    final_answer: str


def _mode(question: str, category: str, continuing: bool) -> str:
    if is_contract_excerpt(question):
        return "clause"
    intent = consultation_intent(category, question)
    if (
        continuing
        and intent not in {"calculate", "general"}
        and not re.search(
            r"[?？]|怎么|如何|什么|能否|是否|多少|请问|合法吗|可以吗|帮我|想问|起诉状|解释一下",
            question,
        )
    ):
        return "followup"
    return intent


_FORMAT = "民法典 提供格式条款一方不合理免除责任 限制或排除对方主要权利 格式条款无效"
_CONDITION = (
    "民法典 附条件的民事法律行为 当事人为自己的利益不正当促成条件成就 视为条件不成就"
)
_PERFORMANCE = "民法典 不履行合同义务 履行不符合约定 继续履行 违约责任"
_NOTICE = "民法典 提供格式条款 未履行提示或者说明义务 主张该条款不成为合同内容"
_CONSUMER_PATH = (
    "消费者与经营者发生争议的解决途径 投诉 仲裁协议 提请仲裁机构仲裁 人民法院诉讼"
)


def _search_plan(
    question: str, profile: CaseProfile, mode: str, *, offline: bool
) -> list[str]:
    category = profile.dispute_category
    if mode == "clause":
        queries = []
        if re.search(r"免责|免除|放弃|不再?承担|无权|不得|格式条款|概不", question):
            queries.extend([_FORMAT, _NOTICE])
        if re.search(r"若|条件|视为|拒绝|累计|达到", question):
            queries.append(_CONDITION)
        if not queries:
            # 排除合同内部编号，不能将其当作法规条号。
            terms = re.sub(r"第[零〇一二三四五六七八九十百千万\d]+条", "", question)
            queries.append(f"{category} {terms[:300]}")
        queries.append(_PERFORMANCE)
        if category == TRAINING:
            queries.append(
                "消费者权益保护法 经营者以格式条款排除限制消费者权利 免除责任 无效"
            )
        return queries
    if mode == "followup":
        if category == TRAINING:
            queries = [_PERFORMANCE]
            if re.search(r"推荐|岗位|拒|没去|offer|准备周", question, re.IGNORECASE):
                queries.extend([_FORMAT, _CONDITION])
            if re.search(r"仲裁", question):
                queries.append(_CONSUMER_PATH)
            elif "管辖" in question:
                queries.append(_NOTICE)
            if re.search(r"写入|写进|合同里|补充协议", question):
                queries.append(
                    "民法典 依法成立的合同 对当事人具有法律约束力 按照约定全面履行义务"
                )
            return queries
        question = f"{profile.confirmed_facts[0][:150]} {question}"
    queries = [_search_terms(question, profile, offline=offline)]
    if mode == "action" and category in {TRAINING, CONSUMER}:
        queries.append(_CONSUMER_PATH)
    elif mode == "action" and category == RENOVATION:
        queries.append("当事人协商一致可以变更合同 变更价款约定不明确 推定为未变更")
    return queries


def _search_terms(question: str, profile: CaseProfile, *, offline: bool) -> str:
    category = profile.dispute_category
    # 查找旧法在民法典中的对应规定时，原条号不能作为新法条号加权。
    if re.search(r"现在|现行|对应|民法典", question):
        migrated = re.sub(
            r"(?<!劳动)(?:旧|原)?(?:《)?(?:中华人民共和国)?(?:合同法|婚姻法|物权法|侵权责任法)》?第[零〇一二三四五六七八九十百千万\d]+条",
            "",
            question,
        )
        if migrated != question:
            return f"民法典 {migrated}"
    if re.search(r"第[零一二三四五六七八九十百千万\d]+条|指导案例\d+号", question):
        return question
    if category == LABOR and re.search(
        r"解除|辞退|赔偿金|经济补偿|裁员|开除", question
    ):
        return "劳动合同法 违法解除 经济补偿 赔偿金 第四十七条 第八十七条"
    if category == LOAN and re.search(r"利息|计息|砍头息|利率|本金", question):
        if "利率" in question and "预扣" not in question and "砍头息" not in question:
            return "民间借贷 借款利率 一年期贷款市场报价利率四倍"
        return "民间借贷 预扣利息 砍头息 实际本金 利率 LPR 四倍"
    if category in {TRAINING, CONSUMER, "服务合同纠纷"} and re.search(
        r"退款|退费|退钱|不退|预付", question
    ):
        if offline:
            return "民法典 不履行合同义务 违约责任 格式条款"
        return f"{category} 经营者收取预付款未按约定提供服务 消费者要求退回预付款并支付利息 违约责任"
    if category == RENOVATION and re.search(r"工期|延误|拖延|加价|停工", question):
        return "合同一方迟延履行 不履行合同义务 违约责任 继续履行 赔偿损失 约定违约金"
    return f"{category} {question}".strip()


def _tool_request(
    profile: CaseProfile, question: str
) -> tuple[StructuredTool, dict] | None:
    category = profile.dispute_category
    if (
        profile.missing_critical_slots
        or consultation_intent(category, question) != "calculate"
    ):
        return None
    numbers = profile.key_numbers
    if category == LABOR:
        reason = f"{question} {numbers.get('termination_reason', '')}"
        mode = "N"
        if re.search(
            r"(?:违法|无故|无理由|无正当理由)(?:解除|辞退|开除|解雇)|2N|赔偿金",
            reason,
            re.IGNORECASE,
        ):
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
    if category == LOAN:
        return TOOLS["calc_loan_overdue_interest"], {
            key: numbers[key] for key in CALC_SLOTS[LOAN]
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
    # 工具附带的通用法条说明未经本轮召回，不能作为模型的引文来源。
    result["rules"] = [
        rule
        for rule in result["rules"]
        if supported_references(rule, state["citations"])
    ]
    if history:
        history.append(
            ToolMessage(
                content=json.dumps(result, ensure_ascii=False),
                tool_call_id=choice.tool_calls[0]["id"],
            )
        )
    return [{"tool": tool.name, **result}], history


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
    refresh_sources=None,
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
        else:
            message = json.dumps(form, ensure_ascii=False) if form else str(supplement)
        message = normalize_pasted_text(message)
        question = message if fresh else state["question"]
        previous = state.get("case_profile", CaseProfile())
        count = 0 if fresh else state["clarification_count"]
        blocked = bool(BLOCKED.search(question) or BLOCKED.search(message))
        prediction = None
        if not config.mock_external_services and not blocked and not form:
            prompt = SLOT_EXTRACTION_PROMPT.format(
                case_profile=previous.model_dump_json(),
                slot_rules=json.dumps(SLOT_RULES, ensure_ascii=False),
                message=message,
            )
            async with BailianClient(config) as models:
                try:
                    prediction = await models.fast_llm.with_structured_output(
                        CaseProfile, method="json_schema"
                    ).ainvoke(prompt)
                except (ValidationError, OutputParserException):
                    prediction = None
        if form:
            extracted = CaseProfile(
                dispute_category=previous.dispute_category, confirmed_facts=[message]
            )
        else:
            pending = list(state["questions"]) if not fresh else []
            answering = pending[0] if len(pending) == 1 else ""
            extracted = extract_offline(
                message, previous, prediction, answering=answering
            )
            if answering in {
                "avg_monthly_salary",
                "last_month_salary",
                "deposit",
                "pre_deducted_fee",
            } and (amount := re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*元?\s*", message)):
                form = {answering: float(amount[1])}
        profile = merge_profile(previous, extracted, form)
        same_case = (
            bool(previous.confirmed_facts)
            and profile.dispute_category == previous.dispute_category
        )
        mode = _mode(question, profile.dispute_category, fresh and same_case)
        # 只有核算参数更正延续上次的计算请求，普通续聊以本轮原话为主。
        if (
            mode == "followup"
            and state.get("tool_results")
            and extracted.key_numbers.keys()
            & (
                CALC_SLOTS.get(profile.dispute_category, set())
                | {"local_avg_salary", "last_month_salary"}
            )
        ):
            question = state["question"]
            mode = "calculate"
        if (
            fresh
            and not profile.dispute_category
            and mode != "clause"
            and not re.search(
                r"合同|违约|法典|法条|法律|仲裁|诉讼|法规|赔偿|起诉|立案|维权|权利|义务|责任|合法|违法|管辖",
                question,
            )
        ):
            blocked = True
        relevant = (
            relevant_slots(profile.dispute_category, question)
            if mode in {"assess", "calculate"}
            else set()
        )
        missing = clarification_questions(profile, relevant=relevant)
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
        queries = _search_plan(
            question, profile, mode, offline=config.mock_external_services
        )
        start = state.get("case_start", 0)
        if not same_case and not blocked:
            start = len(state.get("messages", [])) - int(
                not state.get("message") and fresh
            )
        return {
            "question": question,
            "latest_input": message,
            "answer_mode": mode,
            "case_start": start,
            "prior_citations": state.get("citations", [])
            if same_case and mode in {"clause", "followup"}
            else [],
            "message": "",
            "supplement": None,
            "case_profile": profile,
            "messages": [HumanMessage(content=message)]
            if not fresh or state.get("message")
            else [],
            "questions": missing,
            "decision": decision,
            "clarification_count": count,
            "rewritten_query": queries[0],
            "additional_queries": queries[1:],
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
        queries = [state["rewritten_query"], *state.get("additional_queries", [])]
        batches = await asyncio.gather(
            *(retrieve(query, only_effective=True) for query in queries)
        )
        primary = sorted(
            [c for c in batches[0] if c.validity_status == "现行有效"],
            key=lambda c: c.rerank_score,
            reverse=True,
        )
        prior = [
            c
            for c in state.get("prior_citations", [])
            if c.rerank_score >= 0.55 and c.validity_status == "现行有效"
        ]
        if prior and refresh_sources:
            prior = await refresh_sources(prior)
        # 每个新增争点都保留自己的精排结果，历史命中不计入本轮置信度。
        incremental = state.get("answer_mode") in {"clause", "followup"}
        # 单一问题保留主检索完整 Top-K。多争点按支路分配候选，避免同一主题挤占全部位置。
        limit = 1 if incremental else 2
        main_hits = primary if len(queries) == 1 else primary[:limit]
        pool = {c.chunk_id: c for c in main_hits}
        for batch in batches[1:]:
            matches = [
                c
                for c in batch
                if c.validity_status == "现行有效" and c.rerank_score >= 0.55
            ]
            for c in matches[:limit]:
                pool.setdefault(c.chunk_id, c)
        for c in prior:
            if len(pool) >= 9:
                break
            pool.setdefault(c.chunk_id, c)
        citations = list(pool.values())
        emit("citations", "hybrid_retrieve_node", {"citations": citations})
        # 辅助争点命中不可掩盖主问题依据不足。
        scores = [c.rerank_score for c in primary]
        return {
            "citations": citations,
            "top_score": max(scores, default=0),
            "avg_score": sum(scores) / len(scores) if scores else 0,
        }

    @traced
    async def grade_retrieval_confidence(state: ConsultState) -> dict:
        top = state["top_score"]
        average = state["avg_score"]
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
                    query = _search_terms(state["question"], profile, offline=False)
        return {"rewritten_query": query, "rewrite_count": state["rewrite_count"] + 1}

    @traced
    async def safe_refusal_guard(state: ConsultState) -> dict:
        emit("answer_token", "safe_refusal_guard", {"text": REFUSAL})
        return _finish(REFUSAL, [])

    @traced
    async def generate_syllogism_answer(state: ConsultState) -> dict:
        if config.mock_external_services:
            results, _ = await _calculate(state, None)
            answer = offline_answer(
                state["case_profile"],
                state["question"],
                state["citations"],
                results,
                mode=state["answer_mode"],
            )
            for start in range(0, len(answer), 48):
                emit(
                    "answer_token",
                    "generate_syllogism_answer",
                    {"text": answer[start : start + 48]},
                )
        else:
            async with BailianClient(config) as models:
                results, history = await _calculate(state, models)
                query = state["question"]
                profile = state["case_profile"]
                inputs = [
                    normalize_pasted_text(m.text)
                    for m in state["messages"][state["case_start"] :]
                    if isinstance(m, HumanMessage)
                ]
                topics = known_topics(profile, inputs)
                structure = answer_instructions(state["answer_mode"], topics, profile)
                if state["latest_input"] != query:
                    query += f"\n本轮补充：{state['latest_input']}"
                sources = [
                    {
                        "编号": i,
                        **c.model_dump(
                            include={"title", "article_no", "content", "doc_type"}
                        ),
                    }
                    for i, c in enumerate(state["citations"], 1)
                ]
                prompt = SYLLOGISM_PROMPT.format(
                    query=query,
                    case_profile=profile.model_dump_json(),
                    citations=json.dumps(sources, ensure_ascii=False),
                    tool_results=json.dumps(results, ensure_ascii=False),
                )
                chunks = []
                if history:
                    prompt += CITATION_PROMPT
                else:
                    history = [SystemMessage(content=CITATION_PROMPT)]
                prompt += structure
                stream = models.reasoning_llm.astream(
                    [*history, HumanMessage(content=prompt)], temperature=0.15
                )
                async for text in verified_chunks(
                    stream,
                    state["citations"],
                    known=topics,
                    profile=profile,
                    mode=state["answer_mode"],
                ):
                    chunks.append(text)
                    emit("answer_token", "generate_syllogism_answer", {"text": text})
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
