"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import PROJECT_ROOT
from ..logging_conf import setup_logging
from .routes import router
from .state import AppState

LOGGER = logging.getLogger("axiom.api")

FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create the runtime on startup and release it on shutdown."""
    setup_logging()
    runtime = AppState()
    app.state.runtime = runtime
    runtime.warmup()
    LOGGER.info("AXIOM runtime ready (data source: %s)", runtime.data.source)
    try:
        yield
    finally:
        runtime.shutdown()


def create_app() -> FastAPI:
    """Build the FastAPI application that serves both the API and the UI."""
    app = FastAPI(
        title="AXIOM PERP",
        description="永续合约 SMC 量化研究、回测、模拟执行终端",
        version=__version__,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(router)

    if FRONTEND_DIST.is_dir():
        app.mount(
            "/assets",
            StaticFiles(directory=FRONTEND_DIST / "assets"),
            name="assets",
        )

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            """Serve the built single page application."""
            return FileResponse(FRONTEND_DIST / "index.html")

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str) -> FileResponse:
            """SPA fallback - unknown paths return the application shell."""
            candidate = FRONTEND_DIST / full_path
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(FRONTEND_DIST / "index.html")

    else:

        @app.get("/", include_in_schema=False)
        def index_missing() -> dict[str, str]:
            """Explain how to build the UI when the bundle is absent."""
            return {
                "message": "前端尚未构建，请在 frontend/ 目录执行 npm install && npm run build。",
                "api_docs": "/docs",
            }

    return app


app = create_app()
