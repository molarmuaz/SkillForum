"""Synthetic, file-backed SQLite integration tests including the write boundary."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from skillforum import db
from skillforum.schemas import (
    ConflictError, GateError, NoteCreate, NotFoundError, SkillPatch, SkillSubmit,
    SkillView, behavioral_content_hash, select_inline_notes,
)
from skillforum.validate import validate_note, validate_patch, validate_submit


@pytest.fixture
def conn(settings):
    with closing(db.connect(settings.db_path)) as connection:
        db.init_db(connection)
        yield connection


@pytest.fixture
def create(conn, settings):
    def submit(title="Calendar", **fields):
        payload = {"title": title, "description": "Example", "steps": "Inspect <ITEM>."}
        model = validate_submit(settings, SkillSubmit(**(payload | fields)))
        return db.create_skill(conn, model, author_caller_id="author")
    return submit


def _ids(conn, query, settings):
    return [hit.parent["id"] for hit in db.search_candidates(conn, query, settings)]


def _index(conn):
    return [row[0] for row in conn.execute("SELECT skill_id FROM skills_fts ORDER BY skill_id")]


def test_schema_and_every_connection(conn, settings):
    db.init_db(conn)
    tables = {r["name"] for r in conn.execute("PRAGMA table_list") if r["type"] != "shadow"}
    assert {"api_keys", "skills", "skills_fts", "searches", "votes", "notes"} <= tables
    with closing(db.connect(settings.db_path)) as other:
        for connection in (conn, other):
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert connection.execute("PRAGMA synchronous").fetchone()[0] == 1
            assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_unresolved_risk_cannot_be_persisted(conn):
    skill = SkillSubmit(title="Test", description="Example", steps="Inspect.")
    with pytest.raises(GateError):
        db.create_skill(conn, skill, author_caller_id="author")
    assert not _index(conn)


def test_full_mutation_lifecycle(conn, settings, create):
    first = create("Schedule", keywords=["planning"], services=["agenda"])
    assert _ids(conn, "scheduling", settings) == [first]
    assert _index(conn) == [first]
    before = db.get_skill(conn, first)
    patch = validate_patch(settings, SkillPatch(title="Roster", keywords=["staff"]))
    assert db.patch_skill(conn, first, patch) == first
    assert db.get_skill(conn, first)["content_hash"] == before["content_hash"]
    assert _ids(conn, "schedule planning", settings) == []
    assert _ids(conn, "staff", settings) == [first]
    patch = validate_patch(settings, SkillPatch(services=["payroll"], steps="submit_form", title="Wage"))
    second = db.patch_skill(conn, first, patch)
    assert second != first
    old, new = db.get_skill(conn, first), db.get_skill(conn, second)
    assert old["is_latest"] == 0 and old["version"] == 1
    assert old["title"] == "Roster" and old["services"] == '["agenda"]'
    assert new["is_latest"] == 1 and new["version"] == 2
    assert new["family_id"] == new["supersedes_id"] == first
    assert new["author_caller_id"] == "author"
    assert new["content_hash"] == behavioral_content_hash("submit_form", ["payroll"], "non_idempotent")
    assert _index(conn) == [second]
    assert _ids(conn, "agenda roster", settings) == []
    assert _ids(conn, "payroll", settings) == [second]
    with pytest.raises(ConflictError) as stale:
        db.patch_skill(conn, first, patch)
    assert stale.value.code == "not_latest"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE skills SET is_latest=1 WHERE id=?", (first,))
    db.set_hidden(conn, second, True)
    assert _index(conn) == []
    for skill_id in (first, second):
        with pytest.raises(NotFoundError):
            db.get_skill(conn, skill_id)
    third = db.patch_skill(conn, second, SkillPatch(steps="Review."))
    assert _index(conn) == []
    db.set_hidden(conn, third, False)
    assert _index(conn) == [third]
    assert _ids(conn, "payroll", settings) == [third]
    db.delete_skill(conn, third)
    assert _index(conn) == []
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0


def test_failed_insert_restores_old_latest_and_index(conn, settings, create):
    first = create()
    conn.execute("""CREATE TRIGGER fail_version BEFORE INSERT ON skills WHEN NEW.version=2
                    BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
    with db.transaction(conn):
        with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
            db.patch_skill(conn, first, SkillPatch(steps="Updated"))
        create("Other")
    assert db.get_skill(conn, first)["is_latest"] == 1
    assert _ids(conn, "calendar", settings) == [first]
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            db.set_hidden(conn, first, True)
            raise RuntimeError()
    assert _ids(conn, "calendar", settings) == [first]


def test_child_hits_and_root_visibility(conn, settings, create):
    parent = create("Accounts")
    child = create("Billing", parent_skill_id=parent)
    sibling = create("Billing variant", parent_skill_id=parent)
    other = create("Billing questions")
    latest = db.patch_skill(conn, parent, SkillPatch(steps="Read."))
    hit, fallback = db.search_candidates(conn, "billing", settings)
    assert {hit.parent["id"], fallback.parent["id"]} == {latest, other}
    matched = next(h for h in [hit, fallback] if h.parent["id"] == latest)
    assert matched.matched_child.id == child
    assert [stub.id for stub in db.child_stubs(conn, parent)] == [child, sibling]
    db.set_hidden(conn, sibling, True)
    replacement = db.patch_skill(conn, child, SkillPatch(steps="Review."))
    assert [stub.id for stub in db.child_stubs(conn, parent)] == [replacement]
    db.set_hidden(conn, latest, True)
    assert _ids(conn, "billing", settings) == [other]
    assert not db.child_stubs(conn, parent)
    with pytest.raises(NotFoundError):
        db.get_skill(conn, replacement)
    db.set_hidden(conn, latest, False)
    db.patch_skill(conn, replacement, SkillPatch(parent_skill_id=None))
    assert set(_ids(conn, "billing", settings)) == {replacement, other}
    with pytest.raises(ConflictError):
        db.delete_skill(conn, latest)
    db.delete_skill(conn, sibling)
    db.delete_skill(conn, latest)
    assert db.get_skill(conn, replacement)["parent_skill_id"] is None
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_one_level_hierarchy(conn, create):
    root = create()
    child = create(parent_skill_id=root)
    other = create()
    with pytest.raises(NotFoundError):
        create(parent_skill_id="missing")
    with pytest.raises(ConflictError) as error:
        create(parent_skill_id=child)
    assert error.value.code == "parent_not_root"
    for parent, reason in [(root, "parent_cycle"), (other, "hierarchy_has_children")]:
        with pytest.raises(ConflictError) as error:
            db.patch_skill(conn, root, SkillPatch(parent_skill_id=parent))
        assert error.value.code == reason
    assert len(_index(conn)) == 3


def test_note_and_vote_version_scoping(conn, settings, create):
    first = create()
    for kind in ("prerequisite", "failure_hint"):
        note = NoteCreate(note_type=kind, note_text="Synthetic note.")
        db.add_note(conn, first, note, caller_id="reader")
    child = create("Variant", parent_skill_id=first)
    # The ranker is Phase 2. Only ids and child stubs are used for attribution.
    view = SkillView.model_construct(id=first, children=db.child_stubs(conn, first))
    search = db.record_search(conn, "Calendar\n  task", [view], settings, caller_id="reader")
    row = conn.execute("SELECT * FROM searches WHERE search_id=?", (search,)).fetchone()
    assert json.loads(row["returned_skill_ids"]) == [first, child]
    assert row["caller_id"] == "reader" and row["query_text"] == "Calendar task"
    vote = """INSERT INTO votes VALUES (?,?,1,'reader',?,'worked','user','2026-01-01')"""
    conn.execute(vote, ("one", first, search))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(vote, ("two", first, search))
    db.patch_skill(conn, first, SkillPatch(description="Updated"))
    second = db.patch_skill(conn, first, SkillPatch(steps="Check."))
    assert [r["skill_id"] for r in conn.execute("SELECT * FROM votes")] == [first]
    notes = select_inline_notes(db.family_notes(conn, first), family_id=first,
                                version_skill_id=second, limit=3)
    assert [(n.note_type, n.version) for n in notes] == [("prerequisite", 1)]
    db.delete_skill(conn, child)
    db.delete_skill(conn, second)
    assert not conn.execute("SELECT * FROM notes").fetchall()
    assert not conn.execute("SELECT * FROM votes").fetchall()


def test_raw_storage_at_all_ceilings(conn, settings, create):
    v = settings.validation
    payload = dict(
        title="é" * v.max_title_chars,
        description="猫" * v.max_description_chars,
        steps="🌿" * v.max_steps_chars,
        services=["ß" * v.max_service_chars] * v.max_services,
        keywords=["雪" * v.max_keyword_chars] * v.max_keywords,
    )
    skill = create(**payload)
    note = NoteCreate(note_type="prerequisite", note_text="ø" * v.max_note_chars)
    db.add_note(conn, skill, validate_note(settings, note), caller_id="reader")
    query = "q" * settings.search.max_problem_statement_chars
    db.record_search(conn, query, [], settings, caller_id="reader")
    with closing(db.connect(settings.db_path)) as raw:
        row = raw.execute("SELECT * FROM skills WHERE id=?", (skill,)).fetchone()
        for key in ("title", "description", "steps"):
            assert row[key] == payload[key]
        for key in ("services", "keywords"):
            assert json.loads(row[key]) == payload[key]
        assert raw.execute("SELECT note_text FROM notes").fetchone()[0] == note.note_text
        assert raw.execute("SELECT query_text FROM searches").fetchone()[0] == query


def test_history_scrubbing_and_bounds(conn, settings):
    db.record_search(conn, "reader@example.com", [], settings, caller_id="reader")
    assert conn.execute("SELECT query_text FROM searches").fetchone()[0] == "[REDACTED]"
    too_long = "x" * (settings.search.max_problem_statement_chars + 1)
    with pytest.raises(GateError):
        db.record_search(conn, too_long, [], settings, caller_id="reader")
    with pytest.raises(GateError):
        db.search_candidates(conn, too_long, settings)


@pytest.mark.parametrize("query", [
    "", ' "" ', "\x00 \x01", "!!!", "* : ()", "OR NOT AND", "NEAR(foo , 1)",
    'title:"absent" OR *', "'; DROP TABLE skills; --", "🔥", "\ud800",
])
def test_fts_edge_cases(conn, settings, create, query):
    first = create()
    assert _ids(conn, query, settings) == []
    assert _ids(conn, 'cal"endar\x00foo', settings) == [first]


def test_configurable_weights_and_match_bounds(conn, settings, create):
    limited = replace(settings, search=settings.search.model_copy(
        update={"fts_max_terms": 2, "fts_max_term_chars": 3}))
    assert db.build_match('a"bc\tdefg hij', limited) == '"abc" OR "def"'
    title = create("Vacation", description="Example")
    description = create("Example", description="Vacation")
    hits = db.search_candidates(conn, "vacation", settings)
    assert hits[0].bm25 < hits[1].bm25 < 0
    assert hits[0].parent["id"] == title
    adjusted = replace(settings, search=settings.search.model_copy(
        update={"bm25_description_weight": 10.0}))
    assert _ids(conn, "vacation", adjusted) == [description, title]


_RECALL = (
    ("Block casual leave on calendar", ["PTO", "time off"], "schedule PTO"),
    ("Create issue tracker defect", ["prod bug", "incident"], "file prod bug"),
    ("Reserve conference space", ["room", "meeting"], "book meeting room"),
    ("Review reimbursement requests", ["expense", "claim"], "expense claims"),
    ("Lookup inventory", ["stock", "warehouse"], "check warehouse stock"),
    ("Locate employee directory", ["contact", "staff"], "find staff contacts"),
    ("Check incoming deliveries", ["parcel", "shipping"], "track parcels"),
    ("Inspect purchase orders", ["procurement"], "inspecting procurement orders"),
    ("Prepare quarterly summary", ["report", "metrics"], "metrics reports"),
    ("Review contract renewal", ["vendor", "supplier"], "renew vendor contracts"),
    ("Locate training materials", ["course", "manual"], "find course manuals"),
    ("Update subscription preferences", ["newsletter"], "updating newsletter settings"),
)


@pytest.mark.parametrize("title,query", [(name, q) for name, _, q in _RECALL])
def test_paraphrase_recall_top_three(conn, settings, create, title, query):
    catalog = {name: create(name, keywords=tags) for name, tags, _ in _RECALL}
    assert catalog[title] in _ids(conn, query, settings)[:3]
