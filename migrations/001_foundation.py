from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    Uuid,
    column,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from src.migration_ops import create_tables

metadata = MetaData()
timestamp = DateTime(timezone=True)
roles = ("admin", "manager", "marketer", "viewer")
job_statuses = ("queued", "running", "succeeded", "dead_letter", "cancelled")

users = Table(
    "users",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=func.gen_random_uuid()),
    Column("email", Text, nullable=False, unique=True),
    Column("password_hash", Text, nullable=False),
    Column("role", Text, nullable=False),
    Column("is_active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", timestamp, nullable=False, server_default=func.now()),
    Column("updated_at", timestamp, nullable=False, server_default=func.now()),
    CheckConstraint(column("email") == func.lower(column("email"))),
    CheckConstraint(column("role").in_(roles)),
)
sessions = Table(
    "auth_sessions",
    metadata,
    Column("token_hash", Text, primary_key=True),
    Column("user_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("created_at", timestamp, nullable=False, server_default=func.now()),
    Column("expires_at", timestamp, nullable=False),
    Column("revoked_at", timestamp),
)
Index("auth_sessions_user_idx", sessions.c.user_id)
Index("auth_sessions_expiration_idx", sessions.c.expires_at)
keys = Table(
    "api_keys",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=func.gen_random_uuid()),
    Column("user_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("name", Text, nullable=False),
    Column("key_prefix", Text, nullable=False),
    Column("key_hash", Text, nullable=False, unique=True),
    Column("role", Text, nullable=False),
    Column("created_at", timestamp, nullable=False, server_default=func.now()),
    Column("expires_at", timestamp),
    Column("revoked_at", timestamp),
    CheckConstraint(column("role").in_(roles)),
)
Index("api_keys_owner_idx", keys.c.user_id, keys.c.created_at.desc())
windows = Table(
    "auth_rate_windows",
    metadata,
    Column("bucket", Text, nullable=False),
    Column("window_start", timestamp, nullable=False),
    Column("attempts", Integer, nullable=False),
    PrimaryKeyConstraint("bucket", "window_start"),
)
Index("auth_rate_windows_cleanup_idx", windows.c.window_start)
audit = Table(
    "audit_entries",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("actor_id", Uuid, ForeignKey("users.id")),
    Column("action", Text, nullable=False),
    Column("target", Text, nullable=False),
    Column("details", JSONB, nullable=False, server_default=text("'{}'")),
    Column("created_at", timestamp, nullable=False, server_default=func.now()),
)
Index("audit_entries_actor_idx", audit.c.actor_id, audit.c.id.desc())
logs = Table(
    "application_logs",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("request_id", Uuid),
    Column("component", Text, nullable=False),
    Column("level", Text, nullable=False),
    Column("event", Text, nullable=False),
    Column("actor_id", Uuid, ForeignKey("users.id")),
    Column("details", JSONB, nullable=False, server_default=text("'{}'")),
    Column("created_at", timestamp, nullable=False, server_default=func.now()),
)
Index("application_logs_created_idx", logs.c.created_at.desc())
jobs = Table(
    "jobs",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=func.gen_random_uuid()),
    Column("kind", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("status", Text, nullable=False, server_default="queued"),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("max_attempts", Integer, nullable=False, server_default=text("5")),
    Column("run_at", timestamp, nullable=False, server_default=func.now()),
    Column("lease_token", Uuid),
    Column("lease_until", timestamp),
    Column("last_error", Text),
    Column("created_at", timestamp, nullable=False, server_default=func.now()),
    Column("updated_at", timestamp, nullable=False, server_default=func.now()),
    CheckConstraint(column("status").in_(job_statuses)),
    CheckConstraint(column("attempts") >= 0),
    CheckConstraint(column("max_attempts") > 0),
    CheckConstraint(
        "status <> 'running' OR (lease_token IS NOT NULL AND lease_until IS NOT NULL)"
    ),
)
Index(
    "jobs_due_idx",
    jobs.c.run_at,
    jobs.c.created_at,
    jobs.c.id,
    postgresql_where=jobs.c.status == "queued",
)
Index(
    "jobs_expired_idx",
    jobs.c.lease_until,
    jobs.c.id,
    postgresql_where=jobs.c.status == "running",
)
Index("jobs_list_idx", jobs.c.created_at.desc(), jobs.c.id.desc())
heartbeats = Table(
    "process_heartbeats",
    metadata,
    Column("instance_id", Uuid, primary_key=True),
    Column("component", Text, nullable=False),
    Column("last_seen_at", timestamp, nullable=False, server_default=func.now()),
    CheckConstraint(column("component").in_(("worker",))),
)
Index(
    "process_heartbeats_component_idx",
    heartbeats.c.component,
    heartbeats.c.last_seen_at.desc(),
)


async def upgrade(conn) -> None:
    await create_tables(conn, metadata)
