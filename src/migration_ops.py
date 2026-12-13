"""Compile SQLAlchemy schema operations for execution on an asyncpg connection."""

import json

from sqlalchemy import String, cast, literal
from sqlalchemy.dialects.postgresql import JSONB, dialect
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.types import JSON

DIALECT = dialect()


async def create_tables(conn, metadata) -> None:
    for table in metadata.sorted_tables:
        if not table.info.get("existing"):
            await conn.execute(str(CreateTable(table).compile(dialect=DIALECT)))
        for index in sorted(table.indexes, key=lambda item: item.name):
            await conn.execute(str(CreateIndex(index).compile(dialect=DIALECT)))


async def insert_rows(conn, table, rows) -> None:
    if not rows:
        return
    values = [
        {
            name: cast(literal(json.dumps(value), String), JSONB)
            if isinstance(table.c[name].type, JSON)
            else value
            for name, value in row.items()
        }
        for row in rows
    ]
    statement = (
        table.insert()
        .values(values)
        .compile(dialect=DIALECT, compile_kwargs={"literal_binds": True})
    )
    await conn.execute(str(statement))
