"""Data audit that decides ``session_gap_hours`` and the bulk-import threshold.

Reads only the six projected review columns (``review_text`` is never loaded) for a
deterministic sample of users (``user_id % sample_mod == 0``) so each sampled user keeps
their FULL history even though reviews are spread over shards.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds

from books_recommender.session.config import load_session_config
from books_recommender.session.events import (
    NULL_TS,
    REVIEW_COLUMNS,
    ETYPE_STRONG,
    table_to_events,
    to_seconds,
)
from books_recommender.session.split import (
    assign_regions,
    assign_sessions,
    dedupe_user_item,
    drop_bulk,
    session_starts,
)

GAP_CANDIDATES_HOURS = (24, 72, 168, 720)
BULK_CANDIDATES = (5, 10, 20, 50)


def _load_sample(reviews_dir: Path, sample_mod: int, batch_rows: int = 1_000_000) -> pa.Table:
    dataset = ds.dataset(str(reviews_dir), format="parquet")
    tables = []
    for batch in dataset.to_batches(columns=REVIEW_COLUMNS, batch_size=batch_rows):
        users = batch.column("user_id").to_numpy(zero_copy_only=False).astype(np.int64)
        mask = pa.array(users % sample_mod == 0)
        tables.append(pa.Table.from_batches([batch]).filter(mask))
    return pa.concat_tables(tables)


def _quantiles(values: np.ndarray) -> dict[str, float]:
    if len(values) == 0:
        return {}
    qs = np.quantile(values, [0.1, 0.25, 0.5, 0.75, 0.9, 0.99])
    return {name: float(v) for name, v in zip(["p10", "p25", "p50", "p75", "p90", "p99"], qs)}


def _session_stats(user: np.ndarray, time: np.ndarray, min_events: int, gap_hours: int) -> dict[str, Any]:
    sess = assign_sessions(user, time, gap_hours * 3600)
    sizes = np.bincount(sess)
    total = max(len(sizes), 1)
    starts = session_starts(sess)
    region = assign_regions(user, min_events)
    position = np.arange(len(user))
    has_context = position > starts
    eval_test = region == 2
    return {
        "sessions": int(len(sizes)),
        "share_len_1": float((sizes == 1).sum() / total),
        "share_len_2_5": float(((sizes >= 2) & (sizes <= 5)).sum() / total),
        "share_len_6_30": float(((sizes >= 6) & (sizes <= 30)).sum() / total),
        "share_len_gt_30": float((sizes > 30).sum() / total),
        "events_in_sessions_ge2": float(sizes[sizes >= 2].sum() / max(sizes.sum(), 1)),
        "test_targets": int(eval_test.sum()),
        "test_targets_with_context_share": float(has_context[eval_test].mean()) if eval_test.any() else 0.0,
    }


def run_audit(cfg: dict[str, Any], sample_mod: int = 32) -> dict[str, Any]:
    table = _load_sample(Path(cfg["paths"]["reviews"]), sample_mod)
    rows = table.num_rows
    report: dict[str, Any] = {"sample_mod": sample_mod, "rows": rows}
    report["users"] = int(pc.count_distinct(table["user_id"]).as_py())
    report["null_rate"] = {
        name: float(table[name].null_count / max(rows, 1)) for name in ("date_added", "read_at", "started_at")
    }
    rating = pc.fill_null(table["rating"].cast(pa.int64()), 0).to_numpy(zero_copy_only=False)
    report["rating_share"] = {str(r): float((rating == r).mean()) for r in range(0, 6)}
    report["date_added_before_read_at_share"] = float(
        np.mean(
            (to_seconds(table["date_added"]) < to_seconds(table["read_at"]))[
                (to_seconds(table["date_added"]) != NULL_TS) & (to_seconds(table["read_at"]) != NULL_TS)
            ]
        )
    )

    events = table_to_events(table, cfg)
    user, book, time, etype = events["user"], events["book"], events["time"], events["etype"]
    report["events_after_rules"] = int(len(user))
    report["strong_share"] = float((etype == ETYPE_STRONG).mean())

    bulk = {}
    for threshold in BULK_CANDIDATES:
        bulk[str(threshold)] = float(1.0 - drop_bulk(user, time, threshold).mean())
    report["bulk_dropped_share_by_threshold"] = bulk

    keep = drop_bulk(user, time, int(cfg["session"]["bulk_threshold"]))
    user, book, time, etype = user[keep], book[keep], time[keep], etype[keep]
    user, book, time, etype = dedupe_user_item(user, book, time, etype)
    order = np.lexsort((book, time, user))
    user, time = user[order], time[order]
    report["events_after_cleaning"] = int(len(user))

    same_user = user[1:] == user[:-1]
    gaps_h = (time[1:] - time[:-1])[same_user] / 3600.0
    report["gap_hours_quantiles"] = _quantiles(gaps_h)
    report["gap_share_within"] = {str(h): float((gaps_h <= h).mean()) for h in (1, 24, 72, 168, 720)}
    lengths = np.bincount(np.unique(user, return_inverse=True)[1])
    report["events_per_user"] = _quantiles(lengths.astype(float))
    report["gap_candidates"] = {
        str(h): _session_stats(user, time, int(cfg["session"]["min_events"]), h) for h in GAP_CANDIDATES_HOURS
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit review timestamps for session building.")
    parser.add_argument("--config", default="model/configs/session.yaml")
    parser.add_argument("--sample-mod", type=int, default=32, help="keep users with user_id %% N == 0")
    parser.add_argument("--reviews", default=None, help="override reviews parquet directory")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    cfg = load_session_config(args.config)
    if args.reviews:
        cfg["paths"]["reviews"] = args.reviews
    report = run_audit(cfg, args.sample_mod)
    out = Path(args.out or Path(cfg["paths"]["output"]) / "audit.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
