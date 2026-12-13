from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import asyncpg

from src.db import init_connection
from src.migrate import migrate


@asynccontextmanager
async def isolated_pool(database_url: str, *, max_size: int = 16):
    schema = "test_backend_" + uuid4().hex
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    try:
        parts = urlsplit(database_url)
        options = dict(parse_qsl(parts.query))
        options["search_path"] = schema
        dsn = urlunsplit(parts._replace(query=urlencode(options)))
        await migrate(dsn)
        pool = await asyncpg.create_pool(
            dsn,
            min_size=1,
            max_size=max_size,
            init=init_connection,
            server_settings={"timezone": "UTC"},
        )
        try:
            yield pool
        finally:
            await pool.close()
    finally:
        try:
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            await admin.close()
