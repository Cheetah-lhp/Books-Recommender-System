from __future__ import annotations

import hashlib
import json
import math
from copy import deepcopy
from pathlib import Path
from typing import Any

from books_recommender.artifacts import write_json
from books_recommender.evaluation.hybrid_tuning import (
    SOURCES,
    _coverage_at_k,
    _ready,
    _selected_weights,
    _selection_key,
    _spec,
)
from books_recommender.evaluation.metrics import spark_ranking_metrics
from books_recommender.models.hybrid import hybrid_candidates

RRF_GRID = (
    (10, 0.50, 0.35, 0.15),
    (10, 0.35, 0.35, 0.30),
    (10, 0.25, 0.25, 0.50),
    (60, 0.50, 0.35, 0.15),
    (60, 0.35, 0.35, 0.30),
    (60, 0.35, 0.25, 0.40),
    (60, 0.25, 0.25, 0.50),
)
KS = (5, 10, 20)


def _validate_params(params: dict[str, Any]) -> dict[str, Any]:
    names = ("als", "content", "popularity")
    raw_weights = params.get("weights")
    if not isinstance(raw_weights, dict) or set(raw_weights) != set(names):
        raise ValueError("RRF weights must contain ALS, content, and popularity")
    try:
        weights = {name: float(raw_weights[name]) for name in names}
        rank_constant = int(params["rank_constant"])
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError("RRF parameters must be numeric") from exc
    if rank_constant <= 0 or any(not math.isfinite(v) or v < 0 for v in weights.values()):
        raise ValueError("RRF parameters must be positive and finite")
    if not math.isclose(sum(weights.values()), 1.0, rel_tol=0, abs_tol=1e-6):
        raise ValueError("RRF weights must sum to 1")
    return {"rank_constant": rank_constant, "weights": weights}


def rrf_candidates(candidates: dict[str, Any], params: dict[str, Any], limit: int):
    from pyspark.sql import Window
    from pyspark.sql import functions as F

    params = _validate_params(params)
    if limit <= 0:
        raise ValueError("RRF limit must be positive")
    constant = params["rank_constant"]
    frames = []
    for source in SOURCES:
        frames.append(
            candidates[source]
            .select("user_id", "item_idx", "rank")
            .withColumn(
                "contribution",
                F.lit(params["weights"][source]) / (F.lit(constant) + F.col("rank")),
            )
        )
    union = frames[0].unionByName(frames[1]).unionByName(frames[2])
    scores = union.groupBy("user_id", "item_idx").agg(F.sum("contribution").alias("score"))
    order = Window.partitionBy("user_id").orderBy(F.desc("score"), F.asc("item_idx"))
    return scores.withColumn("rank", F.row_number().over(order)).filter(F.col("rank") <= limit)


def _load_cache_spec(config: dict[str, Any], run_dir: Path, cache_dir: Path, split: str):
    spec_path = cache_dir / "spec.json"
    if not spec_path.is_file():
        raise FileNotFoundError(f"Candidate cache metadata missing: {spec_path}")
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if spec.get("split") != split:
        raise ValueError(f"RRF requires a {split} candidate cache")
    expected = _spec(
        config, run_dir, int(spec["max_users"]), split, int(spec.get("user_offset", 0))
    )
    if spec != expected:
        raise ValueError("Candidate cache does not match the run and prepared data")
    for name in ("truth", *SOURCES):
        if not _ready(cache_dir / name):
            raise FileNotFoundError(f"Cached {name} is incomplete: {cache_dir / name}")
    return spec


def _load_frames(spark, cache_dir: Path):
    truth = spark.read.parquet(str(cache_dir / "truth")).select("user_id", "item_idx").cache()
    candidates = {name: spark.read.parquet(str(cache_dir / name)).cache() for name in SOURCES}
    return truth, candidates


def _metrics(frame, truth, catalog_size: int) -> dict[str, float]:
    metrics = spark_ranking_metrics(frame, truth, list(KS))
    metrics["catalog_coverage@10"] = _coverage_at_k(frame, catalog_size, 10)
    return metrics


def _candidate_hits(truth, candidates) -> dict[str, int]:
    keys = ["user_id", "item_idx"]
    union = (
        candidates["als"].select(*keys)
        .unionByName(candidates["content"].select(*keys))
        .unionByName(candidates["popularity"].select(*keys))
        .dropDuplicates()
    )
    return {
        name: truth.join(frame.select(*keys).dropDuplicates(), keys).count()
        for name, frame in (*candidates.items(), ("union", union))
    }


def tune_rrf(spark, config: dict[str, Any], run_dir: Path, cache_dir: Path) -> dict[str, Any]:
    cache_dir = cache_dir.resolve()
    spec = _load_cache_spec(config, run_dir, cache_dir, "validation")
    if int(spec.get("user_offset", 0)) != 0:
        raise ValueError("RRF tuning expects the original validation cohort")
    truth, candidates = _load_frames(spark, cache_dir)
    try:
        users = truth.select("user_id").distinct().count()
        truth_items = truth.count()
        if not truth_items:
            raise ValueError("Validation cache contains no truth items")
        baseline = _metrics(candidates["popularity"], truth, spec["catalog_size"])
        trials = []
        for index, (constant, als, content, popularity) in enumerate(RRF_GRID):
            params = {
                "rank_constant": constant,
                "weights": {"als": als, "content": content, "popularity": popularity},
            }
            ranked = rrf_candidates(candidates, params, max(KS)).cache()
            try:
                metrics = _metrics(ranked, truth, spec["catalog_size"])
            finally:
                ranked.unpersist()
            trials.append({"index": index, "params": params, "metrics": metrics})
            print(f"RRF {params}: NDCG@10={metrics['ndcg@10']:.4f}", flush=True)
        selected = max(trials, key=_selection_key)
        report = {
            "run_id": run_dir.name,
            "split": "validation",
            "users": users,
            "truth_items": truth_items,
            "candidate_hits": _candidate_hits(truth, candidates),
            "popularity_baseline": baseline,
            "selection_metric": "ndcg@10, then recall@10 and recall@20",
            "trials": trials,
            "selected": selected,
            "selected_beats_popularity_ndcg_at_10": (
                selected["metrics"]["ndcg@10"] > baseline["ndcg@10"]
            ),
        }
        write_json(cache_dir / "rrf_validation_report.json", report)
        write_json(
            cache_dir / "selected_rrf.json",
            {
                "run_id": run_dir.name,
                "selected_on": "validation",
                "validation_users": users,
                "params": selected["params"],
                "validation_metrics": selected["metrics"],
            },
        )
        return report
    finally:
        truth.unpersist()
        for frame in candidates.values():
            frame.unpersist()


def evaluate_rrf(
    spark,
    config: dict[str, Any],
    run_dir: Path,
    cache_dir: Path,
    selected_path: Path,
    reference_hybrid_path: Path,
) -> dict[str, Any]:
    cache_dir = cache_dir.resolve()
    spec = _load_cache_spec(config, run_dir, cache_dir, "test")
    if int(spec.get("user_offset", 0)) < 200:
        raise ValueError("Fresh test cohort must not overlap the first 200 test users")
    selected_path = selected_path.resolve()
    if not selected_path.is_file():
        raise FileNotFoundError(f"Selected RRF file missing: {selected_path}")
    selected = json.loads(selected_path.read_text(encoding="utf-8"))
    if selected.get("run_id") != run_dir.name or selected.get("selected_on") != "validation":
        raise ValueError("RRF parameters must be chosen on validation of the same run")
    params = _validate_params(selected["params"])
    reference_weights, _ = _selected_weights(reference_hybrid_path.resolve(), run_dir.name)
    truth, candidates = _load_frames(spark, cache_dir)
    try:
        users = truth.select("user_id").distinct().count()
        truth_items = truth.count()
        if not truth_items:
            raise ValueError("Test cache contains no truth items")
        baseline = _metrics(candidates["popularity"], truth, spec["catalog_size"])
        reference_config = deepcopy(config)
        reference_config["models"]["hybrid"].update(reference_weights)
        reference = hybrid_candidates(
            candidates["als"], candidates["content"], candidates["popularity"],
            reference_config, max(KS),
        ).cache()
        try:
            reference_metrics = _metrics(reference, truth, spec["catalog_size"])
        finally:
            reference.unpersist()
        ranked = rrf_candidates(candidates, params, max(KS)).cache()
        try:
            rrf_metrics = _metrics(ranked, truth, spec["catalog_size"])
        finally:
            ranked.unpersist()
        report = {
            "run_id": run_dir.name,
            "split": "test",
            "scope": f"fresh_{spec['max_users']}_after_{spec['user_offset']}",
            "users": users,
            "truth_items": truth_items,
            "candidate_hits": _candidate_hits(truth, candidates),
            "rrf_selected_on": selected["selected_on"],
            "selected_rrf_sha256": hashlib.sha256(selected_path.read_bytes()).hexdigest(),
            "popularity_baseline": baseline,
            "previous_hybrid": {"weights": reference_weights, "metrics": reference_metrics},
            "rrf_hybrid": {"params": params, "metrics": rrf_metrics},
        }
        write_json(cache_dir / "rrf_fresh_test_report.json", report)
        return report
    finally:
        truth.unpersist()
        for frame in candidates.values():
            frame.unpersist()
