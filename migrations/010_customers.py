from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from src.migration_ops import create_tables

metadata = MetaData()
Table("users", metadata, Column("id", UUID, primary_key=True), info={"existing": True})
Table("jobs", metadata, Column("id", UUID, primary_key=True), info={"existing": True})

customers = Table(
    "customers",
    metadata,
    Column("id", UUID, primary_key=True, server_default=func.gen_random_uuid()),
    Column("email", Text),
    Column("phone", Text),
    Column("first_name", Text),
    Column("last_name", Text),
    Column(
        "custom_attributes", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    ),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column(
        "updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column("deleted_at", DateTime(timezone=True)),
    CheckConstraint("jsonb_typeof(custom_attributes) = 'object'"),
)
active_customer = customers.c.deleted_at.is_(None)
Index(
    "customers_email_active_key",
    func.lower(customers.c.email),
    unique=True,
    postgresql_where=active_customer,
)
Index(
    "customers_phone_active_key",
    customers.c.phone,
    unique=True,
    postgresql_where=active_customer,
)
Index(
    "customers_created_active_idx",
    customers.c.created_at,
    customers.c.id,
    postgresql_where=active_customer,
)
Index(
    "customers_attributes_active_idx",
    customers.c.custom_attributes,
    postgresql_using="gin",
    postgresql_where=active_customer,
)

customer_tags = Table(
    "customer_tags",
    metadata,
    Column("customer_id", UUID, ForeignKey("customers.id"), primary_key=True),
    Column("tag", Text, primary_key=True),
)
Index("customer_tags_tag_idx", customer_tags.c.tag, customer_tags.c.customer_id)

customer_consents = Table(
    "customer_consents",
    metadata,
    Column("customer_id", UUID, ForeignKey("customers.id"), primary_key=True),
    Column("channel", Text, primary_key=True),
    Column("granted", Boolean, nullable=False),
    Column(
        "updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    CheckConstraint("channel IN ('email', 'sms', 'push')"),
)
Index(
    "customer_consents_granted_channel_idx",
    customer_consents.c.channel,
    customer_consents.c.customer_id,
    postgresql_where=customer_consents.c.granted,
)

segments = Table(
    "segments",
    metadata,
    Column("id", UUID, primary_key=True, server_default=func.gen_random_uuid()),
    Column("name", Text, nullable=False),
    Column("description", Text),
    Column("rules", JSONB, nullable=False),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column(
        "updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column("deleted_at", DateTime(timezone=True)),
    CheckConstraint("jsonb_typeof(rules) = 'object'"),
)
Index(
    "segments_name_active_key",
    func.lower(segments.c.name),
    unique=True,
    postgresql_where=segments.c.deleted_at.is_(None),
)

message_templates = Table(
    "message_templates",
    metadata,
    Column("id", UUID, primary_key=True, server_default=func.gen_random_uuid()),
    Column("name", Text, nullable=False),
    Column("channel", Text, nullable=False),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column(
        "updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column("deleted_at", DateTime(timezone=True)),
    CheckConstraint("channel IN ('email', 'sms', 'push')"),
)
Index(
    "message_templates_name_active_key",
    message_templates.c.channel,
    func.lower(message_templates.c.name),
    unique=True,
    postgresql_where=message_templates.c.deleted_at.is_(None),
)

Table(
    "template_versions",
    metadata,
    Column("template_id", UUID, ForeignKey("message_templates.id"), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("subject", Text),
    Column("body", Text, nullable=False),
    Column("variables", ARRAY(Text), nullable=False),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column("created_by", UUID, ForeignKey("users.id"), nullable=False),
    CheckConstraint("version > 0"),
)

customer_imports = Table(
    "customer_imports",
    metadata,
    Column("id", UUID, primary_key=True, server_default=func.gen_random_uuid()),
    Column("job_id", UUID, ForeignKey("jobs.id"), nullable=False, unique=True),
    Column("requested_by", UUID, ForeignKey("users.id"), nullable=False),
    Column("filename", Text, nullable=False),
    Column("file_data", LargeBinary),
    Column("error_report", LargeBinary),
    Column("total_rows", Integer, nullable=False, server_default=text("0")),
    Column("imported_rows", Integer, nullable=False, server_default=text("0")),
    Column("rejected_rows", Integer, nullable=False, server_default=text("0")),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now()
    ),
    Column("completed_at", DateTime(timezone=True)),
    CheckConstraint("total_rows >= 0"),
    CheckConstraint("imported_rows >= 0"),
    CheckConstraint("rejected_rows >= 0"),
)
Index(
    "customer_imports_created_idx",
    customer_imports.c.created_at.desc(),
    customer_imports.c.id.desc(),
)


async def upgrade(conn) -> None:
    await create_tables(conn, metadata)
