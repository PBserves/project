import asyncio
import re
from typing import Annotated
from uuid import UUID, uuid4

from asyncpg import Connection, Pool
from fastapi import APIRouter, File, Query, Request, Response, UploadFile

from src.audit import audit
from src.constants import Role
from src.errors import AppError
from src.jobs import enqueue

from .access import Writer
from .csv_io import MAX_CSV_BYTES, ImportIssue, ImportRow, error_report, parse_csv
from .models import CustomerImport, CustomerImportPage, Paging

router = APIRouter(prefix="/imports/customers", tags=["customer imports"])

IMPORT_COLUMNS = """
    i.id, i.job_id, i.requested_by, i.filename,
    CASE WHEN i.completed_at IS NOT NULL THEN 'succeeded' ELSE j.status END AS status,
    i.total_rows, i.imported_rows, i.rejected_rows, i.error_report IS NOT NULL AS has_errors,
    i.created_at, i.completed_at
"""
ACCESS_FILTER = "($1::boolean OR i.requested_by = $2::uuid)"


class CancelledImport(Exception):
    """Abort all import writes if cancellation won before completion."""


@router.post("", response_model=CustomerImport, status_code=202)
async def create_import(
    request: Request, file: Annotated[UploadFile, File()], actor: Writer
):
    try:
        filename = re.sub(
            r"[\x00-\x1f\x7f]",
            "",
            (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1],
        )
        if not filename.lower().endswith(".csv") or len(filename) > 255:
            raise AppError(422, "A CSV filename of at most 255 characters is required")
        contents = await file.read(MAX_CSV_BYTES + 1)
        if len(contents) > MAX_CSV_BYTES:
            raise AppError(413, "The CSV file exceeds the 5 MiB limit")
        if not contents:
            raise AppError(422, "The CSV file is empty")
    finally:
        await file.close()
    import_id = uuid4()
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        job_id = await enqueue(conn, "customer_import", {"import_id": str(import_id)})
        await conn.execute(
            """
            INSERT INTO customer_imports(id, job_id, requested_by, filename, file_data)
            VALUES ($1, $2, $3, $4, $5)
            """,
            import_id,
            job_id,
            actor.id,
            filename,
            contents,
        )
        await audit(
            conn, actor.id, "customer.import_queued", f"customer_import:{import_id}"
        )
        return dict(await get_import_row(conn, import_id, actor.id, True))


async def get_import_row(
    conn: Connection, import_id: UUID, actor_id: UUID, can_view_all: bool
):
    row = await conn.fetchrow(
        f"""
        SELECT {IMPORT_COLUMNS} FROM customer_imports i JOIN jobs j ON j.id = i.job_id
        WHERE {ACCESS_FILTER} AND i.id = $3
        """,
        can_view_all,
        actor_id,
        import_id,
    )
    if row is None:
        raise AppError(404, "Customer import not found")
    return row


@router.get("", response_model=CustomerImportPage)
async def list_imports(
    request: Request, query: Annotated[Paging, Query()], actor: Writer
):
    can_view_all = actor.role in {Role.ADMIN, Role.MANAGER}
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        total = await conn.fetchval(
            f"SELECT count(*) FROM customer_imports i WHERE {ACCESS_FILTER}",
            can_view_all,
            actor.id,
        )
        rows = await conn.fetch(
            f"""
            SELECT {IMPORT_COLUMNS} FROM customer_imports i JOIN jobs j ON j.id = i.job_id
            WHERE {ACCESS_FILTER} ORDER BY i.created_at DESC, i.id DESC LIMIT $3 OFFSET $4
            """,
            can_view_all,
            actor.id,
            query.limit,
            query.offset,
        )
    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "limit": query.limit,
        "offset": query.offset,
    }


@router.get("/{import_id}", response_model=CustomerImport)
async def get_import(request: Request, import_id: UUID, actor: Writer):
    async with request.app.state.pool.acquire() as conn:
        return dict(
            await get_import_row(
                conn, import_id, actor.id, actor.role in {Role.ADMIN, Role.MANAGER}
            )
        )


@router.get("/{import_id}/errors")
async def download_import_errors(request: Request, import_id: UUID, actor: Writer):
    async with request.app.state.pool.acquire() as conn:
        report = await conn.fetchval(
            f"SELECT i.error_report FROM customer_imports i WHERE {ACCESS_FILTER} AND i.id = $3",
            actor.role in {Role.ADMIN, Role.MANAGER},
            actor.id,
            import_id,
        )
    if report is None:
        raise AppError(404, "No error report is available for this import")
    return Response(
        report,
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="import-{import_id}-errors.csv"'
        },
    )


async def insert_import_rows(
    conn: Connection, candidates: list[ImportRow]
) -> set[UUID]:
    if not candidates:
        return set()
    records = [
        {"id": str(row.id), **row.customer.model_dump(exclude={"tags"})}
        for row in candidates
    ]
    inserted = await conn.fetch(
        """
        INSERT INTO customers(id, email, phone, first_name, last_name, custom_attributes)
        SELECT id, email, phone, first_name, last_name, custom_attributes
        FROM jsonb_to_recordset($1::jsonb) AS input(
            id uuid, email text, phone text, first_name text, last_name text, custom_attributes jsonb
        )
        ON CONFLICT DO NOTHING RETURNING id
        """,
        records,
    )
    inserted_ids = {row["id"] for row in inserted}
    tags = [
        {"customer_id": str(row.id), "tag": tag}
        for row in candidates
        if row.id in inserted_ids
        for tag in row.customer.tags
    ]
    consents = [
        {"customer_id": str(row.id), "channel": channel, "granted": granted}
        for row in candidates
        if row.id in inserted_ids
        for channel, granted in row.consents.items()
    ]
    if tags:
        await conn.execute(
            """
            INSERT INTO customer_tags(customer_id, tag)
            SELECT customer_id, tag FROM jsonb_to_recordset($1::jsonb) AS input(customer_id uuid, tag text)
            """,
            tags,
        )
    if consents:
        await conn.execute(
            """
            INSERT INTO customer_consents(customer_id, channel, granted)
            SELECT customer_id, channel, granted FROM jsonb_to_recordset($1::jsonb) AS input(
                customer_id uuid, channel text, granted boolean
            )
            """,
            consents,
        )
    return inserted_ids


async def handle_import(pool: Pool, payload: dict, job_id: UUID) -> None:
    import_id = UUID(payload["import_id"])
    async with pool.acquire() as conn:
        work = await conn.fetchrow(
            """
            SELECT i.file_data, j.lease_token FROM customer_imports i JOIN jobs j ON j.id = i.job_id
            WHERE i.id = $1 AND i.job_id = $2 AND i.completed_at IS NULL AND j.status = 'running'
            """,
            import_id,
            job_id,
        )
    if work is None:
        return
    candidates, issues = await asyncio.to_thread(parse_csv, work["file_data"])
    try:
        async with pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT requested_by, completed_at FROM customer_imports WHERE id = $1 AND job_id = $2 FOR UPDATE",
                import_id,
                job_id,
            )
            if row is None or row["completed_at"] is not None:
                return
            inserted_ids = await insert_import_rows(conn, candidates)
            issues.extend(
                ImportIssue(
                    candidate.line,
                    "duplicate_database",
                    "Email or phone matches an active customer",
                )
                for candidate in candidates
                if candidate.id not in inserted_ids
            )
            report = await asyncio.to_thread(error_report, issues)
            settled = await conn.fetchval(
                """
                UPDATE jobs
                SET status = 'succeeded', lease_token = NULL, lease_until = NULL,
                    last_error = NULL, updated_at = now()
                WHERE id = $1 AND lease_token = $2 AND status = 'running' RETURNING id
                """,
                job_id,
                work["lease_token"],
            )
            if settled is None:
                raise CancelledImport
            counts = {
                "total_rows": len(inserted_ids) + len(issues),
                "imported_rows": len(inserted_ids),
                "rejected_rows": len(issues),
            }
            await conn.execute(
                """
                UPDATE customer_imports
                SET file_data = NULL, error_report = $2, total_rows = $3, imported_rows = $4, rejected_rows = $5,
                    completed_at = now()
                WHERE id = $1
                """,
                import_id,
                report,
                counts["total_rows"],
                counts["imported_rows"],
                counts["rejected_rows"],
            )
            await audit(
                conn,
                row["requested_by"],
                "customer.import_completed",
                f"customer_import:{import_id}",
                counts,
            )
    except CancelledImport:
        return
