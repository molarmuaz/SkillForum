"""Registry operations for an authenticated caller. Connections stay on the calling thread."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from uuid import uuid4

from skillforum import auth, db, policy, validate
from skillforum.config import Settings
from skillforum.schemas import (
    ChildStub, ConflictCode, ConflictError, GateError, HideRequest, KeyCreate, KeyCreated, KeyView,
    NoteCreate, Outcome, SearchRequest, SearchResponse, SkillPatch, SkillSubmit,
    SkillView, VerifierSource, VoteRequest, resolve_search_limit, select_inline_notes, utc_now,
)


def _signals(conn: sqlite3.Connection, ids: Sequence[str]) -> dict[str, list[policy.VoteSignal]]:
    """Fetch only the candidate versions, without one query per possible match."""
    votes = defaultdict(list)
    for row in conn.execute(
        """SELECT skill_id, outcome, created_at, verifier_source FROM votes
           WHERE skill_id IN (SELECT value FROM json_each(?))
           ORDER BY skill_id, created_at DESC, id DESC""",
        (json.dumps(ids),),
    ):
        votes[row["skill_id"]].append(policy.VoteSignal(
            Outcome(row["outcome"]), row["created_at"], VerifierSource(row["verifier_source"])
        ))
    return votes


def load_seed(settings: Settings, skills: Sequence[SkillSubmit]) -> int:
    """Local CLI only. A seed:N reference names an earlier one-based row in this batch."""
    checked = [validate.validate_submit(settings, skill) for skill in skills]
    references: dict[str, str] = {}
    with closing(db.connect(settings.db_path)) as conn, db.transaction(conn):
        for index, skill in enumerate(checked, start=1):
            parent = skill.parent_skill_id
            if parent and parent.startswith("seed:"):
                if parent not in references:
                    raise GateError("Seed parent must reference an earlier entry")
                skill = skill.model_copy(update={"parent_skill_id": references[parent]})
            references[f"seed:{index}"] = db.create_skill(
                conn, skill, author_caller_id="synthetic-seed"
            )
    return len(checked)


@dataclass(frozen=True)
class Registry:
    settings: Settings
    caller: auth.Caller

    def _view(
        self, conn: sqlite3.Connection, row: sqlite3.Row, ranked: policy.RankedSkill,
        matched_child: ChildStub | None = None,
    ) -> SkillView:
        notes = select_inline_notes(
            db.family_notes(conn, row["family_id"]), family_id=row["family_id"],
            version_skill_id=row["id"], limit=self.settings.validation.max_inline_notes,
        )
        return SkillView(
            id=row["id"], family_id=row["family_id"], parent_skill_id=row["parent_skill_id"],
            title=row["title"], description=row["description"], steps=row["steps"],
            keywords=json.loads(row["keywords"]), services=json.loads(row["services"]),
            side_effect_level=row["side_effect_level"], version=row["version"],
            content_hash=row["content_hash"], children=db.child_stubs(conn, row["family_id"]),
            notes=notes, trust_score=ranked.score_breakdown.trust_score,
            score_breakdown=ranked.score_breakdown, recent_outcomes=ranked.recent_outcomes,
            matched_via="child" if matched_child else "parent", matched_child=matched_child,
            author_caller_id=row["author_caller_id"] if self.settings.server.expose_author_on_reads else None,
        )

    def _read(self, conn: sqlite3.Connection, skill_id: str) -> SkillView:
        row = db.get_skill(conn, skill_id)
        votes = _signals(conn, [skill_id])[skill_id]
        cfg = self.settings.policy
        # Direct version reads have no lexical query or relative BM25 score.
        ranked = policy.RankedSkill(
            skill_id, policy.score_skill(cfg, votes, norm_bm25=0.0),
            policy.summarize_recent_outcomes(votes, window=cfg.recent_outcomes_window),
        )
        return self._view(conn, row, ranked)

    def get_skill(self, skill_id: str) -> SkillView:
        with closing(db.connect(self.settings.db_path)) as conn:
            conn.execute("BEGIN")  # Read version, votes, notes and children in one snapshot.
            return self._read(conn, skill_id)

    def search(self, request: SearchRequest) -> SearchResponse:
        query = validate.validate_search(self.settings, request).problem_statement
        limit = resolve_search_limit(request.limit, self.settings)
        with closing(db.connect(self.settings.db_path)) as conn, db.transaction(conn):
            hits = {hit.parent["id"]: hit for hit in db.search_candidates(conn, query, self.settings)}
            signals = _signals(conn, list(hits))
            candidates = [
                policy.RankInput(skill_id, hit.bm25, bool(hit.parent["is_latest"]),
                                 bool(hit.parent["hidden"]), signals[skill_id])
                for skill_id, hit in hits.items()
            ]
            ranked = policy.rank_candidates(self.settings.policy, candidates)
            results = []
            for item in ranked[:limit]:
                hit = hits[item.skill_id]
                results.append(self._view(conn, hit.parent, item, hit.matched_child))
            search_id = db.record_search(
                conn, query, results, self.settings, caller_id=self.caller.caller_id
            )
            return SearchResponse(search_id=search_id, results=results)

    def submit(self, request: SkillSubmit) -> SkillView:
        skill = validate.validate_submit(self.settings, request)
        with closing(db.connect(self.settings.db_path)) as conn, db.transaction(conn):
            skill_id = db.create_skill(conn, skill, author_caller_id=self.caller.caller_id)
            return self._read(conn, skill_id)

    def edit(self, skill_id: str, request: SkillPatch) -> SkillView:
        with closing(db.connect(self.settings.db_path)) as conn, db.transaction(conn):
            old = db.get_skill(conn, skill_id)
            auth.check_edit_permission(self.caller, old["author_caller_id"])
            patch = validate.validate_patch(self.settings, request)
            return self._read(conn, db.patch_skill(conn, skill_id, patch))

    def add_note(self, skill_id: str, request: NoteCreate) -> str:
        note = validate.validate_note(self.settings, request)
        with closing(db.connect(self.settings.db_path)) as conn:
            return db.add_note(conn, skill_id, note, caller_id=self.caller.caller_id)

    def vote(self, skill_id: str, request: VoteRequest) -> str:
        caller_id = self.caller.caller_id
        with closing(db.connect(self.settings.db_path)) as conn, db.transaction(conn):
            skill = db.get_skill(conn, skill_id)
            row = conn.execute(
                "SELECT search_id, caller_id, returned_skill_ids FROM searches WHERE search_id=?",
                (request.search_id,),
            ).fetchone()
            search = None if row is None else policy.SearchAttribution(
                row["search_id"], row["caller_id"], tuple(json.loads(row["returned_skill_ids"]))
            )
            duplicate = conn.execute(
                "SELECT 1 FROM votes WHERE caller_id=? AND skill_id=? AND search_id=?",
                policy.vote_key(caller_id, skill_id, request.search_id),
            ).fetchone()
            policy.check_vote(
                request, caller_id=caller_id, role=self.caller.role, skill_id=skill_id,
                author_caller_id=skill["author_caller_id"], search=search,
                duplicate=duplicate is not None,
            )
            vote_id = str(uuid4())
            inserted = conn.execute(
                """INSERT INTO votes(id,skill_id,skill_version,caller_id,search_id,
                                     outcome,verifier_source,created_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(caller_id,skill_id,search_id) DO NOTHING""",
                (vote_id, skill_id, skill["version"], caller_id, request.search_id,
                 request.outcome.value, request.verifier_source.value, utc_now()),
            )
            if not inserted.rowcount:
                raise ConflictError("Vote already recorded", code=ConflictCode.duplicate_vote)
            return vote_id

    def set_hidden(self, skill_id: str, request: HideRequest) -> None:
        auth.require_admin(self.caller)
        with closing(db.connect(self.settings.db_path)) as conn:
            db.set_hidden(conn, skill_id, request.hidden)

    def delete_skill(self, skill_id: str) -> None:
        auth.require_admin(self.caller)
        with closing(db.connect(self.settings.db_path)) as conn:
            db.delete_skill(conn, skill_id)

    def create_key(self, request: KeyCreate) -> KeyCreated:
        auth.require_admin(self.caller)
        with closing(db.connect(self.settings.db_path)) as conn:
            return auth.create_key(conn, self.settings, request)

    def list_keys(self) -> list[KeyView]:
        auth.require_admin(self.caller)
        with closing(db.connect(self.settings.db_path)) as conn:
            return auth.list_keys(conn)

    def revoke_key(self, key_id: str) -> None:
        auth.require_admin(self.caller)
        with closing(db.connect(self.settings.db_path)) as conn:
            auth.revoke_key(conn, key_id)
