"""Apply versioned Python migrations, checking applied-file integrity."""

import argparse
import asyncio
import hashlib
import runpy
from pathlib import Path

import asyncpg

from src.config import get_settings

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
MIGRATION_LOCK = 247516002


async def apply_revisions(
    conn: asyncpg.Connection, *, directory: Path = MIGRATIONS_DIR
) -> list[str]:
    files = sorted(directory.glob("[0-9][0-9][0-9]_*.py"))
    if not files:
        raise RuntimeError(f"No migrations found in {directory}")
    if len({file.name[:3] for file in files}) != len(files):
        raise RuntimeError("Migration version prefixes must be unique")
    applied = []
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1::bigint)", MIGRATION_LOCK)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version text PRIMARY KEY,
                checksum text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        known = dict(
            await conn.fetch("SELECT version, checksum FROM schema_migrations")
        )
        missing = set(known).difference(file.name for file in files)
        if missing:
            raise RuntimeError(
                f"Applied migrations missing from disk: {', '.join(sorted(missing))}"
            )
        for file in files:
            checksum = hashlib.sha256(
                file.read_text(encoding="utf-8").encode()
            ).hexdigest()
            if file.name in known:
                if known[file.name] != checksum:
                    raise RuntimeError(f"Applied migration changed: {file.name}")
                continue
            if known and file.name < max(known):
                raise RuntimeError(
                    f"Migration is older than a migration already applied: {file.name}"
                )
            revision = runpy.run_path(str(file))
            await revision["upgrade"](conn)
            await conn.execute(
                "INSERT INTO schema_migrations (version, checksum) VALUES ($1, $2)",
                file.name,
                checksum,
            )
            applied.append(file.name)
    return applied


async def migrate(database_url: str, *, directory: Path = MIGRATIONS_DIR) -> list[str]:
    conn = await asyncpg.connect(database_url)
    try:
        return await apply_revisions(conn, directory=directory)
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    for name in asyncio.run(migrate(get_settings().database_url)):
        print(f"Applied {name}")


if __name__ == "__main__":
    main()
