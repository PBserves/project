from uuid import UUID

from fastapi.encoders import jsonable_encoder


async def audit(conn, actor: UUID | None, action: str, target, details=None) -> None:
    await conn.execute(
        """
        INSERT INTO audit_entries (actor_id, action, target, details)
        VALUES ($1, $2, $3, $4)
        """,
        actor,
        action,
        str(target),
        jsonable_encoder(details) if details is not None else {},
    )
