from contextlib import asynccontextmanager
from datetime import datetime
from uuid import UUID

from src.constants import JobStatus


class DeferJob(Exception):
    def __init__(self, *, seconds: float):
        self.seconds = max(0.1, seconds)


async def lock_job_lease(conn, job_id: UUID, lease_token: UUID) -> bool:
    return bool(
        await conn.fetchval(
            """
        SELECT true FROM jobs WHERE id=$1 AND lease_token=$2 AND status='running' FOR NO KEY UPDATE
        """,
            job_id,
            lease_token,
        )
    )


async def complete_job_lease(conn, job_id: UUID, lease_token: UUID) -> None:
    await conn.execute(
        """
        UPDATE jobs SET status='succeeded',lease_token=NULL,lease_until=NULL,
                        last_error=NULL,updated_at=now()
        WHERE id=$1 AND lease_token=$2 AND status='running'
        """,
        job_id,
        lease_token,
    )


@asynccontextmanager
async def job_transaction(pool, job_id: UUID, lease_token: UUID | None):
    async with pool.acquire() as conn, conn.transaction():
        if lease_token is not None and not await lock_job_lease(
            conn, job_id, lease_token
        ):
            yield None
            return
        yield conn
        if lease_token is not None:
            await complete_job_lease(conn, job_id, lease_token)


async def enqueue(
    conn,
    kind: str,
    payload: dict,
    *,
    run_at: datetime | None = None,
    max_attempts: int = 5,
) -> UUID:
    return await conn.fetchval(
        """
        INSERT INTO jobs (kind, payload, run_at, max_attempts)
        VALUES ($1, $2, COALESCE($3::timestamptz, now()), $4) RETURNING id
        """,
        kind,
        payload,
        run_at,
        max_attempts,
    )


async def claim(pool, lease_seconds: int):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """
            WITH candidate AS (
                SELECT id FROM jobs
                WHERE (status = 'queued' AND run_at <= now())
                   OR (status = 'running' AND lease_until <= now())
                ORDER BY run_at, created_at, id FOR UPDATE SKIP LOCKED LIMIT 1
            )
            UPDATE jobs AS j
            SET status='running', attempts=attempts+1, lease_token=gen_random_uuid(),
                lease_until=now()+make_interval(secs => $1::integer), updated_at=now()
            FROM candidate WHERE j.id=candidate.id RETURNING j.*
            """,
            lease_seconds,
        )


async def renew(pool, job, lease_seconds: int) -> bool:
    async with pool.acquire() as conn:
        updated = await conn.fetchval(
            """
            UPDATE jobs SET lease_until=now()+make_interval(secs => $3::integer)
            WHERE id=$1 AND lease_token=$2 AND status='running' RETURNING id
            """,
            job["id"],
            job["lease_token"],
            lease_seconds,
        )
    return updated is not None


async def settle(
    pool, job, *, error: str | None = None, defer: float | None = None
) -> None:
    if defer is not None:
        status, delay = JobStatus.QUEUED, defer
    elif error is None:
        status, delay = JobStatus.SUCCEEDED, 0
    elif job["attempts"] >= job["max_attempts"]:
        status, delay = JobStatus.DEAD_LETTER, 0
    else:
        status, delay = JobStatus.QUEUED, min(300, 2 ** job["attempts"])
    async with pool.acquire() as conn, conn.transaction():
        await conn.fetchval(
            """
            UPDATE jobs SET status=$3, last_error=$4, run_at=now()+make_interval(secs => $5::float8),
                attempts=attempts-$6, lease_token=NULL, lease_until=NULL, updated_at=now()
            WHERE id=$1 AND lease_token=$2 AND status='running' RETURNING id
            """,
            job["id"],
            job["lease_token"],
            status,
            error,
            delay,
            int(defer is not None),
        )
