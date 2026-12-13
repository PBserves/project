"""Create the first active administrator."""

import argparse
import asyncio
import getpass
import os

from pydantic import ValidationError

from src.audit import audit
from src.auth import Role, UserCreate, hash_password, password_work
from src.config import get_settings
from src.db import create_pool


async def bootstrap(data: UserCreate) -> bool:
    pool = await create_pool()
    try:
        password_hash = await password_work(hash_password, data.password)
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(247516003)")
            if await conn.fetchval(
                "SELECT EXISTS (SELECT FROM users WHERE is_active AND role = 'admin')"
            ):
                return False
            user_id = await conn.fetchval(
                "INSERT INTO users (email,password_hash,role) VALUES ($1,$2,'admin') RETURNING id",
                data.email.casefold(),
                password_hash,
            )
            await audit(conn, user_id, "user.bootstrapped", user_id)
        return True
    finally:
        await pool.close()


def main() -> None:
    get_settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", default=os.getenv("BOOTSTRAP_ADMIN_EMAIL"))
    args = parser.parse_args()
    if not args.email:
        parser.error("Provide --email or BOOTSTRAP_ADMIN_EMAIL")
    password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD") or getpass.getpass(
        "Admin password: "
    )
    try:
        data = UserCreate(email=args.email, password=password, role=Role.ADMIN)
    except ValidationError:
        parser.error("Use a valid email and a password between 12 and 128 characters")
    print(
        "Administrator created"
        if asyncio.run(bootstrap(data))
        else "An active administrator already exists"
    )


if __name__ == "__main__":
    main()
