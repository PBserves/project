import asyncio
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from src.audit import audit
from src.config import get_settings
from src.constants import AUTH_WINDOW_SECONDS, Role
from src.errors import AppError

ROLE_RANK = {Role.VIEWER: 0, Role.MARKETER: 1, Role.MANAGER: 2, Role.ADMIN: 3}
BEARER = HTTPBearer(auto_error=False)
API_KEY = APIKeyHeader(name="X-API-Key", auto_error=False)
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 3
SCRYPT_MAX_MEMORY = 64 * 1024 * 1024
PASSWORD_SLOTS = asyncio.Semaphore(2)
DUMMY_HASH = f"scrypt${'0' * 32}${'0' * 64}"
USER_COLUMNS = "id,email,role,is_active,created_at,updated_at"
KEY_COLUMNS = "id,name,key_prefix,role,created_at,expires_at,revoked_at"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128, repr=False)


class UserCreate(Input):
    email: EmailStr
    password: str = Field(min_length=12, max_length=128, repr=False)
    role: Role


class UserChange(Input):
    role: Role | None = None
    is_active: bool | None = None
    password: str | None = Field(
        default=None, min_length=12, max_length=128, repr=False
    )


class KeyCreate(Input):
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    role: Role = Role.VIEWER
    expires_in_days: int = Field(default=90, ge=1, le=365)


@dataclass(frozen=True, slots=True)
class Principal:
    id: UUID
    role: str
    method: str
    credential_hash: str


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def derive_password(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAX_MEMORY,
        dklen=32,
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${derive_password(password, salt).hex()}"


def verify_password(password: str, material: str) -> bool:
    scheme, salt, expected = material.split("$")
    return scheme == "scrypt" and hmac.compare_digest(
        derive_password(password, bytes.fromhex(salt)), bytes.fromhex(expected)
    )


async def password_work(function, *args):
    async with PASSWORD_SLOTS:
        return await asyncio.to_thread(function, *args)


async def throttle(request: Request, scope: str, limit: int) -> None:
    address = request.client.host if request.client else "unknown"
    bucket = digest(f"{scope}:{address}")
    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO auth_rate_windows (bucket, window_start, attempts)
            VALUES ($1, to_timestamp(floor(extract(epoch FROM clock_timestamp()) / $2::integer)
                                     * $2::integer), 1)
            ON CONFLICT (bucket, window_start)
            DO UPDATE SET attempts = auth_rate_windows.attempts + 1
            RETURNING attempts, greatest(1, ceil(extract(epoch FROM
                (window_start + make_interval(secs => $2::integer) - clock_timestamp()))))::int AS retry_after
            """,
            bucket,
            AUTH_WINDOW_SECONDS,
        )
    if row["attempts"] > limit:
        raise AppError(
            429,
            "Too many authentication requests",
            headers={"Retry-After": str(row["retry_after"])},
        )


async def auth_throttle(request: Request) -> None:
    await throttle(request, "auth", get_settings().auth_rate_limit)


async def authenticate(
    request: Request,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Security(BEARER)],
    api_key: Annotated[str | None, Security(API_KEY)],
) -> Principal:
    if (bearer is None) == (api_key is None):
        raise AppError(
            401,
            "Provide one bearer token or API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    credential = bearer.credentials if bearer else api_key
    if not credential or len(credential) > 256:
        raise AppError(
            401, "Invalid or expired credential", headers={"WWW-Authenticate": "Bearer"}
        )
    credential_hash = digest(credential)
    async with request.app.state.pool.acquire() as conn:
        if bearer:
            row = await conn.fetchrow(
                """
                SELECT u.id, u.role FROM auth_sessions AS s JOIN users AS u ON u.id = s.user_id
                WHERE s.token_hash = $1 AND s.revoked_at IS NULL AND s.expires_at > now() AND u.is_active
                """,
                credential_hash,
            )
        else:
            row = await conn.fetchrow(
                """
                SELECT u.id, u.role, k.role AS key_role
                FROM api_keys AS k JOIN users AS u ON u.id = k.user_id
                WHERE k.key_hash = $1 AND k.revoked_at IS NULL AND u.is_active
                  AND (k.expires_at IS NULL OR k.expires_at > now())
                """,
                credential_hash,
            )
    if row is None:
        raise AppError(
            401, "Invalid or expired credential", headers={"WWW-Authenticate": "Bearer"}
        )
    role = (
        row["role"]
        if bearer
        else min(row["role"], row["key_role"], key=ROLE_RANK.__getitem__)
    )
    principal = Principal(
        row["id"], role, "session" if bearer else "api_key", credential_hash
    )
    request.state.actor_id = principal.id
    return principal


def require(*roles: str):
    async def authorized(
        principal: Annotated[Principal, Depends(authenticate)],
    ) -> Principal:
        if roles and principal.role not in roles:
            raise AppError(403, "Insufficient permissions")
        return principal

    return authorized


def require_session(principal: Principal) -> None:
    if principal.method != "session":
        raise AppError(403, "This action requires a user session")


router = APIRouter(
    prefix="/auth", tags=["authentication"], dependencies=[Depends(auth_throttle)]
)
admin_router = APIRouter(prefix="/admin", tags=["administration"])
Current = Annotated[Principal, Depends(require())]
Admin = Annotated[Principal, Depends(require(Role.ADMIN))]


@router.post("/login")
async def login(data: Login, request: Request):
    settings = get_settings()
    await throttle(request, "login", settings.login_rate_limit)
    email = data.email.casefold()
    await throttle(request, f"account:{email}", settings.login_rate_limit)
    async with request.app.state.pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT id, password_hash, is_active FROM users WHERE email = $1", email
        )
    password_valid = await password_work(
        verify_password, data.password, user["password_hash"] if user else DUMMY_HASH
    )
    if not password_valid or not user or not user["is_active"]:
        async with request.app.state.pool.acquire() as conn:
            await audit(conn, user["id"] if user else None, "auth.login_failed", "auth")
        raise AppError(401, "Invalid login credentials")
    token = "sess_" + secrets.token_urlsafe(32)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        current = await conn.fetchrow(
            "SELECT password_hash,is_active FROM users WHERE id=$1 FOR SHARE",
            user["id"],
        )
        if (
            not current["is_active"]
            or current["password_hash"] != user["password_hash"]
        ):
            raise AppError(401, "Invalid login credentials")
        expires_at = await conn.fetchval(
            """
            INSERT INTO auth_sessions (token_hash, user_id, expires_at)
            VALUES ($1, $2, now() + make_interval(hours => $3)) RETURNING expires_at
            """,
            digest(token),
            user["id"],
            settings.session_hours,
        )
        await audit(conn, user["id"], "auth.login", user["id"])
    request.state.actor_id = user["id"]
    return {"access_token": token, "token_type": "bearer", "expires_at": expires_at}


@router.post("/logout", status_code=204)
async def logout(request: Request, principal: Current):
    require_session(principal)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "UPDATE auth_sessions SET revoked_at = now() WHERE token_hash = $1",
            principal.credential_hash,
        )
        await audit(conn, principal.id, "auth.logout", principal.id)


@router.get("/me")
async def me(request: Request, principal: Current):
    async with request.app.state.pool.acquire() as conn:
        user = await conn.fetchrow(
            f"SELECT {USER_COLUMNS} FROM users WHERE id = $1", principal.id
        )
    return {**dict(user), "role": principal.role}


@router.post("/api-keys", status_code=201)
async def create_key(data: KeyCreate, request: Request, principal: Current):
    require_session(principal)
    if ROLE_RANK[data.role] > ROLE_RANK[principal.role]:
        raise AppError(403, "The API key role exceeds the account role")
    secret = "mkt_" + secrets.token_urlsafe(32)
    expires = datetime.now(UTC) + timedelta(days=data.expires_in_days)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            f"""
            INSERT INTO api_keys (user_id, name, key_prefix, key_hash, role, expires_at)
            VALUES ($1, $2, $3, $4, $5, $6) RETURNING {KEY_COLUMNS}
            """,
            principal.id,
            data.name,
            secret[:12],
            digest(secret),
            data.role,
            expires,
        )
        await audit(
            conn, principal.id, "api_key.created", row["id"], {"role": data.role}
        )
    return {**dict(row), "key": secret}


@router.get("/api-keys")
async def list_keys(
    request: Request,
    principal: Current,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    require_session(principal)
    async with request.app.state.pool.acquire() as conn:
        return [
            dict(row)
            for row in await conn.fetch(
                f"SELECT {KEY_COLUMNS} FROM api_keys WHERE user_id = $1 ORDER BY created_at DESC,id DESC LIMIT $2 OFFSET $3",
                principal.id,
                limit,
                offset,
            )
        ]


@router.delete("/api-keys/{key_id}", status_code=204)
async def revoke_key(key_id: UUID, request: Request, principal: Current):
    require_session(principal)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        changed = await conn.fetchval(
            """
            UPDATE api_keys SET revoked_at = now()
            WHERE id = $1 AND (user_id = $2 OR $3) AND revoked_at IS NULL RETURNING id
            """,
            key_id,
            principal.id,
            principal.role == Role.ADMIN,
        )
        if not changed:
            raise AppError(404, "Active API key not found")
        await audit(conn, principal.id, "api_key.revoked", key_id)


@admin_router.get("/users")
async def users(
    request: Request,
    principal: Admin,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    async with request.app.state.pool.acquire() as conn:
        return [
            dict(row)
            for row in await conn.fetch(
                f"SELECT {USER_COLUMNS} FROM users ORDER BY created_at DESC,id DESC LIMIT $1 OFFSET $2",
                limit,
                offset,
            )
        ]


@admin_router.post("/users", status_code=201)
async def create_user(data: UserCreate, request: Request, principal: Admin):
    require_session(principal)
    hashed_password = await password_work(hash_password, data.password)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            f"""
            INSERT INTO users (email,password_hash,role) VALUES ($1,$2,$3)
            ON CONFLICT (email) DO NOTHING RETURNING {USER_COLUMNS}
            """,
            data.email.casefold(),
            hashed_password,
            data.role,
        )
        if not row:
            raise AppError(409, "A user already has that email")
        await audit(conn, principal.id, "user.created", row["id"], {"role": data.role})
    return dict(row)


@admin_router.patch("/users/{user_id}")
async def change_user(
    user_id: UUID, data: UserChange, request: Request, principal: Admin
):
    require_session(principal)
    values = data.model_dump(exclude_none=True)
    if not values:
        raise AppError(422, "Provide a role, active status, or password")
    password = values.pop("password", None)
    hashed_password = await password_work(hash_password, password) if password else None
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(247516003)")
        current = await conn.fetchrow(
            "SELECT role,is_active FROM users WHERE id = $1 FOR UPDATE", user_id
        )
        if not current:
            raise AppError(404, "User not found")
        role = data.role or current["role"]
        active = current["is_active"] if data.is_active is None else data.is_active
        removing_admin = (
            current["role"] == Role.ADMIN
            and current["is_active"]
            and (role != Role.ADMIN or not active)
        )
        if removing_admin and not await conn.fetchval(
            "SELECT EXISTS (SELECT FROM users WHERE role = 'admin' AND is_active AND id <> $1)",
            user_id,
        ):
            raise AppError(409, "At least one active admin is required")
        row = await conn.fetchrow(
            f"""
            UPDATE users SET role = $2, is_active = $3, password_hash = COALESCE($4, password_hash),
                             updated_at = now() WHERE id = $1 RETURNING {USER_COLUMNS}
            """,
            user_id,
            role,
            active,
            hashed_password,
        )
        if not active or hashed_password:
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at = now() WHERE user_id = $1 AND revoked_at IS NULL",
                user_id,
            )
        if not active:
            await conn.execute(
                "UPDATE api_keys SET revoked_at = now() WHERE user_id = $1 AND revoked_at IS NULL",
                user_id,
            )
        await audit(
            conn,
            principal.id,
            "user.updated",
            user_id,
            {**values, "password_changed": bool(hashed_password)},
        )
    return dict(row)


@admin_router.get("/audit")
async def list_audit(
    request: Request,
    principal: Admin,
    before_id: int | None = Query(None, gt=0),
    limit: int = Query(50, ge=1, le=200),
):
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM audit_entries WHERE ($1::bigint IS NULL OR id < $1) ORDER BY id DESC LIMIT $2",
            before_id,
            limit,
        )
    return [dict(row) for row in rows]
