"""Serve the ALS/content/popularity RRF weights selected on Kaggle validation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

RANK_CONSTANT = 60
WEIGHTS = {"als": 0.35, "content": 0.25, "popularity": 0.40}
SOURCE_RUN_ID = "kaggle-full-20261204T002229Z"


def reciprocal_rank_scores(
    rankings: Mapping[str, Sequence[int]],
    *,
    rank_constant: int = RANK_CONSTANT,
    weights: Mapping[str, float] = WEIGHTS,
) -> dict[int, float]:
    """Sum source contributions once per item, using one-based ranks."""
    if rank_constant <= 0 or set(weights) != set(WEIGHTS):
        raise ValueError("Invalid RRF parameters")
    scores: dict[int, float] = {}
    for source in ("als", "content", "popularity"):
        seen: set[int] = set()
        for rank, item in enumerate(rankings.get(source, ()), start=1):
            if item in seen:
                continue
            seen.add(item)
            scores[item] = scores.get(item, 0.0) + float(weights[source]) / (
                rank_constant + rank
            )
    return scores
