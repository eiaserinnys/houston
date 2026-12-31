import asyncio
import os
import time
from contextlib import asynccontextmanager, suppress

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse

from .core.audit import query
from .core.auth import seed, worker
from .core.config import load
from .core.db import connect
from .core.scheduler import Scheduler
from .providers.linode.provider import LinodeProvider
from .providers.runpod.client import RunPod
from .providers.runpod.launch import log_provider_error
from .providers.runpod.pool import Pool

MIN_CLIENT_VERSION = (0, 1, 0)


def create_app(config=None, api=None, linode_api=None, linode_transport=None):
    config = config or load()

    @asynccontextmanager
    async def lifespan(app):
        db = connect(config.database)
        seed(db, config.tokens)
        pool = app.state.pool = Pool(db, api or RunPod(), config)
        linode = app.state.linode = LinodeProvider(
            db, linode_api, config.linode, transport=linode_transport
        )
        providers = [pool, linode]
        for p in providers:
            p.register_routes(app)
        scheduler = app.state.scheduler = Scheduler(providers, db, config)
        await scheduler.step(time.time())
        task = asyncio.create_task(scheduler.run())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await linode.close()
            if api is None:
                await pool.api.http.aclose()
            db.close()

    app = FastAPI(
        lifespan=lifespan,
        root_path=os.environ.get("HOUSTON_ROOT_PATH", ""),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.middleware("http")
    async def version(request, call_next):
        v = request.headers.get("X-Houston-Client-Version")
        if v and (
            not all(i.isdigit() for i in v.split("."))
            or tuple(map(int, v.split("."))) < MIN_CLIENT_VERSION
        ):
            return JSONResponse({"detail": "client_too_old"}, 400)
        return await call_next(request)

    @app.exception_handler(HTTPException)
    async def error(request, e):
        return JSONResponse(
            e.detail if isinstance(e.detail, dict) else {"detail": e.detail},
            e.status_code,
        )

    @app.exception_handler(httpx.HTTPError)
    async def upstream(request, e):
        log_provider_error(e)
        return JSONResponse({"detail": "provider_error"}, 502)

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/v1/whoami")
    async def who(user=Depends(worker)):
        return user

    @app.get("/v1/providers")
    async def providers(user=Depends(worker)):
        return [p.name for p in app.state.scheduler.providers]

    @app.get("/v1/status")
    async def status(user=Depends(worker)):
        return {p.name: p.spend_snapshot() for p in app.state.scheduler.providers}

    @app.get("/v1/audit")
    async def audit(
        provider: str | None = None,
        action: str | None = None,
        resource_id: str | None = None,
        actor: str | None = None,
        since: float = 0,
        limit: int = 100,
        user=Depends(worker),
    ):
        return query(
            app.state.pool.db, provider, action, resource_id, actor, since, limit
        )

    return app
