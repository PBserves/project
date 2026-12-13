# Customer Marketing Backend — Milestones 1–3

This is a reduced, standalone copy of the backend for the first three milestones in the assignment:

1. **Foundation and Customer Management** — PostgreSQL setup, health checks, customer CRUD, filtering, tags, custom attributes, soft deletion, and channel consent.
2. **Authentication and Access Control** — login sessions, API keys, admin-managed users, roles, audit records, and authentication rate limits.
3. **Segments, Templates, and Bulk Import** — database-evaluated segments, versioned templates and previews, customer CSV imports with error reports, and customer/segment CSV exports.

Campaigns, message delivery, task tracking, automation, webhooks, analytics, and reporting are outside this copy's scope. Their routers, handlers, and later database migrations are not included.

## Run locally

Use Python 3.13, `uv`, and Docker Compose. From this folder:

```powershell
uv sync --locked
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up -d --wait db
uv run python -m src.migrate
uv run python -m src.bootstrap --email admin@example.com
```

Bootstrap prompts for the first admin password. To provision without a prompt, set `BOOTSTRAP_ADMIN_EMAIL` and `BOOTSTRAP_ADMIN_PASSWORD` in the environment.

Start the API and import worker in separate terminals:

```powershell
uv run uvicorn src.main:app --host 127.0.0.1 --port 8000 --no-access-log
uv run python -m src.worker
```

The Compose database is published on `127.0.0.1:5431`; `.env.example` uses that port. Open `http://127.0.0.1:8000/docs` for the API. `/health/ready` reports ready once PostgreSQL and the worker heartbeat are available.

## Project structure

```text
src/
  auth/          Login, API keys, admin users, and role checks (Milestone 2)
  customers/     Customer CRUD, segments, templates, CSV import/export (Milestones 1 and 3)
  jobs/          PostgreSQL-backed import queue and worker heartbeat
  telemetry/     Request IDs and structured logging
  main.py        FastAPI setup, mounted routes, and health endpoints
  worker.py      Consumer for customer CSV import jobs
  migrate.py     Ordered, checksum-verified migration runner
migrations/
  001_foundation.py  Users, sessions, keys, audit, job, and heartbeat tables
  010_customers.py   Customers, segments, template versions, and import tables
tests/               Foundation, customer, and PostgreSQL integration coverage
```

`src/customers/` is split by responsibility: `customer_api.py` handles customer routes, `models.py` validates API data, and `query.py` builds filtering and segment SQL. `segments.py`, `templates.py`, `csv_io.py`, and `imports.py` isolate those different feature rules. `auth/` is separate because authentication and role enforcement are shared by every protected feature. `jobs/` and `worker.py` remain because larger CSV imports run asynchronously and need to survive API restarts.

## Database and dependencies

`migrations/` contains the only two revisions needed for these milestones. `src/migrate.py` applies them in filename order, serializes concurrent migration attempts, and checks the checksum of each applied file. SQLAlchemy Core describes the DDL; asyncpg runs it and serves runtime queries.

The project keeps its existing `pyproject.toml` and `uv.lock`, so `uv sync --locked` can set up the same pinned dependencies. Local files such as `.env`, `.venv/`, and `logs/` are not copied from the full project.

## Run the tests

Unit tests:

```powershell
uv run python -m unittest discover -s tests -v
```

Database integration tests use a disposable PostgreSQL database. Set `TEST_DATABASE_URL` before running the same command to include them.
