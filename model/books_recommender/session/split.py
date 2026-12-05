"""Sessionization and leakage-free user-level chronological splitting.

Order of operations (matters for leakage):

1. clean + sort one user's events, compute the per-user position ``pos`` and length ``T``;
2. assign the split region from the USER sequence BEFORE any windowing:
   last event -> test (2), second to last -> val (1), everything before -> train (0);
   users with fewer than ``min_events`` events are train-only;
3. cut sessions on a time gap;
4. training windows are generated only for targets in region 0, so a target can never
   appear in the input of an earlier example nor leak val/test events.
"""

from __future__ import annotations

from typing import Any

import numpy as np

REGION_TRAIN = 0
REGION_VAL = 1
REGION_TEST = 2


def drop_bulk(user: np.ndarray, time: np.ndarray, threshold: int) -> np.ndarray:
    """Keep-mask removing events that sit in a (user, minute) bucket above ``threshold``."""
    if len(user) == 0 or threshold <= 0:
        return np.ones(len(user), dtype=bool)
    minute = time // 60
    order = np.lexsort((minute, user))
    u, m = user[order], minute[order]
    boundary = np.r_[True, (u[1:] != u[:-1]) | (m[1:] != m[:-1])]
    group = np.cumsum(boundary) - 1
    counts = np.bincount(group)
    bulk_sorted = counts[group] > threshold
    keep = np.ones(len(user), dtype=bool)
    keep[order[bulk_sorted]] = False
    return keep


def dedupe_user_item(
    user: np.ndarray, item: np.ndarray, time: np.ndarray, etype: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """One event per (user, item): first occurrence time, strongest event type."""
    if len(user) == 0:
        return user, item, time, etype
    order = np.lexsort((time, item, user))
    u, i, t, e = user[order], item[order], time[order], etype[order]
    boundary = np.r_[True, (u[1:] != u[:-1]) | (i[1:] != i[:-1])]
    starts = np.flatnonzero(boundary)
    strongest = np.maximum.reduceat(e, starts)
    return u[starts], i[starts], t[starts], strongest.astype(np.int8)


def assign_sessions(user: np.ndarray, time: np.ndarray, gap_seconds: int) -> np.ndarray:
    """Monotone session ids for arrays already sorted by (user, time)."""
    if len(user) == 0:
        return np.zeros(0, dtype=np.int64)
    new = np.r_[True, (user[1:] != user[:-1]) | ((time[1:] - time[:-1]) > gap_seconds)]
    return np.cumsum(new) - 1


def assign_regions(user: np.ndarray, min_events: int) -> np.ndarray:
    """Split region per event from the user's chronological sequence (sorted input)."""
    if len(user) == 0:
        return np.zeros(0, dtype=np.int8)
    starts = np.flatnonzero(np.r_[True, user[1:] != user[:-1]])
    lengths = np.diff(np.r_[starts, len(user)])
    total = np.repeat(lengths, lengths)
    pos = np.arange(len(user)) - np.repeat(starts, lengths)
    region = np.zeros(len(user), dtype=np.int8)
    evaluable = total >= min_events
    region[evaluable & (pos == total - 2)] = REGION_VAL
    region[evaluable & (pos == total - 1)] = REGION_TEST
    return region


def clean_bucket(
    user: np.ndarray,
    item: np.ndarray,
    time: np.ndarray,
    etype: np.ndarray,
    cfg: dict[str, Any],
) -> dict[str, np.ndarray]:
    """Clean one hash bucket of events into a sorted stream with session + region labels."""
    scfg = cfg["session"]
    keep = drop_bulk(user, time, int(scfg["bulk_threshold"]))
    user, item, time, etype = user[keep], item[keep], time[keep], etype[keep]
    user, item, time, etype = dedupe_user_item(user, item, time, etype)
    order = np.lexsort((item, time, user))
    user, item, time, etype = user[order], item[order], time[order], etype[order]
    sess = assign_sessions(user, time, int(float(scfg["gap_hours"]) * 3600))
    region = assign_regions(user, int(scfg["min_events"]))
    return {
        "user": user.astype(np.int64),
        "item": item.astype(np.int64),
        "time": time.astype(np.int64),
        "etype": etype.astype(np.int8),
        "sess": sess.astype(np.int64),
        "region": region,
    }


def session_starts(sess: np.ndarray) -> np.ndarray:
    """Index of the first event of the session for each event."""
    if len(sess) == 0:
        return np.zeros(0, dtype=np.int64)
    starts = np.flatnonzero(np.r_[True, sess[1:] != sess[:-1]])
    counts = np.diff(np.r_[starts, len(sess)])
    return np.repeat(starts, counts)


def apply_vocab(
    stream: dict[str, np.ndarray], raw_to_idx: np.ndarray
) -> tuple[dict[str, np.ndarray], dict[str, int]]:
    """Drop out-of-vocab events AFTER region/session labelling; report eval-target losses."""
    idx = raw_to_idx[stream["item"]]
    in_vocab = idx > 0
    region = stream["region"]
    stats = {
        "val_targets_total": int((region == REGION_VAL).sum()),
        "test_targets_total": int((region == REGION_TEST).sum()),
        "val_targets_oov": int(((region == REGION_VAL) & ~in_vocab).sum()),
        "test_targets_oov": int(((region == REGION_TEST) & ~in_vocab).sum()),
        "events_total": int(len(idx)),
        "events_oov": int((~in_vocab).sum()),
    }
    out = {key: value[in_vocab] for key, value in stream.items()}
    out["item"] = idx[in_vocab].astype(np.int32)
    out["sess_start"] = session_starts(out["sess"]).astype(np.int64)
    return out, stats


def target_indices(
    sess_start: np.ndarray, region: np.ndarray
) -> dict[str, np.ndarray]:
    """Event indices usable as targets (non-empty in-session context)."""
    position = np.arange(len(sess_start))
    has_context = position > sess_start
    return {
        "train": np.flatnonzero((region == REGION_TRAIN) & has_context),
        "val": np.flatnonzero((region == REGION_VAL) & has_context),
        "test": np.flatnonzero((region == REGION_TEST) & has_context),
    }


def gather_windows(
    items: np.ndarray,
    etypes: np.ndarray,
    sess_start: np.ndarray,
    target_idx: np.ndarray,
    max_len: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Left-padded in-session context (never includes the target itself)."""
    target_idx = np.asarray(target_idx, dtype=np.int64)
    batch = len(target_idx)
    out_items = np.zeros((batch, max_len), dtype=np.int32)
    out_types = np.zeros((batch, max_len), dtype=np.int8)
    length = np.minimum(target_idx - sess_start[target_idx], max_len)
    for k in range(1, max_len + 1):
        valid = length >= k
        if not valid.any():
            break
        source = target_idx[valid] - k
        out_items[valid, max_len - k] = items[source]
        out_types[valid, max_len - k] = etypes[source]
    return out_items, out_types
