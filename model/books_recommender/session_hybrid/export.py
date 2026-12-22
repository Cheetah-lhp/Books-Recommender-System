"""Build the serving bundle from the Kaggle training outputs.

python -m books_recommender.session_hybrid.export \
    --results model/session_assets/training_results \
    --data data/processed/session_hybrid/session_data \
    --books data/full_data/books --web-ids web_book_ids.txt --out model/session_assets
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import scipy.sparse as sp

from books_recommender.session_hybrid.features import FEATS, SEQ_MODELS

RUN_ID = "session-stacking-v1"
META_COLUMNS = (
    "author_idx",
    "series_idx",
    "genre_idx",
    "train_pop",
    "log_ratings",
    "avg_rating",
    "pub_year",
    "log_pop_interactions",
    "n_editions",
)


def covis_matrix(table: pd.DataFrame, n_items: int) -> sp.csr_matrix:
    """``W[v, u]``: row = item in the session, column = candidate."""
    rows = table["item_idx"].to_numpy(np.int64)
    cols = table["neighbor_idx"].to_numpy(np.int64)
    return sp.csr_matrix(
        (table["sim"].to_numpy(np.float32), (rows, cols)), shape=(n_items + 1, n_items + 1)
    )


def build_aliases(meta: pd.DataFrame, books: pd.DataFrame) -> pd.DataFrame:
    """Every edition id (book_id_csv) -> item_idx, keyed like notebook 01 (work id, else -book)."""
    work = pd.to_numeric(books["work_id"], errors="coerce")
    book = books["book_id"].to_numpy(np.int64)
    key = np.where(work.isna(), -book, work.fillna(0)).astype(np.int64)
    editions = pd.DataFrame({"book_id": book, "item_key": key}).merge(
        meta[["item_key", "item_idx"]], on="item_key"
    )
    representative = meta[["rep_book_id", "item_idx"]].rename(columns={"rep_book_id": "book_id"})
    out = pd.concat([representative, editions[["book_id", "item_idx"]]], ignore_index=True)
    return out.drop_duplicates("book_id").sort_values("book_id").astype(np.int64)


def _genre_vec_columns(df: pd.DataFrame) -> list[str]:
    cols = [c for c in df.columns if c.startswith("genre_w") and c[7:].isdigit()]
    return sorted(cols, key=lambda c: int(c[7:]))


def build_items(meta: pd.DataFrame, aliases: pd.DataFrame, web_ids: np.ndarray | None):
    """Item table. With ``web_ids`` the returned edition is one the web catalog can show."""
    extra_genre_cols = _genre_vec_columns(meta)
    items = meta[["item_idx", "rep_book_id", *META_COLUMNS, *extra_genre_cols]].copy()
    if web_ids is None:
        items["canonical_book_id"] = items["rep_book_id"]
        items["displayable"] = True
    else:
        shown = aliases[aliases["book_id"].isin(web_ids)]
        first = items["item_idx"].map(shown.groupby("item_idx")["book_id"].min())
        rep_shown = items["rep_book_id"].isin(web_ids)
        items["canonical_book_id"] = np.where(
            rep_shown, items["rep_book_id"], first.fillna(items["rep_book_id"])
        ).astype(np.int64)
        items["displayable"] = rep_shown | first.notna()
    return items.drop(columns="rep_book_id")


def export(results: Path, data: Path, books: Path, out: Path, web_ids_path: Path | None = None):
    import pyarrow.dataset as ds

    config = json.loads((results / "best_config.json").read_text(encoding="utf-8"))
    meta = pd.read_parquet(data / "item_meta.parquet").sort_values("item_idx")
    meta = meta.reset_index(drop=True)
    n_items = len(meta)
    stats = json.loads((data / "stats.json").read_text(encoding="utf-8"))
    contiguous = (meta["item_idx"].to_numpy() == np.arange(1, n_items + 1)).all()
    if int(stats["n_items"]) != n_items or not contiguous:
        raise ValueError("item_meta.parquet does not match stats.json")

    out.mkdir(parents=True, exist_ok=True)
    # manifest.json marks the bundle complete: remove it first, write it last
    (out / "manifest.json").unlink(missing_ok=True)

    editions = ds.dataset(books, format="parquet").to_table(columns=["book_id", "work_id"])
    aliases = build_aliases(meta, editions.to_pandas())
    web_ids = None
    if web_ids_path is not None:
        web_ids = np.loadtxt(web_ids_path, dtype=np.int64, ndmin=1)
    items = build_items(meta, aliases, web_ids)
    aliases.to_parquet(out / "aliases.parquet", index=False, compression="zstd")
    items.to_parquet(out / "items.parquet", index=False, compression="zstd")

    weights = covis_matrix(pd.read_parquet(results / "covis_topk.parquet"), n_items)
    sp.save_npz(out / "covis.npz", weights)
    for name in SEQ_MODELS:
        shutil.copyfile(results / f"{name}.pt", out / f"{name}.pt")
    shutil.copyfile(results / "lgbm_ranker.txt", out / "ranker.txt")

    covis = config["covis"]
    hybrid = config["hybrid"]
    cfg = config["cfg"]
    manifest = {
        "run_id": RUN_ID,
        "id_namespace": "book_id_csv",
        "num_items": n_items,
        "maxlen": int(cfg["MAXLEN"]),
        "cand_n": int(cfg["CAND_N"]),
        "session_gap_hours": float(covis["gap_h"]),
        "covis": {"last_n": int(cfg["COVIS_LAST_N"]), "decay": float(covis["decay"])},
        "models": {name: cfg[name.upper()] for name in SEQ_MODELS},
        "weighted": {
            "beta": float(hybrid["weighted_beta_covis"]),
            "edges": cfg["HIST_BUCKETS"],
            # dict order written by notebook 02 = bucket order
            "betas": list(hybrid["dynamic_betas_by_hist_bucket"].values()),
        },
        "features": FEATS,
        "displayable_items": int(items["displayable"].sum()),
        "web_filtered": web_ids is not None,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description="Export the session hybrid serving bundle")
    parser.add_argument("--results", type=Path, required=True, help="Kaggle output folder")
    parser.add_argument("--data", type=Path, required=True, help="session_data folder")
    parser.add_argument("--books", type=Path, required=True, help="books parquet folder")
    parser.add_argument("--web-ids", type=Path, help="book_id_csv present in the web catalog")
    parser.add_argument("--out", type=Path, default=Path("model/session_assets"))
    args = parser.parse_args(argv)
    manifest = export(args.results, args.data, args.books, args.out, args.web_ids)
    print(json.dumps({k: v for k, v in manifest.items() if k != "features"}, indent=2))


if __name__ == "__main__":
    main()
