"""Event definition: turn timestamped review rows into ordered weak/strong events.

Only rows with a valid timestamp ever become events. ``interactions`` (which has
no timestamp) is intentionally NOT handled here and never enters a sequence.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

NULL_TS = np.iinfo(np.int64).min
ETYPE_PAD = 0
ETYPE_WEAK = 1
ETYPE_STRONG = 2
REVIEW_COLUMNS = ["user_id", "book_id", "rating", "date_added", "read_at", "started_at"]


def to_seconds(column: pa.Array | pa.ChunkedArray) -> np.ndarray:
    """Timestamp column -> int64 UTC seconds with ``NULL_TS`` for nulls."""
    if isinstance(column, pa.ChunkedArray):
        column = column.combine_chunks()
    if pa.types.is_string(column.type) or pa.types.is_large_string(column.type):
        # Raw Goodreads format ("Fri Feb 24 09:07:07 -0800 2012"), used by samples_data.
        import pandas as pd

        parsed = pd.to_datetime(
            column.to_pandas(), format="%a %b %d %H:%M:%S %z %Y", utc=True, errors="coerce"
        )
        values = parsed.astype("datetime64[s, UTC]").astype("int64").to_numpy()
        values = np.where(parsed.isna().to_numpy(), NULL_TS, values)
        return values.astype(np.int64)
    seconds = column.cast(pa.timestamp("s", tz="UTC")).cast(pa.int64())
    seconds = pc.fill_null(seconds, pa.scalar(NULL_TS, pa.int64()))
    return seconds.to_numpy(zero_copy_only=False).astype(np.int64, copy=False)


def derive_events(
    rating: np.ndarray,
    added: np.ndarray,
    read: np.ndarray,
    started: np.ndarray,
    *,
    strong_rule: str = "read_at_or_rating4",
    strong_rating_min: int = 4,
    drop_ratings: tuple[int, ...] | list[int] = (1, 2),
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(keep, event_time, etype)`` for review rows.

    - ``strong``: ``read_at`` present, or (rule ``read_at_or_rating4``) ``rating >= strong_rating_min``.
      Time = ``read_at`` if present else ``date_added``.
    - ``weak``: everything else. Time = ``date_added`` (or an earlier ``started_at``).
    - Dropped: negative ratings (``drop_ratings``) and rows without any usable time.
    """
    if strong_rule not in {"read_at_or_rating4", "read_at_only"}:
        raise ValueError(f"Unknown strong_rule: {strong_rule}")
    has_read = read != NULL_TS
    has_added = added != NULL_TS
    has_start = started != NULL_TS
    is_strong = has_read.copy()
    if strong_rule == "read_at_or_rating4":
        is_strong |= rating >= strong_rating_min

    weak_time = np.where(has_added, added, NULL_TS)
    earlier_start = has_start & (~has_added | (started < added))
    weak_time = np.where(earlier_start, started, weak_time)
    strong_time = np.where(has_read, read, added)
    event_time = np.where(is_strong, strong_time, weak_time)

    keep = event_time != NULL_TS
    if len(drop_ratings):
        keep &= ~np.isin(rating, np.asarray(drop_ratings))
    etype = np.where(is_strong, ETYPE_STRONG, ETYPE_WEAK).astype(np.int8)
    return keep, event_time.astype(np.int64), etype


def table_to_events(table: pa.Table, cfg: dict[str, Any]) -> dict[str, np.ndarray]:
    """Apply :func:`derive_events` to an Arrow table with ``REVIEW_COLUMNS``."""
    session_cfg = cfg["session"]
    rating = pc.fill_null(table["rating"].cast(pa.int64()), 0)
    rating = rating.combine_chunks().to_numpy(zero_copy_only=False).astype(np.int64)
    keep, event_time, etype = derive_events(
        rating,
        to_seconds(table["date_added"]),
        to_seconds(table["read_at"]),
        to_seconds(table["started_at"]),
        strong_rule=session_cfg["strong_rule"],
        strong_rating_min=int(session_cfg["strong_rating_min"]),
        drop_ratings=session_cfg["drop_ratings"],
    )
    user = table["user_id"].combine_chunks().to_numpy(zero_copy_only=False).astype(np.int64)
    book = table["book_id"].combine_chunks().to_numpy(zero_copy_only=False).astype(np.int64)
    return {
        "user": user[keep],
        "book": book[keep],
        "time": event_time[keep],
        "etype": etype[keep],
    }
