from __future__ import annotations

from datetime import datetime
from math import isfinite
from re import fullmatch
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from src.constants import Channel, JobStatus

CHANNELS = tuple(channel.value for channel in Channel)
Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)
]
Description = Annotated[str, StringConstraints(max_length=2000)]
Tag = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_lower=True, min_length=1, max_length=80
    ),
]
CustomKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,79}$")]
CustomAttributes = Annotated[dict[CustomKey, JsonValue], Field(max_length=50)]
SortField = Literal[
    "created_at", "updated_at", "first_name", "last_name", "email", "phone"
]
Operator = Literal[
    "eq", "ne", "contains", "starts_with", "in", "gt", "gte", "lt", "lte", "exists"
]

TEXT_FIELDS = {"email", "phone", "first_name", "last_name"}
DATE_FIELDS = {"created_at", "updated_at"}
TEXT_OPERATORS = {"eq", "ne", "contains", "starts_with", "in", "exists"}
ORDER_OPERATORS = {"eq", "ne", "gt", "gte", "lt", "lte"}
DATE_ADAPTER = TypeAdapter(AwareDatetime)


def normalize_email(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    email = value.strip().lower()
    if len(email) > 254 or not fullmatch(
        r"[A-Za-z0-9!#$%&'*+/=?^_{}|~.-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
        email,
    ):
        raise ValueError("Email must be a valid address such as customer@example.test")
    local, domain = email.split("@")
    if (
        len(local) > 64
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or any(
            len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in domain.split(".")
        )
    ):
        raise ValueError("Email must be a valid address such as customer@example.test")
    return email


def normalize_phone(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    phone = value.strip()
    if not fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        raise ValueError("Phone must be in E.164 format")
    return phone


def validate_json(value: JsonValue) -> None:
    # PostgreSQL text and JSONB reject null characters, unpaired surrogates and non-finite numbers.
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 15:
            raise ValueError("JSON values can be nested up to 15 levels")
        if isinstance(item, str):
            if "\x00" in item:
                raise ValueError("Text cannot contain null characters")
            try:
                item.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("Text must be valid UTF-8") from exc
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
            stack.extend((key, depth + 1) for key in item)
        elif isinstance(item, float) and not isfinite(item):
            raise ValueError("JSON numbers must be finite")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @model_validator(mode="after")
    def valid_database_values(self) -> Self:
        validate_json(self.model_dump())
        return self


class CustomerFields(Input):
    email: str | None = None
    phone: str | None = None
    first_name: Name | None = None
    last_name: Name | None = None
    tags: Annotated[list[Tag], Field(max_length=50)] = Field(default_factory=list)
    custom_attributes: CustomAttributes = Field(default_factory=dict)

    _normalize_email = field_validator("email")(normalize_email)
    _normalize_phone = field_validator("phone")(normalize_phone)

    @field_validator("tags")
    @classmethod
    def distinct_tags(cls, tags: list[str]) -> list[str]:
        return sorted(set(tags))


class CustomerCreate(CustomerFields):
    consents: dict[Channel, bool] = Field(default_factory=dict)


class CustomerUpdate(CustomerFields):
    @model_validator(mode="after")
    def nonempty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        return self


class Customer(BaseModel):
    id: UUID
    email: str | None
    phone: str | None
    first_name: str | None
    last_name: str | None
    tags: list[str]
    custom_attributes: dict[str, JsonValue]
    created_at: datetime
    updated_at: datetime


class Paging(Input):
    limit: Annotated[int, Field(ge=1, le=100)] = 25
    offset: Annotated[int, Field(ge=0, le=2_147_483_647)] = 0


class CustomerFilter(Input):
    search: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
        ]
        | None
    ) = None
    tag: Tag | None = None
    email: str | None = None
    phone: str | None = None
    consent_channel: Channel | None = None
    consent_granted: bool | None = None
    sort_by: SortField = "created_at"
    sort_direction: Literal["asc", "desc"] = "desc"

    _normalize_email = field_validator("email")(normalize_email)
    _normalize_phone = field_validator("phone")(normalize_phone)

    @model_validator(mode="after")
    def valid_consent_filter(self) -> Self:
        if self.consent_channel is None and self.consent_granted is not None:
            raise ValueError(
                "Consent channel is required when filtering by consent status"
            )
        return self


class CustomerQuery(CustomerFilter, Paging):
    pass


class CustomerPage(BaseModel):
    items: list[Customer]
    total: int
    limit: int
    offset: int


class ConsentUpdate(Input):
    granted: bool


class Consent(BaseModel):
    channel: Channel
    granted: bool
    updated_at: datetime | None


class SegmentRule(Input):
    field: Annotated[str, StringConstraints(min_length=1, max_length=87)]
    op: Operator
    value: JsonValue = None

    @model_validator(mode="after")
    def valid_rule(self) -> Self:
        field, op, value = self.field, self.op, self.value
        if "value" not in self.model_fields_set:
            raise ValueError("Filter rules require a value")
        if op == "exists" and type(value) is not bool:
            raise ValueError("The exists operator requires a boolean")
        if field in TEXT_FIELDS:
            if op not in TEXT_OPERATORS:
                raise ValueError(f"Operator {op} is unsupported for {field}")
            if op == "in" and not (
                isinstance(value, list)
                and 1 <= len(value) <= 50
                and all(isinstance(x, str) for x in value)
            ):
                raise ValueError("The in operator requires a list of 1 to 50 strings")
            if op in {"contains", "starts_with"} and not isinstance(value, str):
                raise ValueError("This operator requires a string")
            if op in {"eq", "ne"} and value is not None and not isinstance(value, str):
                raise ValueError("This operator requires a string or null")
        elif field in DATE_FIELDS:
            if op not in ORDER_OPERATORS or not isinstance(value, str):
                raise ValueError(
                    "Date rules require a comparison against an ISO-8601 timestamp"
                )
            try:
                DATE_ADAPTER.validate_python(value)
            except ValidationError as exc:
                raise ValueError("Date values require an explicit timezone") from exc
        elif field == "tag":
            if (
                op not in {"eq", "ne"}
                or not isinstance(value, str)
                or not 1 <= len(value.strip()) <= 80
            ):
                raise ValueError("Tag rules require eq or ne with a tag name")
        elif field in {f"consent.{channel}" for channel in CHANNELS}:
            if op not in {"eq", "ne"} or type(value) is not bool:
                raise ValueError("Consent rules require eq or ne with a boolean")
        elif field.startswith("custom.") and fullmatch(
            r"[A-Za-z_][A-Za-z0-9_-]{0,79}", field[7:]
        ):
            if op in {"gt", "gte", "lt", "lte"} and type(value) not in {int, float}:
                raise ValueError(
                    "Ordered custom attribute comparisons require a number"
                )
            if op in {"contains", "starts_with"} and not isinstance(value, str):
                raise ValueError("Text custom attribute comparisons require a string")
            if op == "in" and not (isinstance(value, list) and 1 <= len(value) <= 50):
                raise ValueError("The in operator requires a list of 1 to 50 values")
        else:
            raise ValueError("Unknown segment rule field")
        return self


class SegmentRules(Input):
    logic: Literal["all", "any", "not"] = "all"
    rules: Annotated[
        list[SegmentRule | SegmentRules], Field(min_length=1, max_length=50)
    ]

    @model_validator(mode="after")
    def bounded_rules(self) -> Self:
        stack = [(self, 1)]
        count = 0
        while stack:
            group, depth = stack.pop()
            if depth > 5:
                raise ValueError("Segment groups can be nested up to five levels")
            if group.logic == "not" and len(group.rules) != 1:
                raise ValueError("A not group must contain exactly one rule")
            count += len(group.rules)
            if count > 50:
                raise ValueError("A segment definition can contain up to 50 rules")
            stack.extend(
                (rule, depth + 1)
                for rule in group.rules
                if isinstance(rule, SegmentRules)
            )
        return self


class SegmentCreate(Input):
    name: Name
    description: Description | None = None
    rules: SegmentRules


class SegmentUpdate(Input):
    name: Name | None = None
    description: Description | None = None
    rules: SegmentRules | None = None

    @model_validator(mode="after")
    def valid_patch(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for field in ("name", "rules"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class Segment(BaseModel):
    id: UUID
    name: str
    description: str | None
    rules: SegmentRules
    member_count: int
    created_at: datetime
    updated_at: datetime


class SegmentPage(BaseModel):
    items: list[Segment]
    total: int
    limit: int
    offset: int


class TemplateContent(Input):
    subject: Annotated[str, StringConstraints(max_length=500)] | None = None
    body: Annotated[str, StringConstraints(min_length=1, max_length=65536)]


class TemplateCreate(TemplateContent):
    name: Name
    channel: Channel


class TemplateUpdate(Input):
    name: Name


class TemplateVersion(BaseModel):
    template_id: UUID
    version: int
    subject: str | None
    body: str
    variables: list[str]
    created_at: datetime
    created_by: UUID
    channel: Channel


class Template(BaseModel):
    id: UUID
    name: str
    channel: Channel
    created_at: datetime
    updated_at: datetime
    latest_version: TemplateVersion


class TemplatePage(BaseModel):
    items: list[Template]
    total: int
    limit: int
    offset: int


class TemplateVersionPage(BaseModel):
    items: list[TemplateVersion]
    total: int
    limit: int
    offset: int


class TemplatePreview(Input):
    customer_id: UUID
    version: Annotated[int, Field(ge=1, le=2_147_483_647)] | None = None


class RenderedTemplate(BaseModel):
    template_id: UUID
    version: int
    customer_id: UUID
    subject: str | None
    body: str


class CustomerImport(BaseModel):
    id: UUID
    job_id: UUID
    requested_by: UUID
    filename: str
    status: JobStatus
    total_rows: int
    imported_rows: int
    rejected_rows: int
    has_errors: bool
    created_at: datetime
    completed_at: datetime | None


class CustomerImportPage(BaseModel):
    items: list[CustomerImport]
    total: int
    limit: int
    offset: int
