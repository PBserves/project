from typing import Annotated
from uuid import UUID

from asyncpg import Connection, Record, UniqueViolationError
from fastapi import APIRouter, Query, Request, Response

from src.audit import audit
from src.errors import AppError

from .access import Actor, Writer
from .csv_io import export_csv
from .models import (
    CustomerFilter,
    CustomerPage,
    CustomerQuery,
    Paging,
    Segment,
    SegmentCreate,
    SegmentPage,
    SegmentRules,
    SegmentUpdate,
)
from .query import (
    Bindings,
    customer_order,
    customer_page,
    customer_predicate,
    rules_predicate,
    segment_predicate,
)

router = APIRouter(prefix="/segments", tags=["segments"])


async def require_segment(
    conn: Connection, segment_id: UUID, *, lock: bool = False
) -> Record:
    sql = """
        SELECT id, name, description, rules, created_at, updated_at
        FROM segments WHERE id = $1 AND deleted_at IS NULL
    """
    if lock:
        sql += " FOR UPDATE"
    row = await conn.fetchrow(sql, segment_id)
    if row is None:
        raise AppError(404, "Segment not found")
    return row


async def with_member_count(conn: Connection, row: Record) -> dict:
    params = Bindings()
    predicate = rules_predicate(SegmentRules.model_validate(row["rules"]), params)
    count = await conn.fetchval(
        f"SELECT count(*) FROM customers c WHERE c.deleted_at IS NULL AND {predicate}",
        *params.values,
    )
    return dict(row) | {"member_count": count}


@router.get("", response_model=SegmentPage)
async def list_segments(
    request: Request, query: Annotated[Paging, Query()], actor: Actor
):
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        total = await conn.fetchval(
            "SELECT count(*) FROM segments WHERE deleted_at IS NULL"
        )
        records = await conn.fetch(
            """
            SELECT id, name, description, rules, created_at, updated_at
            FROM segments WHERE deleted_at IS NULL ORDER BY lower(name), id LIMIT $1 OFFSET $2
            """,
            query.limit,
            query.offset,
        )
        items = [await with_member_count(conn, row) for row in records]
    return {
        "items": items,
        "total": total,
        "limit": query.limit,
        "offset": query.offset,
    }


@router.post("", response_model=Segment, status_code=201)
async def create_segment(request: Request, data: SegmentCreate, actor: Writer):
    try:
        async with request.app.state.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO segments(name, description, rules) VALUES ($1, $2, $3)
                RETURNING id, name, description, rules, created_at, updated_at
                """,
                data.name,
                data.description,
                data.rules.model_dump(mode="json"),
            )
            await audit(conn, actor.id, "segment.created", f"segment:{row['id']}")
            return await with_member_count(conn, row)
    except UniqueViolationError as exc:
        raise AppError(409, "An active segment already uses this name") from exc


@router.get("/{segment_id}", response_model=Segment)
async def get_segment(request: Request, segment_id: UUID, actor: Actor):
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        return await with_member_count(conn, await require_segment(conn, segment_id))


@router.patch("/{segment_id}", response_model=Segment)
async def update_segment(
    request: Request, segment_id: UUID, data: SegmentUpdate, actor: Writer
):
    try:
        async with request.app.state.pool.acquire() as conn, conn.transaction():
            current = await require_segment(conn, segment_id, lock=True)
            fields = dict(current) | data.model_dump(mode="json", exclude_unset=True)
            row = await conn.fetchrow(
                """
                UPDATE segments SET name = $2, description = $3, rules = $4, updated_at = now() WHERE id = $1
                RETURNING id, name, description, rules, created_at, updated_at
                """,
                segment_id,
                fields["name"],
                fields["description"],
                fields["rules"],
            )
            await audit(conn, actor.id, "segment.updated", f"segment:{segment_id}")
            return await with_member_count(conn, row)
    except UniqueViolationError as exc:
        raise AppError(409, "An active segment already uses this name") from exc


@router.delete("/{segment_id}", status_code=204)
async def delete_segment(request: Request, segment_id: UUID, actor: Writer):
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        await require_segment(conn, segment_id, lock=True)
        await conn.execute(
            "UPDATE segments SET deleted_at = now(), updated_at = now() WHERE id = $1",
            segment_id,
        )
        await audit(conn, actor.id, "segment.deleted", f"segment:{segment_id}")
    return Response(status_code=204)


async def filtered_members(
    conn: Connection, segment_id: UUID, query: CustomerFilter
) -> tuple[str, list]:
    params = Bindings()
    customer_sql = customer_predicate(query, params)
    segment_sql, segment_values = await segment_predicate(
        conn, [segment_id], offset=len(params.values)
    )
    return f"{customer_sql} AND {segment_sql}", [*params.values, *segment_values]


@router.get("/{segment_id}/members", response_model=CustomerPage)
async def list_members(
    request: Request,
    segment_id: UUID,
    query: Annotated[CustomerQuery, Query()],
    actor: Actor,
):
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        predicate, values = await filtered_members(conn, segment_id, query)
        return await customer_page(
            conn, predicate, values, customer_order(query), query.limit, query.offset
        )


@router.get("/{segment_id}/export")
async def export_segment(
    request: Request,
    segment_id: UUID,
    query: Annotated[CustomerFilter, Query()],
    actor: Actor,
):
    pool = request.app.state.pool
    async with pool.acquire() as conn:
        predicate, values = await filtered_members(conn, segment_id, query)
    return export_csv(
        pool, predicate, values, customer_order(query), f"segment-{segment_id}.csv"
    )
