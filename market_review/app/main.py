"""FastAPI application factory for the decoupled market-review web service."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings, get_settings
from .db import Database
from .logging_config import configure_logging
from .web import router as web_router

APP_DIR = Path(__file__).resolve().parent
EXPORTS_DIR = (APP_DIR.parent.parent / "data" / "exports").resolve()
_EXPORT_MEDIA_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
}


def _resolve_export_asset(asset_path: str) -> Path | None:
    """Resolve a requested export without allowing path traversal or other files.

    Only the generated DOCX/PDF artefacts beneath ``data/exports`` are served.
    This keeps the persisted absolute paths used by the worker out of the URL
    surface and avoids exposing report HTML or unrelated local files.
    """

    candidate = (EXPORTS_DIR / asset_path).resolve()
    try:
        candidate.relative_to(EXPORTS_DIR)
    except ValueError:
        return None
    if candidate.suffix.lower() not in _EXPORT_MEDIA_TYPES or not candidate.is_file():
        return None
    return candidate


def create_app(*, database_url: str | None = None, settings: Settings | None = None) -> FastAPI:
    """Create a web-only application; it never imports or logs into iFind."""

    resolved_settings = settings or get_settings()
    database = Database(database_url or resolved_settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging()
        database.create_all()
        app.state.database = database
        app.state.settings = resolved_settings
        try:
            yield
        finally:
            database.dispose()

    application = FastAPI(
        title="每日市场复盘",
        version="0.1.0",
        description="Read-only published review pages and a human approval workflow.",
        lifespan=lifespan,
    )
    # Set state before startup as well, which keeps dependency overrides and
    # lightweight tests deterministic.
    application.state.database = database
    application.state.settings = resolved_settings
    application.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")

    # Create the narrowly scoped export root before adding the route so a
    # freshly cloned project starts without requiring a placeholder artifact.
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)

    @application.get("/exports/{asset_path:path}", name="export_asset", include_in_schema=False)
    def export_asset(asset_path: str) -> FileResponse:
        asset = _resolve_export_asset(asset_path)
        if asset is None:
            raise HTTPException(status_code=404, detail="Export was not found")
        return FileResponse(
            path=asset,
            media_type=_EXPORT_MEDIA_TYPES[asset.suffix.lower()],
            filename=asset.name,
        )

    application.include_router(web_router)
    return application


app = create_app()


def main() -> None:
    """Run the web server without starting collectors or external providers."""

    import uvicorn

    uvicorn.run(
        "market_review.app.main:app",
        host=os.getenv("WEB_HOST", "127.0.0.1"),
        port=int(os.getenv("WEB_PORT", "8000")),
        reload=os.getenv("APP_ENV", "development").lower() in {"development", "dev"},
    )


__all__ = ["app", "create_app", "main"]
