from __future__ import annotations

from pathlib import Path
from typing import Any

from books_recommender.artifacts import update_manifest, write_json
from books_recommender.evaluation.metrics import spark_catalog_coverage, spark_ranking_metrics
from books_recommender.models.als import als_candidates, load_als
from books_recommender.models.content import content_candidates
from books_recommender.models.hybrid import exclude_seen_and_rank, hybrid_candidates
from books_recommender.models.item_item import item_item_candidates
from books_recommender.models.popularity import popularity_candidates


def evaluate_run(spark, config: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    from pyspark.sql import functions as F

    processed = Path(config["paths"]["processed"])
    interactions = spark.read.parquet(str(processed / "interactions")).cache()
    books = spark.read.parquet(str(processed / "books")).cache()
    split_name = config["evaluation"]["split"]
    truth_all = interactions.filter(F.col("split") == split_name).select("user_id", "item_idx")
    user_limit = config["evaluation"].get("max_users")
    if user_limit is not None:
        user_limit = int(user_limit)
        if user_limit <= 0:
            raise ValueError("evaluation.max_users must be positive")
        users = (
            truth_all.select("user_id")
            .distinct()
            .orderBy(F.xxhash64("user_id", F.lit(int(config["seed"]))), "user_id")
            .limit(user_limit)
            .cache()
        )
        truth = truth_all.join(users, "user_id", "inner").cache()
        train = interactions.filter(F.col("split") == "train").join(users, "user_id").cache()
    else:
        truth = truth_all.cache()
        users = truth.select("user_id").distinct().cache()
        train = interactions.filter(F.col("split") == "train").cache()
    ks = sorted({int(value) for value in config["evaluation"]["ks"]})
    if not ks or any(k <= 0 for k in ks):
        raise ValueError("evaluation.ks must contain positive integers")
    max_k = max(ks)
    evaluation_dir = run_dir / "evaluation"
    if user_limit is not None:
        evaluation_dir /= f"smoke-{user_limit}"
    prediction_dir = evaluation_dir / "predictions"
    predictions: dict[str, Any] = {}

    popularity_path = run_dir / "models" / "popularity" / "global"
    if popularity_path.exists():
        popularity = popularity_candidates(
            spark,
            run_dir,
            users,
            max(max_k, int(config["models"]["hybrid"]["popularity_candidates"])),
        )
        predictions["popularity"] = exclude_seen_and_rank(popularity, train, max_k)

    item_path = run_dir / "models" / "item_item" / "neighbors"
    if item_path.exists():
        item_candidates = item_item_candidates(spark, run_dir, train, max_k + 100)
        predictions["item_item"] = exclude_seen_and_rank(item_candidates, train, max_k)

    als_path = run_dir / "models" / "als" / "model"
    als_for_hybrid = None
    if als_path.exists():
        model = load_als(run_dir)
        als_for_hybrid = exclude_seen_and_rank(
            als_candidates(model, users, int(config["models"]["als"]["candidates"]) + 100),
            train,
            int(config["models"]["als"]["candidates"]),
        ).cache()
        predictions["als"] = als_for_hybrid.filter(F.col("rank") <= max_k)

    content_path = run_dir / "models" / "content" / "features"
    content_for_hybrid = None
    if content_path.exists():
        content_for_hybrid = exclude_seen_and_rank(
            content_candidates(
                spark,
                run_dir,
                train.join(users, "user_id", "inner"),
                int(config["models"]["content"]["candidates"]) + 100,
                int(config["models"]["content"]["max_history"]),
            ),
            train,
            int(config["models"]["content"]["candidates"]),
        ).cache()
        predictions["content"] = content_for_hybrid.filter(F.col("rank") <= max_k)

    popularity_for_hybrid = None
    if popularity_path.exists():
        popularity_for_hybrid = exclude_seen_and_rank(
            popularity_candidates(
                spark,
                run_dir,
                users,
                int(config["models"]["hybrid"]["popularity_candidates"]) + 100,
            ),
            train,
            int(config["models"]["hybrid"]["popularity_candidates"]),
        ).cache()

    if (
        als_for_hybrid is not None
        and content_for_hybrid is not None
        and popularity_for_hybrid is not None
    ):
        predictions["hybrid"] = hybrid_candidates(
            als_for_hybrid,
            content_for_hybrid,
            popularity_for_hybrid,
            config,
            max(int(config["models"]["als"]["candidates"]), max_k),
        ).cache()

    report: dict[str, Any] = {
        "split": split_name,
        "scope": "smoke" if user_limit is not None else "all_users",
        "max_users": user_limit,
        "ks": ks,
        "users": users.count(),
        "truth_items": truth.count(),
        "models": {},
    }
    for name, frame in predictions.items():
        frame.write.mode("overwrite").parquet(str(prediction_dir / name))
        metrics = spark_ranking_metrics(frame, truth, ks)
        metrics.update(spark_catalog_coverage(frame, books, ks))
        report["models"][name] = metrics

    metrics_path = evaluation_dir / "metrics.json" if user_limit is not None else run_dir / "metrics.json"
    write_json(metrics_path, report)
    if user_limit is None:
        update_manifest(run_dir, status="evaluated", metrics="metrics.json")
    for frame in (als_for_hybrid, content_for_hybrid, popularity_for_hybrid):
        if frame is not None:
            frame.unpersist()
    users.unpersist()
    truth.unpersist()
    train.unpersist()
    books.unpersist()
    interactions.unpersist()
    return report
