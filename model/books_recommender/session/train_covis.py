"""Fit Co-visitation neighbours on the TRAIN region of the session dataset (CPU only)."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

import numpy as np

from books_recommender.models.co_visitation import CoVisitation, fit_covisitation, save_neighbours
from books_recommender.session.config import load_session_config
from books_recommender.session.data import SessionData
from books_recommender.session.evaluate import (
    covis_lists,
    metrics_from_ranks,
    popular_lists,
    ranks_in_lists,
)


def train_covis(cfg: dict[str, Any], data_dir: str | None = None, out_dir: str | None = None,
                eval_samples: int = 20000) -> dict[str, Any]:
    data = SessionData(data_dir or cfg["paths"]["output"])
    out = Path(out_dir or cfg["paths"]["artifacts"])
    out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    table = fit_covisitation(data.stream(), cfg["covis"], data.num_items)
    save_neighbours(table, out / "covis_neighbors.parquet")
    elapsed = time.time() - started
    items_with_neighbours = int(len(np.unique(table["item"])))
    report: dict[str, Any] = {
        "rows": int(len(table["item"])),
        "items_with_neighbours": items_with_neighbours,
        "item_coverage": items_with_neighbours / max(data.num_items, 1),
        "seconds": round(elapsed, 1),
    }
    # Quick validation read-out (full evaluation lives in books_recommender.session.evaluate).
    model = CoVisitation(table["item"], table["neighbour"], table["score"], data.num_items)
    idx = data.targets["val"]
    if len(idx) > eval_samples:
        idx = np.sort(np.random.default_rng(0).choice(idx, size=eval_samples, replace=False))
    windows, _ = data.windows(idx)
    targets = data.target_items(idx)
    width = int(cfg["hybrid"]["candidates"])
    report["val_covisitation"] = metrics_from_ranks(
        ranks_in_lists(covis_lists(model, windows, int(cfg["covis"]["inference_last_n"]), width), targets)
    )
    report["val_popular"] = metrics_from_ranks(
        ranks_in_lists(popular_lists(data.popularity(), windows, width), targets)
    )
    (out / "covis_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Co-visitation neighbours.")
    parser.add_argument("--config", default="model/configs/session.yaml")
    parser.add_argument("--data", default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("--eval-samples", type=int, default=20000)
    args = parser.parse_args()
    print(json.dumps(train_covis(load_session_config(args.config), args.data, args.out, args.eval_samples), indent=2))


if __name__ == "__main__":
    main()
