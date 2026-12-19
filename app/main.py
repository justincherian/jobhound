"""FastAPI application factory."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app import __version__
from app.config import Settings, get_settings
from app.db import make_engine, make_sessionmaker
from app.web.common import WEB, templates
from app.web.runtime import Runtime


def create_app(settings: Settings | None = None, runtime: Runtime | None = None, *,
               start_scheduler: bool = False) -> FastAPI:
    from contextlib import asynccontextmanager

    settings = settings or get_settings()
    engine = make_engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import asyncio

        app.state.runtime.loop = asyncio.get_running_loop()
        if start_scheduler:
            from app import scheduler

            app.state.scheduler = scheduler.build(app.state.runtime)
        try:
            yield
        finally:
            sch = getattr(app.state, "scheduler", None)
            if sch:
                sch.shutdown()

    app = FastAPI(title="JobHound", version=__version__, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.scheduler = None
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = runtime.sm if runtime else make_sessionmaker(engine)
    app.state.runtime = runtime or Runtime(settings=settings, sm=app.state.sessionmaker)
    app.state.templates = templates
    app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")
    from app.web import routes_admin, routes_jobs, routes_resumes, routes_tasks

    app.include_router(routes_tasks.router)
    app.include_router(routes_admin.router)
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


    return app
