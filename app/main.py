"""FastAPI application factory."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app import __version__
from app.config import Settings, get_settings
from app.db import make_engine, make_sessionmaker
from app.web.common import WEB, render, templates
from app.web.runtime import Runtime


def create_app(settings: Settings | None = None, runtime: Runtime | None = None) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings)
    app = FastAPI(title="JobHound", version=__version__, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = runtime.sm if runtime else make_sessionmaker(engine)
    app.state.runtime = runtime or Runtime(settings=settings, sm=app.state.sessionmaker)
    app.state.templates = templates
    app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")
    from app.web import routes_jobs, routes_resumes

    app.include_router(routes_resumes.router)
    app.include_router(routes_jobs.router)

    @app.get("/health")
    def health() -> JSONResponse:
        db_ok = True
        try:
            with engine.connect() as c:
                c.execute(text("SELECT 1"))
        except Exception:  # pragma: no cover - reported, not raised
            db_ok = False
        return JSONResponse(
            {"status": "ok" if db_ok else "degraded", "version": __version__, "db": db_ok},
            status_code=200 if db_ok else 503,
        )

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        return render(request, "dashboard.html", {"title": "Dashboard"})

    return app
