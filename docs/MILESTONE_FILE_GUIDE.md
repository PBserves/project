# Milestone guide: Customer Marketing Backend (1–3)

This guide applies to this reduced project folder. It covers only the first three milestones shown in `marketingOps.pdf`. The brief's deliverables describe project scope. Its “Hints and standard practice” boxes are suggestions to investigate, not additional commands. Where this implementation makes a different choice, that choice is identified below.

## At a glance

| Milestone | Included capability | Main files |
| --- | --- | --- |
| 1. Foundation and Customer Management | App setup, PostgreSQL, health, customer CRUD/search, tags, attributes, consent | `src/main.py`, `src/config.py`, `src/db.py`, `src/customers/`, `migrations/001_foundation.py`, `migrations/010_customers.py` |
| 2. Authentication and Access Control | Login, sessions, API keys, roles, audit trail, auth throttling | `src/auth/__init__.py`, `src/bootstrap.py`, `src/audit.py`, `src/constants.py`, `migrations/001_foundation.py` |
| 3. Segments, Templates, and Bulk Import | Rule-based segments, template versions/previews, queued CSV imports and exports | `src/customers/segments.py`, `templates.py`, `csv_io.py`, `imports.py`, `src/jobs/`, `src/worker.py`, `migrations/010_customers.py` |

The milestones are cumulative. Milestones 2 and 3 reuse the database and application shell from Milestone 1. The import feature in Milestone 3 also reuses the durable job table and worker support created in the foundation migration.

## Milestone 1 — Foundation and Customer Management

### Files involved

- `pyproject.toml` lists the Python version and runtime packages. `uv.lock` pins the package resolution so an environment can be recreated with `uv sync --locked`.
- `.env.example` documents local settings. Copy it to `.env` before running; `.env` itself is local configuration and is ignored by Git.
- `compose.yaml` provides the local PostgreSQL database and persistent volume. It publishes the database on host port `5431` to avoid requiring a database on the usual local port.
- `src/main.py` creates the FastAPI app, manages database-pool startup/shutdown, mounts only the authentication/admin/customer/segment/template/import routes in this reduced version, and defines live/readiness health checks.
- `src/config.py` reads shared settings such as the database URL, connection-pool bounds, log level, session/rate-limit settings, and worker heartbeat/poll settings.
- `src/db.py` creates the asyncpg pool and initializes each connection for UTC timestamps and JSON/JSONB values.
- `src/errors.py` standardizes expected API errors. `src/constants.py` defines shared roles, channels, job statuses, and paging limits.
- `src/customers/customer_api.py` implements customer list, search, export, create, update, read, soft-delete, and consent endpoints.
- `src/customers/models.py` defines Pydantic request/response models and validates customer data, filters, consents, segments, templates, and imports.
- `src/customers/query.py` creates parameter-bound PostgreSQL filters and stable order/page queries. Search values are parameters; user input is not inserted as raw SQL.
- `src/customers/access.py` defines reusable reader/writer role dependencies for customer features.
- `src/customers/__init__.py` combines the customer, segment, template, and import routers into the `/customers`, `/segments`, `/templates`, and `/imports/customers` API groups.
- `src/audit.py` writes business mutation records used by customer and authentication flows.
- `src/migrate.py` discovers numbered migration files, serializes migration runs, and verifies checksums. `src/migration_ops.py` converts SQLAlchemy Core definitions into DDL executed through asyncpg.
- `migrations/001_foundation.py` creates shared tables: users, sessions, API keys, rate-limit windows, audit entries, application logs, durable jobs, and process heartbeats.
- `migrations/010_customers.py` creates customers, tags, channel consent, segments, message templates and versions, and CSV import records. It defines constraints and indexes close to the schema they support.
- `tests/test_foundation.py`, `tests/test_customers.py`, and `tests/test_customer_postgres.py` cover foundation/authentication and customer behavior.

### Why the files are arranged this way

The API entry point does not contain customer SQL and every data rule. It delegates to a feature package, which keeps route definitions, validation, and query construction close but distinct. This makes it easier to see which feature owns a behavior and to reuse the query rules from segments and exports.

Database constraints and indexes matter even when the API validates input: they protect data when concurrent requests arrive or a second code path writes the same table. Soft deletion keeps historical customer rows, and active-record uniqueness constraints prevent conflicting active identities. Numbered migrations make schema changes explicit and ordered.

## Milestone 2 — Authentication and Access Control

### Files involved

- `src/auth/__init__.py` defines authentication routes and shared credential/authorization logic. It supports bearer sessions and `X-API-Key` credentials, verifies hashed secrets, and provides dependencies that enforce role requirements.
- `src/bootstrap.py` provisions the first active administrator. It serializes concurrent bootstrap attempts and refuses to create a second initial admin.
- `src/audit.py` centralizes business audit records. `src/telemetry/__init__.py` separately handles operational request logs and request IDs; an HTTP log and an audit event have different purposes.
- `src/config.py` provides the session lifetime and rate limits. `src/constants.py` defines the role names used by route dependencies.
- `src/main.py` mounts the authentication and admin routers under `/api/v1`.
- `migrations/001_foundation.py` stores users, password hashes, expiring/revocable sessions, API-key hashes, shared rate-limit windows, and audit entries.
- `tests/test_foundation.py` covers password hashing, login, API-key role limits, logout/revocation, rate limiting, and the mounted route set.

### Why authentication is a shared package

Authentication identifies the caller; authorization checks whether that caller can perform a particular action. Keeping both in `src/auth/` means feature routers can rely on consistent role checks instead of writing custom checks in every handler. Hashes are stored for passwords, session credentials, and API keys; an API key's raw value is returned only at creation. Rate-limit counters are stored in PostgreSQL so multiple API processes use the same limits.

The brief mentions registration and token refresh. This reduced copy preserves the authentication flow present in the built app: admin bootstrap/user management, database-backed bearer sessions, and logout revocation. It does not add public self-registration or a refresh-token endpoint.

## Milestone 3 — Segments, Templates, and Bulk Import

### Files involved

- `src/customers/segments.py` defines segment routes and evaluates rules/counts in PostgreSQL. The rules are data validated by `models.py` and compiled by `query.py`, not concatenated into an SQL string.
- `src/customers/templates.py` manages templates and immutable numbered versions, validates allowed customer placeholders, renders previews, and resolves template versions.
- `src/customers/csv_io.py` parses CSV rows, normalizes them through the customer models, identifies duplicates/invalid rows, generates error reports, and streams safe CSV exports.
- `src/customers/imports.py` accepts a CSV upload, stores it and creates a `customer_import` job in the same transaction, serves progress/error routes, and implements worker-side import processing.
- `src/jobs/__init__.py` provides durable job enqueue, claim, lease renewal, and retry/settlement operations. It uses PostgreSQL row locking so multiple workers do not claim the same available job at once.
- `src/jobs/heartbeat.py` records worker liveness for readiness checks.
- `src/worker.py` is a separate process that currently handles only `customer_import` jobs. It bounds concurrency and renews job leases while work is in progress.
- `src/telemetry/__init__.py` records worker/API logs without allowing a logging failure to break business work.
- `migrations/010_customers.py` creates segment rules, template/version records, and import rows including stored input, counters, completion time, and downloadable error output. The job foreign key refers back to the foundation job table.
- `tests/test_customers.py` covers rule safety, template rendering, CSV validation, duplicate detection, and export safety. `tests/test_customer_postgres.py` covers real PostgreSQL segment evaluation and imports.

### Why imports are background work

CSV parsing and bulk database writes can take longer than a small API request. The request validates and stores the upload, records a durable job, and returns an import identifier. A worker later parses and inserts rows, saves accepted/rejected counts and an error report, and marks the import complete. This keeps blocking file work away from the API event loop and lets the caller check progress.

## Why the project folders are separate

- **`src/`** contains runtime code. Feature folders group behavior by domain; `auth`, `jobs`, and `telemetry` are shared concerns.
- **`migrations/`** contains schema history, separate from runtime code because revisions must be applied in order and verified before starting services.
- **`tests/`** contains unit and PostgreSQL integration coverage. `tests/postgres.py` gives integration tests an isolated schema so they do not need to alter the default database schema.
- **`docs/`** holds this explanation, separate from the root `README.md` used for setup and API usage.

This copy deliberately has only `001_foundation.py` and `010_customers.py`. Campaign, messaging, task, automation, and analytics code and later migrations are not needed to operate these first three milestone areas.
