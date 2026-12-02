from __future__ import annotations

import math
from collections.abc import Iterable


def precision_at_k(recommended: Iterable[int], relevant: set[int], k: int) -> float:
    items = list(recommended)[:k]
    return sum(item in relevant for item in items) / k if k else 0.0


def recall_at_k(recommended: Iterable[int], relevant: set[int], k: int) -> float:
    if not relevant:
        return 0.0
    return sum(item in relevant for item in list(recommended)[:k]) / len(relevant)


def ndcg_at_k(recommended: Iterable[int], relevant: set[int], k: int) -> float:
    gains = [
        1.0 / math.log2(index + 2)
        for index, item in enumerate(list(recommended)[:k])
        if item in relevant
    ]
    ideal = sum(1.0 / math.log2(index + 2) for index in range(min(k, len(relevant))))
    return sum(gains) / ideal if ideal else 0.0


def catalog_coverage_at_k(recommendations: Iterable[Iterable[int]], catalog: Iterable[int], k: int) -> float:
    """Fraction of catalog works appearing in at least one user's top-K list."""
    catalog_ids = set(catalog)
    if not catalog_ids or k <= 0:
        return 0.0
    recommended = {
        item
        for ranking in recommendations
        for item in list(ranking)[:k]
        if item in catalog_ids
    }
    return len(recommended) / len(catalog_ids)


def average_precision_at_k(recommended: Iterable[int], relevant: set[int], k: int) -> float:
    if not relevant:
        return 0.0
    hits = 0
    total = 0.0
    for rank, item in enumerate(list(recommended)[:k], start=1):
        if item in relevant:
            hits += 1
            total += hits / rank
    return total / min(k, len(relevant))


def reciprocal_rank(recommended: Iterable[int], relevant: set[int], k: int) -> float:
    for rank, item in enumerate(list(recommended)[:k], start=1):
        if item in relevant:
            return 1.0 / rank
    return 0.0


def spark_ranking_metrics(predictions, truth, ks: list[int]) -> dict[str, float]:
    from pyspark.sql import functions as F

    truth = truth.select("user_id", "item_idx").dropDuplicates().cache()
    users = truth.select("user_id").distinct()
    truth_counts = truth.groupBy("user_id").agg(F.count(F.lit(1)).alias("truth_count"))
    results: dict[str, float] = {}

    for k in sorted(set(int(value) for value in ks)):
        top = predictions.filter(F.col("rank") <= k).select("user_id", "item_idx", "rank")
        marked = (
            top.join(truth.withColumn("hit", F.lit(1)), ["user_id", "item_idx"], "left")
            .fillna(0, subset=["hit"])
            .withColumn("discounted_gain", F.col("hit") / F.log2(F.col("rank") + F.lit(1)))
        )
        per_user = marked.groupBy("user_id").agg(
            F.sum("hit").alias("hits"),
            F.sum("discounted_gain").alias("dcg"),
        )
        complete = (
            users.join(truth_counts, "user_id")
            .join(per_user, "user_id", "left")
            .fillna(0.0, subset=["hits", "dcg"])
            .withColumn("recall", F.col("hits") / F.col("truth_count"))
            .withColumn(
                "ideal_dcg",
                F.expr(
                    f"aggregate(sequence(1, cast(least({k}, truth_count) as int)), 0D, "
                    "(acc, x) -> acc + 1D / log2(x + 1D))"
                ),
            )
            .withColumn(
                "ndcg",
                F.when(F.col("ideal_dcg") > 0, F.col("dcg") / F.col("ideal_dcg")).otherwise(0.0),
            )
        )
        row = complete.agg(
            F.avg("recall").alias("recall"),
            F.avg("ndcg").alias("ndcg"),
        ).first()
        for metric in ("recall", "ndcg"):
            results[f"{metric}@{k}"] = float(row[metric] or 0.0)
    truth.unpersist()
    return results


def spark_catalog_coverage(predictions, books, ks: list[int]) -> dict[str, float]:
    from pyspark.sql import functions as F

    unique_books = books.select("item_idx").dropDuplicates().cache()
    try:
        catalog_size = unique_books.count()
        if not catalog_size:
            return {f"catalog_coverage@{k}": 0.0 for k in ks}
        first_ranks = (
            predictions.filter(F.col("rank") <= max(ks))
            .select("item_idx", "rank")
            .join(unique_books, "item_idx", "inner")
            .groupBy("item_idx")
            .agg(F.min("rank").alias("first_rank"))
        )
        counts = first_ranks.agg(
            *[
                F.sum(F.when(F.col("first_rank") <= int(k), 1).otherwise(0)).alias(f"k{k}")
                for k in ks
            ]
        ).first()
        return {
            f"catalog_coverage@{k}": float(counts[f"k{k}"] or 0) / catalog_size
            for k in ks
        }
    finally:
        unique_books.unpersist()


def catalog_metrics(predictions, train, books, k: int) -> dict[str, float]:
    from pyspark.sql import functions as F

    top = predictions.filter(F.col("rank") <= int(k)).select("user_id", "item_idx", "rank")
    catalog_size = books.select("item_idx").distinct().count()
    coverage = top.select("item_idx").distinct().count() / catalog_size if catalog_size else 0.0

    counts = train.groupBy("item_idx").agg(F.count(F.lit(1)).alias("item_count"))
    total = train.count()
    novelty_row = (
        top.join(counts, "item_idx", "left")
        .fillna(0, subset=["item_count"])
        .agg(
            F.avg(
                -F.log2(
                    (F.col("item_count") + F.lit(1.0)) / F.lit(float(total + max(catalog_size, 1)))
                )
            ).alias("novelty")
        )
        .first()
    )

    ranked_genres = top.join(books.select("item_idx", "genres"), "item_idx", "left")
    left = ranked_genres.alias("left")
    right = ranked_genres.alias("right")
    pairs = left.join(
        right,
        (F.col("left.user_id") == F.col("right.user_id"))
        & (F.col("left.rank") < F.col("right.rank")),
        "inner",
    )
    diversity_row = (
        pairs.select(
            F.when(
                F.size(F.array_union(F.col("left.genres"), F.col("right.genres"))) > 0,
                1.0
                - F.size(F.array_intersect(F.col("left.genres"), F.col("right.genres")))
                / F.size(F.array_union(F.col("left.genres"), F.col("right.genres"))),
            )
            .otherwise(0.0)
            .alias("distance")
        )
        .agg(F.avg("distance").alias("diversity"))
        .first()
    )

    return {
        f"catalog_coverage@{k}": float(coverage),
        f"novelty@{k}": float(novelty_row["novelty"] or 0.0),
        f"genre_diversity@{k}": float(diversity_row["diversity"] or 0.0),
    }
