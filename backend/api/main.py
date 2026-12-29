"""律盾智审 FastAPI 入口。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import uvicorn
from fastapi import FastAPI, Response, status
from fastapi.middleware.cors import CORSMiddleware

from backend.agents.checkpointer import open_checkpointer
from backend.api.routes.admin_kb import router as admin_router
from backend.api.routes.agents import AgentGateway, router
from backend.core.clients import StorageClients
from backend.core.config import Settings, get_settings
from backend.ingestion.store import KnowledgeStore
from backend.retrieval.service import RetrievalService
from backend.schemas.protocol import HealthResponse


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(app.state.storage.close)
            app.state.langfuse = None
            if config.langfuse_enabled:
                from langfuse import Langfuse

                app.state.langfuse = Langfuse(
                    public_key=config.langfuse_public_key,
                    secret_key=config.langfuse_secret_key.get_secret_value(),
                    base_url=config.langfuse_base_url,
                    tracing_enabled=True,
                )
                stack.push_async_callback(
                    asyncio.to_thread, app.state.langfuse.shutdown
                )
            saver = await stack.enter_async_context(open_checkpointer(config))
            app.state.agents = AgentGateway(
                app.state.storage, app.state.retrieval, saver
            )
            app.state.kb_saver = saver
            app.state.ingestions = set()
            try:
                yield
            finally:
                await asyncio.gather(*app.state.ingestions, return_exceptions=True)

    app = FastAPI(title="律盾智审 LexGuard", lifespan=lifespan)
    app.state.storage = StorageClients(config)
    app.state.retrieval = RetrievalService(app.state.storage)
    app.state.kb = KnowledgeStore(app.state.retrieval)
    app.include_router(admin_router)
    app.include_router(router)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Last-Event-ID",
            "X-Admin-Token",
        ],
    )

    @app.get(
        "/api/health",
        responses={503: {"model": HealthResponse}},
        response_model_exclude_none=True,
    )
    async def health(response: Response) -> HealthResponse:
        details = {}
        services = await app.state.storage.health(error_details=details)
        degraded = "error" in services.values()
        if degraded:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(
            status="degraded" if degraded else "ok",
            mock_external_services=config.mock_external_services,
            services=services,
            error_details=details or None,
        )

    return app


app = create_app()


def main() -> None:
    uvicorn.run(app)
