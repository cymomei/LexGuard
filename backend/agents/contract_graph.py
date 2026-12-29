"""立场确认、并行条款审查、逐条引文核验和报告汇总。"""

import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from itertools import batched
from typing import Literal, TypedDict

import httpx
from langchain_core.exceptions import OutputParserException
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from openai import APIError
from pydantic import BaseModel, Field, ValidationError

from backend.agents.checkpointer import memory_saver
from backend.agents.citation_check import supported_references
from backend.agents.tracing import emit, traced
from backend.core.bailian import BailianClient, transient_failure
from backend.core.config import Settings, get_settings
from backend.parsers.contract_parser import ARTICLE, ContractClause
from backend.prompts.templates import (
    CONTRACT_REVIEW_PROMPT,
    PARTIES_PROMPT,
    REFLECTION_PROMPT,
    TRIAGE_PROMPT,
)
from backend.retrieval.service import search_legal_knowledge
from backend.schemas.protocol import ClauseRiskItem, LegalCitation

LEVELS = ("high", "medium", "low", "pass")
STANCE = {"party_a": "甲方", "party_b": "乙方"}
logger = logging.getLogger(__name__)


class ContractState(TypedDict, total=False):
    task_id: str
    minio_url: str
    minio_key: str
    header: str
    contract_type: str
    party_a_name: str
    party_b_name: str
    party_a_role: str
    party_b_role: str
    party_stance: str
    review_stance: str
    raw_clauses: list[dict]
    substantive_clauses: list[dict]
    drafts: list[tuple[ClauseRiskItem | None, list[LegalCitation]]]
    risk_items: list[ClauseRiskItem]
    regenerated_count: int
    risk_counts: dict[str, int]
    summary_markdown: str


class Parties(BaseModel):
    contract_type: str
    party_a_name: str = ""
    party_b_name: str = ""
    party_a_role: str = ""
    party_b_role: str = ""


class Triage(BaseModel):
    boilerplate_ids: list[str] = Field(default_factory=list)


class ReviewDraft(BaseModel):
    risk_level: Literal["high", "medium", "low", "pass"]
    stance_impact: str = Field(min_length=1)
    suggested_revision: str = Field(min_length=1)
    cited_chunk_ids: list[str]


class UnknownCitation(ValueError):
    """草稿包含候选集以外的引用，交给局部重生成处理。"""


DRAFT_ERRORS = (UnknownCitation, ValidationError, OutputParserException)


class Verification(BaseModel):
    citation_verified: bool
    feedback: str = ""
    errors: list[str] = Field(default_factory=list)


def _offline_parties(text: str) -> Parties:
    kind, role_a, role_b = "一般合同", "", ""
    if re.search(r"租赁|出租人|租金|承租方", text):
        kind, role_a, role_b = "房屋租赁合同", "出租人", "承租人"
    elif re.search(r"劳动合同|用人单位|试用期|竞业限制", text):
        kind, role_a, role_b = "劳动合同", "用人单位", "劳动者"
    elif re.search(r"借款|借贷|出借人", text):
        kind, role_a, role_b = "借款合同", "出借人", "借款人"

    def party(label: str, role: str) -> tuple[str, str]:
        match = re.search(
            rf"{label}[ \t]*(?:[（(]([^）)\n]+)[）)])?[ \t]*[:：][ \t]*([^\n，；,;]+)",
            text,
        )
        if not match and role:
            match = re.search(rf"({role})[ \t]*[:：][ \t]*([^\n，；,;]+)", text)
        if not match:
            return "", role
        return re.split(r"\s+[甲乙]方", match[2])[0].strip(), match[1] or role

    a, role_a = party("甲方", role_a)
    b, role_b = party("乙方", role_b)
    return Parties(
        contract_type=kind,
        party_a_name=a,
        party_b_name=b,
        party_a_role=role_a,
        party_b_role=role_b,
    )


def normalize_stance(value: str | dict) -> str:
    if isinstance(value, dict):
        value = value.get("party_stance") or value.get("stance")
    if value not in ("party_a", "party_b", "甲方", "乙方"):
        raise ValueError("请选择甲方或乙方")
    return {"甲方": "party_a", "乙方": "party_b"}.get(value, value)


def _substantive(text: str) -> bool:
    body = re.sub(r"^第[一二三四五六七八九十百千零\d]+条\s*", "", text.strip())
    if re.search(
        r"应当|必须|不得|支付|责任|赔偿|视为|生效|违约|解除|权利|有权|费用|管辖|期限|租金|押金|工资",
        body,
    ):
        return True
    return not re.fullmatch(
        r"(?:.{0,20}合同(?:书)?|(?:甲方|乙方|双方)?[（(]?(?:签字|签章|盖章|签名|签字盖章)[）)]?.*|"
        r"(?:甲方|乙方)?(?:通讯地址|送达地址|联系地址|联系电话|签订日期).*|"
        r"(?:甲方|乙方)(?:[（(].+?[）)])?[：:].*|(?:本合同)?一式.{1,5}份.*|合同份数|签署页)",
        body,
    )


def _review_query(contract_type: str, text: str, offline: bool) -> str:
    # 合同自身的条号不是检索目标法规的条号。
    body = ARTICLE.sub("", text, count=1).strip()
    if offline:
        # 离线 BM25 没有 HyDE，补充争点关键词以匹配种子库中的规范用语。
        for pattern, keywords in (
            ("违约金", "违约金过分高于造成的损失 请求调整"),
            ("押金|不退还|没收", "不履行合同义务 采取补救措施 赔偿损失 违约责任"),
            (
                "单方|随时|免责|无条件|概不负责",
                "格式条款 不合理地免除责任 排除对方主要权利",
            ),
            ("预扣|砍头息", "借款的利息 预先在本金中扣除 实际出借本金"),
        ):
            if re.search(pattern, body):
                return f"{keywords} {body}"
    return f"{contract_type} {body}".strip() or text


def _offline_review(
    state: ContractState, clause: dict, citations: list[LegalCitation]
) -> ClauseRiskItem:
    text = clause["original_text"]
    side = STANCE[state["review_stance"]]
    level, issue, revision, reference = (
        "low",
        "履行条件和留证方式需要明确。",
        "双方应以书面形式确认履行时间、交付内容及验收结果，各自留存凭证。",
        "",
    )
    if re.search(r"违约金|押金|不退还|没收", text):
        level = (
            "high"
            if re.search("一律|概不|无条件|全部|任何|不予退还", text)
            else "medium"
        )
        issue = "扣款条件或金额缺少限制，可能导致实际损失与承担的费用不相称。"
        revision = "合同终止并完成交接后五个工作日内退还押金。扣款方应列明应付未付费用及损失并提供凭证，余额一并退还。"
        if "押金" not in text:
            revision = "违约方应赔偿可证明的实际损失。约定违约金与损失明显不相当时，双方可依法请求调整。"
        reference = "第五百八十五条" if "违约金" in text else "第五百七十七条"
    elif "维修" in text:
        level, issue, reference = (
            "medium",
            "维修范围和费用负担可能不清，影响正常使用。",
            "第七百一十三条",
        )
        revision = "出租人收到维修通知后应在合理期限内维修。因承租人过错造成的损坏，由承租人承担相应费用。"
    elif "试用期" in text:
        level, issue, reference = (
            "medium",
            "需结合合同期限核对试用期长度及是否重复约定。",
            "第十九条",
        )
        revision = (
            "双方仅约定一次试用期，计入劳动合同期限，期限不得超过法律规定的相应上限。"
        )
    elif "竞业" in text:
        level, issue, reference = (
            "medium",
            "需限制适用人员、地域、期限和竞争业务范围。",
            "第二十四条",
        )
        revision = "竞业限制仅适用于负有保密义务的人员，范围以双方书面列明的竞争业务为限，离职后最长两年，单位按月支付约定补偿。"
    elif re.search("预扣|砍头息", text):
        level, issue, reference = (
            "high",
            "预扣利息会造成名义本金与实际交付额不一致。",
            "第六百七十条",
        )
        revision = "出借人应足额交付本金，利息按借款人实际收到的本金计算，不预先扣除。"
    elif re.search(r"单方|随时|免责|无条件|概不负责", text):
        level, issue, reference = (
            "high",
            "单方决定权缺少适用条件，对方可能无法获得救济。",
            "第四百九十七条",
        )
        revision = "出现约定的重大违约情形时，守约方应书面通知并给予合理补救期，逾期未补救的可依法解除合同。"
    matched = [c for c in citations if c.article_no == reference]
    focus = (
        "明确权利行使边界并保留通知凭证" if side == "甲方" else "保留书面异议和补救权利"
    )
    return ClauseRiskItem(
        **clause,
        risk_level=level,
        stance_impact=f"从{side}立场看，{issue}建议{focus}。",
        suggested_revision=revision,
        citations=matched,
    )


def _clause_input(state: ContractState, clause: dict) -> dict:
    text = clause["original_text"]
    context = {"待审原文": text}
    if "试用" in text:
        context["关联期限约定"] = "\n".join(
            row["original_text"]
            for row in state.get("raw_clauses", [])
            if row["clause_id"] != clause["clause_id"]
            and re.search(r"期限|合同期|起至|固定期", row["original_text"])
        )[:1200]
    return context


def _cards(citations: list[LegalCitation]) -> str:
    return json.dumps(
        [
            c.model_dump(include={"chunk_id", "title", "article_no", "content"})
            for c in citations
        ],
        ensure_ascii=False,
    )


async def _structured[T: BaseModel](
    models: BailianClient, schema: type[T], prompt: str
) -> T:
    # 限时从实际获准发起请求算起，避免等待并发名额耗尽请求预算。
    model = models.reasoning_llm.with_structured_output(schema, method="json_schema")

    async def invoke():
        async with models.llm_semaphore:
            async with asyncio.timeout(
                min(35, models.settings.dashscope_timeout_seconds)
            ):
                return await model.ainvoke(prompt, temperature=0)

    try:
        return await invoke()
    except (TimeoutError, APIError, httpx.HTTPError) as exc:
        if not transient_failure(exc):
            raise
        logger.warning(
            "%s 暂不可用，重新排队一次 (%s)", schema.__name__, type(exc).__name__
        )
        return await invoke()


async def review_clause(
    state: ContractState,
    clause: dict,
    citations: list[LegalCitation],
    models: BailianClient,
    feedback: str = "",
) -> ClauseRiskItem:
    if models.settings.mock_external_services:
        return _offline_review(state, clause, citations)
    sources = {c.chunk_id: c for c in citations if c.validity_status == "现行有效"}
    prompt = CONTRACT_REVIEW_PROMPT.format(
        contract_type=state["contract_type"],
        party_a_name=state["party_a_name"],
        party_b_name=state["party_b_name"],
        stance=STANCE[state["review_stance"]],
        clause=json.dumps(_clause_input(state, clause), ensure_ascii=False),
        citations=_cards(list(sources.values())),
        feedback=feedback,
    )
    draft = await _structured(models, ReviewDraft, prompt)
    ids = dict.fromkeys(draft.cited_chunk_ids)
    if not ids.keys() <= sources.keys():
        raise UnknownCitation("引用 ID 不在本条召回结果中")
    return ClauseRiskItem(
        **clause,
        risk_level=draft.risk_level,
        stance_impact=draft.stance_impact,
        suggested_revision=draft.suggested_revision,
        citations=[sources[key] for key in ids],
    )


def _match_sources(
    item: ClauseRiskItem, candidates: list[LegalCitation]
) -> list[LegalCitation] | None:
    sources = {c.chunk_id: c for c in candidates if c.validity_status == "现行有效"}
    matched = []
    for citation in item.citations:
        actual = sources.get(citation.chunk_id)
        if not actual or any(
            getattr(actual, field) != getattr(citation, field)
            for field in (
                "title",
                "article_no",
                "doc_type",
                "content",
                "validity_status",
            )
        ):
            return None
        matched.append(actual)
    if item.risk_level in {"high", "medium"} and not matched:
        return None
    if not supported_references(item.stance_impact, matched):
        return None
    if not supported_references(
        item.suggested_revision, matched, original_text=item.original_text
    ):
        return None
    return matched


def _fallback(clause: dict) -> ClauseRiskItem:
    return ClauseRiskItem(
        **clause,
        risk_level="low",
        stance_impact="一般商业条款谈判建议：本条缺少可核验的法律依据，建议人工复核权利义务边界。",
        suggested_revision="双方应书面明确本条的履行条件、期限及费用承担，变更须经双方书面确认。",
    )


async def _verify(
    state: ContractState,
    clause: dict,
    item: ClauseRiskItem | None,
    candidates: list[LegalCitation],
    models: BailianClient,
) -> tuple[ClauseRiskItem, int]:
    feedback = "仅返回本条候选中的准确 chunk_id，不要在分析和建议中引入法规名称或条号。"
    for attempt in range(2):
        try:
            if attempt:
                item = await review_clause(state, clause, candidates, models, feedback)
            if item is None:
                continue
            item = item.model_copy(update={**clause, "citation_verified": False})
            matched = _match_sources(item, candidates)
            if matched is None:
                logger.warning(
                    "条款 %s 引用匹配失败，轮次 %d", clause["clause_id"], attempt + 1
                )
                continue
            if matched and not models.settings.mock_external_services:
                prompt = REFLECTION_PROMPT.format(
                    risk_item=json.dumps(
                        {
                            **_clause_input(state, clause),
                            **item.model_dump(
                                include={
                                    "risk_level",
                                    "stance_impact",
                                    "suggested_revision",
                                }
                            ),
                        },
                        ensure_ascii=False,
                    ),
                    citations=_cards(matched),
                )
                verdict = await _structured(models, Verification, prompt)
                if not verdict.citation_verified or verdict.errors:
                    logger.warning(
                        "条款 %s 引文复核未通过，轮次 %d",
                        clause["clause_id"],
                        attempt + 1,
                    )
                    feedback = verdict.feedback or "；".join(verdict.errors) or feedback
                    continue
            return item.model_copy(
                update={"citations": matched, "citation_verified": bool(matched)}
            ), attempt
        except DRAFT_ERRORS as exc:
            logger.warning(
                "条款 %s 核验输出异常 (%s)", clause["clause_id"], type(exc).__name__
            )
            feedback = "请返回符合协议的 JSON，仅选择提供的 chunk_id。"
    logger.warning("条款 %s 二次核验失败，转人工复核", clause["clause_id"])
    return _fallback(clause), 1


async def _parallel(items, worker: Callable[..., Awaitable]):
    semaphore = asyncio.Semaphore(5)

    async def limited(item):
        async with semaphore:
            return await worker(item)

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(limited(item)) for item in items]
    return [task.result() for task in tasks]


def build_contract_graph(
    checkpointer: BaseCheckpointSaver | None = None,
    *,
    settings: Settings | None = None,
    search=None,
    save_report: Callable[[dict], Awaitable[None]] | None = None,
):
    config = settings or get_settings()
    retrieve = search or search_legal_knowledge

    @traced
    async def parse_and_detect_parties(state: ContractState) -> dict:
        clauses = [
            ContractClause.model_validate(c).model_dump() for c in state["raw_clauses"]
        ]
        text = (
            state.get("header", "")
            + "\n"
            + "\n".join(c["original_text"] for c in clauses[:5])
        )
        if config.mock_external_services:
            parties = _offline_parties(text)
        else:
            async with BailianClient(config) as models:
                model = models.fast_llm.with_structured_output(
                    Parties, method="json_schema"
                )
                try:
                    async with asyncio.timeout(
                        min(config.dashscope_timeout_seconds, 20)
                    ):
                        parties = await model.ainvoke(
                            PARTIES_PROMPT.format(text=text[:6000])
                        )
                except (ValidationError, OutputParserException):
                    parties = _offline_parties(text)
                except (APIError, httpx.HTTPError, TimeoutError) as exc:
                    if not transient_failure(exc):
                        raise
                    logger.warning(
                        "主体识别暂不可用，使用本地识别 (%s)", type(exc).__name__
                    )
                    parties = _offline_parties(text)
        return {**parties.model_dump(), "raw_clauses": clauses}

    @traced
    async def confirm_stance_hitl(state: ContractState) -> dict:
        stance = state.get("party_stance") or state.get("review_stance")
        if not stance:
            stance = interrupt(
                {
                    "task_type": "contract",
                    "prompt": "请选择审查保护立场。",
                    "options": STANCE,
                    **{key: state[key] for key in Parties.model_fields},
                }
            )
        return {"review_stance": normalize_stance(stance)}

    @traced
    async def triage_boilerplate_clauses(state: ContractState) -> dict:
        clauses = state["raw_clauses"]
        excluded = set()
        if config.mock_external_services:
            excluded = {
                c["clause_id"] for c in clauses if not _substantive(c["original_text"])
            }
        else:
            async with BailianClient(config) as models:
                triage = models.fast_llm.with_structured_output(
                    Triage, method="json_schema"
                )
                for batch in batched(clauses, 20):
                    prompt = TRIAGE_PROMPT.format(
                        clauses=json.dumps(batch, ensure_ascii=False)
                    )
                    try:
                        async with asyncio.timeout(
                            min(config.dashscope_timeout_seconds, 20)
                        ):
                            result = await triage.ainvoke(prompt)
                    except (ValidationError, OutputParserException):
                        continue
                    except (APIError, httpx.HTTPError, TimeoutError) as exc:
                        if not transient_failure(exc):
                            raise
                        logger.warning(
                            "初筛暂不可用，本批全部送审 (%s)", type(exc).__name__
                        )
                        continue
                    excluded.update(
                        c["clause_id"]
                        for c in batch
                        if c["clause_id"] in result.boilerplate_ids
                        and not _substantive(c["original_text"])
                    )
        return {
            "substantive_clauses": [
                c for c in clauses if c["clause_id"] not in excluded
            ]
        }

    @traced
    async def parallel_clause_workers(state: ContractState) -> dict:
        async with BailianClient(config) as models:

            async def worker(clause):
                query = _review_query(
                    state["contract_type"],
                    clause["original_text"],
                    config.mock_external_services,
                )
                rows = await retrieve(query, only_effective=True)
                text = clause["original_text"]
                if (
                    not config.mock_external_services
                    and "违约金" in text
                    and re.search(r"工资|报酬|薪资", text)
                    and re.search(r"没收|扣|不发|不付", text)
                ):
                    # 同一条款的违约责任常挤掉工资支付依据，分开检索再按主键合并。
                    wages = await retrieve(
                        "劳动法 工资支付 不得克扣或者无故拖欠劳动者工资 及时足额支付劳动报酬",
                        only_effective=True,
                    )
                    rows = [*rows, *wages[:3]]
                candidates = list(
                    {
                        c.chunk_id: c for c in rows if c.validity_status == "现行有效"
                    }.values()
                )
                try:
                    item = await review_clause(state, clause, candidates, models)
                except DRAFT_ERRORS as exc:
                    logger.warning(
                        "条款 %s 初审输出异常 (%s)",
                        clause["clause_id"],
                        type(exc).__name__,
                    )
                    item = None
                return item, candidates

            return {"drafts": await _parallel(state["substantive_clauses"], worker)}

    @traced
    async def verify_citations_reflector(state: ContractState) -> dict:
        async with BailianClient(config) as models:

            async def verify(pair):
                clause, (draft, candidates) = pair
                item, retries = await _verify(state, clause, draft, candidates, models)
                emit("clause_risk", "verify_citations_reflector", {"item": item})
                return item, retries

            verified = await _parallel(
                zip(state["substantive_clauses"], state["drafts"], strict=True), verify
            )
        return {
            "risk_items": [item for item, _ in verified],
            "regenerated_count": sum(n for _, n in verified),
            "drafts": [],
        }

    @traced
    async def compile_contract_report(state: ContractState) -> dict:
        items = sorted(
            state["risk_items"], key=lambda item: LEVELS.index(item.risk_level)
        )
        counts = Counter(item.risk_level for item in items)
        summary = (
            f"## {state['contract_type']} · {STANCE[state['review_stance']]}立场\n"
            f"共 {len(state['raw_clauses'])} 条，审查 {len(items)} 条。"
            f"高风险 {counts['high']} 条，中风险 {counts['medium']} 条，低风险 {counts['low']} 条，通过 {counts['pass']} 条。"
        )
        risk_counts = {key: counts[key] for key in LEVELS}
        if save_report:
            await save_report(
                {
                    "task_id": state["task_id"],
                    "contract_type": state["contract_type"],
                    "minio_key": state["minio_key"],
                    "stance": state["review_stance"],
                    "total_clauses": len(state["raw_clauses"]),
                    "risk_items": [item.model_dump(mode="json") for item in items],
                    "risk_counts": risk_counts,
                    "summary_markdown": summary,
                }
            )
        return {
            "risk_items": items,
            "risk_counts": risk_counts,
            "summary_markdown": summary,
        }

    graph = StateGraph(ContractState)
    previous = START
    for node in (
        parse_and_detect_parties,
        confirm_stance_hitl,
        triage_boilerplate_clauses,
        parallel_clause_workers,
        verify_citations_reflector,
        compile_contract_report,
    ):
        graph.add_node(node)
        graph.add_edge(previous, node.__name__)
        previous = node.__name__
    graph.add_edge(previous, END)
    return graph.compile(checkpointer=checkpointer or memory_saver())
