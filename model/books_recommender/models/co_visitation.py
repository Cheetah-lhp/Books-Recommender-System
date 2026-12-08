"""Session Co-visitation: item neighbours from in-session event pairs.

Training uses ONLY train-region events (never val/test targets). Pair weights follow the
slide, with book-domain proxies for the web events:

- weak -> weak     : recency decay ``exp(-(d-1)/tau)`` over position distance ``d``
- weak -> strong   : x6 for the next ``weak_strong_near_positions`` events, x3 otherwise
- strong -> strong : x3 with the same recency decay
- every pair must be within ``pair_window_days``; only the last ``window`` events of a
  session are paired; the table is symmetric ("often go together").

Memory guard: pairs are packed as int64 ``a * (V+1) + b`` and accumulated shard by shard
(``a % shards``) with periodic per-item pruning, so peak RAM is bounded by one shard.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np

ETYPE_WEAK = 1
ETYPE_STRONG = 2


def _train_stream(stream: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    mask = stream["region"] == 0
    item = stream["item"][mask]
    etype = stream["etype"][mask]
    time = stream["time"][mask]
    sess = stream["sess_start"][mask]  # equal value == same session
    return {"item": item, "etype": etype, "time": time, "sess": sess}


def _chunks(sess: np.ndarray, chunk_events: int) -> Iterator[tuple[int, int]]:
    """Yield [start, stop) ranges that never split a session."""
    n = len(sess)
    start = 0
    while start < n:
        stop = min(start + chunk_events, n)
        if stop < n:
            while stop < n and sess[stop] == sess[stop - 1]:
                stop += 1
        yield start, stop
        start = stop


def _pairs_for_chunk(
    item: np.ndarray,
    etype: np.ndarray,
    time: np.ndarray,
    sess: np.ndarray,
    cfg: dict[str, Any],
    num_items: int,
    shard: int,
    shards: int,
) -> tuple[np.ndarray, np.ndarray]:
    window = int(cfg["window"])
    tau = float(cfg["tau"])
    near = int(cfg["weak_strong_near_positions"])
    max_dt = int(float(cfg["pair_window_days"]) * 86400)
    n = len(item)
    if n < 2:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float32)
    boundary = np.r_[True, sess[1:] != sess[:-1]]
    starts = np.flatnonzero(boundary)
    lengths = np.diff(np.r_[starts, n])
    ends = np.repeat(starts + lengths, lengths)  # exclusive end of each event's session
    from_end = ends - np.arange(n) - 1  # 0 = last event of the session
    in_window = from_end < window

    keys: list[np.ndarray] = []
    weights: list[np.ndarray] = []
    base = np.int64(num_items + 1)
    for d in range(1, window):
        left = np.arange(0, n - d)
        right = left + d
        ok = (sess[left] == sess[right]) & in_window[left] & (item[left] != item[right])
        if not ok.any():
            if not (sess[left] == sess[right]).any():
                break
            continue
        left, right = left[ok], right[ok]
        dt = time[right] - time[left]
        ok = (dt >= 0) & (dt <= max_dt)
        left, right = left[ok], right[ok]
        if len(left) == 0:
            continue
        et_l, et_r = etype[left], etype[right]
        decay = np.exp(-(d - 1) / tau)
        w = np.zeros(len(left), dtype=np.float64)
        ww = (et_l == ETYPE_WEAK) & (et_r == ETYPE_WEAK)
        ws = (et_l == ETYPE_WEAK) & (et_r == ETYPE_STRONG)
        ss = (et_l == ETYPE_STRONG) & (et_r == ETYPE_STRONG)
        w[ww] = decay
        w[ws] = (
            float(cfg["weak_strong_weight"]) if d <= near else float(cfg["weak_strong_far_weight"])
        )
        w[ss] = float(cfg["strong_strong_weight"]) * decay
        positive = w > 0
        a, b, w = (
            item[left][positive].astype(np.int64),
            item[right][positive].astype(np.int64),
            w[positive],
        )
        # symmetric table: add both directions, keep this shard's first element only
        first = np.concatenate([a, b])
        second = np.concatenate([b, a])
        weight = np.concatenate([w, w])
        sel = (first % shards) == shard
        keys.append(first[sel] * base + second[sel])
        weights.append(weight[sel].astype(np.float32))
    if not keys:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float32)
    return np.concatenate(keys), np.concatenate(weights)


def _merge(
    acc_keys: np.ndarray, acc_w: np.ndarray, keys: np.ndarray, weights: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    all_keys = np.concatenate([acc_keys, keys])
    all_w = np.concatenate([acc_w, weights])
    unique, inverse = np.unique(all_keys, return_inverse=True)
    summed = np.bincount(inverse, weights=all_w, minlength=len(unique)).astype(np.float32)
    return unique, summed


def _top_per_item(
    keys: np.ndarray, w: np.ndarray, num_items: int, k: int
) -> tuple[np.ndarray, np.ndarray]:
    if len(keys) == 0:
        return keys, w
    base = np.int64(num_items + 1)
    a = keys // base
    order = np.lexsort((-w, a))
    a_sorted = a[order]
    boundary = np.r_[True, a_sorted[1:] != a_sorted[:-1]]
    starts = np.flatnonzero(boundary)
    lengths = np.diff(np.r_[starts, len(a_sorted)])
    rank = np.arange(len(a_sorted)) - np.repeat(starts, lengths)
    keep = order[rank < k]
    keep.sort()
    return keys[keep], w[keep]


def fit_covisitation(
    stream: dict[str, np.ndarray],
    cfg: dict[str, Any],
    num_items: int,
    chunk_events: int = 2_000_000,
) -> dict[str, np.ndarray]:
    """Return the top-N neighbour table ``{item, neighbour, score, rank}`` (train region only)."""
    train = _train_stream(stream)
    shards = int(cfg["shards"])
    prune = int(cfg["prune_per_item"])
    top = int(cfg["top_neighbours"])
    base = np.int64(num_items + 1)
    result_keys: list[np.ndarray] = []
    result_w: list[np.ndarray] = []
    for shard in range(shards):
        acc_keys = np.zeros(0, dtype=np.int64)
        acc_w = np.zeros(0, dtype=np.float32)
        for start, stop in _chunks(train["sess"], chunk_events):
            keys, weights = _pairs_for_chunk(
                train["item"][start:stop],
                train["etype"][start:stop],
                train["time"][start:stop],
                train["sess"][start:stop],
                cfg,
                num_items,
                shard,
                shards,
            )
            if len(keys) == 0:
                continue
            acc_keys, acc_w = _merge(acc_keys, acc_w, keys, weights)
            if len(acc_keys) > 30_000_000:
                acc_keys, acc_w = _top_per_item(acc_keys, acc_w, num_items, prune)
        acc_keys, acc_w = _top_per_item(acc_keys, acc_w, num_items, top)
        result_keys.append(acc_keys)
        result_w.append(acc_w)
    keys = np.concatenate(result_keys) if result_keys else np.zeros(0, dtype=np.int64)
    w = np.concatenate(result_w) if result_w else np.zeros(0, dtype=np.float32)
    order = np.lexsort((-w, keys // base))
    keys, w = keys[order], w[order]
    item = (keys // base).astype(np.int32)
    neighbour = (keys % base).astype(np.int32)
    boundary = np.r_[True, item[1:] != item[:-1]] if len(item) else np.zeros(0, dtype=bool)
    starts = np.flatnonzero(boundary)
    lengths = np.diff(np.r_[starts, len(item)]) if len(item) else np.zeros(0, dtype=np.int64)
    rank = (np.arange(len(item)) - np.repeat(starts, lengths) + 1).astype(np.int16)
    return {"item": item, "neighbour": neighbour, "score": w.astype(np.float32), "rank": rank}


def save_neighbours(table: dict[str, np.ndarray], path: str | Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    arrow = pa.table(
        {
            "item_idx": table["item"],
            "neighbour_idx": table["neighbour"],
            "score": table["score"],
            "rank": table["rank"],
        }
    )
    pq.write_table(arrow, str(path), compression="zstd")


class CoVisitation:
    """Inference over a neighbour table (CSR)."""

    def __init__(self, item: np.ndarray, neighbour: np.ndarray, score: np.ndarray, num_items: int):
        order = np.lexsort((-score, item))
        item, neighbour, score = item[order], neighbour[order], score[order]
        self.num_items = int(num_items)
        counts = np.bincount(item, minlength=self.num_items + 1)
        self.indptr = np.concatenate([[0], np.cumsum(counts)]).astype(np.int64)
        self.neighbour = neighbour.astype(np.int32)
        self.score = score.astype(np.float32)

    @classmethod
    def load(cls, path: str | Path, num_items: int) -> CoVisitation:
        import pyarrow.parquet as pq

        table = pq.read_table(str(path), columns=["item_idx", "neighbour_idx", "score"])
        return cls(
            table["item_idx"].to_numpy().astype(np.int64),
            table["neighbour_idx"].to_numpy().astype(np.int64),
            table["score"].to_numpy().astype(np.float32),
            num_items,
        )

    def neighbours(self, item: int) -> tuple[np.ndarray, np.ndarray]:
        if item <= 0 or item > self.num_items:
            return np.zeros(0, dtype=np.int32), np.zeros(0, dtype=np.float32)
        lo, hi = self.indptr[item], self.indptr[item + 1]
        return self.neighbour[lo:hi], self.score[lo:hi]

    def recommend(
        self,
        session_items: list[int] | np.ndarray,
        last_n: int = 15,
        exclude: set[int] | None = None,
        top_n: int = 50,
    ) -> list[tuple[int, float]]:
        """Sum neighbour scores of the last ``last_n`` items; more recent items weigh more."""
        items = [int(i) for i in session_items if int(i) > 0][-last_n:]
        if not items:
            return []
        scores: dict[int, float] = {}
        for r, item in enumerate(reversed(items)):
            weight = 1.0 - r / (len(items) + 1)
            nbr, sc = self.neighbours(item)
            for n, s in zip(nbr.tolist(), sc.tolist(), strict=True):
                scores[n] = scores.get(n, 0.0) + weight * s
        blocked = set(int(i) for i in session_items) | (exclude or set())
        ranked = sorted(
            ((n, s) for n, s in scores.items() if n not in blocked), key=lambda p: (-p[1], p[0])
        )
        return ranked[:top_n]

    def recommend_batch(
        self, sessions: list[list[int]], last_n: int = 15, top_n: int = 50
    ) -> list[list[tuple[int, float]]]:
        return [self.recommend(s, last_n=last_n, top_n=top_n) for s in sessions]
