from __future__ import annotations

import hashlib
import json
import math
from copy import deepcopy
from pathlib import Path
from typing import Any

from books_recommender.artifacts import write_json
from books_recommender.evaluation.metrics import spark_ranking_metrics
from books_recommender.models.als import als_candidates, load_als
from books_recommender.models.content import content_candidates
from books_recommender.models.hybrid import exclude_seen_and_rank, hybrid_candidates
from books_recommender.models.popularity import popularity_candidates

SOURCES = ("popularity", "als", "content")
WEIGHT_GRID = (
    (0.70, 0.25, 0.05),
    (0.55, 0.25, 0.20),
    (0.45, 0.25, 0.30),
    (0.35, 0.25, 0.40),
    (0.25, 0.25, 0.50),
)


def _ready(path: Path) -> bool:
    return (path / "_SUCCESS").is_file()


def _candidate_options(config: dict[str, Any]) -> dict[str, int]:
    return {
        "als": int(config["models"]["als"]["candidates"]),
        "content": int(config["models"]["content"]["candidates"]),
        "popularity": int(config["models"]["hybrid"]["popularity_candidates"]),
        "content_max_history": int(config["models"]["content"]["max_history"]),
    }


def _spec(
    config: dict[str, Any], run_dir: Path, max_users: int, split: str, user_offset: int = 0
) -> dict[str, Any]:
    if max_users <= 0:
        raise ValueError("max_users must be positive")
    if user_offset < 0:
        raise ValueError("user_offset must be nonnegative")
    if split not in {"validation", "test"}:
        raise ValueError("split must be validation or test")
    prepared_manifest = Path(config["paths"]["processed"]) / "manifest.json"
    if not prepared_manifest.is_file():
        raise FileNotFoundError(f"Prepared data missing: {prepared_manifest}")
    manifest = json.loads(prepared_manifest.read_text(encoding="utf-8"))
    if manifest.get("seed") != config["seed"] or manifest.get("mode") != config["mode"]:
        raise ValueError("Prepared data does not match the saved run configuration")
    spec = {
        "version": 1,
        "run_id": run_dir.name,
        "split": split,
        "max_users": max_users,
        "seed": int(config["seed"]),
        "catalog_size": int(manifest["books"]),
        "prepared_manifest_sha256": hashlib.sha256(prepared_manifest.read_bytes()).hexdigest(),
        "candidates": _candidate_options(config),
    }
    if user_offset:
        spec["user_offset"] = user_offset
    return spec


def cache_candidates(
    spark,
    config: dict[str, Any],
    run_dir: Path,
    cache_dir: Path,
    *,
    split: str,
    max_users: int,
    source: str,
    user_offset: int = 0,
) -> dict[str, Any]:
    from pyspark.sql import functions as F

    if source not in SOURCES:
        raise ValueError(f"Unknown source: {source}")
    spec = _spec(config, run_dir, max_users, split, user_offset)
    cache_dir = cache_dir.resolve()
    spec_path = cache_dir / "spec.json"
    if spec_path.is_file():
        if json.loads(spec_path.read_text(encoding="utf-8")) != spec:
            raise ValueError(f"Candidate cache has a different run, split, or data: {cache_dir}")
    elif cache_dir.exists() and any(cache_dir.iterdir()):
        raise ValueError(f"Candidate cache has no spec.json: {cache_dir}")
    else:
        cache_dir.mkdir(parents=True, exist_ok=True)
        write_json(spec_path, spec)

    destination = cache_dir / source
    if _ready(destination):
        print(f"Skipping completed {split} candidates: {source}", flush=True)
        return spec

    interactions = spark.read.parquet(str(Path(config["paths"]["processed"]) / "interactions"))
    truth_path = cache_dir / "truth"
    if not _ready(truth_path):
        truth_all = interactions.filter(F.col("split") == split).select("user_id", "item_idx")
        ordered = (
            truth_all.select("user_id")
            .distinct()
            .orderBy(F.xxhash64("user_id", F.lit(int(config["seed"]))), "user_id")
            .limit(max_users + user_offset)
            .cache()
        )
        try:
            if user_offset:
                skipped = (
                    ordered.orderBy(
                        F.xxhash64("user_id", F.lit(int(config["seed"]))), "user_id"
                    )
                    .limit(user_offset)
                    .select("user_id")
                )
                users = ordered.join(skipped, "user_id", "left_anti")
            else:
                users = ordered
            truth_all.join(users, "user_id").write.mode("overwrite").parquet(str(truth_path))
        finally:
            ordered.unpersist()
        print(f"Cached {split} truth: {truth_path}", flush=True)

    truth = spark.read.parquet(str(truth_path))
    users = truth.select("user_id").distinct().cache()
    train = interactions.filter(F.col("split") == "train").join(users, "user_id").cache()
    try:
        options = spec["candidates"]
        if source == "popularity":
            frame = exclude_seen_and_rank(
                popularity_candidates(spark, run_dir, users, options["popularity"] + 100),
                train,
                options["popularity"],
            )
        elif source == "als":
            frame = exclude_seen_and_rank(
                als_candidates(load_als(run_dir), users, options["als"] + 100),
                train,
                options["als"],
            )
        else:
            frame = exclude_seen_and_rank(
                content_candidates(
                    spark,
                    run_dir,
                    train,
                    options["content"] + 100,
                    options["content_max_history"],
                ),
                train,
                options["content"],
            )
        frame.select("user_id", "item_idx", "score", "rank").write.mode("overwrite").parquet(
            str(destination)
        )
        print(f"Cached {source} candidates: {destination}", flush=True)
    finally:
        train.unpersist()
        users.unpersist()
    return spec


def _coverage_at_k(frame, catalog_size: int, k: int) -> float:
    if catalog_size <= 0:
        return 0.0
    from pyspark.sql import functions as F

    return frame.filter(F.col("rank") <= k).select("item_idx").distinct().count() / catalog_size


def _selection_key(trial: dict[str, Any]) -> tuple[float, float, float, int]:
    metrics = trial["metrics"]
    return (
        metrics["ndcg@10"],
        metrics["recall@10"],
        metrics["recall@20"],
        -trial["index"],
    )


def tune_hybrid(spark, config: dict[str, Any], run_dir: Path, cache_dir: Path) -> dict[str, Any]:
    cache_dir = cache_dir.resolve()
    spec_path = cache_dir / "spec.json"
    if not spec_path.is_file():
        raise FileNotFoundError(f"Candidate cache metadata missing: {spec_path}")
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if spec.get("run_id") != run_dir.name or spec.get("split") != "validation":
        raise ValueError("Hybrid tuning requires validation candidates from this run")
    if (
        spec.get("version") != 1
        or spec.get("seed") != int(config["seed"])
        or spec.get("candidates") != _candidate_options(config)
    ):
        raise ValueError("Candidate cache does not match the saved model configuration")
    for name in ("truth", *SOURCES):
        if not _ready(cache_dir / name):
            raise FileNotFoundError(f"Cached {name} is incomplete: {cache_dir / name}")

    truth = spark.read.parquet(str(cache_dir / "truth")).select("user_id", "item_idx").cache()
    candidates = {name: spark.read.parquet(str(cache_dir / name)).cache() for name in SOURCES}
    ks = (5, 10, 20)
    try:
        truth_count = truth.count()
        users = truth.select("user_id").distinct().count()
        if truth_count == 0:
            raise ValueError("Validation cache contains no positive test items")
        keys = ["user_id", "item_idx"]
        union = (
            candidates["als"]
            .select(*keys)
            .unionByName(candidates["content"].select(*keys))
            .unionByName(candidates["popularity"].select(*keys))
            .dropDuplicates()
        )
        candidate_hits = {
            name: truth.join(frame.select(*keys).dropDuplicates(), keys).count()
            for name, frame in (*candidates.items(), ("union", union))
        }
        baseline = spark_ranking_metrics(candidates["popularity"], truth, list(ks))
        baseline["catalog_coverage@10"] = _coverage_at_k(
            candidates["popularity"], spec["catalog_size"], 10
        )
        trials: list[dict[str, Any]] = []
        for index, (als_weight, content_weight, popularity_weight) in enumerate(WEIGHT_GRID):
            trial_config = deepcopy(config)
            weights = {
                "als_weight": als_weight,
                "content_weight": content_weight,
                "popularity_weight": popularity_weight,
            }
            trial_config["models"]["hybrid"].update(weights)
            ranked = hybrid_candidates(
                candidates["als"],
                candidates["content"],
                candidates["popularity"],
                trial_config,
                max(ks),
            ).cache()
            try:
                metrics = spark_ranking_metrics(ranked, truth, list(ks))
                metrics["catalog_coverage@10"] = _coverage_at_k(ranked, spec["catalog_size"], 10)
            finally:
                ranked.unpersist()
            trial = {"index": index, "weights": weights, "metrics": metrics}
            trials.append(trial)
            print(
                f"Validation {weights}: ndcg@10={metrics['ndcg@10']:.4f}, "
                f"recall@10={metrics['recall@10']:.4f}",
                flush=True,
            )
        selected = max(trials, key=_selection_key)
        report = {
            "run_id": run_dir.name,
            "split": "validation",
            "scope": f"sample_{spec['max_users']}",
            "users": users,
            "truth_items": truth_count,
            "candidate_hits": candidate_hits,
            "popularity_baseline": baseline,
            "selection_metric": "ndcg@10, then recall@10 and recall@20",
            "trials": trials,
            "selected": selected,
            "selected_beats_popularity_ndcg_at_10": (
                selected["metrics"]["ndcg@10"] > baseline["ndcg@10"]
            ),
        }
        write_json(cache_dir / "validation_report.json", report)
        write_json(
            cache_dir / "selected_hybrid.json",
            {
                "run_id": run_dir.name,
                "selected_on": "validation",
                "max_users": spec["max_users"],
                "weights": selected["weights"],
                "validation_metrics": selected["metrics"],
            },
        )
        return report
    finally:
        truth.unpersist()
        for frame in candidates.values():
            frame.unpersist()


def _selected_weights(path: Path, run_id: str) -> tuple[dict[str, float], dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(f"Selected validation weights missing: {path}")
    selected = json.loads(path.read_text(encoding="utf-8"))
    if selected.get("run_id") != run_id or selected.get("selected_on") != "validation":
        raise ValueError("Selected weights must come from validation of the same run")
    names = ("als_weight", "content_weight", "popularity_weight")
    raw = selected.get("weights")
    if not isinstance(raw, dict) or set(raw) != set(names):
        raise ValueError("Selected weights must contain ALS, content, and popularity")
    try:
        weights = {name: float(raw[name]) for name in names}
    except (TypeError, ValueError) as exc:
        raise ValueError("Selected weights must be numeric") from exc
    if any(not math.isfinite(value) or value < 0 for value in weights.values()):
        raise ValueError("Selected weights must be finite and nonnegative")
    if not math.isclose(sum(weights.values()), 1.0, rel_tol=0, abs_tol=1e-6):
        raise ValueError("Selected weights must sum to 1")
    return weights, selected


def evaluate_selected_hybrid(
    spark,
    config: dict[str, Any],
    run_dir: Path,
    cache_dir: Path,
    selected_path: Path,
) -> dict[str, Any]:
    """Score one frozen validation choice on cached test candidates, without tuning."""
    cache_dir = cache_dir.resolve()
    spec_path = cache_dir / "spec.json"
    if not spec_path.is_file():
        raise FileNotFoundError(f"Test candidate cache metadata missing: {spec_path}")
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if spec.get("split") != "test":
        raise ValueError("Selected hybrid evaluation requires a test cache")
    expected = _spec(
        config, run_dir, int(spec["max_users"]), "test", int(spec.get("user_offset", 0))
    )
    if spec != expected:
        raise ValueError("Test candidate cache does not match this run and prepared data")
    for name in ("truth", *SOURCES):
        if not _ready(cache_dir / name):
            raise FileNotFoundError(f"Cached {name} is incomplete: {cache_dir / name}")
    selected_path = selected_path.resolve()
    weights, selected = _selected_weights(selected_path, run_dir.name)

    truth = spark.read.parquet(str(cache_dir / "truth")).select("user_id", "item_idx").cache()
    candidates = {name: spark.read.parquet(str(cache_dir / name)).cache() for name in SOURCES}
    ks = (5, 10, 20)
    try:
        truth_count = truth.count()
        users = truth.select("user_id").distinct().count()
        if truth_count == 0:
            raise ValueError("Test cache contains no positive items")
        keys = ["user_id", "item_idx"]
        union = (
            candidates["als"].select(*keys)
            .unionByName(candidates["content"].select(*keys))
            .unionByName(candidates["popularity"].select(*keys))
            .dropDuplicates()
        )
        candidate_hits = {
            name: truth.join(frame.select(*keys).dropDuplicates(), keys).count()
            for name, frame in (*candidates.items(), ("union", union))
        }
        baseline = spark_ranking_metrics(candidates["popularity"], truth, list(ks))
        baseline["catalog_coverage@10"] = _coverage_at_k(
            candidates["popularity"], spec["catalog_size"], 10
        )
        variants = {}
        default_weights = {
            name: float(config["models"]["hybrid"][name]) for name in weights
        }
        for label, variant_weights in (
            ("default_hybrid", default_weights),
            ("selected_hybrid", weights),
        ):
            trial_config = deepcopy(config)
            trial_config["models"]["hybrid"].update(variant_weights)
            ranked = hybrid_candidates(
                candidates["als"],
                candidates["content"],
                candidates["popularity"],
                trial_config,
                max(ks),
            ).cache()
            try:
                metrics = spark_ranking_metrics(ranked, truth, list(ks))
                metrics["catalog_coverage@10"] = _coverage_at_k(
                    ranked, spec["catalog_size"], 10
                )
            finally:
                ranked.unpersist()
            variants[label] = {"weights": variant_weights, "metrics": metrics}
            print(
                f"Test {label}: ndcg@10={metrics['ndcg@10']:.4f}, "
                f"recall@10={metrics['recall@10']:.4f}",
                flush=True,
            )
        report = {
            "run_id": run_dir.name,
            "split": "test",
            "scope": f"sample_{spec['max_users']}",
            "users": users,
            "truth_items": truth_count,
            "candidate_hits": candidate_hits,
            "selected_on": selected["selected_on"],
            "validation_users": selected.get("max_users"),
            "selected_file_sha256": hashlib.sha256(selected_path.read_bytes()).hexdigest(),
            "popularity_baseline": baseline,
            **variants,
        }
        write_json(cache_dir / "test_report.json", report)
        return report
    finally:
        truth.unpersist()
        for frame in candidates.values():
            frame.unpersist()
