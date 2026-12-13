import asyncio
import os
import unittest
from uuid import uuid4

from src.customers import handle_import, segment_customer_ids, segment_predicate
from src.customers.csv_io import parse_csv
from src.customers.imports import insert_import_rows
from src.jobs import claim, enqueue
from tests.postgres import isolated_pool


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Set TEST_DATABASE_URL to run PostgreSQL customer tests",
)
class CustomerPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await self.enterAsyncContext(
            isolated_pool(os.environ["TEST_DATABASE_URL"], max_size=4)
        )

    async def test_database_filters_members_and_applies_excluded_segments(self):
        candidates, issues = parse_csv(
            b"email,tags,custom_attributes,consent_email\n"
            b'one@example.test,VIP,"{""points"":7}",true\n'
            b'two@example.test,VIP|Exclude,"{""points"":10}",true\n'
            b'three@example.test,Regular,"{""points"":""gold""}",false\n'
        )
        self.assertEqual(issues, [])
        async with self.pool.acquire() as conn:
            await insert_import_rows(conn, candidates)
            include = await conn.fetchval(
                "INSERT INTO segments(name,rules) VALUES('VIPs',$1) RETURNING id",
                {
                    "rules": [
                        {"field": "custom.points", "op": "gte", "value": 5},
                        {"field": "consent.email", "op": "eq", "value": True},
                    ],
                },
            )
            exclude = await conn.fetchval(
                "INSERT INTO segments(name,rules) VALUES('Exclusions',$1) RETURNING id",
                {"rules": [{"field": "tag", "op": "eq", "value": "exclude"}]},
            )
            self.assertEqual(
                set(await segment_customer_ids(conn, [include])),
                {candidates[0].id, candidates[1].id},
            )
            predicate, args = await segment_predicate(
                conn, [include], [exclude], offset=1
            )
            eligible = await conn.fetchval(
                f"SELECT c.id FROM customers c WHERE c.email IS DISTINCT FROM $1 AND {predicate}",
                "unused@example.test",
                *args,
            )
        self.assertEqual(eligible, candidates[0].id)

    async def test_import_is_idempotent_and_reports_existing_duplicates(self):
        import_id = uuid4()
        payload = {"import_id": str(import_id)}
        async with self.pool.acquire() as conn, conn.transaction():
            user_id = await conn.fetchval(
                "INSERT INTO users(email,password_hash,role) VALUES('t@example.test','test','admin') RETURNING id"
            )
            await conn.execute(
                "INSERT INTO customers(email) VALUES('existing@example.test')"
            )
            job_id = await enqueue(conn, "customer_import", payload)
            await conn.execute(
                """
                INSERT INTO customer_imports(id,job_id,requested_by,filename,file_data)
                VALUES($1,$2,$3,'customers.csv',$4)
                """,
                import_id,
                job_id,
                user_id,
                b"email,consent_email\nexisting@example.test,true\nnew@example.test,true\n",
            )
        self.assertEqual((await claim(self.pool, 30))["id"], job_id)
        await asyncio.gather(
            handle_import(self.pool, payload, job_id),
            handle_import(self.pool, payload, job_id),
        )
        async with self.pool.acquire() as conn:
            self.assertEqual(await conn.fetchval("SELECT count(*) FROM customers"), 2)
            self.assertEqual(
                await conn.fetchval("SELECT status FROM jobs WHERE id=$1", job_id),
                "succeeded",
            )
            imported = await conn.fetchrow(
                "SELECT imported_rows, rejected_rows, error_report, file_data FROM customer_imports WHERE id=$1",
                import_id,
            )
        self.assertEqual((imported["imported_rows"], imported["rejected_rows"]), (1, 1))
        self.assertIn(b"duplicate_database", imported["error_report"])
        self.assertIsNone(imported["file_data"])
