from __future__ import annotations

from pathlib import Path
from typing import Any


def train_popularity(spark, config: dict[str, Any], run_dir: Path) -> None:
    from pyspark.sql import Window
    from pyspark.sql import functions as F

    processed = Path(config["paths"]["processed"])
    train = spark.read.parquet(str(processed / "interactions")).filter(F.col("split") == "train")
    books = spark.read.parquet(str(processed / "books"))
    destination = run_dir / "models" / "popularity"

    all_scores = (
        train.groupBy("item_idx", "work_id")
        .agg(
            F.count(F.lit(1)).alias("positive_count"),
            F.sum("strength").alias("strength_sum"),
            F.avg("strength").alias("strength_mean"),
        )
        .withColumn("score", F.log1p("positive_count") * F.col("strength_mean"))
    )
    top_n = int(config["models"]["popularity"]["top_n"])
    global_scores = all_scores.orderBy(F.desc("score"), F.asc("item_idx")).limit(top_n)
    global_scores.write.mode("overwrite").parquet(str(destination / "global"))

    min_share = float(config.get("data", {}).get("genre_popularity_min_share", 0.15))
    if "genre_shares" in books.columns and "genre_weights" in books.columns:
        paired = books.select(
            "item_idx",
            F.explode(
                F.arrays_zip(F.map_entries("genre_shares"), F.map_entries("genre_weights"))
            ).alias("pair"),
        ).select(
            "item_idx",
            F.col("pair.0.key").alias("genre"),
            F.col("pair.0.value").cast("double").alias("genre_share"),
            F.col("pair.1.value").cast("double").alias("genre_weight"),
        )
        fallback = (
            books.filter((F.col("genre_shares").isNull()) | (F.size("genre_shares") == 0))
            .select("item_idx", F.explode_outer("genres").alias("genre"))
            .filter(F.col("genre").isNotNull())
            .withColumn("genre_share", F.lit(1.0))
            .withColumn("genre_weight", F.lit(1.0))
        )
        book_genres = paired.filter(F.col("genre_share") >= F.lit(min_share)).unionByName(fallback)
    else:
        book_genres = (
            books.select("item_idx", F.explode_outer("genres").alias("genre"))
            .filter(F.col("genre").isNotNull())
            .withColumn("genre_share", F.lit(1.0))
            .withColumn("genre_weight", F.lit(1.0))
        )

    genre_scores = (
        book_genres.join(
            all_scores.select("item_idx", F.col("score").alias("pop_score"), "positive_count"),
            "item_idx",
            "inner",
        )
        .withColumn("score", F.col("pop_score") * F.col("genre_weight"))
        .withColumn(
            "rank",
            F.row_number().over(
                Window.partitionBy("genre").orderBy(F.desc("score"), F.asc("item_idx"))
            ),
        )
        .filter(F.col("rank") <= top_n)
    )
    genre_scores.write.mode("overwrite").partitionBy("genre").parquet(str(destination / "by_genre"))


def popularity_candidates(spark, run_dir: Path, users, limit: int):
    from pyspark.sql import functions as F

    scores = (
        spark.read.parquet(str(run_dir / "models" / "popularity" / "global"))
        .orderBy(F.desc("score"), F.asc("item_idx"))
        .limit(int(limit))
        .select("item_idx", F.col("score").cast("double").alias("score"))
    )
    return users.select("user_id").distinct().crossJoin(F.broadcast(scores))
