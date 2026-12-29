"""按业务和会话隔离的 LangGraph 断点与 SSE 网关。"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated, Literal
from uuid import uuid4
from weakref import WeakValueDictionary

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.types import Command
from sse_starlette import EventSourceResponse

from backend.agents.checkpointer import graph_config
from backend.agents.consult_graph import build_consult_graph
from backend.agents.contract_graph import (
    Parties,
    build_contract_graph,
    normalize_stance,
)
from backend.parsers.contract_parser import parse_contract, upload_contract
from backend.schemas.protocol import (
    AgentResumeRequest,
    ConsultRequest,
    ContractReviewResponse,
    ContractStreamRequest,
    SSETraceEvent,
    UploadedContract,
)

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


class SessionConflict(ValueError):
    """仅使用可直接展示给用户的固定会话状态提示。"""


def _safe_exception(
    exc: BaseException, seen: frozenset[int] = frozenset()
) -> BaseException:
    """保留异常组中各个任务的完整调用栈，避免 SDK 异常原文泄露请求内容。"""
    if id(exc) in seen:
        return RuntimeError(type(exc).__name__)
    seen = seen | {id(exc)}
    if isinstance(exc, BaseExceptionGroup):
        safe = BaseExceptionGroup(
            "并发任务异常", [_safe_exception(e, seen) for e in exc.exceptions]
        )
    else:
        status = getattr(exc, "status_code", None)
        detail = f" HTTP {status}" if isinstance(status, int) else ""
        safe = RuntimeError(type(exc).__name__ + detail)
    cause = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    if cause is not None and cause is not exc:
        safe.__cause__ = _safe_exception(cause, seen)
    return safe.with_traceback(exc.__traceback__)


class AgentGateway:
    def __init__(self, storage, retrieval, saver):
        self.storage = storage
        self.settings = storage.settings
        options = {
            "checkpointer": saver,
            "settings": self.settings,
            "search": retrieval.search,
        }
        self.graphs = {
            "consult": build_consult_graph(
                **options, refresh_sources=retrieval.refresh_sources
            ),
            "contract": build_contract_graph(
                **options,
                save_report=self.save_report
                if isinstance(saver, MongoDBSaver)
                else None,
            ),
        }
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def save_report(self, report: dict) -> None:
        collection = self.storage.mongodb[self.settings.mongodb_db]["contract_reports"]
        await collection.replace_one({"_id": report["task_id"]}, report, upsert=True)

    def lock(self, thread_id: str) -> asyncio.Lock:
        return self._locks.setdefault(thread_id, asyncio.Lock())

    def config(self, task: str, thread_id: str):
        return graph_config(self.settings, task, thread_id)

    async def snapshot(self, task: str, thread_id: str):
        return await self.graphs[task].aget_state(self.config(task, thread_id))

    async def events(
        self,
        task: str,
        thread_id: str,
        data: dict | Command | None,
        *,
        contract_id: str | None = None,
        stance: str | None = None,
        interrupt_id: str | None = None,
    ) -> AsyncIterator[SSETraceEvent]:
        graph = self.graphs[task]
        config = self.config(task, thread_id)
        async with self.lock(thread_id):
            current = await graph.aget_state(config)
            pending = current.interrupts
            if contract_id and current.values.get("task_id") != contract_id:
                raise SessionConflict("未找到对应合同，请核对会话与合同编号。")
            if isinstance(data, Command):
                if not pending or (interrupt_id and pending[0].id != interrupt_id):
                    raise SessionConflict("该断点已失效，请刷新会话状态。")
            elif task == "consult":
                if pending:
                    raise SessionConflict("请先恢复当前追问。")
            elif pending:
                if not stance:
                    yield _interruption(current)
                    return
                data = Command(resume=stance)
            elif current.values.get("summary_markdown"):
                if stance and stance != current.values["review_stance"]:
                    raise SessionConflict("合同已按其他立场完成审查。")
                yield _done(task, thread_id, current.values)
                return
            elif not current.values:
                raise SessionConflict("请先上传合同。")
            elif not current.next:
                raise SessionConflict("当前会话缺少可恢复的审查断点，请重新上传合同。")
            elif stance and current.next == ("confirm_stance_hitl",):
                await graph.aupdate_state(
                    config, {"party_stance": stance}, as_node="parse_and_detect_parties"
                )
            elif stance and stance != current.values.get("review_stance"):
                raise SessionConflict("审查已开始，请沿用已选立场。")
            # 已选立场且后续节点中途失败时，以 None 从最新完成的检查点继续。

            stream = graph.astream(data, config, stream_mode="custom")
            async with aclosing(stream):
                async for payload in stream:
                    yield SSETraceEvent.model_validate(payload)
            snapshot = await graph.aget_state(config)
            if snapshot.interrupts:
                yield _interruption(snapshot)
            else:
                yield _done(task, thread_id, snapshot.values)


def _interruption(snapshot) -> SSETraceEvent:
    pending = snapshot.interrupts[0]
    return SSETraceEvent(
        event_type="hitl_interrupt",
        node_name=snapshot.next[0],
        payload={**pending.value, "interrupt_id": pending.id},
    )


def _contract_report(thread_id: str, state: dict) -> dict:
    return ContractReviewResponse(
        thread_id=thread_id,
        task_id=state["task_id"],
        stance=state["review_stance"],
        total_clauses=len(state["raw_clauses"]),
        risk_items=state["risk_items"],
        summary_markdown=state["summary_markdown"],
    ).model_dump(mode="json")


def _done(task: str, thread_id: str, state: dict) -> SSETraceEvent:
    if task == "contract":
        payload = _contract_report(thread_id, state)
    else:
        payload = {
            k: state[k]
            for k in (
                "final_answer",
                "case_profile",
                "citations",
                "tool_results",
                "rewrite_count",
            )
        }
    return SSETraceEvent(
        event_type="done",
        payload={"task_type": task, "thread_id": thread_id, **payload},
    )


def _stream(events: AsyncIterator[SSETraceEvent]) -> EventSourceResponse:
    async def frames():
        try:
            async with aclosing(events):
                async for event in events:
                    yield {"event": event.event_type, "data": event.model_dump_json()}
        except Exception as exc:
            if isinstance(exc, SessionConflict):
                message = str(exc)
                logger.info("会话状态冲突：%s", message)
            else:
                logger.exception("智能体流中断", exc_info=_safe_exception(exc))
                message = "本次请求未完成，请刷新会话状态后重试。"
            event = SSETraceEvent(
                event_type="error",
                payload={"message": message},
            )
            yield {"event": "error", "data": event.model_dump_json()}

    return EventSourceResponse(frames(), send_timeout=30)


@router.post("/consult/stream", response_class=EventSourceResponse)
async def consult(request: Request, body: ConsultRequest):
    gateway = request.app.state.agents
    return _stream(gateway.events("consult", body.thread_id, {"message": body.message}))


@router.post("/agent/resume", response_class=EventSourceResponse)
async def resume(request: Request, body: AgentResumeRequest):
    gateway = request.app.state.agents
    value = body.resume_value
    if body.task_type == "contract":
        try:
            value = normalize_stance(value)
        except ValueError as exc:
            raise HTTPException(422, "请选择甲方或乙方") from exc
    return _stream(
        gateway.events(
            body.task_type,
            body.thread_id,
            Command(resume=value),
            interrupt_id=body.interrupt_id,
        )
    )


@router.post("/contract/upload")
async def upload(
    request: Request,
    file: UploadFile,
    thread_id: Annotated[str | None, Form()] = None,
    party_stance: Annotated[Literal["party_a", "party_b"] | None, Form()] = None,
) -> UploadedContract:
    gateway: AgentGateway = request.app.state.agents
    # 每个合同会话只接收一份原件，任一标识均可定位同一个持久化断点。
    thread_id = (thread_id or "").strip() or uuid4().hex
    filename = file.filename or ""
    data = await file.read(32 * 1024**2 + 1)
    try:
        document = await parse_contract(filename, data)
    except (ValueError, RuntimeError, KeyError, OSError) as exc:
        raise HTTPException(
            422, "合同格式无效或没有可提取的正文，请上传 DOCX 或文字版 PDF"
        ) from exc
    async with gateway.lock(thread_id):
        previous = await gateway.snapshot("contract", thread_id)
        if previous.values:
            raise HTTPException(409, "该会话已有合同，请为新合同使用新的 thread_id")
        stored = await upload_contract(filename, data, gateway.storage)
        state = await gateway.graphs["contract"].ainvoke(
            {
                "task_id": thread_id,
                "header": document.text[:2500],
                "raw_clauses": [c.model_dump() for c in document.clauses],
                "party_stance": party_stance or "",
                **stored.model_dump(),
            },
            gateway.config("contract", thread_id),
            interrupt_before=["confirm_stance_hitl"] if party_stance else None,
        )
    return UploadedContract(
        thread_id=thread_id,
        task_id=thread_id,
        contract_id=thread_id,
        minio_url=stored.minio_url,
        total_clauses=len(document.clauses),
        **{key: state[key] for key in Parties.model_fields},
    )


@router.post("/contract/review/stream", response_class=EventSourceResponse)
async def review(request: Request, body: ContractStreamRequest):
    gateway = request.app.state.agents
    return _stream(
        gateway.events(
            "contract",
            body.thread_id,
            None,
            contract_id=body.contract_id,
            stance=body.party_stance,
        )
    )


@router.get("/threads/{thread_id}/state")
async def thread_state(request: Request, thread_id: str):
    gateway: AgentGateway = request.app.state.agents
    consult_state, contract_state = await asyncio.gather(
        gateway.snapshot("consult", thread_id), gateway.snapshot("contract", thread_id)
    )
    if not consult_state.values and not contract_state.values:
        raise HTTPException(404, "会话不存在")
    pending = [
        _interruption(snapshot).payload
        for snapshot in (consult_state, contract_state)
        if snapshot.interrupts
    ]
    contract = contract_state.values
    report = (
        _contract_report(thread_id, contract)
        if contract.get("summary_markdown")
        else None
    )
    return {
        "thread_id": thread_id,
        "interrupted": bool(pending),
        "interrupts": pending,
        "case_profile": consult_state.values.get("case_profile"),
        "final_answer": consult_state.values.get("final_answer", ""),
        "citations": consult_state.values.get("citations", []),
        "contract_id": contract.get("task_id"),
        "contract_report": report,
        "summary_markdown": contract.get("summary_markdown", ""),
    }
