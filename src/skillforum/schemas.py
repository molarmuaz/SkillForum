"""Request and response contract.

Ceilings are read from Settings at validation time so presets can change
them without a second copy of the numbers living in Field().

Normative rules locked at Step 1
--------------------------------
Identity and versions
- Row ``id`` is the version id. ``family_id`` equals the first version's id
  and stays stable across behavioral edits.
- ``parent_skill_id`` stores the parent ``family_id``, never a version id.
- ``content_hash`` covers ``steps``, ``services``, and ``side_effect_level`` only.
- Metadata fields (``title``, ``description``, ``keywords``, ``parent_skill_id``)
  update in place and keep votes.
- Behavioral fields (``steps``, ``services``, ``side_effect_level``) insert
  version + 1 with fresh trust. A patch that sets any behavioral field is
  behavioral even if it also changes metadata.

Hierarchy
- The target parent must exist and itself have ``parent_skill_id IS NULL``.
  Missing target -> 404. Target exists but is not a root -> 409 ``parent_not_root``.
- A skill that already has children cannot gain a parent -> 409
  ``hierarchy_has_children``. One level only.
- Setting ``parent_skill_id`` to null detaches the skill and is metadata.
- Only the original author or an admin may PATCH the latest version.
- New versions atomically replace the sole latest row in their family.
  ``supersedes_id`` references the preceding row. Family/version pairs are unique.

Notes on a read of one version
- Caller passes notes for a single ``family_id``.
- ``failure_hint`` notes are included only when their ``skill_id`` is the
  version being read.
- ``prerequisite`` notes from any version in that family are included and
  keep the version they were written on.
- Combine eligible visible notes newest first, breaking ties by descending id.
  Return at most ``max_inline_notes``.

Votes
- ``worked`` / ``skill_wrong`` inside ``recent_outcomes`` count the latest
  ``window`` non-environment votes. Environment totals are lifetime counts
  and do not consume the window.
- Non-``test_runner`` + ``verifier_source=test`` -> 403.
- Self-upvote and duplicate ``(caller_id, skill_id, search_id)`` -> 409.
- Every role, including test_runner, requires its own search_id and a
  returned version id. Returned child stubs are eligible for attribution.

Search
- ``POST /search`` only. ``limit`` defaults from config. ``max_search_limit = 0``
  means uncapped; a positive cap clamps.
- A child hit surfaces its visible latest parent once with matched_via
  set to child and matched_child identifying the matching version.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from skillforum.config import Settings

METADATA_FIELDS = frozenset({"title", "description", "keywords", "parent_skill_id"})
BEHAVIORAL_FIELDS = frozenset({"steps", "services", "side_effect_level"})
HASH_FIELDS = ("services", "side_effect_level", "steps")


class Role(str, Enum):
    agent = "agent"
    test_runner = "test_runner"
    admin = "admin"


class SideEffectLevel(str, Enum):
    read_only = "read_only"
    idempotent = "idempotent"
    non_idempotent = "non_idempotent"


class Outcome(str, Enum):
    worked = "worked"
    skill_wrong = "skill_wrong"
    env_or_auth_error = "env_or_auth_error"
    missing_tool = "missing_tool"


class VerifierSource(str, Enum):
    user = "user"
    test = "test"
    agent_self = "agent_self"


class NoteType(str, Enum):
    prerequisite = "prerequisite"
    failure_hint = "failure_hint"


class WriteGateCode(str, Enum):
    out_of_range = "out_of_range"
    too_long = "too_long"
    too_many = "too_many"
    empty = "empty"
    secret = "secret"
    pii = "pii"
    hardcoded_id = "hardcoded_id"
    prompt_injection = "prompt_injection"


class ConflictCode(str, Enum):
    self_upvote = "self_upvote"
    duplicate_vote = "duplicate_vote"
    parent_not_root = "parent_not_root"
    hierarchy_has_children = "hierarchy_has_children"
    not_latest = "not_latest"
    parent_cycle = "parent_cycle"


class SkillForumError(Exception):
    """Domain error. server.py maps status_code and never invents a second table."""

    status_code = 500
    code = "error"

    def __init__(
        self,
        detail: str,
        *,
        code: str | None = None,
        errors: list[FieldError] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        if code is not None:
            self.code = code.value if isinstance(code, Enum) else code
        self.errors = errors or []


class AuthError(SkillForumError):
    status_code = 401
    code = "unauthorized"


class ForbiddenError(SkillForumError):
    status_code = 403
    code = "forbidden"


class NotFoundError(SkillForumError):
    status_code = 404
    code = "not_found"


class ConflictError(SkillForumError):
    status_code = 409
    code = "conflict"


class GateError(SkillForumError):
    status_code = 422
    code = "validation"


class FieldError(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    field: str
    hint: str


class ErrorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    detail: str
    errors: list[FieldError] = Field(default_factory=list)


def utc_now() -> str:
    """UTC timestamp with microsecond precision. Lexicographic order matches time order."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def behavioral_content_hash(
    steps: str,
    services: list[str],
    side_effect_level: str,
) -> str:
    """SHA-256 hex of the canonical behavioral payload. Service order is significant."""
    payload = {
        "services": list(services),
        "side_effect_level": side_effect_level,
        "steps": steps,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def patch_kind(fields_set: set[str]) -> Literal["empty", "metadata", "behavioral"]:
    changed = fields_set & (METADATA_FIELDS | BEHAVIORAL_FIELDS)
    if not changed:
        return "empty"
    if changed & BEHAVIORAL_FIELDS:
        return "behavioral"
    return "metadata"


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    problem_statement: str = Field(min_length=1)
    limit: int | None = Field(default=None, ge=1)


class ChildStub(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str


class NoteView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note_type: NoteType
    note_text: str
    version: int
    skill_id: str


class ScoreBreakdown(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worked_weight: float
    wrong_weight: float
    trust_score: float
    norm_bm25: float
    final_score: float


class RecentOutcomes(BaseModel):
    """``worked`` and ``skill_wrong`` are inside the window of non-env votes.

    ``env_or_auth_error_total`` and ``missing_tool_total`` are lifetime counts.
    """

    model_config = ConfigDict(extra="forbid")

    window: int
    worked: int
    skill_wrong: int
    env_or_auth_error_total: int
    missing_tool_total: int


class SkillView(BaseModel):
    """Full skill returned by search and get. Author is omitted unless exposed."""

    model_config = ConfigDict(extra="forbid")

    id: str
    family_id: str
    parent_skill_id: str | None = None
    title: str
    description: str
    keywords: list[str]
    services: list[str]
    steps: str
    side_effect_level: SideEffectLevel
    version: int
    content_hash: str
    children: list[ChildStub] = Field(default_factory=list)
    notes: list[NoteView] = Field(default_factory=list)
    trust_score: float
    score_breakdown: ScoreBreakdown
    recent_outcomes: RecentOutcomes
    matched_via: Literal["parent", "child"] = "parent"
    matched_child: ChildStub | None = None
    author_caller_id: str | None = None


class SearchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_id: str
    results: list[SkillView]


class SkillSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    keywords: list[str] = Field(default_factory=list)
    services: list[str] = Field(default_factory=list)
    steps: str = Field(min_length=1)
    side_effect_level: SideEffectLevel | None = None
    parent_skill_id: str | None = Field(default=None, min_length=1, max_length=64)


class SkillPatch(BaseModel):
    """Absent fields are unchanged. ``parent_skill_id: null`` detaches the skill."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, min_length=1)
    keywords: list[str] | None = None
    services: list[str] | None = None
    steps: str | None = Field(default=None, min_length=1)
    side_effect_level: SideEffectLevel | None = None
    parent_skill_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def reject_explicit_nulls(self) -> Self:
        for name in sorted(self.model_fields_set - {"parent_skill_id"}):
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class VoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_id: str = Field(min_length=1)
    outcome: Outcome
    verifier_source: VerifierSource


class NoteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note_type: NoteType
    note_text: str = Field(min_length=1)


class HideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hidden: bool


class KeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    caller_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    role: Role
    expires_days: int | None = Field(default=None, ge=1, le=3650)


class KeyView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    key_prefix: str
    caller_id: str
    role: Role
    created_at: str
    expires_at: str | None = None
    revoked_at: str | None = None
    last_used_at: str | None = None


class KeyCreated(KeyView):
    token: str = Field(repr=False)


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    db: Literal["ok"]


@dataclass(frozen=True)
class NoteRecord:
    id: str
    family_id: str
    skill_id: str
    version: int
    note_type: NoteType
    note_text: str
    created_at: str
    hidden: bool = False


@dataclass(frozen=True)
class OutcomeVote:
    outcome: Outcome
    created_at: str


def enforce_skill_bounds(
    settings: Settings,
    model: SkillSubmit | SkillPatch,
) -> list[FieldError]:
    """Reject over-limit skill fields. Hints never include the field value."""
    present = model.model_dump(exclude_unset=True)
    ceilings = settings.validation
    errors: list[FieldError] = []
    _check_len(errors, "title", present.get("title"), ceilings.max_title_chars)
    _check_len(
        errors, "description", present.get("description"), ceilings.max_description_chars
    )
    _check_len(errors, "steps", present.get("steps"), ceilings.max_steps_chars)
    _check_list(
        errors,
        "keywords",
        present.get("keywords"),
        max_items=ceilings.max_keywords,
        max_item_chars=ceilings.max_keyword_chars,
    )
    _check_list(
        errors,
        "services",
        present.get("services"),
        max_items=ceilings.max_services,
        max_item_chars=ceilings.max_service_chars,
    )
    return errors


def enforce_note_bounds(settings: Settings, model: NoteCreate) -> list[FieldError]:
    errors: list[FieldError] = []
    _check_len(errors, "note_text", model.note_text, settings.validation.max_note_chars)
    return errors


def enforce_problem_statement(settings: Settings, text: str) -> list[FieldError]:
    errors: list[FieldError] = []
    _check_len(
        errors,
        "problem_statement",
        text,
        settings.search.max_problem_statement_chars,
    )
    return errors


def resolve_search_limit(requested: int | None, settings: Settings) -> int:
    """Default from config. A positive max_search_limit clamps. Zero does not."""
    if requested is not None and requested < 1:
        raise GateError(
            "limit must be >= 1",
            errors=[
                FieldError(code=WriteGateCode.out_of_range, field="limit", hint="limit must be >= 1")
            ],
        )
    limit = settings.server.default_search_limit if requested is None else requested
    cap = settings.server.max_search_limit
    if cap > 0:
        limit = min(limit, cap)
    return limit


def select_inline_notes(
    notes: list[NoteRecord],
    *,
    family_id: str,
    version_skill_id: str,
    limit: int,
) -> list[NoteView]:
    """Inline notes for one version of one family. See module docstring."""
    eligible = [
        note for note in notes
        if note.family_id == family_id and not note.hidden
        and (note.note_type == NoteType.prerequisite or note.skill_id == version_skill_id)
    ]
    chosen = sorted(eligible, key=_note_sort_key, reverse=True)[:limit]
    return [
        NoteView(
            note_type=note.note_type,
            note_text=note.note_text,
            version=note.version,
            skill_id=note.skill_id,
        )
        for note in chosen
    ]


def summarize_recent_outcomes(
    votes: list[OutcomeVote],
    *,
    window: int,
) -> RecentOutcomes:
    """Window counts non-env votes only. Environment totals are lifetime counts."""
    env_total = sum(1 for vote in votes if vote.outcome == Outcome.env_or_auth_error)
    missing_total = sum(1 for vote in votes if vote.outcome == Outcome.missing_tool)
    ranked = [
        vote
        for vote in votes
        if vote.outcome in (Outcome.worked, Outcome.skill_wrong)
    ]
    ranked.sort(key=lambda vote: vote.created_at, reverse=True)
    recent = ranked[:window]
    return RecentOutcomes(
        window=window,
        worked=sum(1 for vote in recent if vote.outcome == Outcome.worked),
        skill_wrong=sum(1 for vote in recent if vote.outcome == Outcome.skill_wrong),
        env_or_auth_error_total=env_total,
        missing_tool_total=missing_total,
    )


def public_dump(model: BaseModel, *, expose_author: bool) -> dict:
    """JSON-ready dict. Drops author_caller_id everywhere when expose_author is false."""
    data = model.model_dump(mode="json")
    if not expose_author:
        _strip_author(data)
    return data


def _strip_author(value: object) -> None:
    if isinstance(value, dict):
        value.pop("author_caller_id", None)
        for child in value.values():
            _strip_author(child)
    elif isinstance(value, list):
        for child in value:
            _strip_author(child)


def _note_sort_key(note: NoteRecord) -> tuple[str, str]:
    return (note.created_at, note.id)


def _check_len(
    errors: list[FieldError],
    field: str,
    value: object,
    limit: int,
) -> None:
    if not isinstance(value, str):
        return
    if len(value) > limit:
        errors.append(
            FieldError(
                code=WriteGateCode.too_long,
                field=field,
                hint=f"{field} exceeds {limit} characters",
            )
        )


def _check_list(
    errors: list[FieldError],
    field: str,
    value: object,
    *,
    max_items: int,
    max_item_chars: int,
) -> None:
    if not isinstance(value, list):
        return
    if len(value) > max_items:
        errors.append(
            FieldError(
                code=WriteGateCode.too_many,
                field=field,
                hint=f"{field} exceeds {max_items} items",
            )
        )
    for index, item in enumerate(value):
        if not isinstance(item, str) or item == "":
            errors.append(
                FieldError(
                    code=WriteGateCode.empty,
                    field=f"{field}[{index}]",
                    hint=f"{field} items must be non-empty strings",
                )
            )
            continue
        if len(item) > max_item_chars:
            errors.append(
                FieldError(
                    code=WriteGateCode.too_long,
                    field=f"{field}[{index}]",
                    hint=f"{field} item exceeds {max_item_chars} characters",
                )
            )
