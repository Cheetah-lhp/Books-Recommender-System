"""Build the leakage-free session dataset (RAM-safe, column-pruned, hash-bucketed).

Pass 1  stream ``reviews`` (6 columns only) -> events -> ``work/raw/bucket=XX`` (user_id % N)
Pass 2a per bucket: bulk-drop, dedupe, sort, sessionize, split region -> ``work/clean``
        and accumulate TRAIN-region item support
Vocab   items with train support >= min_item_support (top ``max_items``)
Pass 2b per bucket: drop out-of-vocab events (after labelling), write the final stream
``interactions`` (no timestamp) is streamed for ``item_support`` only; it never enters a sequence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds
from books_recommender.session.config import load_session_config
from books_recommender.session.events import NULL_TS, REVIEW_COLUMNS, table_to_events
from books_recommender.session.split import apply_vocab, clean_bucket, target_indices


def _log(message: str) -> None:
    print(f"[session-data {time.strftime('%H:%M:%S')}] {message}", flush=True)


def load_work_maps(cfg: dict[str, Any]) -> dict[str, Any]:
    """book_id -> work index, and work index -> canonical (best) book_id."""
    books = ds.dataset(cfg["paths"]["books"], format="parquet").to_table(columns=["book_id", "work_id"])
    books_df = books.to_pandas()
    books_df = books_df[books_df["work_id"].notna()]
    codes, uniques = pd.factorize(books_df["work_id"].astype(str))
    book_ids = books_df["book_id"].to_numpy(dtype=np.int64)
    book_to_work = np.full(int(book_ids.max()) + 1, -1, dtype=np.int64)
    book_to_work[book_ids] = codes

    n_works = len(uniques)
    best = np.full(n_works, -1, dtype=np.int64)
    works = ds.dataset(cfg["paths"]["works"], format="parquet").to_table(
        columns=["work_id", "best_book_id"]
    ).to_pandas()
    work_index = pd.Series(np.arange(n_works), index=uniques)
    works = works[works["work_id"].astype(str).isin(work_index.index) & works["best_book_id"].notna()]
    best[work_index.loc[works["work_id"].astype(str)].to_numpy()] = works["best_book_id"].to_numpy(np.int64)
    # Fall back to the smallest book id of the work when ``best_book_id`` is absent.
    missing = best < 0
    if missing.any():
        fallback = np.full(n_works, np.iinfo(np.int64).max, dtype=np.int64)
        np.minimum.at(fallback, codes, book_ids)
        best[missing] = fallback[missing]
    return {
        "book_to_work": book_to_work,
        "work_ids": np.asarray(uniques, dtype=object),
        "work_best_book": best,
        "books": book_ids,
        "book_work": codes.astype(np.int64),
    }


def _select_users(reviews_dir: str, max_users: int | None, seed: int) -> np.ndarray | None:
    if not max_users:
        return None
    column = ds.dataset(reviews_dir, format="parquet").to_table(columns=["user_id"])["user_id"]
    users = np.unique(column.to_numpy())
    rng = np.random.default_rng(seed)
    if len(users) > max_users:
        users = np.sort(rng.choice(users, size=max_users, replace=False))
    return users


def pass1_stream_reviews(cfg: dict[str, Any], maps: dict[str, Any], work_dir: Path) -> dict[str, int]:
    scfg = cfg["session"]
    n_buckets = int(scfg["n_buckets"])
    raw_dir = work_dir / "raw"
    if raw_dir.exists():
        shutil.rmtree(raw_dir)
    raw_dir.mkdir(parents=True)
    selected = _select_users(cfg["paths"]["reviews"], scfg.get("max_users"), int(cfg["seed"]))
    dataset = ds.dataset(cfg["paths"]["reviews"], format="parquet")
    book_to_work = maps["book_to_work"]
    stats = {"rows": 0, "events": 0, "unmapped_books": 0}
    part = 0
    # Buffer events per bucket and flush in large chunks: few big files instead of
    # thousands of tiny ones (file creation is slow on Windows with real-time AV scanning).
    flush_rows = 4_000_000
    buffers: dict[int, list[dict[str, np.ndarray]]] = {}
    buffered = 0

    def flush() -> None:
        nonlocal part, buffered
        for b, chunks in buffers.items():
            bucket_dir = raw_dir / f"bucket={b:03d}"
            bucket_dir.mkdir(exist_ok=True)
            np.savez(
                bucket_dir / f"part-{part:05d}.npz",
                **{key: np.concatenate([c[key] for c in chunks]) for key in ("user", "item", "time", "etype")},
            )
        buffers.clear()
        buffered = 0
        part += 1

    for batch in dataset.to_batches(columns=REVIEW_COLUMNS, batch_size=500_000):
        table = pa.Table.from_batches([batch])
        stats["rows"] += table.num_rows
        events = table_to_events(table, cfg)
        if selected is not None:
            keep = np.isin(events["user"], selected)
            events = {key: value[keep] for key, value in events.items()}
        in_range = (events["book"] >= 0) & (events["book"] < len(book_to_work))
        work = np.full(len(events["book"]), -1, dtype=np.int64)
        work[in_range] = book_to_work[events["book"][in_range]]
        mapped = work >= 0
        stats["unmapped_books"] += int((~mapped).sum())
        events = {key: value[mapped] for key, value in events.items()}
        events["item"] = work[mapped]
        stats["events"] += len(events["user"])
        bucket = events["user"] % n_buckets
        for b in np.unique(bucket):
            sel = bucket == b
            buffers.setdefault(int(b), []).append({key: events[key][sel] for key in ("user", "item", "time", "etype")})
        buffered += len(events["user"])
        if buffered >= flush_rows:
            flush()
    if buffers:
        flush()
    return stats


def _read_bucket(bucket_dir: Path) -> dict[str, np.ndarray]:
    parts = sorted(bucket_dir.glob("part-*.npz"))
    arrays: dict[str, list[np.ndarray]] = {"user": [], "item": [], "time": [], "etype": []}
    for path in parts:
        with np.load(path) as data:
            for key in arrays:
                arrays[key].append(data[key])
    return {key: np.concatenate(value) if value else np.zeros(0, dtype=np.int64) for key, value in arrays.items()}


def pass2a_clean(cfg: dict[str, Any], n_works: int, work_dir: Path) -> tuple[np.ndarray, dict[str, int]]:
    clean_dir = work_dir / "clean"
    if clean_dir.exists():
        shutil.rmtree(clean_dir)
    clean_dir.mkdir(parents=True)
    support = np.zeros(n_works, dtype=np.int64)
    totals = {"events": 0, "users": 0, "eval_users": 0}
    for bucket_dir in sorted((work_dir / "raw").glob("bucket=*")):
        raw = _read_bucket(bucket_dir)
        stream = clean_bucket(raw["user"], raw["item"], raw["time"], raw["etype"], cfg)
        assert (stream["time"] != NULL_TS).all(), "event without timestamp reached the stream"
        np.savez(clean_dir / f"{bucket_dir.name}.npz", **stream)
        train = stream["region"] == 0
        support += np.bincount(stream["item"][train], minlength=n_works)
        totals["events"] += len(stream["user"])
        totals["users"] += len(np.unique(stream["user"]))
        totals["eval_users"] += int((stream["region"] == 2).sum())
    return support, totals


def build_vocab(support: np.ndarray, cfg: dict[str, Any]) -> tuple[np.ndarray, np.ndarray]:
    scfg = cfg["session"]
    eligible = np.flatnonzero(support >= int(scfg["min_item_support"]))
    order = np.lexsort((eligible, -support[eligible]))
    chosen = eligible[order][: int(scfg["max_items"])]
    raw_to_idx = np.zeros(len(support), dtype=np.int32)
    raw_to_idx[chosen] = np.arange(1, len(chosen) + 1, dtype=np.int32)
    return raw_to_idx, chosen


def pass2b_finalize(cfg: dict[str, Any], raw_to_idx: np.ndarray, work_dir: Path, out_dir: Path) -> dict[str, Any]:
    events_dir = out_dir / "events"
    if events_dir.exists():
        shutil.rmtree(events_dir)
    events_dir.mkdir(parents=True)
    pieces: dict[str, list[np.ndarray]] = {k: [] for k in ("user", "item", "time", "etype", "sess_start", "region")}
    offset = 0
    stats = {
        "val_targets_total": 0, "test_targets_total": 0, "val_targets_oov": 0,
        "test_targets_oov": 0, "events_total": 0, "events_oov": 0,
    }
    for path in sorted((work_dir / "clean").glob("bucket=*.npz")):
        with np.load(path) as data:
            stream = {key: data[key] for key in data.files}
        out, bucket_stats = apply_vocab(stream, raw_to_idx)
        for key, value in bucket_stats.items():
            stats[key] += value
        out["sess_start"] = out["sess_start"] + offset
        for key in pieces:
            pieces[key].append(out[key])
        offset += len(out["item"])
    final = {key: np.concatenate(value) if value else np.zeros(0) for key, value in pieces.items()}
    dtypes = {"user": np.int32, "item": np.int32, "time": np.int64, "etype": np.int8,
              "sess_start": np.int64, "region": np.int8}
    for key, array in final.items():
        np.save(events_dir / f"{key}.npy", array.astype(dtypes[key]))
    sess_start = final["sess_start"].astype(np.int64)
    targets = target_indices(sess_start, final["region"])
    for name, idx in targets.items():
        np.save(out_dir / f"targets_{name}.npy", idx.astype(np.int64))
    stats["events_kept"] = int(len(final["item"]))
    stats.update({f"targets_{name}": int(len(idx)) for name, idx in targets.items()})
    eval_val = stats["val_targets_total"]
    eval_test = stats["test_targets_total"]
    stats["val_evaluable_share"] = stats["targets_val"] / eval_val if eval_val else 0.0
    stats["test_evaluable_share"] = stats["targets_test"] / eval_test if eval_test else 0.0
    return stats


def compute_item_support(cfg: dict[str, Any], maps: dict[str, Any], raw_to_idx: np.ndarray, n_items: int) -> np.ndarray:
    """Popularity from ``interactions`` (no timestamps): per-item distinct-edition rows."""
    path = Path(cfg["paths"]["interactions"])
    support = np.zeros(n_items + 1, dtype=np.float64)
    if not path.exists():
        return support.astype(np.float32)
    book_to_work = maps["book_to_work"]
    book_to_item = np.zeros(len(book_to_work), dtype=np.int32)
    valid = book_to_work >= 0
    book_to_item[valid] = raw_to_idx[book_to_work[valid]]
    dataset = ds.dataset(str(path), format="parquet")
    for batch in dataset.to_batches(columns=["book_id"], batch_size=4_000_000):
        books = batch.column("book_id").to_numpy(zero_copy_only=False).astype(np.int64)
        books = books[(books >= 0) & (books < len(book_to_item))]
        items = book_to_item[books]
        support += np.bincount(items, minlength=n_items + 1)[: n_items + 1]
    support[0] = 0.0
    return support.astype(np.float32)


def write_vocab(cfg: dict[str, Any], maps: dict[str, Any], raw_to_idx: np.ndarray, chosen: np.ndarray,
                train_support: np.ndarray, out_dir: Path, stats: dict[str, Any]) -> None:
    items = pd.DataFrame(
        {
            "item_idx": np.arange(1, len(chosen) + 1, dtype=np.int32),
            "work_id": maps["work_ids"][chosen].astype(str),
            "canonical_book_id": maps["work_best_book"][chosen],
            "train_support": train_support[chosen],
        }
    )
    items.to_parquet(out_dir / "vocab_items.parquet", index=False)
    alias_idx = raw_to_idx[maps["book_work"]]
    mask = alias_idx > 0
    aliases = pd.DataFrame({"book_id": maps["books"][mask], "item_idx": alias_idx[mask]})
    aliases.to_parquet(out_dir / "vocab_aliases.parquet", index=False)
    meta = {
        "format": 1,
        "book_id_namespace": "book_id_csv",
        "num_items": int(len(chosen)),
        "max_len": int(cfg["session"]["max_len"]),
        "session_gap_hours": float(cfg["session"]["gap_hours"]),
        "strong_rule": cfg["session"]["strong_rule"],
        "strong_rating_min": int(cfg["session"]["strong_rating_min"]),
        "min_events": int(cfg["session"]["min_events"]),
        "vocab_hash": hashlib.md5(np.ascontiguousarray(chosen).tobytes()).hexdigest()[:12],
    }
    (out_dir / "vocab.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    (out_dir / "stats.json").write_text(json.dumps(stats, indent=2, default=int), encoding="utf-8")


def build_dataset(cfg: dict[str, Any], keep_work: bool = False) -> dict[str, Any]:
    out_dir = Path(cfg["paths"]["output"])
    work_dir = out_dir / "work"
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    _log("loading book->work maps")
    maps = load_work_maps(cfg)
    n_works = len(maps["work_ids"])
    _log(f"{len(maps['books']):,} books -> {n_works:,} works")

    _log("pass 1: stream reviews into user buckets")
    stats = {"pass1": pass1_stream_reviews(cfg, maps, work_dir)}
    _log(f"pass 1 done: {stats['pass1']}")

    _log("pass 2a: clean, sessionize, split per user")
    support, totals = pass2a_clean(cfg, n_works, work_dir)
    stats["pass2a"] = totals
    raw_to_idx, chosen = build_vocab(support, cfg)
    stats["vocab_items"] = int(len(chosen))
    _log(f"vocab: {len(chosen):,} items (min support {cfg['session']['min_item_support']})")

    _log("pass 2b: apply vocab, write compact stream")
    stats["pass2b"] = pass2b_finalize(cfg, raw_to_idx, work_dir, out_dir)
    _log(f"pass 2b done: {stats['pass2b']}")

    _log("item support from interactions (popularity only, never in sequences)")
    item_support = compute_item_support(cfg, maps, raw_to_idx, len(chosen))
    np.save(out_dir / "item_support.npy", item_support)

    write_vocab(cfg, maps, raw_to_idx, chosen, support, out_dir, stats)
    if not keep_work:
        shutil.rmtree(work_dir, ignore_errors=True)
    _log("done")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the session dataset.")
    parser.add_argument("--config", default="model/configs/session.yaml")
    parser.add_argument("--max-users", type=int, default=None, help="smoke runs on a user subset")
    parser.add_argument("--gap-hours", type=float, default=None)
    parser.add_argument("--strong-rule", default=None)
    parser.add_argument("--reviews", default=None)
    parser.add_argument("--interactions", default=None)
    parser.add_argument("--books", default=None)
    parser.add_argument("--works", default=None)
    parser.add_argument("--output", default=None)
    parser.add_argument("--keep-work", action="store_true")
    args = parser.parse_args()
    cfg = load_session_config(args.config)
    for key in ("reviews", "interactions", "books", "works"):
        value = getattr(args, key)
        if value:
            cfg["paths"][key] = value
    if args.output:
        cfg["paths"]["output"] = args.output
    if args.max_users:
        cfg["session"]["max_users"] = args.max_users
    if args.gap_hours is not None:
        cfg["session"]["gap_hours"] = args.gap_hours
    if args.strong_rule:
        cfg["session"]["strong_rule"] = args.strong_rule
    build_dataset(cfg, keep_work=args.keep_work)


if __name__ == "__main__":
    main()
