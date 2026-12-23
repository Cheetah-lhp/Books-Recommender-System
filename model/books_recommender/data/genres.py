"""Vote-weighted genre denoising, Bayesian confidence smoothing, and IDF helpers."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Set as AbstractSet

BROAD_GENRES: frozenset[str] = frozenset({"fiction", "non-fiction"})
DEFAULT_MIN_SHARE: float = 0.05
DEFAULT_POPULARITY_MIN_SHARE: float = 0.15
DEFAULT_SECONDARY_PROMOTE_SHARE: float = 0.20
DEFAULT_SMOOTHING_VOTES: float = 10.0


def compute_genre_distribution(
    raw_votes: Mapping[str, int | float] | Iterable[tuple[str, int | float]],
    *,
    min_share: float = DEFAULT_MIN_SHARE,
    smoothing_votes: float = DEFAULT_SMOOTHING_VOTES,
) -> tuple[dict[str, float], dict[str, float]]:
    """Convert raw ``(genre, votes)`` counts into denoised shares and smoothed weights.

    1. Drops non-positive votes (``votes <= 0``) and blank genre names.
    2. Computes internal share ``v_{i,g} / sum_{g'} v_{i,g'}`` and drops crowd noise
       below ``min_share`` (always retaining the highest-vote genre if any positive vote exists).
    3. Renormalizes kept shares ``p_{i,g}`` so they sum to ``1.0``.
    4. Applies Bayesian shrinkage ``p_tilde_{i,g} = p_{i,g} * V_i / (V_i + m)`` with ``m = smoothing_votes``.

    Returns ``(shares, smoothed_weights)`` ordered by descending votes then genre name.
    """
    items = raw_votes.items() if isinstance(raw_votes, Mapping) else raw_votes
    aggregated: dict[str, float] = {}
    for raw_genre, raw_vote in items:
        if raw_genre is None or raw_vote is None:
            continue
        genre = str(raw_genre).strip().lower()
        if not genre:
            continue
        try:
            vote = float(raw_vote)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(vote) or vote <= 0.0:
            continue
        aggregated[genre] = aggregated.get(genre, 0.0) + vote

    if not aggregated:
        return {}, {}

    total_votes = sum(aggregated.values())
    if total_votes <= 0.0:
        return {}, {}

    max_vote = max(aggregated.values())
    threshold = max(0.0, float(min_share))
    kept = [
        (genre, vote)
        for genre, vote in aggregated.items()
        if (vote / total_votes) >= threshold or vote >= max_vote
    ]
    kept.sort(key=lambda pair: (-pair[1], pair[0]))

    kept_total = sum(vote for _, vote in kept)
    m = max(0.0, float(smoothing_votes))
    confidence = total_votes / (total_votes + m) if (total_votes + m) > 0.0 else 1.0

    shares: dict[str, float] = {}
    weights: dict[str, float] = {}
    for genre, vote in kept:
        share = vote / kept_total
        shares[genre] = share
        weights[genre] = share * confidence
    return shares, weights


def select_primary_genre(
    shares: Mapping[str, float],
    *,
    promote_share: float = DEFAULT_SECONDARY_PROMOTE_SHARE,
    broad_genres: AbstractSet[str] = BROAD_GENRES,
) -> str | None:
    """Pick a representative primary genre, promoting a specific sub-genre over ``fiction``/``non-fiction``."""
    if not shares:
        return None
    ordered = sorted(
        ((str(g).strip().lower(), float(s)) for g, s in shares.items() if float(s) > 0.0),
        key=lambda pair: (-pair[1], pair[0]),
    )
    if not ordered:
        return None
    top_genre, _ = ordered[0]
    if top_genre in broad_genres:
        for genre, share in ordered[1:]:
            if genre not in broad_genres and share >= float(promote_share):
                return genre
    return top_genre


def compute_idf_weights(doc_freqs: Mapping[str, int | float], total_docs: int) -> dict[str, float]:
    """Smooth IDF ``log((N + 1) / (df + 1)) + 1.0`` (strictly >= 1.0 even on small catalogs)."""
    n_docs = max(int(total_docs), 1)
    idf: dict[str, float] = {}
    for raw_genre, df in doc_freqs.items():
        genre = str(raw_genre).strip().lower()
        if not genre:
            continue
        freq = min(max(float(df), 0.0), float(n_docs))
        idf[genre] = math.log((n_docs + 1.0) / (freq + 1.0)) + 1.0
    return idf


def l2_normalize_genre_vector(
    weights: Mapping[str, float],
    idf: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Apply optional IDF weights to smoothed genre weights and L2-normalize."""
    if not weights:
        return {}
    scaled: dict[str, float] = {}
    norm_sq = 0.0
    for genre, weight in weights.items():
        w = float(weight)
        if w <= 0.0:
            continue
        factor = float(idf.get(genre, 1.0)) if idf is not None else 1.0
        val = w * factor
        if val > 0.0:
            scaled[genre] = val
            norm_sq += val * val
    if norm_sq <= 1e-24:
        return {}
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return {genre: val * inv_norm for genre, val in scaled.items()}
