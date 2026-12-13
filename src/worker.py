"""Run durable queue consumers in a separate process."""

import asyncio
from uuid import uuid4

import asyncpg

from src.config import get_settings
from src.customers import handle_import
from src.db import create_pool
from src.jobs import DeferJob, claim, renew, settle
from src.jobs.heartbeat import beat
from src.telemetry import configure_logging, log_event

HANDLERS = {"customer_import": handle_import}
LEASE_AWARE_HANDLERS: set[str] = set()


async def monitor_lease(pool, job, seconds: int) -> None:
    while True:
        await asyncio.sleep(seconds / 3)
        if not await renew(pool, job, seconds):
            return


async def run_job(pool, job, lease_seconds: int) -> None:
    handler = HANDLERS.get(job["kind"])
    if handler is None:
        await settle(pool, job, error="Unknown job kind")
        return
    if job["attempts"] > job["max_attempts"]:
        await settle(pool, job, error="Worker lease expired at retry limit")
        return
    kwargs = (
        {"lease_token": job["lease_token"]}
        if job["kind"] in LEASE_AWARE_HANDLERS
        else {}
    )
    work = asyncio.create_task(handler(pool, job["payload"], job["id"], **kwargs))
    lease = asyncio.create_task(monitor_lease(pool, job, lease_seconds))
    try:
        done, _ = await asyncio.wait({work, lease}, return_when=asyncio.FIRST_COMPLETED)
        if work not in done:
            lease.result()
            return
        try:
            work.result()
        except DeferJob as defer:
            await settle(pool, job, defer=defer.seconds)
        except Exception as exc:  # noqa: BLE001 - any handler failure enters the durable retry policy.
            await settle(pool, job, error=type(exc).__name__)
            await log_event(
                pool,
                "worker",
                "job.failed",
                level="ERROR",
                job_id=str(job["id"]),
                kind=job["kind"],
                attempt=job["attempts"],
                error_type=type(exc).__name__,
            )
        else:
            await settle(pool, job)
    finally:
        for task in (work, lease):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, lease, return_exceptions=True)


async def consume(pool) -> None:
    settings = get_settings()
    while True:
        try:
            job = await claim(pool, settings.worker_lease_seconds)
            if job:
                await run_job(pool, job, settings.worker_lease_seconds)
                continue
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            TimeoutError,
        ) as exc:
            await log_event(
                pool,
                "worker",
                "worker.poll_failed",
                level="ERROR",
                error_type=type(exc).__name__,
            )
        await asyncio.sleep(settings.worker_poll_seconds)


async def heartbeat_loop(pool, instance_id) -> None:
    while True:
        try:
            await beat(pool, "worker", instance_id)
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            TimeoutError,
        ) as exc:
            await log_event(
                pool,
                "worker",
                "heartbeat.failed",
                level="ERROR",
                error_type=type(exc).__name__,
            )
        await asyncio.sleep(get_settings().heartbeat_seconds)


async def serve() -> None:
    configure_logging("worker")
    pool = await create_pool()
    instance_id = uuid4()
    try:
        await log_event(pool, "worker", "worker.started", instance_id=str(instance_id))
        async with asyncio.TaskGroup() as group:
            group.create_task(heartbeat_loop(pool, instance_id))
            for _ in range(get_settings().worker_concurrency):
                group.create_task(consume(pool))
    finally:
        await pool.close()


def main() -> None:
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
