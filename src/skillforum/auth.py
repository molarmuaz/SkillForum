"""API key lifecycle and FastAPI dependencies. Set app.state.settings at startup."""

from __future__ import annotations

import base64
import hmac
import re
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import BackgroundTasks, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from skillforum import db
from skillforum.config import Settings
from skillforum.schemas import (
    AuthError, ForbiddenError, KeyCreate, KeyCreated, KeyView, NotFoundError, Role, utc_now,
)

_bearer = HTTPBearer(auto_error=False)
_INVALID = "Missing or invalid API key"


@dataclass(frozen=True)
class Caller:
    """Identity from a verified key. No credential material leaves verification."""

    key_id: str
    caller_id: str
    role: Role


def _digest(settings: Settings, secret: str) -> str:
    return hmac.new(
        settings.pepper.encode("utf-8"), secret.encode("ascii"), "sha256"
    ).hexdigest()


def create_key(conn: sqlite3.Connection, settings: Settings, request: KeyCreate) -> KeyCreated:
    """Issue a key for the admin service or CLI. Only this return value has the token."""
    key_id = secrets.token_hex(16)
    secret = base64.b32encode(secrets.token_bytes(32)).decode("ascii")
    created_at = utc_now()
    expires_at = None
    if request.expires_days is not None:
        expiry = datetime.fromisoformat(created_at) + timedelta(days=request.expires_days)
        expires_at = expiry.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    # The display prefix identifies the key without revealing any secret bytes.
    conn.execute(
        """INSERT INTO api_keys(id, key_prefix, key_hash, caller_id, role, created_at, expires_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (key_id, key_id[:8], _digest(settings, secret), request.caller_id,
         request.role.value, created_at, expires_at),
    )
    return KeyCreated(
        id=key_id, key_prefix=key_id[:8], caller_id=request.caller_id, role=request.role,
        created_at=created_at, expires_at=expires_at,
        token=f"{settings.policy.key_namespace}.v1.{key_id}.{secret}",
    )


def list_keys(conn: sqlite3.Connection) -> list[KeyView]:
    rows = conn.execute(
        """SELECT id, key_prefix, caller_id, role, created_at, expires_at, revoked_at, last_used_at
           FROM api_keys ORDER BY created_at DESC, id"""
    )
    return [KeyView(**dict(row)) for row in rows]


def revoke_key(conn: sqlite3.Connection, key_id: str) -> None:
    """Repeat revocations preserve the first timestamp."""
    result = conn.execute(
        "UPDATE api_keys SET revoked_at=coalesce(revoked_at, ?) WHERE id=?", (utc_now(), key_id)
    )
    if not result.rowcount:
        raise NotFoundError("API key not found")


def verify_key(conn: sqlite3.Connection, settings: Settings, token: str) -> Caller:
    """Verify the credential part of the Bearer header with a single primary-key lookup."""
    parts = token.split(".", 3)
    if len(parts) != 4 or parts[0] != settings.policy.key_namespace or parts[1] != "v1":
        raise AuthError(_INVALID)
    key_id, secret = parts[2:]
    if not re.fullmatch(r"[0-9a-f]{32}", key_id) or not re.fullmatch(r"[A-Z2-7]{52}====", secret):
        raise AuthError(_INVALID)
    row = conn.execute(
        "SELECT caller_id, role, key_hash, revoked_at, expires_at FROM api_keys WHERE id=?",
        (key_id,),
    ).fetchone()
    if row is None or row["revoked_at"] is not None:
        raise AuthError(_INVALID)
    if row["expires_at"] is not None:
        try:
            expired = datetime.fromisoformat(row["expires_at"]) <= datetime.fromisoformat(utc_now())
        except (ValueError, TypeError):
            raise AuthError(_INVALID) from None
        if expired:
            raise AuthError(_INVALID)
    if not hmac.compare_digest(_digest(settings, secret), row["key_hash"]):
        raise AuthError(_INVALID)
    return Caller(key_id, row["caller_id"], Role(row["role"]))


def _record_usage(path: Path, key_id: str, used_at: str) -> None:
    # A background worker may run on another thread and finish out of order.
    with closing(db.connect(path)) as conn:
        conn.execute(
            """UPDATE api_keys SET last_used_at=? WHERE id=?
               AND (last_used_at IS NULL OR last_used_at < ?)""",
            (used_at, key_id, used_at),
        )


def current_caller(
    request: Request,
    background_tasks: BackgroundTasks,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Caller:
    if credentials is None or len(request.headers.getlist("authorization")) != 1:
        raise AuthError(_INVALID)
    settings: Settings = request.app.state.settings
    with closing(db.connect(settings.db_path)) as conn:
        caller = verify_key(conn, settings, credentials.credentials)
    background_tasks.add_task(_record_usage, settings.db_path, caller.key_id, utc_now())
    return caller


def require_roles(*roles: Role) -> Callable[[Caller], Caller]:
    """FastAPI dependency factory. Roles are explicit, with no implicit admin override."""
    def dependency(caller: Annotated[Caller, Depends(current_caller)]) -> Caller:
        if caller.role not in roles:
            raise ForbiddenError("Role not permitted")
        return caller

    return dependency


require_agent = require_roles(Role.agent)
require_test_runner = require_roles(Role.test_runner)
require_admin = require_roles(Role.admin)


def check_edit_permission(caller: Caller, author_caller_id: str) -> None:
    if caller.role != Role.admin and caller.caller_id != author_caller_id:
        raise ForbiddenError("Only the author or an admin may edit this skill")
