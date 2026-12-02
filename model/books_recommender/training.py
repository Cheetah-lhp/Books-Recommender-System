from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from time import monotonic
from typing import Any

from books_recommender.artifacts import create_run, load_run, update_manifest
from books_recommender.models.als import train_als
from books_recommender.models.content import train_content
from books_recommender.models.item_item import train_item_item
from books_recommender.models.popularity import train_popularity

AVAILABLE_MODELS = ("popularity", "item_item", "als", "content", "hybrid")
MODEL_MARKERS = {
    "popularity": ("models/popularity/global/_SUCCESS", "models/popularity/by_genre/_SUCCESS"),
    "item_item": ("models/item_item/neighbors/_SUCCESS",),
    "als": ("models/als/parameters.json",),
    "content": ("models/content/tag_index/_SUCCESS",),
}


def _model_ready(run_dir: Path, name: str) -> bool:
    return all((run_dir / marker).is_file() for marker in MODEL_MARKERS.get(name, ()))


def _saved_config(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items() if key not in {"config_path", "repo_root"}}


def normalize_models(models: Iterable[str]) -> list[str]:
    values = [value.strip().lower().replace("-", "_") for value in models if value.strip()]
    if not values or "all" in values:
        return list(AVAILABLE_MODELS)
    unknown = sorted(set(values) - set(AVAILABLE_MODELS))
    if unknown:
        raise ValueError(f"Unknown models: {', '.join(unknown)}")
    if "hybrid" in values:
        values = list(dict.fromkeys(["popularity", "als", "content", *values]))
    return values


def train_models(
    spark,
    config: dict[str, Any],
    models: Iterable[str],
    run_id: str | None = None,
    resume: bool = False,
) -> tuple[str, Path]:
    processed = Path(config["paths"]["processed"])
    if not (processed / "manifest.json").exists():
        raise FileNotFoundError(
            f"Prepared data not found in {processed}. Run the 'prepare' command first."
        )
    requested = normalize_models(models)
    if resume:
        if not run_id:
            raise ValueError("--resume requires --run-id")
        identifier = run_id
        run_dir = Path(config["paths"]["artifacts"]) / identifier
        if not (run_dir / "manifest.json").is_file():
            raise FileNotFoundError(f"Run to resume not found: {run_dir}")
        if _saved_config(load_run(run_dir)) != _saved_config(config):
            raise ValueError("Resume config differs from the run config; use the original config")
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        completed = list(manifest.get("completed_models", []))
        if "completed_models" not in manifest:
            # Runs created before model checkpoints can recover only completed outputs.
            completed = [name for name in MODEL_MARKERS if _model_ready(run_dir, name)]
        missing = [name for name in completed if name in MODEL_MARKERS and not _model_ready(run_dir, name)]
        if missing:
            raise FileNotFoundError(f"Completed model artifacts are missing: {', '.join(missing)}")
    else:
        identifier, run_dir = create_run(config, run_id)
        completed = []
    selected = list(dict.fromkeys([*completed, *requested]))
    update_manifest(run_dir, status="training", models=selected, completed_models=completed)
    trainers = {
        "popularity": train_popularity,
        "item_item": train_item_item,
        "als": train_als,
        "content": train_content,
    }
    for name in requested:
        if name in trainers:
            if name in completed:
                print(f"Skipping completed {name}", flush=True)
                continue
            update_manifest(run_dir, current_model=name)
            print(f"Training {name}...", flush=True)
            started = monotonic()
            trainers[name](spark, config, run_dir)
            completed.append(name)
            update_manifest(run_dir, completed_models=completed, current_model=None)
            print(f"Trained {name} in {(monotonic() - started) / 60:.1f} minutes", flush=True)
    if (
        config.get("serving", {}).get("enabled")
        and {"als", "content"}.issubset(selected)
        and {"als", "content"}.issubset(requested)
    ):
        from books_recommender.serving.export import export_serving

        export_serving(spark, config, run_dir)
    if "hybrid" in requested and "hybrid" not in completed:
        completed.append("hybrid")
        update_manifest(run_dir, completed_models=completed)
    update_manifest(run_dir, status="trained", current_model=None)
    return identifier, run_dir
