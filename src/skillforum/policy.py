"""Pure ranking and attribution rules. The service supplies trusted, version-scoped data."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import fsum, isfinite

from skillforum.config import PolicySettings
from skillforum.schemas import (
    ConflictCode, ConflictError, ForbiddenError, NotFoundError, Outcome, OutcomeVote,
    RecentOutcomes, Role, ScoreBreakdown, VerifierSource, VoteRequest,
    summarize_recent_outcomes as summarize_recent_outcomes,
)


@dataclass(frozen=True)
class VoteSignal(OutcomeVote):
    verifier_source: VerifierSource


@dataclass(frozen=True)
class RankInput:
    """One distinct parent version after lexical retrieval and child-hit grouping."""

    skill_id: str
    bm25: float
    is_latest: bool
    hidden: bool
    votes: Sequence[VoteSignal]


@dataclass(frozen=True)
class RankedSkill:
    skill_id: str
    score_breakdown: ScoreBreakdown
    recent_outcomes: RecentOutcomes


def normalize_bm25(scores: Sequence[float]) -> list[float]:
    """SQLite sorts lowest first. Equally relevant matches share full lexical credit."""
    if not scores:
        return []
    if not all(isfinite(score) for score in scores):
        raise ValueError("BM25 scores must be finite")
    relevance = [-score for score in scores]
    low, high = min(relevance), max(relevance)
    if high == low:
        return [1.0] * len(scores)
    if not isfinite(high - low):
        # Opposite-sign finite endpoints can overflow when subtracted.
        low, high = low / 2, high / 2
        relevance = [value / 2 for value in relevance]
    return [(value - low) / (high - low) for value in relevance]


def trust_score(policy: PolicySettings, worked: float, wrong: float) -> float:
    """Compute trust from weighted counts, including the raw no-evidence fallback."""
    if policy.ranking_mode == "bayesian":
        worked += policy.prior_alpha
        wrong += policy.prior_beta
    total = worked + wrong
    return worked / total if total else 0.5


def score_skill(
    policy: PolicySettings, votes: Sequence[VoteSignal], *, norm_bm25: float
) -> ScoreBreakdown:
    weights = {
        VerifierSource.agent_self: policy.agent_self_weight,
        VerifierSource.user: policy.user_vote_weight,
        VerifierSource.test: policy.test_vote_weight,
    }
    worked = fsum(weights[v.verifier_source] for v in votes if v.outcome == Outcome.worked)
    wrong = fsum(weights[v.verifier_source] for v in votes if v.outcome == Outcome.skill_wrong)
    trust = trust_score(policy, worked, wrong)
    return ScoreBreakdown(
        worked_weight=worked, wrong_weight=wrong, trust_score=trust, norm_bm25=norm_bm25,
        final_score=policy.relevance_weight * norm_bm25 + policy.trust_weight * trust,
    )


def rank_candidates(policy: PolicySettings, candidates: Sequence[RankInput]) -> list[RankedSkill]:
    """Filter before normalization. Preserve input order on ties, before the service limits."""
    visible = [c for c in candidates if c.is_latest and not c.hidden]
    normalized = normalize_bm25([c.bm25 for c in visible])
    ranked = [
        RankedSkill(
            c.skill_id,
            score_skill(policy, c.votes, norm_bm25=relevance),
            summarize_recent_outcomes(list(c.votes), window=policy.recent_outcomes_window),
        )
        for c, relevance in zip(visible, normalized, strict=True)
    ]
    return sorted(ranked, key=lambda item: item.score_breakdown.final_score, reverse=True)


@dataclass(frozen=True)
class SearchAttribution:
    """Snapshot from the searches table, including returned child version ids."""

    search_id: str
    caller_id: str
    returned_skill_ids: tuple[str, ...]


def vote_key(caller_id: str, skill_id: str, search_id: str) -> tuple[str, str, str]:
    """Column order matches the votes uniqueness constraint."""
    return caller_id, skill_id, search_id


def check_vote(
    request: VoteRequest,
    *,
    caller_id: str,
    role: Role,
    skill_id: str,
    author_caller_id: str,
    search: SearchAttribution | None,
    duplicate: bool,
) -> None:
    """Validate one vote. Check vote_key existence and insert in the same transaction."""
    if request.verifier_source == VerifierSource.test and role != Role.test_runner:
        raise ForbiddenError("Only test runners may report test results", code="verifier_not_permitted")
    if search is None or search.search_id != request.search_id:
        raise NotFoundError("Search not found")
    if search.caller_id != caller_id or skill_id not in search.returned_skill_ids:
        raise ForbiddenError("Vote not attributable to this search", code="search_not_eligible")
    if request.outcome == Outcome.worked and author_caller_id == caller_id:
        raise ConflictError("Authors cannot upvote their own skills", code=ConflictCode.self_upvote)
    if duplicate:
        raise ConflictError("Vote already recorded", code=ConflictCode.duplicate_vote)
