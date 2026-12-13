from typing import Annotated
from uuid import UUID

from asyncpg import Connection, UniqueViolationError
from fastapi import APIRouter, Query, Request, Response

from src.audit import audit
from src.constants import Channel
from src.errors import AppError

from .access import Actor, Writer
from .csv_io import export_csv
from .models import (
    CHANNELS,
    Consent,
    ConsentUpdate,
    Customer,
    CustomerCreate,
    CustomerFilter,
    CustomerPage,
    CustomerQuery,
    CustomerUpdate,
)
from .query import (
    Bindings,
    customer_order,
    customer_page,
    customer_predicate,
    require_customer,
)

router = APIRouter(prefix="/customers", tags=["customers"])

CUSTOMER_TYPES = {
    "email": "text",
    "phone": "text",
    "first_name": "text",
    "last_name": "text",
    "custom_attributes": "jsonb",
}


async def replace_tags(conn: Connection, customer_id: UUID, tags: list[str]) -> None:
    await conn.execute("DELETE FROM customer_tags WHERE customer_id = $1", customer_id)
    if tags:
        await conn.execute(
            "INSERT INTO customer_tags(customer_id, tag) SELECT $1, unnest($2::text[])",
            customer_id,
            tags,
        )


async def store_consent(
    conn: Connection, customer_id: UUID, channel: str, granted: bool
):
    return await conn.fetchrow(
        """
        INSERT INTO customer_consents(customer_id, channel, granted, updated_at)
        VALUES ($1, $2, $3, clock_timestamp())
        ON CONFLICT (customer_id, channel) DO UPDATE
        SET granted = EXCLUDED.granted, updated_at = EXCLUDED.updated_at
        RETURNING channel, granted, updated_at
        """,
        customer_id,
        channel,
        granted,
    )


@router.get("", response_model=CustomerPage)
async def list_customers(
    request: Request, query: Annotated[CustomerQuery, Query()], actor: Actor
):
    params = Bindings()
    predicate = customer_predicate(query, params)
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        return await customer_page(
            conn,
            predicate,
            params.values,
            customer_order(query),
            query.limit,
            query.offset,
        )


@router.get("/export")
async def export_customers(
    request: Request, query: Annotated[CustomerFilter, Query()], actor: Actor
):
    params = Bindings()
    predicate = customer_predicate(query, params)
    return export_csv(
        request.app.state.pool,
        predicate,
        params.values,
        customer_order(query),
        "customers.csv",
    )


@router.post("", response_model=Customer, status_code=201)
async def create_customer(request: Request, data: CustomerCreate, actor: Writer):
    try:
        async with request.app.state.pool.acquire() as conn, conn.transaction():
            customer_id = await conn.fetchval(
                """
                INSERT INTO customers(email, phone, first_name, last_name, custom_attributes)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                data.email,
                data.phone,
                data.first_name,
                data.last_name,
                data.custom_attributes,
            )
            await replace_tags(conn, customer_id, data.tags)
            for channel, granted in data.consents.items():
                await store_consent(conn, customer_id, channel, granted)
            await audit(
                conn,
                actor.id,
                "customer.created",
                f"customer:{customer_id}",
                {"consents": data.consents},
            )
            return dict(await require_customer(conn, customer_id))
    except UniqueViolationError as exc:
        raise AppError(
            409, "An active customer already uses this email or phone"
        ) from exc


@router.get("/{customer_id}", response_model=Customer)
async def get_customer(request: Request, customer_id: UUID, actor: Actor):
    async with request.app.state.pool.acquire() as conn:
        return dict(await require_customer(conn, customer_id))


@router.patch("/{customer_id}", response_model=Customer)
async def update_customer(
    request: Request, customer_id: UUID, data: CustomerUpdate, actor: Writer
):
    fields = data.model_dump(exclude_unset=True)
    params = Bindings(offset=1)
    changes = ["updated_at = now()"]
    for name, pg_type in CUSTOMER_TYPES.items():
        if name in fields:
            changes.append(f"{name} = {params.bind(fields[name], pg_type)}")
    try:
        async with request.app.state.pool.acquire() as conn, conn.transaction():
            await require_customer(conn, customer_id, lock=True)
            await conn.execute(
                f"UPDATE customers SET {', '.join(changes)} WHERE id = $1",
                customer_id,
                *params.values,
            )
            if "tags" in fields:
                await replace_tags(conn, customer_id, data.tags)
            await audit(
                conn,
                actor.id,
                "customer.updated",
                f"customer:{customer_id}",
                {"fields": sorted(fields)},
            )
            return dict(await require_customer(conn, customer_id))
    except UniqueViolationError as exc:
        raise AppError(
            409, "An active customer already uses this email or phone"
        ) from exc


@router.delete("/{customer_id}", status_code=204)
async def delete_customer(request: Request, customer_id: UUID, actor: Writer):
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        await require_customer(conn, customer_id, lock=True)
        await conn.execute(
            "UPDATE customers SET deleted_at = now(), updated_at = now() WHERE id = $1",
            customer_id,
        )
        await audit(conn, actor.id, "customer.deleted", f"customer:{customer_id}")
    return Response(status_code=204)


@router.get("/{customer_id}/consents", response_model=list[Consent])
async def customer_consents(request: Request, customer_id: UUID, actor: Actor):
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        await require_customer(conn, customer_id)
        rows = await conn.fetch(
            "SELECT channel, granted, updated_at FROM customer_consents WHERE customer_id = $1",
            customer_id,
        )
    by_channel = {row["channel"]: dict(row) for row in rows}
    return [
        by_channel.get(
            channel, {"channel": channel, "granted": False, "updated_at": None}
        )
        for channel in CHANNELS
    ]


@router.put("/{customer_id}/consents/{channel}", response_model=Consent)
async def set_consent(
    request: Request,
    customer_id: UUID,
    channel: Channel,
    data: ConsentUpdate,
    actor: Writer,
):
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        await require_customer(conn, customer_id, lock=True)
        row = await store_consent(conn, customer_id, channel, data.granted)
        await audit(
            conn,
            actor.id,
            "customer.consent_updated",
            f"customer:{customer_id}",
            {"channel": channel, "granted": data.granted},
        )
        return dict(row)
