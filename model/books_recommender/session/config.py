"""Configuration loading for the session pipeline."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "seed": 42,
    "paths": {
        "reviews": "data/full_data/reviews",
        "interactions": "data/full_data/interactions",
        "books": "data/full_data/books",
        "works": "data/full_data/works",
        "output": "data/processed/session",
        "artifacts": "artifacts/session",
    },
    "session": {
        # New session when two events of one user are further apart than this.
        "gap_hours": 168,
        "max_len": 30,
        "min_events": 5,
        "min_item_support": 5,
        "max_items": 100000,
        "n_buckets": 64,
        # More than this many events of one user inside the same minute = bulk import.
        "bulk_threshold": 20,
        # read_at_or_rating4 | read_at_only
        "strong_rule": "read_at_or_rating4",
        "strong_rating_min": 4,
        "drop_ratings": [1, 2],
        "max_users": None,
    },
    "covis": {
        "window": 30,
        "inference_last_n": 15,
        "tau": 5.0,
        "weak_strong_weight": 6.0,
        "weak_strong_far_weight": 3.0,
        "weak_strong_near_positions": 1,
        "strong_strong_weight": 3.0,
        "pair_window_days": 14,
        "shards": 8,
        "prune_per_item": 100,
        "top_neighbours": 20,
        "min_score": 0.0,
    },
    "sasrec": {
        "d_model": 128,
        "n_heads": 4,
        "n_layers": 2,
        "dropout": 0.2,
        "use_type_embedding": True,
        "negatives": 256,
        "batch_size": 512,
        "lr": 1e-3,
        "epochs": 30,
        "patience": 4,
        "weight_decay": 0.0,
        "fp16": True,
        "max_train_samples": None,
        "eval_max_samples": 50000,
        "time_budget_minutes": None,
    },
    "hybrid": {
        "k": 10,
        "w_sas": 0.6,
        "candidates": 50,
        "limit": 20,
        "tune_k": [10, 30, 60],
        "tune_w": [0.3, 0.5, 0.6, 0.8, 1.0],
    },
}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def load_session_config(path: str | Path | None = None, **overrides: Any) -> dict[str, Any]:
    """Load ``session.yaml`` over the defaults; ``overrides`` use dotted keys."""
    loaded: dict[str, Any] = {}
    if path is not None:
        with Path(path).open("r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle) or {}
    config = _merge(DEFAULTS, loaded)
    for dotted, value in overrides.items():
        node = config
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    return config
