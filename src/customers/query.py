from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

from asyncpg import Connection

from src.errors import AppError

from .models import (
    DATE_ADAPTER,
    DATE_FIELDS,
    TEXT_FIELDS,
    CustomerFilter,
    SegmentRule,
    SegmentRules,
)

CUSTOMER_COLUMNS = """
    c.id, c.email, c.phone, c.first_name, c.last_name, c.custom_attributes,
    c.created_at, c.updated_at,
    ARRAY(SELECT ct.tag FROM customer_tags ct WHERE ct.customer_id = c.id ORDER BY ct.tag) AS tags
"""
ORDER_OPERATORS = {
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "eq": "=",
    "ne": "<>",
}
SORT_COLUMNS = {
    "created_at": "c.created_at",
    "updated_at": "c.updated_at",
    "first_name": "lower(c.first_name)",
    "last_name": "lower(c.last_name)",
    "email": "lower(c.email)",
    "phone": "c.phone",
}


@dataclass
class Bindings:
    offset: int = 0
    values: list[Any] = field(default_factory=list)

    def bind(self, value: Any, pg_type: str) -> str:
        self.values.append(value)
        return f"${self.offset + len(self.values)}::{pg_type}"


def consent_expression(channel: str, params: Bindings) -> str:
    return (
        "COALESCE((SELECT cc.granted FROM customer_consents cc "
        f"WHERE cc.customer_id = c.id AND cc.channel = {params.bind(channel, 'text')}), FALSE)"
    )


def tag_expression(tag: str, params: Bindings) -> str:
    return (
        "EXISTS (SELECT 1 FROM customer_tags ct "
        f"WHERE ct.customer_id = c.id AND ct.tag = {params.bind(tag, 'text')})"
    )


def text_expression(expression: str, op: str, value: Any, params: Bindings) -> str:
    if op == "exists":
        return f"{expression} IS {'NOT ' if value else ''}NULL"
    if op == "in":
        placeholder = params.bind([item.lower() for item in value], "text[]")
        return f"COALESCE(lower({expression}) = ANY({placeholder}), FALSE)"
    placeholder = params.bind(value, "text")
    if op == "eq":
        return f"lower({expression}) IS NOT DISTINCT FROM lower({placeholder})"
    if op == "ne":
        return f"lower({expression}) IS DISTINCT FROM lower({placeholder})"
    if op == "contains":
        return f"COALESCE(strpos(lower({expression}), lower({placeholder})) > 0, FALSE)"
    return f"COALESCE(starts_with(lower({expression}), lower({placeholder})), FALSE)"


def custom_expression(key: str, op: str, value: Any, params: Bindings) -> str:
    key_param = params.bind(key, "text")
    expression = f"(c.custom_attributes -> {key_param})"
    if op == "exists":
        return f"{'' if value else 'NOT '}(c.custom_attributes ? {key_param})"
    if op == "eq":
        val_param = params.bind([value], "jsonb")
        val_expression = f"({val_param} -> 0)"
        return (
            f"(c.custom_attributes @> jsonb_build_object({key_param}, {val_expression}) "
            f"AND {expression} = {val_expression})"
        )
    if op == "ne":
        val_param = params.bind([value], "jsonb")
        return f"{expression} IS DISTINCT FROM ({val_param} -> 0)"
    if op == "in":
        values_param = params.bind(value, "jsonb")
        return f"EXISTS (SELECT 1 FROM jsonb_array_elements({values_param}) v(value) WHERE v.value = {expression})"
    if op in ("contains", "starts_with"):
        expression = f"(CASE WHEN jsonb_typeof({expression}) = 'string' THEN c.custom_attributes ->> {key_param} END)"
        return text_expression(expression, op, value, params)
    numeric = f"(CASE WHEN jsonb_typeof({expression}) = 'number' THEN ({expression})::numeric END)"
    return f"COALESCE({numeric} {ORDER_OPERATORS[op]} {params.bind(Decimal(str(value)), 'numeric')}, FALSE)"


def rule_predicate(rule: SegmentRule, params: Bindings) -> str:
    field, op, value = rule.field, rule.op, rule.value
    if field in TEXT_FIELDS:
        return text_expression(f"c.{field}", op, value, params)
    if field in DATE_FIELDS:
        operand = params.bind(DATE_ADAPTER.validate_python(value), "timestamptz")
        return f"c.{field} {ORDER_OPERATORS[op]} {operand}"
    if field == "tag":
        expression = tag_expression(value.strip().lower(), params)
        return expression if op == "eq" else f"NOT {expression}"
    if field.startswith("consent."):
        expression = consent_expression(field[8:], params)
        return f"{expression} {ORDER_OPERATORS[op]} {params.bind(value, 'bool')}"
    return custom_expression(field[7:], op, value, params)


def rules_predicate(group: SegmentRules, params: Bindings) -> str:
    parts = [
        rules_predicate(rule, params)
        if isinstance(rule, SegmentRules)
        else rule_predicate(rule, params)
        for rule in group.rules
    ]
    if group.logic == "not":
        return f"(NOT ({parts[0]}))"
    connector = " AND " if group.logic == "all" else " OR "
    return "(" + connector.join(f"({part})" for part in parts) + ")"


async def segment_predicate(
    conn: Connection,
    include_ids: list[UUID],
    exclude_ids: list[UUID] | None = None,
    *,
    offset: int = 0,
) -> tuple[str, list[Any]]:
    ids = list(dict.fromkeys([*include_ids, *(exclude_ids or [])]))
    rows = await conn.fetch(
        "SELECT id, rules FROM segments WHERE deleted_at IS NULL AND id = ANY($1::uuid[])",
        ids,
    )
    rules = {row["id"]: SegmentRules.model_validate(row["rules"]) for row in rows}
    if len(rules) != len(ids):
        raise AppError(404, "One or more segments do not exist")

    params = Bindings(offset)
    predicates = {
        segment_id: rules_predicate(definition, params)
        for segment_id, definition in rules.items()
    }
    included = (
        " OR ".join(predicates[segment_id] for segment_id in include_ids) or "FALSE"
    )
    excluded = (
        " OR ".join(predicates[segment_id] for segment_id in exclude_ids or [])
        or "FALSE"
    )
    return f"(({included}) AND NOT ({excluded}))", params.values


async def segment_customer_ids(conn: Connection, segment_ids: list[UUID]) -> list[UUID]:
    predicate, values = await segment_predicate(conn, segment_ids)
    records = await conn.fetch(
        f"SELECT c.id FROM customers c WHERE c.deleted_at IS NULL AND {predicate} ORDER BY c.id",
        *values,
    )
    return [record["id"] for record in records]


def customer_predicate(query: CustomerFilter, params: Bindings) -> str:
    clauses = ["c.deleted_at IS NULL"]
    if query.search is not None:
        search = params.bind(query.search, "text")
        clauses.append(
            "(strpos(lower(concat_ws(' ', c.first_name, c.last_name, c.email, c.phone)), "
            f"lower({search})) > 0 OR EXISTS (SELECT 1 FROM customer_tags ct "
            f"WHERE ct.customer_id = c.id AND strpos(ct.tag, lower({search})) > 0))"
        )
    if query.tag is not None:
        clauses.append(tag_expression(query.tag, params))
    if query.email is not None:
        clauses.append(f"lower(c.email) = {params.bind(query.email, 'text')}")
    if query.phone is not None:
        clauses.append(f"c.phone = {params.bind(query.phone, 'text')}")
    if query.consent_channel is not None:
        expression = consent_expression(query.consent_channel, params)
        consent = True if query.consent_granted is None else query.consent_granted
        clauses.append(f"{expression} = {params.bind(consent, 'bool')}")
    return " AND ".join(clauses)


def customer_order(query: CustomerFilter) -> str:
    direction = "ASC" if query.sort_direction == "asc" else "DESC"
    nulls = "" if query.sort_by in DATE_FIELDS else " NULLS LAST"
    return f"{SORT_COLUMNS[query.sort_by]} {direction}{nulls}, c.id {direction}"


async def customer_page(
    conn: Connection,
    predicate: str,
    values: list[Any],
    order: str,
    limit: int,
    offset: int,
) -> dict:
    total = await conn.fetchval(
        f"SELECT count(*) FROM customers c WHERE {predicate}", *values
    )
    limit_param, offset_param = len(values) + 1, len(values) + 2
    rows = await conn.fetch(
        f"SELECT {CUSTOMER_COLUMNS} FROM customers c WHERE {predicate} ORDER BY {order} "
        f"LIMIT ${limit_param} OFFSET ${offset_param}",
        *values,
        limit,
        offset,
    )
    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


async def require_customer(conn: Connection, customer_id: UUID, *, lock: bool = False):
    if lock:
        sql = "SELECT id FROM customers WHERE id = $1 AND deleted_at IS NULL FOR UPDATE"
        row = await conn.fetchrow(sql, customer_id)
    else:
        sql = f"SELECT {CUSTOMER_COLUMNS} FROM customers c WHERE c.id = $1 AND c.deleted_at IS NULL"
        row = await conn.fetchrow(sql, customer_id)
    if row is None:
        raise AppError(404, "Customer not found")
    return row
