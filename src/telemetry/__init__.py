import atexit
import json
import logging
import os
from datetime import UTC, datetime
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from queue import SimpleQueue
from time import perf_counter
from uuid import uuid4

from src.config import get_settings

LOGGER = logging.getLogger("customer_marketing")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps(
            {
                "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
                "level": record.levelname,
                "event": record.getMessage(),
                **getattr(record, "fields", {}),
            },
            default=str,
        )


def configure_logging(component: str) -> None:
    if LOGGER.handlers:
        return
    settings = get_settings()
    settings.log_directory.mkdir(parents=True, exist_ok=True)
    formatter = JsonFormatter()
    file_handler = RotatingFileHandler(
        settings.log_directory / f"{component}-{os.getpid()}.log",
        maxBytes=5_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    console = logging.StreamHandler()
    for handler in (file_handler, console):
        handler.setFormatter(formatter)
    queue = SimpleQueue()
    LOGGER.addHandler(QueueHandler(queue))
    listener = QueueListener(queue, file_handler, console, respect_handler_level=True)
    listener.start()
    atexit.register(listener.stop)
    LOGGER.setLevel(settings.log_level.upper())
    LOGGER.propagate = False


async def log_event(
    pool,
    component: str,
    event: str,
    *,
    level: str = "INFO",
    request_id=None,
    actor_id=None,
    **details,
) -> None:
    LOGGER.log(
        getattr(logging, level),
        event,
        extra={
            "fields": {
                "component": component,
                "request_id": request_id,
                "actor_id": actor_id,
                **details,
            }
        },
    )
    try:
        async with pool.acquire(timeout=2) as conn:
            await conn.execute(
                """
                INSERT INTO application_logs (request_id, component, level, event, actor_id, details)
                VALUES ($1,$2,$3,$4,$5,$6)
                """,
                request_id,
                component,
                level,
                event,
                actor_id,
                details,
                timeout=3,
            )
    except Exception as exc:  # noqa: BLE001 - telemetry failures must leave the API response intact.
        LOGGER.error(
            "log.database_write_failed",
            extra={
                "fields": {"request_id": request_id, "error_type": type(exc).__name__}
            },
        )


class RequestLogging:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = perf_counter()
        request_id = uuid4()
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        status = 500

        async def add_request_header(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [
                    *message.get("headers", []),
                    (b"x-request-id", str(request_id).encode()),
                ]
            await send(message)

        try:
            await self.app(scope, receive, add_request_header)
        finally:
            route = scope.get("route")
            await log_event(
                scope["app"].state.pool,
                "api",
                "request.complete",
                request_id=request_id,
                actor_id=state.get("actor_id"),
                method=scope["method"],
                path=getattr(route, "path", "<unmatched>"),
                status=status,
                duration_ms=round((perf_counter() - started) * 1000, 2),
                level="ERROR" if status >= 500 else "INFO",
            )
