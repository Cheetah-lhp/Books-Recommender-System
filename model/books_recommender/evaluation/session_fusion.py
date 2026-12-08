"""Pure ranking logic for a shared long-term/session benchmark.

All IDs passed here must already be canonical work IDs. The caller must prove
that both models were trained without the held-out targets.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any


def _unique(items: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(item) for item in items))


def fuse_rrf(
    long_term: Sequence[str],
    session: Sequence[str],
    *,
    session_weight: float,
    rank_constant: int = 60,
    limit: int = 20,
    seen: Sequence[str] = (),
) -> list[str]:
    """Fuse two ordered work-ID lists; preserve the long-term-only fallback."""
    if not 0 <= session_weight <= 1 or not math.isfinite(session_weight):
        raise ValueError("session_weight must be finite and in [0, 1]")
    if rank_constant <= 0 or limit <= 0:
        raise ValueError("rank_constant and limit must be positive")
    blocked = set(map(str, seen))
    long_term = [item for item in _unique(long_term) if item not in blocked]
    session = [item for item in _unique(session) if item not in blocked]
    if not session:
        return long_term[:limit]
    if not long_term:
        return session[:limit]
    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    for weight, ranking in ((1 - session_weight, long_term), (session_weight, session)):
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + weight / (rank_constant + rank)
            best_rank[item] = min(best_rank.get(item, rank), rank)
    return sorted(scores, key=lambda item: (-scores[item], best_rank[item], item))[:limit]


def evaluate(
    rankings: Mapping[str, Sequence[str]],
    truth: Mapping[str, str],
    *,
    k: int = 10,
) -> dict[str, float | int]:
    """Evaluate on every truth user, including users without recommendations."""
    if k <= 0 or not truth:
        raise ValueError("k must be positive and truth must contain users")
    ndcg = 0.0
    hits = 0
    served = 0
    recommended: set[str] = set()
    for user, target in truth.items():
        top = _unique(rankings.get(user, ()))[:k]
        served += bool(top)
        recommended.update(top)
        if str(target) in top:
            hits += 1
            ndcg += 1.0 / math.log2(top.index(str(target)) + 2)
    n = len(truth)
    return {
        "users": n,
        f"hit_rate@{k}": hits / n,
        f"ndcg@{k}": ndcg / n,
        "served_share": served / n,
        f"distinct_works@{k}": len(recommended),
    }


def fuse_cohort(
    long_term: Mapping[str, Sequence[str]],
    session: Mapping[str, Sequence[str]],
    truth: Mapping[str, str],
    *,
    session_weight: float,
    seen: Mapping[str, Sequence[str]] | None = None,
    k: int = 10,
) -> dict[str, list[str]]:
    """Rank the same users and remove works seen before each held-out target."""
    seen = seen or {}
    for user, target in truth.items():
        if str(target) in set(map(str, seen.get(user, ()))):
            raise ValueError(f"held-out target appears in visible history for user {user}")
    return {
        user: fuse_rrf(
            long_term.get(user, ()),
            session.get(user, ()),
            session_weight=session_weight,
            seen=seen.get(user, ()),
            limit=k,
        )
        for user in truth
    }


def tune_on_validation(
    long_term: Mapping[str, Sequence[str]],
    session: Mapping[str, Sequence[str]],
    truth: Mapping[str, str],
    *,
    seen: Mapping[str, Sequence[str]] | None = None,
    weights: Sequence[float] = (0.25, 0.5, 0.75),
    k: int = 10,
) -> dict[str, Any]:
    """Select one weight on validation; test data is never an input."""
    trials = []
    for weight in weights:
        rankings = fuse_cohort(
            long_term, session, truth, session_weight=weight, seen=seen, k=k
        )
        trials.append({"session_weight": weight, "metrics": evaluate(rankings, truth, k=k)})
    selected = max(
        trials,
        key=lambda trial: (
            trial["metrics"][f"ndcg@{k}"],
            trial["metrics"][f"hit_rate@{k}"],
            -trial["session_weight"],
        ),
    )
    return {"selected": selected, "trials": trials}


def release_gate(
    incumbent: Mapping[str, float | int],
    candidate: Mapping[str, float | int],
    *,
    k: int = 10,
    min_users: int = 200,
    same_cohort: bool = False,
    leakage_audit_passed: bool = False,
) -> dict[str, Any]:
    """Allow the web switch only after a verified common held-out test improves."""
    if incumbent["users"] != candidate["users"]:
        raise ValueError("models must be evaluated on the same users")
    checks = {
        "same_cohort": same_cohort,
        "leakage_audit_passed": leakage_audit_passed,
        "enough_users": int(candidate["users"]) >= min_users,
        "ndcg_improved": candidate[f"ndcg@{k}"] > incumbent[f"ndcg@{k}"],
        "served_share_preserved": candidate["served_share"] >= incumbent["served_share"],
    }
    return {"enabled": all(checks.values()), "checks": checks}
