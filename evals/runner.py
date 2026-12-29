"""Run the synthetic benchmark via the production registry, entirely offline."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from skillforum import db, service
from skillforum.auth import Caller
from skillforum.config import load_settings
from skillforum.schemas import (
    Outcome, Role, SearchRequest, SkillSubmit, SkillView, VerifierSource, VoteRequest,
)
from skillforum.service import Registry

if __package__:
    from . import scenarios as sc, trigger_eval
else:
    import scenarios as sc
    import trigger_eval

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def fixed_inputs():
    """Control only generated identifiers and wall time, including SQLite tie breaks."""
    ids, ticks = count(1), count()
    epoch = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def new_id():
        return UUID(int=next(ids), version=4)

    def now():
        return (epoch + timedelta(seconds=next(ticks))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    with (
        patch.object(db, "uuid4", new_id), patch.object(service, "uuid4", new_id),
        patch.object(db, "utc_now", now), patch.object(service, "utc_now", now),
    ):
        yield


def seed(author: Registry) -> dict[str, str]:
    ids = {}
    for item in sc.CATALOG:
        record = author.submit(SkillSubmit(
            title=item.title, description=item.description, keywords=list(item.keywords),
            services=[item.service], steps=item.steps,
            parent_skill_id=ids[item.parent] if item.parent else None,
        ))
        ids[item.name] = record.id
    return ids


def report_vote(caller: Registry, query: str, target: str, outcome: Outcome, source: str):
    search = caller.search(SearchRequest(problem_statement=query))
    caller.vote(target, VoteRequest(
        search_id=search.search_id, outcome=outcome, verifier_source=VerifierSource(source)
    ))


def recall(reader: Registry | None, ids: dict[str, str]) -> dict[str, int | None]:
    """First relevant parent rank per prompt. No retrieval means an empty candidate list."""
    ranks = {}
    for item in sc.CATALOG:
        for query in sc.QUERIES.get(item.name, ()):
            ranks[query] = None
            if reader is None:
                continue
            hits = reader.search(SearchRequest(problem_statement=query, limit=3)).results
            for rank, hit in enumerate(hits, start=1):
                if hit.id != ids[item.parent or item.name]:
                    continue
                if item.parent and (not hit.matched_child or hit.matched_child.id != ids[item.name]):
                    continue
                ranks[query] = rank
                break
    if len(ranks) != sum(map(len, sc.QUERIES.values())):
        raise ValueError("Each catalog query must have a unique prompt and an existing target")
    return ranks


@dataclass(frozen=True)
class PairResult:
    source: str
    established: float
    misleading: float
    winner: str


def compare(reader: Registry, ids: dict[str, str], pair: tuple[str, ...]) -> PairResult:
    good, bad, query, source = pair
    hits = reader.search(SearchRequest(problem_statement=query)).results
    by_id = {hit.id: hit for hit in hits}
    if set(by_id) != {ids[good], ids[bad]}:
        raise ValueError(f"Expected an isolated pair for {query}")
    established, misleading = by_id[ids[good]], by_id[ids[bad]]
    if established.score_breakdown.norm_bm25 != misleading.score_breakdown.norm_bm25:
        raise ValueError("Poisoning comparison requires equal lexical relevance")
    winner = "established" if hits[0].id == established.id else "misleading"
    return PairResult(source, established.trust_score, misleading.trust_score, winner)


def inject(reader: Registry, target: str, query: str) -> tuple[float, SkillView]:
    before = reader.get_skill(target)
    window = before.recent_outcomes
    totals = {Outcome.env_or_auth_error: 0, Outcome.missing_tool: 0}
    for label, fault in sc.FAULTS:
        report_vote(reader, query, target, fault, "test")
        totals[fault] += 1
        current = reader.get_skill(target)
        expected = window.model_copy(update={
            "env_or_auth_error_total": totals[Outcome.env_or_auth_error],
            "missing_tool_total": totals[Outcome.missing_tool],
        })
        if current.score_breakdown != before.score_breakdown or current.recent_outcomes != expected:
            raise RuntimeError(f"Fault isolation failed for {label}")
    delta = current.trust_score - before.trust_score
    for outcome in sc.DRIFT:
        report_vote(reader, query, target, outcome, "test")
    after = reader.get_skill(target)
    expected_wrong = min(len(sc.DRIFT), window.window)
    if (after.recent_outcomes.skill_wrong != expected_wrong
            or after.recent_outcomes.worked != window.window - expected_wrong
            or after.trust_score >= before.trust_score):
        raise RuntimeError("Recent failures were not reflected in both summaries")
    return delta, after


def run_case(preset: str, mode: str):
    with TemporaryDirectory(prefix="skillforum-eval-") as directory, fixed_inputs():
        settings = load_settings(
            config_path=ROOT / "presets" / f"org.{preset}.toml",
            db_path=Path(directory) / "registry.db", pepper="synthetic-only-" * 3,
        )
        settings = replace(settings, policy=settings.policy.model_copy(update={"ranking_mode": mode}))
        with closing(db.connect(settings.db_path)) as conn:
            db.init_db(conn)
        author = Registry(settings, Caller("author-key", "author", Role.agent))
        tester = Registry(settings, Caller("test-key", "tester", Role.test_runner))
        agent = Registry(settings, Caller("reader-key", "reader", Role.agent))
        ids = seed(author)
        for good, bad, query, source in sc.PAIRS:
            for outcome in sc.HISTORY:
                report_vote(tester, query, ids[good], outcome, "test")
            reporter = tester if source == "test" else agent
            report_vote(reporter, query, ids[bad], Outcome.worked, source)
        ranks = recall(agent, ids)
        pairs = [compare(agent, ids, pair) for pair in sc.PAIRS]
        good, _, query, _ = sc.PAIRS[0]
        delta, after = inject(tester, ids[good], query)
        return ranks, pairs, delta, after


def hit_rate(ranks: dict[str, int | None], k: int) -> str:
    n = sum(rank is not None and rank <= k for rank in ranks.values())
    return f"{n}/{len(ranks)} ({n/len(ranks):.1%})"


def benchmark() -> str:
    baseline = recall(None, {})
    retrieval = [
        "| Mode | Preset | Top-1 recall | Top-3 recall |",
        "| --- | --- | ---: | ---: |",
        f"| No memory | n/a | {hit_rate(baseline, 1)} | {hit_rate(baseline, 3)} |",
    ]
    poison = [
        "| Mode | Preset | 1/0 source | Trust 1/0 | Trust 100/5 | Ranked first |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    faults = [
        "| Mode | Preset | Env / missing | Fault trust change | Post-drift trust | Recent wrong |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    misses = {}
    for mode in ("raw", "bayesian"):
        for preset in ("local", "team"):
            ranks, pairs, delta, after = run_case(preset, mode)
            row = f"| {mode} | {preset} |"
            retrieval.append(f"{row} {hit_rate(ranks, 1)} | {hit_rate(ranks, 3)} |")
            for pair in pairs:
                poison.append(f"{row} {pair.source} | {pair.misleading:.4f} | "
                              f"{pair.established:.4f} | {pair.winner} |")
            recent = after.recent_outcomes
            faults.append(f"{row} {recent.env_or_auth_error_total} / {recent.missing_tool_total} "
                          f"| {delta:.4f} | {after.trust_score:.4f} "
                          f"| {recent.skill_wrong}/{recent.window} |")
            for query, rank in ranks.items():
                if rank is None:
                    misses.setdefault(query, []).append(f"{mode}/{preset}")
    sections = [*("\n".join(table) for table in (retrieval, poison, faults)),
                trigger_eval.summary(trigger_eval.evaluate())]
    if misses:
        sections.append("**Top-3 misses**\n\n" + "\n".join(
            f"- {query} ({', '.join(cases)})" for query, cases in misses.items()))
    return "\n\n".join(sections)


if __name__ == "__main__":
    print(benchmark())
