from uuid import UUID


async def beat(pool, component: str, instance_id: UUID) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO process_heartbeats (instance_id, component) VALUES ($1, $2)
            ON CONFLICT (instance_id) DO UPDATE SET last_seen_at=now()
            """,
            instance_id,
            component,
        )
