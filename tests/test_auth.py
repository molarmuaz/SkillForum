"""Synthetic credentials and a test-only dependency harness."""

import base64
import hmac
import re
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError

from skillforum import auth, db
from skillforum.schemas import (
    AuthError, ForbiddenError, KeyCreate, NotFoundError, Role, SkillForumError, VoteRequest,
)


@pytest.fixture
def conn(settings):
    with closing(db.connect(settings.db_path)) as connection:
        db.init_db(connection)
        yield connection


def _issue(conn, settings, role=Role.agent, days=None):
    return auth.create_key(
        conn, settings, KeyCreate(caller_id="demo", role=role, expires_days=days)
    )


def _require(condition):
    # Assertion introspection must never print the credential or a digest.
    if not condition:
        pytest.fail("Credential contract failed", pytrace=False)


@pytest.mark.parametrize("namespace", ["skf", "demo_2"])
def test_split_key_storage_and_one_time_return(conn, settings, namespace):
    cfg = replace(settings, policy=settings.policy.model_copy(update={"key_namespace": namespace}))
    first = _issue(conn, cfg)
    second = _issue(conn, cfg)
    _require(first.id != second.id)
    _require(re.fullmatch(rf"{namespace}\.v1\.[0-9a-f]{{32}}\.[A-Z2-7]{{52}}====", first.token))
    secret = first.token.split(".")[3]
    _require(len(base64.b32decode(secret)) == 32)
    _require(secret != second.token.split(".")[3])
    row = dict(conn.execute("SELECT * FROM api_keys WHERE id=?", (first.id,)).fetchone())
    _require(secret not in str(row) and secret not in repr(first))
    expected = hmac.digest(cfg.pepper.encode(), secret.encode(), "sha256").hex()
    _require(row["key_hash"] == expected)
    assert first.key_prefix == first.id[:8]
    assert first.expires_at is None
    listed = auth.list_keys(conn)
    assert {item.id for item in listed} == {first.id, second.id}
    for view in listed:
        _require("token" not in view.model_dump() and "key_hash" not in view.model_dump())
        _require(expected not in view.model_dump_json() and secret not in view.model_dump_json())
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        with patch.object(auth.hmac, "compare_digest", wraps=hmac.compare_digest) as compare:
            caller = auth.verify_key(conn, cfg, first.token)
            _require(compare.call_count == 1)
    finally:
        conn.set_trace_callback(None)
    assert caller == auth.Caller(first.id, "demo", Role.agent)
    _require(len(statements) == 1 and "WHERE id=" in statements[0] and secret not in statements[0])


def test_invalid_keys_have_uniform_safe_errors(conn, settings):
    key = _issue(conn, settings)
    other = _issue(conn, settings)
    prefix, secret = key.token.rsplit(".", 1)
    different_pepper = replace(settings, pepper="cd" * 32)
    for cfg, token in [
        (settings, ""), (settings, "malformed"), (settings, key.token + ".extra"),
        (settings, key.token.replace("skf.", "other.")),
        (settings, key.token.replace(".v1.", ".v2.")),
        (settings, key.token.replace(key.id, "z" * 32)),
        (settings, key.token.replace(key.id, "0" * 32)),
        (settings, prefix + ".invalid"), (settings, prefix + "." + other.token.split(".")[3]),
        (settings, key.token[:-1] + "é"), (different_pepper, key.token),
    ]:
        with pytest.raises(AuthError) as error:
            auth.verify_key(conn, cfg, token)
        _require(error.value.status_code == 401 and str(error.value) == "Missing or invalid API key")
        _require(secret not in repr(error.value))
    assert all(item.last_used_at is None for item in auth.list_keys(conn))


def test_expiry_boundary_and_non_expiring_key(conn, settings, monkeypatch):
    monkeypatch.setattr(auth, "utc_now", lambda: "2026-01-01T00:00:00.000000Z")
    temporary = _issue(conn, settings, days=2)
    permanent = _issue(conn, settings)
    assert datetime.fromisoformat(temporary.expires_at) - datetime.fromisoformat(
        temporary.created_at
    ) == timedelta(days=2)
    auth.verify_key(conn, settings, temporary.token)
    for now in (temporary.expires_at, "2026-02-01T00:00:00.000000Z"):
        monkeypatch.setattr(auth, "utc_now", lambda: now)
        with pytest.raises(AuthError):
            auth.verify_key(conn, settings, temporary.token)
        auth.verify_key(conn, settings, permanent.token)


def test_revocation_immediate_idempotent_and_key_scoped(conn, settings):
    first, second = _issue(conn, settings), _issue(conn, settings)
    auth.revoke_key(conn, first.id)
    before = auth.list_keys(conn)
    assert next(item for item in before if item.id == first.id).revoked_at is not None
    auth.revoke_key(conn, first.id)
    assert auth.list_keys(conn) == before
    with closing(db.connect(settings.db_path)) as other:
        with pytest.raises(AuthError):
            auth.verify_key(other, settings, first.token)
        auth.verify_key(other, settings, second.token)
    with pytest.raises(NotFoundError):
        auth.revoke_key(conn, "absent")


@pytest.fixture
def client(settings):
    app = FastAPI()
    app.state.settings = settings

    @app.exception_handler(SkillForumError)
    async def handle_error(request, exc):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    @app.get("/identity")
    def identity(caller=Depends(auth.current_caller)):
        return {"caller_id": caller.caller_id, "role": caller.role}

    for role, dependency in (
        ("agent", auth.require_agent), ("test_runner", auth.require_test_runner),
        ("admin", auth.require_admin), ("writer", auth.require_roles(Role.agent, Role.admin)),
    ):
        app.add_api_route(
            f"/{role}", identity, methods=["GET"], dependencies=[Depends(dependency)]
        )

    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize("role", list(Role))
def test_verified_identity_roles_and_background_updates(conn, settings, client, role):
    key = _issue(conn, settings, role)
    headers = {"Authorization": f"Bearer {key.token}", "X-Caller-Id": "other", "X-Role": "admin"}
    response = client.get("/identity?caller_id=other&role=admin", headers=headers)
    assert response.status_code == 200
    _require(response.json() == {"caller_id": "demo", "role": role.value})
    used = auth.list_keys(conn)[0].last_used_at
    assert used is not None and used >= key.created_at
    auth._record_usage(settings.db_path, key.id, "2000-01-01T00:00:00.000000Z")
    assert auth.list_keys(conn)[0].last_used_at == used
    for required in Role:
        result = client.get(f"/{required.value}", headers=headers)
        assert result.status_code == (200 if required == role else 403)
    writer = client.get("/writer", headers=headers)
    assert writer.status_code == (403 if role == Role.test_runner else 200)
    auth.revoke_key(conn, key.id)
    assert client.get("/identity", headers=headers).status_code == 401


def test_authentication_required_and_failures_do_not_record_usage(conn, settings, client):
    key = _issue(conn, settings)
    bearer = ("Authorization", f"Bearer {key.token}")
    for headers in ([], [("Authorization", f"Basic {key.token}")], [bearer, bearer],
                    [("Authorization", "Bearer incorrect")]):
        result = client.get("/identity", headers=headers)
        _require(result.status_code == 401 and key.token not in result.text)
    assert auth.list_keys(conn)[0].last_used_at is None


@pytest.mark.parametrize("field", ["caller_id", "role"])
def test_vote_request_forbids_client_identity(field):
    with pytest.raises(ValidationError):
        VoteRequest.model_validate({
            "search_id": "search", "outcome": "worked", "verifier_source": "user", field: "admin",
        })


def test_author_and_admin_edit_permission():
    author = auth.Caller("id", "demo", Role.agent)
    auth.check_edit_permission(author, "demo")
    auth.check_edit_permission(replace(author, role=Role.admin), "other")
    with pytest.raises(ForbiddenError):
        auth.check_edit_permission(author, "other")
