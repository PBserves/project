import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from src.auth import hash_password, verify_password
from src.config import get_settings
from src.jobs import claim, enqueue, settle
from src.jobs.heartbeat import beat
from src.main import app
from src.migrate import apply_revisions
from tests.postgres import isolated_pool

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


class FoundationTests(unittest.TestCase):
    def test_password_hash_uses_per_password_salt(self):
        password = "test passphrase for hashing"
        first = hash_password(password)
        self.assertNotEqual(first, hash_password(password))
        self.assertTrue(verify_password(password, first))
        self.assertFalse(verify_password("wrong passphrase", first))

    def test_openapi_includes_only_first_three_milestone_domains(self):
        paths = app.openapi()["paths"]
        for path in (
            "/auth/login",
            "/admin/users",
            "/customers",
            "/segments",
            "/templates",
            "/imports/customers",
        ):
            self.assertIn(f"/api/v1{path}", paths)
        for path in ("/campaigns", "/tasks", "/automation", "/analytics/reports"):
            self.assertNotIn(f"/api/v1{path}", paths)


@unittest.skipUnless(
    TEST_DATABASE_URL, "Set TEST_DATABASE_URL for PostgreSQL integration tests"
)
class DatabaseFoundationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await self.enterAsyncContext(isolated_pool(TEST_DATABASE_URL))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            )
        )
        app.state.pool = self.pool
        self.env = patch.dict(os.environ, LOGIN_RATE_LIMIT="3")
        self.env.start()
        get_settings.cache_clear()
        self.addCleanup(self.env.stop)
        self.addCleanup(get_settings.cache_clear)

    async def test_migrations_and_worker_readiness(self):
        async with self.pool.acquire() as conn:
            self.assertEqual(await apply_revisions(conn), [])
            self.assertEqual(
                await conn.fetchval("SELECT count(*) FROM schema_migrations"), 2
            )
        pending = await self.client.get("/health/ready")
        self.assertEqual(pending.status_code, 503)
        self.assertTrue(pending.json()["database"])
        await beat(self.pool, "worker", uuid4())
        ready = await self.client.get("/health/ready")
        self.assertEqual(ready.status_code, 200)

    async def test_login_api_key_roles_and_audit(self):
        window = patch("src.auth.AUTH_WINDOW_SECONDS", 2_000_000_000)
        window.start()
        self.addCleanup(window.stop)
        password = "a synthetic admin passphrase"
        async with self.pool.acquire() as conn:
            user_id = await conn.fetchval(
                "INSERT INTO users(email,password_hash,role) VALUES ($1,$2,'admin') RETURNING id",
                "admin@example.com",
                hash_password(password),
            )
        login = await self.client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": password},
        )
        self.assertEqual(login.status_code, 200, login.text)
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        key = await self.client.post(
            "/api/v1/auth/api-keys",
            json={"name": "Synthetic integration"},
            headers=headers,
        )
        self.assertEqual(key.status_code, 201, key.text)
        api_headers = {"X-API-Key": key.json()["key"]}
        self.assertEqual(
            (await self.client.get("/api/v1/customers", headers=api_headers)).status_code,
            200,
        )
        self.assertEqual(
            (
                await self.client.post(
                    "/api/v1/customers", json={}, headers=api_headers
                )
            ).status_code,
            403,
        )
        self.assertEqual(
            (await self.client.post("/api/v1/auth/logout", headers=headers)).status_code,
            204,
        )
        self.assertEqual(
            (await self.client.get("/api/v1/auth/me", headers=headers)).status_code,
            401,
        )
        for _ in range(3):
            invalid = await self.client.post(
                "/api/v1/auth/login",
                json={"email": "admin@example.com", "password": "wrong"},
            )
        self.assertEqual(invalid.status_code, 429)
        self.assertIn("retry-after", invalid.headers)
        async with self.pool.acquire() as conn:
            self.assertTrue(
                await conn.fetchval(
                    "SELECT EXISTS(SELECT FROM audit_entries WHERE actor_id=$1 AND action='auth.logout')",
                    user_id,
                )
            )

    async def test_expired_worker_lease_fences_stale_settlement(self):
        async with self.pool.acquire() as conn:
            job_id = await enqueue(conn, "customer_import", {"import_id": "unused"})
        stale = await claim(self.pool, 15)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE jobs SET lease_until=now()-interval '1 second' WHERE id=$1",
                job_id,
            )
        current = await claim(self.pool, 15)
        self.assertNotEqual(stale["lease_token"], current["lease_token"])
        await settle(self.pool, stale)
        async with self.pool.acquire() as conn:
            self.assertEqual(
                await conn.fetchval("SELECT status FROM jobs WHERE id=$1", job_id),
                "running",
            )
        await settle(self.pool, current)
        async with self.pool.acquire() as conn:
            self.assertEqual(
                await conn.fetchval("SELECT status FROM jobs WHERE id=$1", job_id),
                "succeeded",
            )
