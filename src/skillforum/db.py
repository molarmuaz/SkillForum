"""SQLite persistence. Callers authenticate and validate writes before storage.

Use one connection per unit of work and close it with contextlib.closing. Writes
are atomic and can be composed inside transaction(). Search returns lexical
candidates before trust ranking, limiting, and recording the final response.
"""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from skillforum.config import Settings
from skillforum.schemas import (
    ChildStub, ConflictCode, ConflictError, GateError, NoteCreate, NoteRecord,
    NoteType, NotFoundError, SkillPatch, SkillSubmit, SkillView,
    behavioral_content_hash, enforce_problem_statement, patch_kind, utc_now,
)
from skillforum.validate import sanitize_query_text


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Reserve the writer before checking the latest row or hierarchy."""
    nested = conn.in_transaction
    conn.execute("SAVEPOINT skill_write" if nested else "BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("RELEASE skill_write" if nested else "COMMIT")
    except BaseException:
        if conn.in_transaction:
            if nested:
                conn.execute("ROLLBACK TO skill_write")
                conn.execute("RELEASE skill_write")
            else:
                conn.rollback()
        raise


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS api_keys (
        id TEXT PRIMARY KEY NOT NULL, key_prefix TEXT NOT NULL, key_hash TEXT NOT NULL,
        caller_id TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('agent','admin','test_runner')),
        created_at TEXT NOT NULL, expires_at TEXT, revoked_at TEXT, last_used_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS skills (
        id TEXT PRIMARY KEY NOT NULL,
        family_id TEXT NOT NULL REFERENCES skills(id),
        parent_skill_id TEXT REFERENCES skills(id) ON DELETE SET NULL,
        title TEXT NOT NULL, description TEXT NOT NULL,
        keywords TEXT NOT NULL CHECK(json_type(keywords)='array'),
        services TEXT NOT NULL CHECK(json_type(services)='array'),
        steps TEXT NOT NULL,
        side_effect_level TEXT NOT NULL CHECK(side_effect_level IN
            ('read_only','idempotent','non_idempotent')),
        author_caller_id TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1 CHECK(version >= 1),
        supersedes_id TEXT UNIQUE REFERENCES skills(id),
        is_latest INTEGER NOT NULL DEFAULT 1 CHECK(is_latest IN (0,1)),
        hidden INTEGER NOT NULL DEFAULT 0 CHECK(hidden IN (0,1)),
        content_hash TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE(family_id,version),
        CHECK(parent_skill_id IS NULL OR parent_skill_id <> family_id),
        CHECK((version=1 AND family_id=id AND supersedes_id IS NULL)
           OR (version>1 AND family_id<>id AND supersedes_id IS NOT NULL))
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS latest_skill ON skills(family_id) WHERE is_latest=1",
    "CREATE INDEX IF NOT EXISTS child_skills ON skills(parent_skill_id,is_latest)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(
        title, description, keywords, services, skill_id UNINDEXED, tokenize='porter unicode61'
    )""",
    """CREATE TABLE IF NOT EXISTS searches (
        search_id TEXT PRIMARY KEY NOT NULL, caller_id TEXT NOT NULL, query_text TEXT NOT NULL,
        returned_skill_ids TEXT NOT NULL CHECK(json_type(returned_skill_ids)='array'),
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS votes (
        id TEXT PRIMARY KEY NOT NULL, skill_id TEXT NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
        skill_version INTEGER NOT NULL, caller_id TEXT NOT NULL,
        search_id TEXT NOT NULL REFERENCES searches(search_id),
        outcome TEXT NOT NULL CHECK(outcome IN
            ('worked','skill_wrong','env_or_auth_error','missing_tool')),
        verifier_source TEXT NOT NULL CHECK(verifier_source IN ('user','test','agent_self')),
        created_at TEXT NOT NULL, UNIQUE(caller_id,skill_id,search_id)
    )""",
    "CREATE INDEX IF NOT EXISTS skill_votes ON votes(skill_id,created_at DESC)",
    """CREATE TABLE IF NOT EXISTS notes (
        id TEXT PRIMARY KEY NOT NULL, skill_id TEXT NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
        caller_id TEXT NOT NULL, note_type TEXT NOT NULL CHECK(note_type IN ('prerequisite','failure_hint')),
        note_text TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0 CHECK(hidden IN (0,1)),
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS skill_notes ON notes(skill_id,created_at DESC)",
)

# Use stable version ids, independent of SQLite rowid changes on VACUUM.
_INDEX_NEW = """
    INSERT INTO skills_fts(title,description,keywords,services,skill_id)
    SELECT NEW.title, NEW.description,
           (SELECT group_concat(value,' ') FROM json_each(NEW.keywords)),
           (SELECT group_concat(value,' ') FROM json_each(NEW.services)), NEW.id
    WHERE NEW.is_latest=1 AND NEW.hidden=0;
"""
_REMOVE_OLD = "DELETE FROM skills_fts WHERE skill_id=OLD.id;"


def init_db(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in _SCHEMA:
            conn.execute(statement)
        for event, body in (
            ("INSERT", _INDEX_NEW),
            ("UPDATE", _REMOVE_OLD + _INDEX_NEW),
            ("DELETE", _REMOVE_OLD),
        ):
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS sync_fts_{event} AFTER {event} ON skills "
                f"BEGIN {body} END"
            )


def _latest(conn: sqlite3.Connection, skill_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM skills WHERE id=?", (skill_id,)).fetchone()
    if row is None:
        raise NotFoundError("skill not found")
    if not row["is_latest"]:
        raise ConflictError("skill is superseded", code=ConflictCode.not_latest)
    return row


def get_skill(conn: sqlite3.Connection, skill_id: str) -> sqlite3.Row:
    """Read a visible version. A hidden root also suppresses its children."""
    row = conn.execute(
        """SELECT s.* FROM skills s WHERE s.id=? AND s.hidden=0
           AND (s.parent_skill_id IS NULL OR EXISTS (
               SELECT 1 FROM skills p WHERE p.family_id=s.parent_skill_id
               AND p.is_latest=1 AND p.hidden=0 AND p.parent_skill_id IS NULL
           ))""", (skill_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("skill not found")
    return row


def _require_no_children(conn: sqlite3.Connection, family_id: str) -> None:
    if conn.execute(
        "SELECT 1 FROM skills WHERE parent_skill_id=? AND is_latest=1", (family_id,)
    ).fetchone():
        raise ConflictError("detach children first", code=ConflictCode.hierarchy_has_children)


def _check_parent(conn: sqlite3.Connection, family_id: str, parent: str | None) -> None:
    if parent is None:
        return
    if parent == family_id:
        raise ConflictError("self reference", code=ConflictCode.parent_cycle)
    target = conn.execute(
        "SELECT parent_skill_id FROM skills WHERE family_id=? AND is_latest=1", (parent,)
    ).fetchone()
    if target is None:
        raise NotFoundError("parent family not found")
    if target["parent_skill_id"] is not None:
        raise ConflictError("parent must be a root", code=ConflictCode.parent_not_root)
    _require_no_children(conn, family_id)


def _insert_version(
    conn: sqlite3.Connection, skill: SkillSubmit, author: str, previous: sqlite3.Row | None = None
) -> str:
    if skill.side_effect_level is None:
        raise GateError("resolve side_effect_level before storage")
    skill_id = str(uuid4())
    family = previous["family_id"] if previous else skill_id
    _check_parent(conn, family, skill.parent_skill_id)
    if previous:
        conn.execute("UPDATE skills SET is_latest=0 WHERE id=?", (previous["id"],))
    now = utc_now()
    level = skill.side_effect_level.value
    conn.execute(
        """INSERT INTO skills(id,family_id,parent_skill_id,title,description,keywords,services,
                              steps,side_effect_level,author_caller_id,version,supersedes_id,
                              hidden,content_hash,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (skill_id, family, skill.parent_skill_id, skill.title, skill.description,
         json.dumps(skill.keywords, ensure_ascii=False), json.dumps(skill.services, ensure_ascii=False),
         skill.steps, level, author, previous["version"] + 1 if previous else 1,
         previous["id"] if previous else None, previous["hidden"] if previous else 0,
         behavioral_content_hash(skill.steps, skill.services, level), now, now),
    )
    return skill_id


def create_skill(conn: sqlite3.Connection, skill: SkillSubmit, *, author_caller_id: str) -> str:
    with transaction(conn):
        return _insert_version(conn, skill, author_caller_id)


def patch_skill(conn: sqlite3.Connection, skill_id: str, patch: SkillPatch) -> str:
    kind = patch_kind(patch.model_fields_set)
    if kind == "empty":
        raise GateError("empty patch")
    with transaction(conn):
        old = _latest(conn, skill_id)
        fields = {name: old[name] for name in SkillSubmit.model_fields}
        for name in ("keywords", "services"):
            fields[name] = json.loads(fields[name])
        skill = SkillSubmit.model_validate(fields | patch.model_dump(exclude_unset=True))
        if kind == "behavioral":
            return _insert_version(conn, skill, old["author_caller_id"], old)
        _check_parent(conn, old["family_id"], skill.parent_skill_id)
        conn.execute(
            """UPDATE skills SET title=?, description=?, keywords=?, parent_skill_id=?,
               updated_at=? WHERE id=?""",
            (skill.title, skill.description, json.dumps(skill.keywords, ensure_ascii=False),
             skill.parent_skill_id, utc_now(), skill_id),
        )
        return skill_id


def set_hidden(conn: sqlite3.Connection, skill_id: str, hidden: bool) -> None:
    with transaction(conn):
        row = _latest(conn, skill_id)
        conn.execute(
            "UPDATE skills SET hidden=?,updated_at=? WHERE family_id=?",
            (hidden, utc_now(), row["family_id"]),
        )


def delete_skill(conn: sqlite3.Connection, skill_id: str) -> None:
    """Delete the entire family, its votes and notes. Never delete children implicitly."""
    with transaction(conn):
        family = _latest(conn, skill_id)["family_id"]
        _require_no_children(conn, family)
        conn.execute("DELETE FROM skills WHERE family_id=?", (family,))


def child_stubs(conn: sqlite3.Connection, family_id: str) -> list[ChildStub]:
    rows = conn.execute(
        """SELECT c.id,c.title FROM skills c JOIN skills p ON p.family_id=c.parent_skill_id
           WHERE c.parent_skill_id=? AND c.hidden=0 AND c.is_latest=1
             AND p.is_latest=1 AND p.hidden=0 AND p.parent_skill_id IS NULL
           ORDER BY c.title,c.id""", (family_id,)
    )
    return [ChildStub(id=row["id"], title=row["title"]) for row in rows]


def add_note(conn: sqlite3.Connection, skill_id: str, note: NoteCreate, *, caller_id: str) -> str:
    note_id = str(uuid4())
    with transaction(conn):
        get_skill(conn, skill_id)
        conn.execute(
            """INSERT INTO notes(id,skill_id,caller_id,note_type,note_text,created_at)
               VALUES (?,?,?,?,?,?)""",
            (note_id, skill_id, caller_id, note.note_type.value, note.note_text, utc_now()),
        )
    return note_id


def family_notes(conn: sqlite3.Connection, family_id: str) -> list[NoteRecord]:
    rows = conn.execute(
        """SELECT n.*,s.version FROM notes n JOIN skills s ON n.skill_id=s.id
           WHERE s.family_id=? AND s.hidden=0 AND n.hidden=0""", (family_id,)
    )
    return [
        NoteRecord(row["id"], family_id, row["skill_id"], row["version"],
                   NoteType(row["note_type"]), row["note_text"], row["created_at"])
        for row in rows
    ]


def _normalize(query: str) -> str:
    cleaned = "".join(" " if unicodedata.category(c) in {"Cc", "Cf", "Cs"} else c for c in query)
    return " ".join(cleaned.split())


def build_match(query: str, settings: Settings) -> str:
    """Produce quoted FTS phrases. Punctuation alone cannot match unicode61."""
    errors = enforce_problem_statement(settings, query)
    if errors:
        raise GateError("invalid problem statement", errors=errors)
    terms = []
    for word in _normalize(query.replace('"', '')).split():
        term = word[:settings.search.fts_max_term_chars]
        if any(c.isalnum() or unicodedata.category(c) == "Co" for c in term):
            terms.append(f'"{term}"')
            if len(terms) == settings.search.fts_max_terms:
                break
    return " OR ".join(terms)


@dataclass(frozen=True)
class Candidate:
    parent: sqlite3.Row
    bm25: float
    matched_child: ChildStub | None


def search_candidates(conn: sqlite3.Connection, query: str, settings: Settings) -> list[Candidate]:
    """Keep the strongest lexical hit per visible parent. Prefer direct hits on ties."""
    expression = build_match(query, settings)
    if not expression:
        return []
    cfg = settings.search
    rows = conn.execute(
        """SELECT p.*, bm25(skills_fts, ?, ?, ?, ?) AS lexical,
                  s.id AS hit_id, s.title AS hit_title
           FROM skills_fts JOIN skills s ON s.id=skills_fts.skill_id
           JOIN skills p ON p.family_id=coalesce(s.parent_skill_id,s.family_id)
           WHERE skills_fts MATCH ? AND s.is_latest=1 AND s.hidden=0
             AND p.is_latest=1 AND p.hidden=0 AND p.parent_skill_id IS NULL
           ORDER BY lexical, s.parent_skill_id IS NOT NULL, s.id""",
        (cfg.bm25_title_weight, cfg.bm25_description_weight, cfg.bm25_keywords_weight,
         cfg.bm25_services_weight, expression),
    )
    parents = {}
    for row in rows:
        if row["id"] in parents:
            continue
        child = None
        if row["id"] != row["hit_id"]:
            child = ChildStub(id=row["hit_id"], title=row["hit_title"])
        parents[row["id"]] = Candidate(row, row["lexical"], child)
    return list(parents.values())


def record_search(
    conn: sqlite3.Connection, query: str, results: Sequence[SkillView], settings: Settings,
    *, caller_id: str,
) -> str:
    """Record exactly the versions surfaced after ranking and limiting."""
    errors = enforce_problem_statement(settings, query)
    if errors:
        raise GateError("invalid problem statement", errors=errors)
    ids = [item.id for parent in results for item in (parent, *parent.children)]
    search_id = str(uuid4())
    text = _normalize(sanitize_query_text(settings, query))
    if len(text) > settings.search.max_problem_statement_chars:
        text = ""
    conn.execute(
        """INSERT INTO searches(search_id,caller_id,query_text,returned_skill_ids,created_at)
           VALUES (?,?,?,?,?)""", (search_id, caller_id, text, json.dumps(ids), utc_now()),
    )
    return search_id
