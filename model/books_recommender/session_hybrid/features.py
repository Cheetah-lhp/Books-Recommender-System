"""Single-user version of notebook 02's candidate pool, ranker features and weighted hybrid.

Item index 0 is padding. ``history`` is chronological (newest last) with one entry per work.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import scipy.sparse as sp

SEQ_MODELS = ("sasrec", "sasrec_f", "bert4rec")
ITEM_FEATS = (
    "log_train_pop",
    "log_ratings",
    "avg_rating",
    "pub_year",
    "log_pop_interactions",
    "n_editions",
)
CONTEXT_ATTRS = (
    ("same_author", "author_idx"),
    ("same_series", "series_idx"),
    ("same_genre", "genre_idx"),
)
FEATS = (
    ["covis", "covis_rank", "covis_links", "covis_n_cands"]
    + [c for n in SEQ_MODELS for c in (n, f"{n}_rank")]
    + ["hist_len", "last_gap_h"]
    + [name for name, _ in CONTEXT_ATTRS]
    + ["genre_sim"]
    + list(ITEM_FEATS)
)
LEGACY_FEATS = [f for f in FEATS if f != "genre_sim"]


def covis_scores(
    weights: sp.csr_matrix, history: np.ndarray, last_n: int, decay: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``(items, scores, links)`` for every non-history item linked to the last ``last_n`` items.

    ``items`` is sorted ascending; ``scores`` is the decayed sum of similarities and ``links``
    the number of context items pointing at the candidate.
    """
    context = history[-last_n:]
    empty = np.empty(0, np.float32)
    if len(context) == 0:
        return np.empty(0, np.int64), empty, empty
    rows = weights[context]
    # newest item has weight 1, the one before it ``decay``, then decay**2, ...
    w = np.power(decay, np.arange(len(context))[::-1]).astype(np.float32)
    per_entry = np.repeat(w, np.diff(rows.indptr))
    items, inverse = np.unique(rows.indices, return_inverse=True)
    scores = np.bincount(inverse, weights=rows.data * per_entry, minlength=len(items))
    links = np.bincount(inverse, minlength=len(items))
    keep = ~np.isin(items, history) & (items > 0) & (scores > 0)
    return (
        items[keep].astype(np.int64),
        scores[keep].astype(np.float32),
        links[keep].astype(np.float32),
    )


def top_items(items: np.ndarray, scores: np.ndarray, k: int) -> np.ndarray:
    """Items of the ``k`` highest scores, ties broken by the smaller item index."""
    return items[np.lexsort((items, -scores))[:k]]


def rank_within(score: np.ndarray) -> np.ndarray:
    """1 = best. ``score`` follows the pool order (item ascending), which breaks ties."""
    order = np.argsort(-score, kind="stable")
    out = np.empty(len(score), np.float32)
    out[order] = np.arange(1, len(score) + 1)
    return out


def minmax(score: np.ndarray) -> np.ndarray:
    if len(score) == 0:
        return score.astype(np.float32)
    lo, hi = score.min(), score.max()
    if not hi > lo:
        return np.zeros(len(score), np.float32)
    return ((score - lo) / max(hi - lo, 1e-12)).astype(np.float32)


def lookup(items: np.ndarray, values: np.ndarray, wanted: np.ndarray) -> np.ndarray:
    """``values`` of ``wanted`` in the sorted ``items`` array, 0 when absent."""
    out = np.zeros(len(wanted), np.float32)
    if len(items):
        pos = np.clip(np.searchsorted(items, wanted), 0, len(items) - 1)
        hit = items[pos] == wanted
        out[hit] = values[pos[hit]]
    return out


def genre_profile_similarity(
    pool: np.ndarray,
    context: np.ndarray,
    item_table: dict[str, np.ndarray],
    decay: float = 0.8,
) -> np.ndarray:
    """Cosine similarity between each candidate's genre vector and the decayed session genre profile."""
    n = len(pool)
    if n == 0 or len(context) == 0:
        return np.zeros(n, np.float32)
    w = np.power(float(decay), np.arange(len(context))[::-1]).astype(np.float32)
    genre_vec = item_table.get("genre_vec")
    if genre_vec is not None:
        profile = w @ genre_vec[context]
        norm = float(np.linalg.norm(profile))
        if norm <= 1e-12:
            return np.zeros(n, np.float32)
        profile = (profile / norm).astype(np.float32)
        return (genre_vec[pool] @ profile).astype(np.float32)

    genre_idx = item_table["genre_idx"]
    ctx_g = genre_idx[context]
    valid = ctx_g > 0
    if not valid.any():
        return np.zeros(n, np.float32)
    max_g = int(max(ctx_g.max(), genre_idx[pool].max() if n else 0))
    hist = np.bincount(ctx_g[valid], weights=w[valid], minlength=max_g + 1).astype(np.float32)
    hist[0] = 0.0
    norm = float(np.linalg.norm(hist))
    if norm <= 1e-12:
        return np.zeros(n, np.float32)
    hist /= norm
    cand_g = genre_idx[pool]
    return np.where(cand_g > 0, hist[np.clip(cand_g, 0, max_g)], 0.0).astype(np.float32)


def feature_matrix(
    pool: np.ndarray,
    covis: tuple[np.ndarray, np.ndarray, np.ndarray],
    seq_scores: dict[str, np.ndarray],
    history: np.ndarray,
    hist_len: int,
    last_gap_h: float,
    item_table: dict[str, np.ndarray],
    last_n: int,
    decay: float = 0.8,
    feat_names: list[str] | tuple[str, ...] = FEATS,
) -> np.ndarray:
    """``(len(pool), len(feat_names))`` float32 matrix; ``pool`` must be sorted ascending, unique."""
    c_items, c_scores, c_links = covis
    n = len(pool)
    columns: dict[str, np.ndarray] = {}
    cov = lookup(c_items, c_scores, pool)
    columns["covis"] = cov
    columns["covis_rank"] = np.where(cov > 0, rank_within(cov), 1e4)
    columns["covis_links"] = lookup(c_items, c_links, pool)
    columns["covis_n_cands"] = np.full(n, len(c_items))
    for name in SEQ_MODELS:
        columns[name] = seq_scores[name]
        columns[f"{name}_rank"] = rank_within(seq_scores[name])
    columns["hist_len"] = np.full(n, hist_len)
    columns["last_gap_h"] = np.full(n, last_gap_h)
    context = history[-last_n:]
    for feat, attr in CONTEXT_ATTRS:
        table = item_table[attr]
        candidate = table[pool]
        same = (candidate[:, None] == table[context][None, :]).sum(1)
        columns[feat] = np.where(candidate > 0, same, 0)
    if "genre_sim" in feat_names:
        columns["genre_sim"] = genre_profile_similarity(pool, context, item_table, decay)
    for feat in ITEM_FEATS:
        columns[feat] = item_table[feat][pool]
    return np.stack([np.asarray(columns[f], np.float32) for f in feat_names], axis=1)


def bucket_beta(hist_len: int, edges: list[int], betas: list[float], default: float) -> float:
    """Co-visitation share of the dynamic weighted hybrid for this history length."""
    bucket = int(np.digitize(hist_len, edges[1:-1], right=True))
    return betas[bucket] if bucket < len(betas) else default


def weighted_scores(covis: np.ndarray, seq: np.ndarray, beta: float) -> np.ndarray:
    return beta * minmax(covis) + (1 - beta) * minmax(seq)
