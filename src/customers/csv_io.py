import asyncio
import csv
import io
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from asyncpg import Pool, Record
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from .models import CHANNELS, ConsentUpdate, CustomerFields
from .query import CUSTOMER_COLUMNS

MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_CSV_ROWS = 10_000
EXPORT_BATCH_SIZE = 500
EDITABLE_COLUMNS = (
    "email",
    "phone",
    "first_name",
    "last_name",
    "tags",
    "custom_attributes",
)
CONSENT_COLUMNS = tuple(f"consent_{channel}" for channel in CHANNELS)
EXPORT_COLUMNS = ("id", *EDITABLE_COLUMNS, *CONSENT_COLUMNS, "created_at", "updated_at")


@dataclass
class ImportRow:
    line: int
    id: UUID
    customer: CustomerFields
    consents: dict[str, bool]


@dataclass
class ImportIssue:
    line: int
    code: str
    message: str


def safe_csv_cell(value: Any) -> Any:
    if isinstance(value, str) and (
        value.lstrip().startswith(("=", "+", "-", "@"))
        or value.startswith(("\t", "\r"))
    ):
        return "'" + value
    return value


def write_csv(rows) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerows([safe_csv_cell(value) for value in row] for row in rows)
    return stream.getvalue().encode("utf-8")


def read_export_cell(value: str) -> str:
    if value.startswith("'") and safe_csv_cell(value[1:]) == value:
        return value[1:]
    return value


def parse_csv(data: bytes) -> tuple[list[ImportRow], list[ImportIssue]]:
    try:
        source = io.StringIO(data.decode("utf-8-sig"), newline="")
    except UnicodeDecodeError:
        return [], [ImportIssue(1, "encoding", "The file must use UTF-8 encoding")]

    reader = csv.reader(source, strict=True)
    candidates = []
    issues = []
    seen = {"email": set(), "phone": set()}
    try:
        header = [name.strip().lower() for name in next(reader, [])]
        if (
            not header
            or len(header) != len(set(header))
            or (set(header) - set(EXPORT_COLUMNS))
            or not (set(header) & set(EDITABLE_COLUMNS))
        ):
            return [], [
                ImportIssue(
                    1,
                    "header",
                    "The CSV needs unique, recognized customer column headers",
                )
            ]
        is_export = tuple(header) == EXPORT_COLUMNS
        for values in reader:
            line = reader.line_num
            if not any(value.strip() for value in values):
                continue
            if len(candidates) + len(issues) >= MAX_CSV_ROWS:
                return [], [
                    ImportIssue(
                        line,
                        "file_limit",
                        f"The CSV can contain up to {MAX_CSV_ROWS} data rows",
                    )
                ]
            if len(values) != len(header):
                issues.append(
                    ImportIssue(
                        line, "columns", "The row does not match the number of headers"
                    )
                )
                continue
            row = dict(zip(header, values, strict=True))
            if is_export:
                row = {column: read_export_cell(value) for column, value in row.items()}
            try:
                candidate = parse_row(row, line)
            except ValidationError as exc:
                fields = sorted(
                    {
                        str(entry["loc"][0]) if entry["loc"] else "row"
                        for entry in exc.errors()
                    }
                )
                issues.append(
                    ImportIssue(
                        line, "validation", f"Invalid value for {', '.join(fields)}"
                    )
                )
                continue
            except ValueError as exc:
                issues.append(ImportIssue(line, "validation", str(exc)))
                continue

            identifiers = {kind: getattr(candidate.customer, kind) for kind in seen}
            clashes = [
                kind for kind, value in identifiers.items() if value in seen[kind]
            ]
            if clashes:
                issues.append(
                    ImportIssue(
                        line,
                        "duplicate_file",
                        f"Repeated {', '.join(clashes)} in this file",
                    )
                )
                continue
            for kind, value in identifiers.items():
                if value is not None:
                    seen[kind].add(value)
            candidates.append(candidate)
    except csv.Error:
        return [], [
            ImportIssue(
                reader.line_num or 1, "format", "CSV quoting or field length is invalid"
            )
        ]
    return candidates, issues


def parse_row(row: dict[str, str], line: int) -> ImportRow:
    attributes = row.get("custom_attributes", "").strip()
    tags = row.get("tags", "").strip()
    try:
        customer = CustomerFields(
            email=row.get("email"),
            phone=row.get("phone"),
            first_name=row.get("first_name", "").strip() or None,
            last_name=row.get("last_name", "").strip() or None,
            tags=json.loads(tags)
            if tags.startswith("[")
            else [tag for tag in tags.split("|") if tag.strip()],
            custom_attributes=json.loads(attributes) if attributes else {},
        )
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Tags and custom attributes require valid JSON") from exc
    if not any(customer.model_dump().values()):
        raise ValueError("Provide at least one customer value")
    consents = {}
    for channel in CHANNELS:
        value = row.get(f"consent_{channel}", "").strip()
        if value:
            try:
                consents[channel] = ConsentUpdate(granted=value).granted
            except ValidationError as exc:
                raise ValueError(f"consent_{channel} must be true or false") from exc
    return ImportRow(line, uuid4(), customer, consents)


def error_report(issues: list[ImportIssue]) -> bytes | None:
    if not issues:
        return None
    sorted_issues = sorted(issues, key=lambda issue: issue.line)
    return write_csv(
        [
            ("row", "code", "message"),
            *((issue.line, issue.code, issue.message) for issue in sorted_issues),
        ]
    )


def encode_export_batch(rows: list[Record]) -> bytes:
    return write_csv(
        (
            row["id"],
            row["email"],
            row["phone"],
            row["first_name"],
            row["last_name"],
            json.dumps(row["tags"], ensure_ascii=False),
            json.dumps(row["custom_attributes"], ensure_ascii=False),
            row["consent_email"],
            row["consent_sms"],
            row["consent_push"],
            row["created_at"].isoformat(),
            row["updated_at"].isoformat(),
        )
        for row in rows
    )


async def customer_csv(
    pool: Pool,
    predicate: str,
    values: list[Any],
    order: str,
) -> AsyncIterator[bytes]:
    consent_columns = ", ".join(
        f"(SELECT cc.granted FROM customer_consents cc WHERE cc.customer_id = c.id AND cc.channel = '{channel}')"
        f" AS consent_{channel}"
        for channel in CHANNELS
    )
    async with (
        pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        cursor = await conn.cursor(
            f"SELECT {CUSTOMER_COLUMNS}, {consent_columns} FROM customers c WHERE {predicate} ORDER BY {order}",
            *values,
        )
        yield write_csv([EXPORT_COLUMNS])
        while rows := await cursor.fetch(EXPORT_BATCH_SIZE):
            yield await asyncio.to_thread(encode_export_batch, rows)


def export_csv(
    pool: Pool, predicate: str, values: list[Any], order: str, filename: str
) -> StreamingResponse:
    return StreamingResponse(
        customer_csv(pool, predicate, values, order),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
