"""管理员专属的知识库入库、预览与回滚接口。"""

import asyncio
import hmac
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request, UploadFile
from sse_starlette import EventSourceResponse

from backend.agents.ingest_graph import IngestionGraph
from backend.api.routes.agents import _stream
from backend.ingestion.chunking import Options
from backend.ingestion.store import KnowledgeStore
from backend.parsers.knowledge import MAX_UPLOAD
from backend.schemas.protocol import ValidityStatus


async def require_admin(request: Request, x_admin_token: Annotated[str, Header()] = ""):
    expected = request.app.state.storage.settings.admin_token.get_secret_value()
    if not expected.strip() or not hmac.compare_digest(
        x_admin_token.encode(), expected.encode()
    ):
        raise HTTPException(401, "管理员口令无效或未提供")


router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


@router.post("/auth/verify")
async def verify():
    return {"verified": True}


@router.post("/kb/ingest/stream", response_class=EventSourceResponse)
async def ingest(
    request: Request,
    file: UploadFile,
    title: Annotated[str, Form()] = "",
    doc_type: Annotated[Literal["statute", "guiding_case"], Form()] = "statute",
    validity_status: Annotated[ValidityStatus, Form()] = "现行有效",
    effective_date: Annotated[date | None, Form()] = None,
    chunk_strategy: Annotated[
        Literal["auto", "legal_article", "sliding_window"], Form()
    ] = "auto",
    chunk_size: Annotated[int, Form(ge=1, le=16384)] = 800,
    chunk_overlap: Annotated[int, Form(ge=0)] = 0,
):
    if chunk_overlap >= chunk_size:
        raise HTTPException(422, "重叠字数必须小于切片大小")
    filename = Path((file.filename or "").replace("\\", "/")).name
    options = Options(
        title=title.strip() or Path(filename).stem,
        doc_type=doc_type,
        validity_status=validity_status,
        effective_date=effective_date,
        chunk_strategy=chunk_strategy,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )
    state = request.app.state
    job = IngestionGraph(
        state.kb, state.kb_saver, filename, await file.read(MAX_UPLOAD + 1), options
    )
    # 先完成正文校验再发送 HTTP 200。断开 SSE 时仍要完成写入或回滚。
    task = asyncio.create_task(job.run())
    state.ingestions.add(task)
    task.add_done_callback(state.ingestions.discard)
    await job.ready.wait()
    if job.invalid:
        raise HTTPException(422, job.invalid)
    return _stream(job.events())


@router.get("/kb/documents")
async def documents(request: Request):
    return await request.app.state.kb.documents()


async def document(request: Request, doc_id: str):
    record = await request.app.state.kb.find(doc_id)
    if record is None:
        raise HTTPException(404, "未找到该入库文档")
    return record


@router.get("/kb/documents/{doc_id}/chunks")
async def chunks(request: Request, doc_id: str):
    await document(request, doc_id)
    return await request.app.state.kb.chunks(doc_id)


@router.delete("/kb/documents/{doc_id}")
async def delete(request: Request, doc_id: str):
    record = await document(request, doc_id)
    store: KnowledgeStore = request.app.state.kb
    try:
        await store.remove(doc_id, record["format"], record["chunk_ids"])
    except Exception as exc:
        raise HTTPException(503, "删除未完成，请检查服务后重试") from exc
    return {"doc_id": doc_id, "deleted_count": len(record["chunk_ids"])}
