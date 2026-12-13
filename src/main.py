from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from src.auth import admin_router
from src.auth import router as auth_router
from src.config import get_settings
from src.customers import router as customers_router
from src.db import create_pool
from src.errors import AppError
from src.telemetry import RequestLogging, configure_logging, log_event


@asynccontextmanager
async def lifespan(application: FastAPI):
    configure_logging("api")
    application.state.pool = await create_pool()
    try:
        yield
    finally:
        await application.state.pool.close()


app = FastAPI(title="Customer Marketing API", version="1.0.0", lifespan=lifespan)
app.add_middleware(RequestLogging)

for router in (
    auth_router,
    admin_router,
    customers_router,
):
    app.include_router(router, prefix="/api/v1")


@app.exception_handler(AppError)
async def application_error(request: Request, error: AppError):
    return JSONResponse(
        {"detail": error.message}, status_code=error.status_code, headers=error.headers
    )


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, error: RequestValidationError):
    return JSONResponse(
        {
            "detail": [
                {"loc": item["loc"], "msg": item["msg"], "type": item["type"]}
                for item in error.errors()
            ]
        },
        status_code=422,
    )


@app.exception_handler(Exception)
async def unexpected_error(request: Request, error: Exception):
    request_id = getattr(request.state, "request_id", None)
    await log_event(
        request.app.state.pool,
        "api",
        "request.failed",
        level="ERROR",
        request_id=request_id,
        actor_id=getattr(request.state, "actor_id", None),
        error_type=type(error).__name__,
        sqlstate=getattr(error, "sqlstate", None),
    )
    return JSONResponse(
        {"detail": "Internal server error"},
        status_code=500,
        headers={"X-Request-ID": str(request_id)} if request_id else None,
    )


@app.get("/health/live", tags=["health"])
async def live():
    return {"status": "alive"}


@app.get("/health/ready", tags=["health"])
async def ready(request: Request):
    services = {"database": False, "worker": False}
    try:
        async with request.app.state.pool.acquire(timeout=2) as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT component FROM process_heartbeats
                WHERE last_seen_at > now()-make_interval(secs => $1::integer)
                """,
                get_settings().heartbeat_timeout_seconds,
                timeout=2,
            )
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        pass
    else:
        services["database"] = True
        for row in rows:
            services[row["component"]] = True
    is_ready = all(services.values())
    return JSONResponse(
        {"status": "ready" if is_ready else "unready", **services},
        status_code=200 if is_ready else 503,
    )
