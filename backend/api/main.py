"""律盾智审 FastAPI 入口。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Response, status
from fastapi.middleware.cors import CORSMiddleware

from backend.core.clients import StorageClients
from backend.core.config import Settings, get_settings
from backend.schemas.protocol import HealthResponse


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await app.state.storage.close()

    app = FastAPI(title="律盾智审 LexGuard", lifespan=lifespan)
    app.state.storage = StorageClients(config)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
    )

    @app.get("/api/health", responses={503: {"model": HealthResponse}})
    async def health(response: Response) -> HealthResponse:
        services = await app.state.storage.health()
        degraded = "error" in services.values()
        if degraded:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(
            status="degraded" if degraded else "ok",
            mock_external_services=config.mock_external_services,
            services=services,
        )

    return app


app = create_app()


def main() -> None:
    uvicorn.run(app)
