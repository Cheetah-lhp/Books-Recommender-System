from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

from books_recommender.data.languages import normalize_language_code, normalize_language_list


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


def wrong_language_rate(
    recommended_languages: Iterable[str | None], allowed_languages: Iterable[str]
) -> float:
    allowed = set(normalize_language_list(allowed_languages))
    recs = list(recommended_languages)
    if not recs or not allowed:
        return 0.0
    mismatches = sum(
        (normalize_language_code(lang) not in allowed) for lang in recs
    )
    return mismatches / len(recs)


def fulfillment_rate(user_result_counts: Iterable[int], k: int) -> float:
    counts = list(user_result_counts)
    if not counts or k <= 0:
        return 0.0
    return sum(int(c) >= int(k) for c in counts) / len(counts)


def language_evaluation_summary(
    user_cases: Iterable[dict[str, Any]], k: int
) -> dict[str, float]:
    """Compute wrong_language_rate@k, language_match_rate@k, fulfillment_rate@k & per-language slices."""
    cases = list(user_cases)
    if not cases or k <= 0:
        return {
            f"wrong_language_rate@{k}": 0.0,
            f"language_match_rate@{k}": 0.0,
            f"fulfillment_rate@{k}": 0.0,
        }

    total_recs = 0
    total_wrong = 0
    fulfilled = 0
    per_lang_stats: dict[str, dict[str, int]] = {}

    for case in cases:
        allowed = normalize_language_list(case.get("allowed_languages"))
        allowed_set = set(allowed)
        recs = list(case.get("recommended_languages") or [])[:k]
        if len(recs) >= k:
            fulfilled += 1
        case_wrong = 0
        if allowed_set and recs:
            case_wrong = sum(
                (normalize_language_code(lang) not in allowed_set) for lang in recs
            )
            total_recs += len(recs)
            total_wrong += case_wrong

        slice_lang = normalize_language_code(case.get("primary_language")) or (
            allowed[0] if len(allowed) == 1 else None
        )
        if slice_lang:
            bucket = per_lang_stats.setdefault(
                slice_lang, {"users": 0, "fulfilled": 0, "recs": 0, "wrong": 0}
            )
            bucket["users"] += 1
            if len(recs) >= k:
                bucket["fulfilled"] += 1
            if allowed_set and recs:
                bucket["recs"] += len(recs)
                bucket["wrong"] += case_wrong

    wrong_rate = (total_wrong / total_recs) if total_recs else 0.0
    summary: dict[str, float] = {
        f"wrong_language_rate@{k}": float(wrong_rate),
        f"language_match_rate@{k}": float(1.0 - wrong_rate) if total_recs else 0.0,
        f"fulfillment_rate@{k}": float(fulfilled / len(cases)),
    }
    for lang, stats in sorted(per_lang_stats.items()):
        users_n = stats["users"]
        recs_n = stats["recs"]
        lang_wrong = (stats["wrong"] / recs_n) if recs_n else 0.0
        summary[f"language/{lang}/fulfillment_rate@{k}"] = (
            float(stats["fulfilled"] / users_n) if users_n else 0.0
        )
        summary[f"language/{lang}/wrong_language_rate@{k}"] = float(lang_wrong)
    return summary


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


def spark_language_metrics(predictions, truth, train, books, k: int) -> dict[str, float]:
    from pyspark.sql import functions as F

    k_int = int(k)
    top = predictions.filter(F.col("rank") <= k_int).select("user_id", "item_idx")
    users = truth.select("user_id").distinct()
    user_count = users.count()
    if user_count == 0:
        return {
            f"fulfillment_rate@{k_int}": 0.0,
            f"language_match_rate@{k_int}": 0.0,
            f"wrong_language_rate@{k_int}": 0.0,
        }

    rec_counts = (
        users.join(top.groupBy("user_id").agg(F.count(F.lit(1)).alias("cnt")), "user_id", "left")
        .fillna(0, subset=["cnt"])
    )
    fulfilled_users = rec_counts.filter(F.col("cnt") >= k_int).count()
    fulfillment = float(fulfilled_users / user_count)

    book_langs = books.select(
        "item_idx",
        F.lower(F.trim(F.coalesce(F.col("language_code"), F.lit("unknown")))).alias("lang"),
    ).filter(~F.col("lang").isin("", "unknown", "und", "mul"))

    user_hist_langs = (
        train.select("user_id", "item_idx")
        .join(book_langs, "item_idx", "inner")
        .groupBy("user_id")
        .agg(F.collect_set("lang").alias("hist_langs"))
    )
    truth_langs = (
        truth.select("user_id", "item_idx")
        .join(book_langs, "item_idx", "inner")
        .groupBy("user_id")
        .agg(F.collect_set("lang").alias("truth_langs"))
    )
    user_allowed_langs = (
        users.join(user_hist_langs, "user_id", "left")
        .join(truth_langs, "user_id", "left")
        .withColumn(
            "allowed_langs",
            F.when(
                F.size(F.coalesce(F.col("hist_langs"), F.array().cast("array<string>"))) > 0,
                F.col("hist_langs"),
            ).otherwise(F.coalesce(F.col("truth_langs"), F.array().cast("array<string>"))),
        )
        .select("user_id", "allowed_langs")
    )

    checked = (
        top.join(book_langs, "item_idx", "left")
        .join(user_allowed_langs, "user_id", "left")
        .filter(F.size(F.coalesce(F.col("allowed_langs"), F.array().cast("array<string>"))) > 0)
        .withColumn(
            "matched",
            F.when(
                F.col("lang").isNotNull() & F.array_contains(F.col("allowed_langs"), F.col("lang")),
                F.lit(1),
            ).otherwise(F.lit(0)),
        )
    )
    agg = checked.agg(
        F.count(F.lit(1)).alias("total"),
        F.sum("matched").alias("matched"),
    ).first()
    total_checked = int(agg["total"] or 0)
    matched_checked = int(agg["matched"] or 0)
    match_rate = float(matched_checked / total_checked) if total_checked else 0.0

    results: dict[str, float] = {
        f"fulfillment_rate@{k_int}": fulfillment,
        f"language_match_rate@{k_int}": match_rate,
        f"wrong_language_rate@{k_int}": float(1.0 - match_rate) if total_checked else 0.0,
    }

    primary_truth_lang = (
        truth.select("user_id", "item_idx")
        .join(book_langs, "item_idx", "inner")
        .groupBy("user_id")
        .agg(F.first("lang").alias("primary_lang"))
    )
    per_lang_rows = (
        rec_counts.join(primary_truth_lang, "user_id", "inner")
        .groupBy("primary_lang")
        .agg(
            F.count(F.lit(1)).alias("users"),
            F.sum(F.when(F.col("cnt") >= k_int, F.lit(1)).otherwise(F.lit(0))).alias("fulfilled"),
        )
        .filter(F.col("users") >= 10)
        .collect()
    )
    for row in per_lang_rows:
        code = row["primary_lang"]
        results[f"language/{code}/fulfillment_rate@{k_int}"] = float(
            row["fulfilled"] / row["users"]
        )
    return results
