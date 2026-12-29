"""End-to-end requests with temporary databases and synthetic inputs only."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from skillforum import cli, db
from skillforum.server import create_app

_SKILL = {
    "title": "Block casual leave on calendar", "keywords": ["PTO", "time off"],
    "steps": "Call create_event for <DATE>.", "description": "Reserve a day.",
    "services": ["calendar"],
}
_SEARCH = {"problem_statement": "schedule PTO"}
_NOTE = {"note_type": "prerequisite", "note_text": "Requires calendar write scope."}


def _safe(condition):
    if not condition:
        pytest.fail("Unexpected credential handling", pytrace=False)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.fixture
def admin(settings, capsys):
    assert cli.main(["create-key", "--caller-id", "operator", "--role", "admin"]) == 0
    issued = json.loads(capsys.readouterr().out)
    return {"Authorization": "Bearer " + issued["token"]}


def _create_key(client, admin, name, role="agent"):
    response = client.post("/admin/keys", headers=admin, json={"caller_id": name, "role": role})
    _safe(response.status_code == 201 and response.headers["cache-control"] == "no-store")
    return {"Authorization": "Bearer " + response.json()["token"]}


@pytest.fixture
def author(client, admin):
    return _create_key(client, admin, "author")


@pytest.fixture
def reader(client, admin):
    return _create_key(client, admin, "reader")


def _submit(client, headers, **changes):
    result = client.post("/skills", headers=headers, json=_SKILL | changes)
    assert result.status_code == 201
    return result.json()


def _search(client, headers, **changes):
    result = client.post("/search", headers=headers, json=_SEARCH | changes)
    assert result.status_code == 200
    return result.json()


def _vote(search, outcome="worked", verifier="user"):
    return {"search_id": search["search_id"], "outcome": outcome, "verifier_source": verifier}


def test_health_and_authentication(client, settings):
    assert client.app.state.settings is settings
    response = client.get("/health")
    assert response.status_code == 200 and response.json() == {"status": "ok", "db": "ok"}
    for path, method in (
        ("/search", "POST"), ("/skills", "POST"), ("/skills/x", "GET"), ("/skills/x", "PATCH"),
        ("/skills/x/notes", "POST"), ("/skills/x/votes", "POST"),
        ("/admin/skills/x/hide", "POST"), ("/admin/skills/x", "DELETE"),
        ("/admin/keys", "POST"), ("/admin/keys", "GET"), ("/admin/keys/x/revoke", "POST"),
    ):
        response = client.request(method, path)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"


def test_health_checks_database_and_hides_internal_failures(client, monkeypatch):
    def unavailable(path):
        raise sqlite3.OperationalError("Synthetic internal diagnostic")

    monkeypatch.setattr(db, "connect", unavailable)
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}


def test_full_versioned_workflow(client, admin, author, reader, settings):
    first = _submit(client, author)
    assert first["side_effect_level"] == "non_idempotent"
    assert first["version"] == 1 and first["trust_score"] == 0.5
    assert "author_caller_id" not in first
    path = "/skills/" + first["id"]
    search = _search(client, reader)
    hit, = search["results"]
    assert hit["id"] == first["id"] and "author_caller_id" not in hit
    assert hit["score_breakdown"]["norm_bm25"] == 1
    assert client.post(path + "/votes", headers=reader, json=_vote(search)).status_code == 201
    for kind in ("prerequisite", "failure_hint"):
        note = client.post(path + "/notes", headers=reader, json=_NOTE | {"note_type": kind})
        assert note.status_code == 201
    view = client.get(path, headers=reader).json()
    assert "author_caller_id" not in view
    assert view["trust_score"] == 0.6 and view["recent_outcomes"]["worked"] == 1
    assert len(view["notes"]) == 2
    assert len(_search(client, reader)["results"][0]["notes"]) == 2
    fix = {"title": "Update calendar"}
    assert client.patch(path, json=fix, headers=reader).status_code == 403
    updated = client.patch(path, json=fix, headers=author).json()
    assert updated["id"] == first["id"] and updated["trust_score"] == 0.6
    assert updated["content_hash"] == first["content_hash"]
    late = _search(client, reader)
    revised = client.patch(path, headers=admin, json={"steps": "Call book_day."}).json()
    assert revised["version"] == 2 and revised["family_id"] == first["id"]
    assert revised["id"] != first["id"] and revised["content_hash"] != first["content_hash"]
    assert revised["trust_score"] == 0.5
    assert [n["note_type"] for n in revised["notes"]] == ["prerequisite"]
    assert client.patch(path, headers=author, json=fix).status_code == 409
    latest_path = "/skills/" + revised["id"]
    assert client.post(latest_path + "/votes", headers=reader, json=_vote(late)).status_code == 403
    assert client.post(path + "/votes", headers=reader, json=_vote(late)).status_code == 201
    assert client.get(latest_path, headers=reader).json()["recent_outcomes"]["worked"] == 0
    assert _search(client, reader)["results"][0]["id"] == revised["id"]
    with closing(db.connect(settings.db_path)) as conn:
        rows = conn.execute("SELECT skill_id,skill_version,caller_id FROM votes").fetchall()
        assert [tuple(row) for row in rows] == [(first["id"], 1, "reader")] * 2


def test_child_match_attribution_and_admin_visibility(client, admin, reader, author):
    parent = _submit(client, author)
    child = _submit(client, author, title="Billing variant", parent_skill_id=parent["id"])
    search = _search(client, reader, problem_statement="billing")
    hit, = search["results"]
    assert hit["id"] == parent["id"] and hit["matched_via"] == "child"
    assert hit["matched_child"]["id"] == child["id"]
    assert hit["children"] == [hit["matched_child"]]
    child_path = "/skills/" + child["id"]
    assert client.post(child_path + "/votes", json=_vote(search), headers=reader).status_code == 201
    assert client.get(child_path, headers=reader).json()["trust_score"] == 0.6
    path = "/skills/" + parent["id"]
    control = "/admin" + path
    assert client.delete(control, headers=admin).status_code == 409
    assert client.post(control + "/hide", headers=admin, json={"hidden": True}).status_code == 204
    assert _search(client, reader)["results"] == []
    for route in (path, child_path):
        assert client.get(route, headers=admin).status_code == 404
        assert client.patch(route, headers=author, json={"title": "New"}).status_code == 404
        assert client.post(route + "/notes", headers=reader, json=_NOTE).status_code == 404
    assert client.post(control + "/hide", headers=admin, json={"hidden": False}).status_code == 204
    assert _search(client, reader)["results"][0]["id"] == parent["id"]
    assert client.delete("/admin" + child_path, headers=admin).status_code == 204
    assert client.delete(control, headers=admin).status_code == 204
    assert client.get(path, headers=reader).status_code == 404
    assert not _search(client, reader)["results"]


def test_verified_votes_and_neutrality(client, admin, reader, author):
    runner = _create_key(client, admin, "runner", "test_runner")
    path = "/skills/" + _submit(client, author)["id"]
    votes = path + "/votes"
    search = _search(client, reader)
    assert client.post(votes, headers=reader, json=_vote({"search_id": "absent"})).status_code == 404
    assert client.post(votes, headers=runner, json=_vote(search)).status_code == 403
    assert client.post(votes, headers=author, json=_vote(_search(client, author))).status_code == 409
    for caller in (reader, admin, runner):
        vote = _vote(_search(client, caller), verifier="test")
        result = client.post(votes, headers=caller, json=vote)
        assert result.status_code == (201 if caller is runner else 403)
    for outcome in ("env_or_auth_error", "missing_tool", "skill_wrong"):
        vote = _vote(_search(client, reader), outcome, "agent_self")
        assert client.post(votes, headers=reader, json=vote).status_code == 201
        assert client.post(votes, headers=reader, json=vote).status_code == 409
    view = client.get(path, headers=admin).json()
    assert view["trust_score"] == pytest.approx(3 / 5.25)
    assert view["recent_outcomes"] == {
        "window": 10, "worked": 1, "skill_wrong": 1, "env_or_auth_error_total": 1,
        "missing_tool_total": 1,
    }


def test_concurrent_duplicates_produce_one_vote(client, reader, author):
    path = "/skills/" + _submit(client, author)["id"]
    vote = _vote(_search(client, reader))
    barrier = Barrier(2, timeout=10)

    def send():
        barrier.wait()
        return client.post(path + "/votes", headers=reader, json=vote).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send) for _ in range(2)]
        assert sorted(f.result() for f in futures) == [201, 409]
    assert client.get(path, headers=reader).json()["recent_outcomes"]["worked"] == 1


def test_admin_lifecycle_and_rbac(client, admin, reader):
    runner = _create_key(client, admin, "runner", "test_runner")
    for caller in (reader, runner):
        for verb, route, body in [
            ("GET", "/admin/keys", None),
            ("POST", "/admin/keys", {"caller_id": "other", "role": "admin"}),
            ("POST", "/admin/keys/absent/revoke", None),
            ("POST", "/admin/skills/absent/hide", {"hidden": True}),
            ("DELETE", "/admin/skills/absent", None),
        ]:
            assert client.request(verb, route, headers=caller, json=body).status_code == 403
    assert client.post("/admin/keys/absent/revoke", headers=admin).status_code == 404
    listed = client.get("/admin/keys", headers=admin).json()
    _safe(all("token" not in row and "key_hash" not in row for row in listed))
    key = next(row for row in listed if row["caller_id"] == "reader")
    assert client.post("/admin/keys/" + key["id"] + "/revoke", headers=admin).status_code == 204
    assert client.post("/search", headers=reader, json=_SEARCH).status_code == 401


def test_search_history_is_bounded_and_sanitized(client, reader, settings):
    result = _search(client, reader, problem_statement="reader@example.com")
    assert result["results"] == []
    with closing(db.connect(settings.db_path)) as conn:
        stored = conn.execute(
            "SELECT query_text, caller_id FROM searches WHERE search_id=?", (result["search_id"],)
        ).fetchone()
        assert tuple(stored) == ("[REDACTED]", "reader")
    response = client.post("/search", headers=reader, json=_SEARCH | {"limit": 0})
    assert response.status_code == 422
    assert response.json()["errors"][0]["code"] == "out_of_range"
    response = client.post("/search", headers=reader, json={
        "problem_statement": "q" * (settings.search.max_problem_statement_chars + 1),
    })
    assert response.status_code == 422
    assert response.json()["errors"][0]["code"] == "too_long"


def test_privacy_override_and_ranking_before_limit(settings, admin):
    cfg = replace(settings, server=settings.server.model_copy(update={
        "expose_author_on_reads": True, "default_search_limit": 1, "max_search_limit": 1,
    }))
    with TestClient(create_app(cfg)) as client:
        reader = _create_key(client, admin, "reader")
        skills = [_submit(client, admin) for _ in range(2)]
        hit, = _search(client, reader, limit=100)["results"]
        other = next(s for s in skills if s["id"] != hit["id"])
        assert hit["author_caller_id"] == "operator"
        assert client.get("/skills/" + hit["id"], headers=reader).json()["author_caller_id"] == "operator"
        vote = _vote(_search(client, reader), outcome="skill_wrong")
        assert client.post("/skills/" + other["id"] + "/votes", headers=reader, json=vote).status_code == 403
        assert client.post("/skills/" + hit["id"] + "/votes", headers=reader, json=vote).status_code == 201
        assert _search(client, reader)["results"][0]["id"] == other["id"]


def test_validation_errors_are_structured_safe_and_atomic(client, author, settings):
    path = "/skills/" + _submit(client, author)["id"]
    marker = "SYNTHETIC"
    secret = "password=" + marker
    for method, route, payload in [
        ("POST", "/skills", _SKILL | {"steps": secret}),
        ("POST", "/skills", _SKILL | {"caller_id": marker}),
        ("POST", "/skills", _SKILL | {secret: secret}),
        ("POST", "/skills", _SKILL | {"side_effect_level": marker}),
        ("POST", "/skills", _SKILL | {"title": "t" * (settings.validation.max_title_chars + 1)}),
        ("PATCH", path, {"title": "Changed", "description": secret}),
        ("PATCH", path, {"title": None, "steps": secret}),
        ("POST", path + "/notes", _NOTE | {"note_text": secret}),
        ("POST", path + "/votes", _vote({"search_id": marker}) | {"role": "admin"}),
        ("POST", "/search", {"problem_statement": secret, "limit": 0}),
    ]:
        result = client.request(method, route, headers=author, json=payload)
        _safe(result.status_code == 422 and marker not in result.text)
        _safe(set(result.json()["errors"][0]) == {"code", "field", "hint"})
    malformed = client.post("/skills", headers=author | {"content-type": "application/json"},
                            content='{"steps":"' + secret)
    _safe(malformed.status_code == 422 and marker not in malformed.text)
    assert client.get(path, headers=author).json()["title"] == _SKILL["title"]
    with closing(db.connect(settings.db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 1
        for table in ("searches", "votes", "notes"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_cli_lifecycle_and_atomic_synthetic_seed(settings, capsys, tmp_path):
    args = ["create-key", "--caller-id", "operator", "--role", "admin", "--expires-days", "5"]
    assert cli.main(args) == 0
    key = json.loads(capsys.readouterr().out)
    _safe(key["expires_at"] is not None and bool(key["token"]))
    assert cli.main(["list-keys"]) == 0
    listed = json.loads(capsys.readouterr().out)
    _safe(len(listed) == 1 and "token" not in listed[0] and "key_hash" not in listed[0])
    assert cli.main(["revoke-key", key["id"]]) == 0
    capsys.readouterr()
    assert cli.main(["list-keys"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["revoked_at"] is not None
    path = tmp_path / "synthetic.json"
    for bad in ({"steps": "secret=SYNTHETIC"}, {"parent_skill_id": "missing"}, {"role": "SYNTHETIC"}):
        path.write_text(json.dumps([_SKILL, _SKILL | bad]), encoding="utf-8")
        assert cli.main(["load-seed", str(path)]) == 1
        result = capsys.readouterr()
        _safe(not result.out and "SYNTHETIC" not in result.err)
        with closing(db.connect(settings.db_path)) as conn:
            assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    path.write_text(json.dumps([_SKILL]), encoding="utf-8")
    assert cli.main(["load-seed", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"loaded": 1}
    with TestClient(create_app(settings)) as client:
        reader = _create_key_from_cli(capsys)
        assert _search(client, reader)["results"][0]["title"] == _SKILL["title"]


def _create_key_from_cli(capsys):
    assert cli.main(["create-key", "--caller-id", "reader", "--role", "agent"]) == 0
    return {"Authorization": "Bearer " + json.loads(capsys.readouterr().out)["token"]}


def test_seed_references_are_atomic_and_local_to_each_import(settings, tmp_path, capsys):
    path = tmp_path / "synthetic.json"
    for ref, status in (("seed:2", 1), ("seed:1", 0), ("seed:1", 0)):
        child = _SKILL | {"title": "Variant", "parent_skill_id": ref}
        path.write_text(json.dumps([_SKILL, child]), encoding="utf-8")
        assert cli.main(["load-seed", str(path)]) == status
        capsys.readouterr()
    with closing(db.connect(settings.db_path)) as conn:
        roots = conn.execute("SELECT id FROM skills WHERE parent_skill_id IS NULL").fetchall()
        assert len(roots) == 2
        for root in roots:
            stub, = db.child_stubs(conn, root["id"])
            assert stub.title == "Variant"
