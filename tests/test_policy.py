"""Synthetic version-scoped signals and service-provided attribution snapshots."""

from dataclasses import replace
from math import inf, nan

import pytest

from skillforum import policy, schemas
from skillforum.schemas import (
    ConflictError, ForbiddenError, NotFoundError, Outcome, Role, VerifierSource, VoteRequest,
)


def _vote(outcome=Outcome.worked, verifier=VerifierSource.user, day=1):
    return policy.VoteSignal(outcome, f"2026-01-{day:02}T00:00:00.000000Z", verifier)


def _candidate(name, bm25, *votes):
    return policy.RankInput(name, bm25, is_latest=True, hidden=False, votes=votes)


@pytest.mark.parametrize("mode,one,established", [
    ("bayesian", 3 / 5, 102 / 109),
    ("raw", 1.0, 100 / 105),
])
def test_weighted_trust_and_ranking_reversal(settings, mode, one, established):
    cfg = settings.policy.model_copy(update={"ranking_mode": mode})
    assert policy.trust_score(cfg, 0, 0) == 0.5
    new = _candidate("new", -1, _vote())
    old = _candidate("established", -1, *([_vote()] * 100 + [_vote(Outcome.skill_wrong)] * 5))
    results = policy.rank_candidates(cfg, [new, old])
    scores = {r.skill_id: r.score_breakdown.trust_score for r in results}
    assert scores == pytest.approx({"new": one, "established": established})
    assert results[0].skill_id == ("established" if mode == "bayesian" else "new")


def test_configurable_priors_verifier_weights_and_blend(settings):
    cfg = settings.policy.model_copy(update={
        "prior_alpha": 1, "prior_beta": 3,
        "user_vote_weight": 0.8, "test_vote_weight": 1.2, "agent_self_weight": 0.2,
        "trust_weight": 0.7, "relevance_weight": 0.3,
    })
    assert policy.trust_score(cfg, 0, 0) == 0.25
    votes = [
        _vote(verifier=VerifierSource.agent_self), _vote(),
        _vote(Outcome.skill_wrong, VerifierSource.test),
        _vote(Outcome.skill_wrong, VerifierSource.agent_self),
    ]
    score = policy.score_skill(cfg, votes, norm_bm25=0.6)
    assert score.worked_weight == pytest.approx(1)
    assert score.wrong_weight == pytest.approx(1.4)
    assert score.trust_score == pytest.approx(2 / 6.4)
    assert score.final_score == pytest.approx(0.3 * 0.6 + 0.7 * (2 / 6.4))


@pytest.mark.parametrize("mode", ["bayesian", "raw"])
def test_zero_weight_signals_affect_recent_counts_only(settings, mode):
    cfg = settings.policy.model_copy(update={"ranking_mode": mode, "agent_self_weight": 0.0})
    candidate = _candidate("test", -1, _vote(verifier=VerifierSource.agent_self))
    result, = policy.rank_candidates(cfg, [candidate])
    assert result.score_breakdown.trust_score == 0.5
    assert result.score_breakdown.worked_weight == 0
    assert result.recent_outcomes.worked == 1


@pytest.mark.parametrize("mode", ["bayesian", "raw"])
def test_recent_window_and_neutral_environment_outcomes(settings, mode):
    cfg = settings.policy.model_copy(update={"recent_outcomes_window": 2, "ranking_mode": mode})
    signals = [_vote(Outcome.skill_wrong, day=4), _vote(day=1), _vote(Outcome.skill_wrong, day=2)]
    neutral = [_vote(Outcome.env_or_auth_error, day=5), _vote(Outcome.missing_tool, day=3),
               _vote(Outcome.env_or_auth_error, VerifierSource.test, day=6)]
    ranked, = policy.rank_candidates(cfg, [_candidate("test", -1, *signals, *neutral)])
    assert ranked.score_breakdown == policy.score_skill(cfg, signals, norm_bm25=1)
    assert ranked.score_breakdown.worked_weight == 1
    assert ranked.score_breakdown.wrong_weight == 2
    assert ranked.recent_outcomes.model_dump() == {
        "window": 2, "worked": 0, "skill_wrong": 2,
        "env_or_auth_error_total": 2, "missing_tool_total": 1,
    }
    assert policy.summarize_recent_outcomes is schemas.summarize_recent_outcomes


@pytest.mark.parametrize("raw,expected", [
    ([], []), ([-2.0], [1]), ([0.0, 0.0], [1, 1]), ([-1, -1], [1, 1]),
    ([-1, -4, -2.5], [0, 1, 0.5]), ([-3e-12, -2e-12, -1e-12], [1, 0.5, 0]),
    ([-1e308, 0, 1e308], [1, 0.5, 0]),
])
def test_negated_bm25_and_zero_spread(raw, expected):
    assert policy.normalize_bm25(raw) == pytest.approx(expected)


@pytest.mark.parametrize("value", [nan, inf, -inf])
def test_nonfinite_scores_are_rejected(value):
    with pytest.raises(ValueError):
        policy.normalize_bm25([-1, value])


def test_filtering_precedes_normalization_and_ties_are_stable(settings):
    latest = _candidate("latest", -3)
    other = _candidate("other", -3)
    hidden = replace(_candidate("hidden", -100), hidden=True)
    stale = replace(_candidate("stale", -0.01), is_latest=False)
    assert policy.rank_candidates(settings.policy, [hidden, stale]) == []
    inputs = [hidden, _candidate("weak", -1), latest, stale, other]
    ranked = policy.rank_candidates(settings.policy, inputs)
    assert [r.skill_id for r in ranked] == ["latest", "other", "weak"]
    assert [r.score_breakdown.norm_bm25 for r in ranked] == [1, 1, 0]


def _check(**changes):
    request = VoteRequest(
        search_id="search", outcome=changes.pop("outcome", Outcome.worked),
        verifier_source=changes.pop("verifier_source", VerifierSource.agent_self),
    )
    defaults = {
        "caller_id": "reader", "role": Role.agent, "skill_id": "version",
        "author_caller_id": "author", "duplicate": False,
        "search": policy.SearchAttribution("search", "reader", ("version", "child")),
    }
    policy.check_vote(request, **(defaults | changes))


@pytest.mark.parametrize("role", list(Role))
def test_search_owner_and_version_required_for_all_roles(role):
    source = VerifierSource.test if role == Role.test_runner else VerifierSource.user
    _check(role=role, verifier_source=source, skill_id="child")
    with pytest.raises(NotFoundError):
        _check(role=role, verifier_source=source, search=None)
    with pytest.raises(NotFoundError):
        _check(role=role, verifier_source=source,
               search=policy.SearchAttribution("wrong", "reader", ("version",)))
    with pytest.raises(ForbiddenError):
        _check(role=role, verifier_source=source, caller_id="someone_else")
    with pytest.raises(ForbiddenError):
        _check(role=role, verifier_source=source, skill_id="new_version")


@pytest.mark.parametrize("role", [Role.agent, Role.admin])
def test_test_verifier_is_exclusive_to_runner(role):
    with pytest.raises(ForbiddenError) as caught:
        _check(role=role, verifier_source=VerifierSource.test)
    assert caught.value.status_code == 403
    assert caught.value.code == "verifier_not_permitted"


@pytest.mark.parametrize("role", list(Role))
def test_self_upvote_block_is_caller_scoped_and_outcome_specific(role):
    with pytest.raises(ConflictError) as caught:
        _check(author_caller_id="reader", role=role)
    assert caught.value.status_code == 409 and caught.value.code == "self_upvote"
    for outcome in (Outcome.skill_wrong, Outcome.env_or_auth_error, Outcome.missing_tool):
        _check(author_caller_id="reader", role=role, outcome=outcome)


@pytest.mark.parametrize("outcome", list(Outcome))
def test_duplicate_is_per_caller_version_and_search_for_every_outcome(outcome):
    key = policy.vote_key("reader", "version", "search")
    assert key == ("reader", "version", "search")
    assert key != policy.vote_key("reader", "child", "search")
    assert key != policy.vote_key("reader", "version", "other")
    assert key != policy.vote_key("another", "version", "search")
    with pytest.raises(ConflictError) as caught:
        _check(duplicate=True, outcome=outcome)
    assert caught.value.status_code == 409 and caught.value.code == "duplicate_vote"
