import asyncio
import json
import re
from typing import Annotated
from uuid import UUID

from asyncpg import Connection, Record, UniqueViolationError
from fastapi import APIRouter, Path, Query, Request, Response

from src.audit import audit
from src.errors import AppError

from .access import Actor, Writer
from .models import (
    Paging,
    RenderedTemplate,
    Template,
    TemplateContent,
    TemplateCreate,
    TemplatePage,
    TemplatePreview,
    TemplateUpdate,
    TemplateVersion,
    TemplateVersionPage,
)
from .query import require_customer

router = APIRouter(prefix="/templates", tags=["templates"])

VARIABLE_PATTERN = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*}}")
CUSTOM_VARIABLE = re.compile(r"custom\.[A-Za-z_][A-Za-z0-9_-]{0,79}")
STANDARD_VARIABLES = {"customer_id", "email", "phone", "first_name", "last_name"}
VERSION_COLUMNS = "v.template_id, v.version, v.subject, v.body, v.variables, v.created_at, v.created_by, t.channel"


def template_variables(subject: str | None, body: str) -> list[str]:
    variables: set[str] = set()
    for component in (subject or "", body):
        for match in VARIABLE_PATTERN.finditer(component):
            name = match.group(1)
            if name not in STANDARD_VARIABLES and not CUSTOM_VARIABLE.fullmatch(name):
                raise AppError(422, "Template uses an unsupported variable")
            variables.add(name)
        remainder = VARIABLE_PATTERN.sub("", component)
        if "{{" in remainder or "}}" in remainder or re.search(r"{{{|}}}", component):
            raise AppError(422, "Template variables must use balanced double braces")
    return sorted(variables)


def render_template(subject: str | None, body: str, customer) -> tuple[str | None, str]:
    def substitute(match: re.Match[str]) -> str:
        variable = match.group(1)
        if variable.startswith("custom."):
            value = (customer.get("custom_attributes") or {}).get(variable[7:])
        elif variable == "customer_id":
            value = customer.get("id")
        else:
            value = customer.get(variable)
        if value is None:
            return ""
        if isinstance(value, (dict, list, bool)):
            return json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        return str(value)

    rendered_subject = (
        None if subject is None else VARIABLE_PATTERN.sub(substitute, subject)
    )
    return rendered_subject, VARIABLE_PATTERN.sub(substitute, body)


async def require_template(
    conn: Connection, template_id: UUID, *, lock: bool = False
) -> Record:
    sql = """
        SELECT id, name, channel, created_at, updated_at
        FROM message_templates WHERE id = $1 AND deleted_at IS NULL
    """
    if lock:
        sql += " FOR UPDATE"
    row = await conn.fetchrow(sql, template_id)
    if row is None:
        raise AppError(404, "Template not found")
    return row


async def get_template_version(
    conn: Connection, template_id: UUID, version: int | None = None
) -> Record:
    row = await conn.fetchrow(
        f"""
        SELECT {VERSION_COLUMNS}
        FROM template_versions v JOIN message_templates t ON t.id = v.template_id
        WHERE v.template_id = $1
          AND (($2::integer IS NULL AND t.deleted_at IS NULL) OR v.version = $2)
        ORDER BY v.version DESC LIMIT 1
        """,
        template_id,
        version,
    )
    if row is None:
        raise AppError(404, "Template version not found")
    return row


async def insert_version(
    conn: Connection,
    template: Record,
    data: TemplateContent,
    actor_id: UUID,
    variables: list[str],
) -> dict:
    version = await conn.fetchrow(
        """
        INSERT INTO template_versions(template_id, version, subject, body, variables, created_by)
        SELECT $1, COALESCE(max(version), 0) + 1, $2, $3, $4, $5
        FROM template_versions WHERE template_id = $1
        RETURNING template_id, version, subject, body, variables, created_at, created_by
        """,
        template["id"],
        data.subject,
        data.body,
        variables,
        actor_id,
    )
    return dict(version) | {"channel": template["channel"]}


@router.get("", response_model=TemplatePage)
async def list_templates(
    request: Request, query: Annotated[Paging, Query()], actor: Actor
):
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        total = await conn.fetchval(
            "SELECT count(*) FROM message_templates WHERE deleted_at IS NULL"
        )
        rows = await conn.fetch(
            """
            SELECT t.id, t.name, t.channel, t.created_at, t.updated_at,
                latest.version, latest.subject, latest.body, latest.variables,
                latest.created_at AS version_created_at, latest.created_by
            FROM message_templates t JOIN LATERAL (
                SELECT version, subject, body, variables, created_at, created_by
                FROM template_versions WHERE template_id = t.id ORDER BY version DESC LIMIT 1
            ) latest ON TRUE
            WHERE t.deleted_at IS NULL ORDER BY lower(t.name), t.id LIMIT $1 OFFSET $2
            """,
            query.limit,
            query.offset,
        )
    items = [
        dict(row)
        | {
            "latest_version": {
                "template_id": row["id"],
                "version": row["version"],
                "subject": row["subject"],
                "body": row["body"],
                "variables": row["variables"],
                "created_at": row["version_created_at"],
                "created_by": row["created_by"],
                "channel": row["channel"],
            }
        }
        for row in rows
    ]
    return {
        "items": items,
        "total": total,
        "limit": query.limit,
        "offset": query.offset,
    }


@router.post("", response_model=Template, status_code=201)
async def create_template(request: Request, data: TemplateCreate, actor: Writer):
    variables = template_variables(data.subject, data.body)
    try:
        async with request.app.state.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO message_templates(name, channel) VALUES ($1, $2)
                RETURNING id, name, channel, created_at, updated_at
                """,
                data.name,
                data.channel,
            )
            version = await insert_version(conn, row, data, actor.id, variables)
            await audit(
                conn,
                actor.id,
                "template.created",
                f"template:{row['id']}",
                {"version": 1},
            )
            return dict(row) | {"latest_version": version}
    except UniqueViolationError as exc:
        raise AppError(
            409, "An active template already uses this name and channel"
        ) from exc


@router.get("/{template_id}", response_model=Template)
async def get_template(request: Request, template_id: UUID, actor: Actor):
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        template = await require_template(conn, template_id)
        version = await get_template_version(conn, template_id)
        return dict(template) | {"latest_version": dict(version)}


@router.patch("/{template_id}", response_model=Template)
async def update_template(
    request: Request, template_id: UUID, data: TemplateUpdate, actor: Writer
):
    try:
        async with request.app.state.pool.acquire() as conn, conn.transaction():
            await require_template(conn, template_id, lock=True)
            template = await conn.fetchrow(
                """
                UPDATE message_templates SET name = $2, updated_at = now() WHERE id = $1
                RETURNING id, name, channel, created_at, updated_at
                """,
                template_id,
                data.name,
            )
            version = await get_template_version(conn, template_id)
            await audit(conn, actor.id, "template.updated", f"template:{template_id}")
            return dict(template) | {"latest_version": dict(version)}
    except UniqueViolationError as exc:
        raise AppError(
            409, "An active template already uses this name and channel"
        ) from exc


@router.delete("/{template_id}", status_code=204)
async def delete_template(request: Request, template_id: UUID, actor: Writer):
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        await require_template(conn, template_id, lock=True)
        await conn.execute(
            "UPDATE message_templates SET deleted_at = now(), updated_at = now() WHERE id = $1",
            template_id,
        )
        await audit(conn, actor.id, "template.archived", f"template:{template_id}")
    return Response(status_code=204)


@router.get("/{template_id}/versions", response_model=TemplateVersionPage)
async def list_versions(
    request: Request, template_id: UUID, query: Annotated[Paging, Query()], actor: Actor
):
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        await require_template(conn, template_id)
        total = await conn.fetchval(
            "SELECT count(*) FROM template_versions WHERE template_id = $1", template_id
        )
        rows = await conn.fetch(
            f"""
            SELECT {VERSION_COLUMNS} FROM template_versions v JOIN message_templates t ON t.id = v.template_id
            WHERE v.template_id = $1 ORDER BY v.version DESC LIMIT $2 OFFSET $3
            """,
            template_id,
            query.limit,
            query.offset,
        )
    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "limit": query.limit,
        "offset": query.offset,
    }


@router.get("/{template_id}/versions/{version}", response_model=TemplateVersion)
async def get_version(
    request: Request,
    template_id: UUID,
    version: Annotated[int, Path(ge=1, le=2_147_483_647)],
    actor: Actor,
):
    async with request.app.state.pool.acquire() as conn:
        return dict(await get_template_version(conn, template_id, version))


@router.post("/{template_id}/versions", response_model=TemplateVersion, status_code=201)
async def create_version(
    request: Request, template_id: UUID, data: TemplateContent, actor: Writer
):
    variables = template_variables(data.subject, data.body)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        template = await require_template(conn, template_id, lock=True)
        version = await insert_version(conn, template, data, actor.id, variables)
        await conn.execute(
            "UPDATE message_templates SET updated_at = now() WHERE id = $1", template_id
        )
        await audit(
            conn,
            actor.id,
            "template.version_created",
            f"template:{template_id}",
            {"version": version["version"]},
        )
        return version


@router.post("/{template_id}/preview", response_model=RenderedTemplate)
async def preview_template(
    request: Request, template_id: UUID, data: TemplatePreview, actor: Actor
):
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        version = await get_template_version(conn, template_id, data.version)
        customer = await require_customer(conn, data.customer_id)
    subject, body = await asyncio.to_thread(
        render_template, version["subject"], version["body"], customer
    )
    return {
        "template_id": template_id,
        "version": version["version"],
        "customer_id": data.customer_id,
        "subject": subject,
        "body": body,
    }
