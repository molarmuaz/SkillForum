"""Step 1 gate. Presets load, models round-trip, ceilings and note rules hold."""

from __future__ import annotations

import traceback
from pathlib import Path

import pytest
from pydantic import ValidationError

from skillforum import __version__
from skillforum.config import (
    MIN_PEPPER_BYTES,
    ConfigError,
    load_policy_file,
    load_settings,
    redact_text,
    redact_url,
)
from skillforum.schemas import (
    AuthError,
    ChildStub,
    ConflictCode,
    ConflictError,
    ForbiddenError,
    GateError,
    NoteCreate,
    NoteRecord,
    NoteType,
    NotFoundError,
    Outcome,
    OutcomeVote,
    RecentOutcomes,
    ScoreBreakdown,
    SearchRequest,
    SearchResponse,
    SideEffectLevel,
    SkillSubmit,
    SkillPatch,
    SkillView,
    WriteGateCode,
    behavioral_content_hash,
    enforce_note_bounds,
    enforce_problem_statement,
    enforce_skill_bounds,
    patch_kind,
    public_dump,
    resolve_search_limit,
    select_inline_notes,
    summarize_recent_outcomes,
)

ROOT = Path(__file__).resolve().parents[1]


def _rewrite(tmp_path: Path, old: str, new: str) -> Path:
    text = (ROOT / "org.toml").read_text(encoding="utf-8")
    assert old in text
    path = tmp_path / "policy.toml"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return path


def _sample_skill(**overrides: object) -> dict:
    payload = {
        "title": "Block casual leave",
        "description": "Block a full day on the calendar",
        "keywords": ["PTO", "casual leave", "time off"],
        "services": ["calendar"],
        "steps": "Open the calendar. Create an all-day event for <DATE>.",
        "side_effect_level": "non_idempotent",
    }
    payload.update(overrides)
    return payload


def _view() -> SkillView:
    breakdown = ScoreBreakdown(
        worked_weight=0.0,
        wrong_weight=0.0,
        trust_score=0.5,
        norm_bm25=1.0,
        final_score=0.825,
    )
    recent = RecentOutcomes(
        window=10,
        worked=0,
        skill_wrong=0,
        env_or_auth_error_total=0,
        missing_tool_total=0,
    )
    return SkillView(
        id="11111111-1111-4111-8111-111111111111",
        family_id="11111111-1111-4111-8111-111111111111",
        title="Block casual leave",
        description="Block a full day on the calendar",
        keywords=["PTO"],
        services=["calendar"],
        steps="Create an all-day event.",
        side_effect_level=SideEffectLevel.non_idempotent,
        version=1,
        content_hash="ab" * 32,
        trust_score=0.5,
        score_breakdown=breakdown,
        recent_outcomes=recent,
        author_caller_id="agent-1",
        matched_child=ChildStub(id="child", title="Payments variant"),
    )


def test_package_version() -> None:
    assert __version__ == "0.1.0"


def test_default_and_presets_load() -> None:
    default = load_policy_file(ROOT / "org.toml")
    local = load_policy_file(ROOT / "presets" / "org.local.toml")
    team = load_policy_file(ROOT / "presets" / "org.team.toml")

    assert default.validation.scrub_pii is True
    assert default.server.max_search_limit == 0
    assert default.policy.agent_self_weight == 0.25
    assert default.policy.ranking_mode == "bayesian"
    assert default.policy.require_approval is False
    assert default.search.semantic_search is False
    assert default.search.bm25_title_weight == 4.0
    assert default.search.bm25_keywords_weight == 3.0
    assert default.validation.max_title_chars == 120
    assert default.validation.max_keywords == 12
    assert default.validation.max_inline_notes == 3

    assert local.validation.scrub_pii is False
    assert local.policy.agent_self_weight == 0.25
    assert local.server.max_search_limit == 0

    assert team.validation.scrub_pii is True
    assert team.policy.agent_self_weight == 0.0
    assert team.server.max_search_limit == 20
    assert team.validation.allowed_emails == ("requests@example.com",)


def test_allowed_email_is_casefolded(tmp_path: Path) -> None:
    path = _rewrite(tmp_path, "allowed_emails = []",
                    'allowed_emails = ["Requests@Example.com", "requests@example.com"]')
    loaded = load_policy_file(path)
    assert loaded.validation.allowed_emails == ("requests@example.com",)
    with pytest.raises(TypeError):
        loaded.validation.allowed_emails[0] = "other@example.com"


def test_unimplemented_flags_fail_closed(tmp_path: Path) -> None:
    cases = [
        ("require_approval = false", "require_approval = true", "require_approval"),
        ("auto_hide = false", "auto_hide = true", "auto_hide"),
        ("semantic_search = false", "semantic_search = true", "semantic_search"),
    ]
    for old, new, token in cases:
        path = _rewrite(tmp_path, old, new)
        with pytest.raises(ConfigError) as caught:
            load_policy_file(path)
        assert token in str(caught.value)


def test_invalid_policy_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_policy_file(_rewrite(tmp_path, 'key_namespace = "skf"', 'key_namespace = "SKF"'))
    with pytest.raises(ConfigError):
        load_policy_file(
            _rewrite(tmp_path, "allowed_emails = []", 'allowed_emails = ["not-an-email"]')
        )
    with pytest.raises(ConfigError):
        load_policy_file(
            _rewrite(tmp_path, "max_search_limit = 0", "max_search_limit = 3")
        )
    text = (ROOT / "org.toml").read_text(encoding="utf-8")
    text = text.replace("relevance_weight = 0.65", "relevance_weight = 0.0", 1)
    text = text.replace("trust_weight = 0.35", "trust_weight = 0.0", 1)
    path = tmp_path / "weights.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_policy_file(path)


def test_pepper_is_required_and_never_echoed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SKILLFORUM_API_KEY_PEPPER", raising=False)
    with pytest.raises(ConfigError) as missing:
        load_settings(config_path=ROOT / "org.toml", db_path=tmp_path / "skillforum.db")
    assert "token_hex" in str(missing.value)

    short = "sekret-value"
    assert len(short.encode("utf-8")) < MIN_PEPPER_BYTES
    with pytest.raises(ConfigError) as caught:
        load_settings(
            config_path=ROOT / "org.toml",
            db_path=tmp_path / "skillforum.db",
            pepper=short,
        )
    assert short not in str(caught.value)
    assert "32" in str(caught.value)


def test_settings_repr_hides_pepper(settings) -> None:
    assert settings.pepper not in repr(settings)
    assert "REDACTED" in repr(settings)


def test_redaction_drops_secrets() -> None:
    secret = "s3cret-token"
    redacted_url = redact_url(f"postgres://app:{secret}@db.internal:5432/skillforum")
    assert secret not in redacted_url
    assert "app:***" in redacted_url
    assert "db.internal:5432" in redacted_url

    bearer = "Bearer abcdefghijklmnop"
    api_key = "sk-testFAKEtestFAKE"
    text = redact_text(f"{bearer} {api_key} password={secret}")
    assert "abcdefghijklmnop" not in text
    assert api_key not in text
    assert secret not in text
    assert "Bearer [REDACTED]" in text


def test_skill_submit_round_trip_and_rejects_spoofed_caller() -> None:
    payload = _sample_skill()
    model = SkillSubmit.model_validate(payload)
    assert model.model_dump(mode="json") == {**payload, "parent_skill_id": None}
    with pytest.raises(ValidationError):
        SkillSubmit.model_validate({**payload, "caller_id": "someone-else"})
    with pytest.raises(ValidationError):
        SkillSubmit.model_validate({**payload, "side_effect_level": "dangerous"})


def test_ceilings_reject_one_past_the_limit_without_echoing(settings) -> None:
    title_limit = settings.validation.max_title_chars
    ok = SkillSubmit.model_validate(_sample_skill(title="a" * title_limit))
    assert enforce_skill_bounds(settings, ok) == []

    too_long = "b" * (title_limit + 1)
    bad = SkillSubmit.model_validate(_sample_skill(title=too_long))
    errors = enforce_skill_bounds(settings, bad)
    assert errors[0].code == WriteGateCode.too_long
    assert errors[0].field == "title"
    assert too_long not in errors[0].hint

    keywords = [f"k{i}" for i in range(settings.validation.max_keywords + 1)]
    crowded = SkillSubmit.model_validate(_sample_skill(keywords=keywords))
    keyword_errors = enforce_skill_bounds(settings, crowded)
    assert keyword_errors[0].code == WriteGateCode.too_many
    assert keyword_errors[0].field == "keywords"

    note_limit = settings.validation.max_note_chars
    note = NoteCreate(note_type=NoteType.prerequisite, note_text="n" * (note_limit + 1))
    note_errors = enforce_note_bounds(settings, note)
    assert note_errors[0].field == "note_text"
    assert "n" * (note_limit + 1) not in note_errors[0].hint

    statement = "q" * (settings.search.max_problem_statement_chars + 1)
    statement_errors = enforce_problem_statement(settings, statement)
    assert statement_errors[0].field == "problem_statement"
    assert statement not in statement_errors[0].hint


def test_patch_kind_splits_metadata_from_behavior() -> None:
    assert patch_kind(SkillPatch.model_validate({}).model_fields_set) == "empty"
    assert patch_kind(SkillPatch.model_validate({"title": "Typo fix"}).model_fields_set) == "metadata"
    assert (
        patch_kind(SkillPatch.model_validate({"parent_skill_id": None}).model_fields_set)
        == "metadata"
    )
    assert patch_kind(SkillPatch.model_validate({"steps": "Do the new thing."}).model_fields_set) == "behavioral"
    both = SkillPatch.model_validate({"title": "Typo fix", "steps": "Do the new thing."})
    assert patch_kind(both.model_fields_set) == "behavioral"


def test_content_hash_ignores_metadata_and_is_stable() -> None:
    first = behavioral_content_hash("Create an event.", ["calendar"], "non_idempotent")
    second = behavioral_content_hash("Create an event.", ["calendar"], "non_idempotent")
    assert first == second
    assert len(first) == 64
    assert first != behavioral_content_hash("Create an event.", ["calendar"], "read_only")
    assert first != behavioral_content_hash("Create an event.", ["mail", "calendar"], "non_idempotent")


def test_inline_notes_carry_prerequisites_and_pin_failure_hints() -> None:
    notes = [
        NoteRecord("n1", "fam", "v1", 1, NoteType.failure_hint, "old breakage", "2026-01-01T00:00:00.000000Z"),
        NoteRecord("n2", "fam", "v1", 1, NoteType.prerequisite, "needs write scope", "2026-01-02T00:00:00.000000Z"),
        NoteRecord("n3", "fam", "v2", 2, NoteType.failure_hint, "still missing submit", "2026-01-04T00:00:00.000000Z"),
        NoteRecord("n4", "fam", "v2", 2, NoteType.prerequisite, "newer prerequisite", "2026-01-03T00:00:00.000000Z"),
        NoteRecord("n5", "other", "vx", 1, NoteType.prerequisite, "other family", "2026-01-05T00:00:00.000000Z"),
        NoteRecord("n6", "fam", "v1", 1, NoteType.prerequisite, "hidden", "2026-01-06T00:00:00.000000Z", hidden=True),
    ]
    selected = select_inline_notes(notes, family_id="fam", version_skill_id="v2", limit=3)
    assert [note.note_text for note in selected] == [
        "still missing submit",
        "newer prerequisite",
        "needs write scope",
    ]
    assert selected[1].version == 2
    assert selected[2].version == 1
    assert all(note.note_text != "old breakage" for note in selected)


def test_recent_outcomes_keep_environment_votes_out_of_the_window() -> None:
    votes = [
        OutcomeVote(Outcome.skill_wrong, "2026-01-01T00:00:00.000000Z"),
        OutcomeVote(Outcome.worked, "2026-01-02T00:00:00.000000Z"),
        OutcomeVote(Outcome.env_or_auth_error, "2026-01-03T00:00:00.000000Z"),
        OutcomeVote(Outcome.missing_tool, "2026-01-04T00:00:00.000000Z"),
        OutcomeVote(Outcome.env_or_auth_error, "2026-01-05T00:00:00.000000Z"),
    ]
    summary = summarize_recent_outcomes(votes, window=1)
    assert summary.window == 1
    assert summary.worked == 1
    assert summary.skill_wrong == 0
    assert summary.env_or_auth_error_total == 2
    assert summary.missing_tool_total == 1


def test_search_limit_defaults_and_clamps(settings) -> None:
    assert resolve_search_limit(None, settings) == 5
    assert resolve_search_limit(100, settings) == 100
    team = load_settings(
        config_path=ROOT / "presets" / "org.team.toml",
        db_path=settings.db_path,
        pepper=settings.pepper,
    )
    assert resolve_search_limit(100, team) == 20
    assert resolve_search_limit(None, team) == 5
    with pytest.raises(GateError) as caught:
        resolve_search_limit(0, settings)
    assert caught.value.status_code == 422
    assert caught.value.errors[0].code == WriteGateCode.out_of_range
    with pytest.raises(ValidationError):
        SearchRequest.model_validate({"problem_statement": "schedule PTO", "limit": 0})


def test_public_dump_omits_author_unless_asked() -> None:
    response = SearchResponse(search_id="search-1", results=[_view()])
    hidden = public_dump(response, expose_author=False)
    visible = public_dump(response, expose_author=True)
    assert "author_caller_id" not in hidden["results"][0]
    assert visible["results"][0]["author_caller_id"] == "agent-1"
    assert hidden["results"][0]["matched_via"] == "parent"


def test_domain_error_status_codes() -> None:
    assert AuthError("nope").status_code == 401
    forbidden = ForbiddenError("test verifier", code="verifier_not_permitted")
    assert forbidden.status_code == 403
    assert forbidden.code == "verifier_not_permitted"
    assert NotFoundError("missing").status_code == 404
    conflict = ConflictError("author", code=ConflictCode.self_upvote)
    assert conflict.status_code == 409
    assert conflict.code == "self_upvote"
    assert GateError("bounds").status_code == 422


@pytest.mark.parametrize("field", ["title", "description", "steps", "keywords",
                                   "services", "side_effect_level"])
def test_patch_rejects_explicit_null_even_in_mixed_edits(field):
    with pytest.raises(ValidationError, match=field):
        SkillPatch.model_validate({"parent_skill_id": None, field: None})
    assert SkillPatch().model_dump(exclude_unset=True) == {}
    assert SkillPatch(parent_skill_id=None).model_dump(exclude_unset=True) == {
        "parent_skill_id": None
    }


@pytest.mark.parametrize("replacement", [
    'max_title_chars = "synthetic-sensitive-value"',
    'synthetic-sensitive-value = 123',
    'max_title_chars = "synthetic-sensitive-value',
])
def test_bad_config_does_not_echo_input(tmp_path, replacement):
    path = _rewrite(tmp_path, "max_title_chars = 120", replacement)
    with pytest.raises(ConfigError) as caught:
        load_policy_file(path)
    assert "synthetic-sensitive-value" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("namespace", ["skf", "team_2", "a", "x" * 16])
def test_redaction_handles_configured_namespace(tmp_path, namespace):
    path = _rewrite(tmp_path, 'key_namespace = "skf"', f'key_namespace = "{namespace}"')
    prefix = load_policy_file(path).policy.key_namespace
    token = f"{prefix}.v1.abcdef12." + "A" * 52 + "===="
    assert redact_text(f"key {token} end") == f"key {prefix}.v1.[REDACTED] end"


@pytest.mark.parametrize("model", [SkillSubmit, SkillPatch])
@pytest.mark.parametrize("field,setting,kind", [
    ("title", "max_title_chars", "text"),
    ("description", "max_description_chars", "text"),
    ("steps", "max_steps_chars", "text"),
    ("keywords", "max_keywords", "count"),
    ("keywords", "max_keyword_chars", "item"),
    ("services", "max_services", "count"),
    ("services", "max_service_chars", "item"),
])
@pytest.mark.parametrize("extra", [0, 1])
def test_skill_field_boundaries(settings, model, field, setting, kind, extra):
    size = getattr(settings.validation, setting) + extra
    if kind == "count":
        value = [f"item{i}" for i in range(size)]
    elif kind == "item":
        value = ["x" * size]
    else:
        value = "x" * size
    payload = _sample_skill() if model is SkillSubmit else {}
    request = model.model_validate({**payload, field: value})
    errors = enforce_skill_bounds(settings, request)
    assert getattr(request, field) == value
    if extra:
        assert len(errors) == 1
        assert errors[0].field == (field + "[0]" if kind == "item" else field)
        assert errors[0].code == ("too_many" if kind == "count" else "too_long")
    else:
        assert errors == []


@pytest.mark.parametrize("extra", [0, 1])
def test_note_and_search_boundaries(settings, extra):
    text = "n" * (settings.validation.max_note_chars + extra)
    note = NoteCreate(note_type=NoteType.failure_hint, note_text=text)
    query = "q" * (settings.search.max_problem_statement_chars + extra)
    assert len(enforce_note_bounds(settings, note)) == extra
    assert len(enforce_problem_statement(settings, query)) == extra
    assert note.note_text == text


def test_inline_notes_order_across_types_before_limiting():
    notes = [
        NoteRecord("a", "f", "v2", 2, NoteType.failure_hint, "older", "2026-01-01"),
        NoteRecord("b", "f", "v2", 2, NoteType.failure_hint, "second", "2026-01-02"),
        NoteRecord("c", "f", "v1", 1, NoteType.prerequisite, "first", "2026-01-02"),
    ]
    for ordered in (notes, notes[::-1]):
        chosen = select_inline_notes(ordered, family_id="f", version_skill_id="v2", limit=2)
        assert [note.note_text for note in chosen] == ["first", "second"]
