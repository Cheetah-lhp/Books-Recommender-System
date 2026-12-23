from __future__ import annotations

import json
from pathlib import Path

from books_recommender.artifacts import update_manifest, write_json
from books_recommender.data.languages import normalize_language_code
from books_recommender.models.als import load_als


def export_serving(spark, config: dict, run_dir: Path) -> Path:
    """Write a bounded demo serving bundle with distributed Spark writers.

    Serving deliberately loads a small catalog into memory. Full-dataset training
    remains distributed; it must not silently create an unbounded serving bundle.
    """
    from pyspark.sql import Window
    from pyspark.sql import functions as F
    from pyspark.sql.types import StringType

    processed = Path(config["paths"]["processed"])
    prepared = json.loads((processed / "manifest.json").read_text(encoding="utf-8"))
    if prepared.get("book_id_namespace") != "book_id_csv":
        raise ValueError("Prepared data has an old ID namespace. Run prepare and train again.")
    books = spark.read.parquet(str(processed / "books"))
    count = books.count()
    maximum = int(config.get("serving", {}).get("max_items", 50000))
    if count > maximum:
        raise ValueError(f"Serving catalog has {count} works; limit is {maximum}. Use demo.yaml.")
    features_path = run_dir / "models" / "content" / "features"
    als_path = run_dir / "models" / "als" / "model"
    if not features_path.exists() or not als_path.exists():
        raise ValueError("Serving requires ALS and content models. Train --models hybrid first.")
    destination = run_dir / "serving"
    train = spark.read.parquet(str(processed / "interactions")).filter("split = 'train'")
    popularity = train.groupBy("item_idx").agg(
        (F.log1p(F.count(F.lit(1))) * F.avg("strength")).alias("popularity")
    )
    norm_lang_udf = F.udf(
        lambda val: normalize_language_code(val) or "unknown",
        StringType(),
    )
    features = spark.read.parquet(str(features_path)).select("item_idx", "features")
    if "genre_weights" in books.columns:
        genre_weights_col = F.coalesce(
            F.col("genre_weights"), F.create_map().cast("map<string,double>")
        ).alias("genre_weights")
    else:
        genre_weights_col = F.map_from_entries(
            F.transform(
                F.coalesce(F.col("genres"), F.array().cast("array<string>")),
                lambda g: F.struct(g, (1.0 / F.greatest(F.size("genres"), F.lit(1))).cast("double")),
            )
        ).alias("genre_weights")
    items = (
        books.join(features, "item_idx")
        .join(popularity, "item_idx", "left")
        .fillna(0.0, subset=["popularity"])
        .withColumn("language_code", norm_lang_udf(F.col("language_code")))
        .select(
            "item_idx",
            "work_id",
            "canonical_book_id",
            "title",
            "genres",
            genre_weights_col,
            "language_code",
            "features",
            "popularity",
        )
    )
    items.write.mode("overwrite").parquet(str(destination / "items"))

    edition_to_work = spark.read.parquet(str(processed / "edition_to_work"))
    edition_to_work.select(
        F.col("edition_id").cast("string").alias("source_book_id"), "item_idx"
    ).write.mode("overwrite").parquet(str(destination / "aliases"))

    # Export (item_idx, language_code) -> best edition_id so serving can switch edition by language.
    if "language_code" in edition_to_work.columns:
        editions_src = edition_to_work.withColumn(
            "language_code", norm_lang_udf(F.col("language_code"))
        )
        support_col = (
            F.col("edition_support").cast("long")
            if "edition_support" in editions_src.columns
            else F.lit(0).cast("long")
        )
        editions_src = editions_src.withColumn("_support", support_col)
    else:
        editions_src = (
            books.select(
                F.col("canonical_book_id").cast("long").alias("edition_id"),
                "item_idx",
                norm_lang_udf(F.col("language_code")).alias("language_code"),
            )
            .withColumn("_support", F.lit(0).cast("long"))
        )

    lang_window = Window.partitionBy("item_idx", "language_code").orderBy(
        F.desc("_support"), F.asc("edition_id")
    )
    work_languages = (
        editions_src.filter(F.col("language_code") != "unknown")
        .withColumn("_rn", F.row_number().over(lang_window))
        .filter(F.col("_rn") == 1)
        .select(
            "item_idx",
            "language_code",
            F.col("edition_id").cast("string").alias("source_book_id"),
        )
    )
    work_languages.write.mode("overwrite").parquet(str(destination / "work_languages"))

    lang_cfg = config.get("language", {})
    min_lang_books = int(lang_cfg.get("min_books", 20))
    lang_counts_rows = (
        work_languages.groupBy("language_code")
        .agg(F.countDistinct("item_idx").alias("work_count"))
        .orderBy(F.desc("work_count"), F.asc("language_code"))
        .collect()
    )
    available_languages = [
        {"code": row["language_code"], "count": int(row["work_count"])}
        for row in lang_counts_rows
        if int(row["work_count"]) >= min_lang_books
    ]
    if not available_languages and lang_counts_rows:
        available_languages = [
            {
                "code": lang_counts_rows[0]["language_code"],
                "count": int(lang_counts_rows[0]["work_count"]),
            }
        ]

    load_als(run_dir).itemFactors.write.mode("overwrite").parquet(str(destination / "als_items"))
    parameters = json.loads((run_dir / "models" / "als" / "parameters.json").read_text())
    write_json(
        destination / "manifest.json",
        {
            "version": 1,
            "run_id": run_dir.name,
            "book_id_namespace": "book_id_csv",
            "items": count,
            "num_features": config["models"]["content"]["num_features"],
            "max_history": config["models"]["content"]["max_history"],
            "als_candidates": config["models"]["als"]["candidates"],
            "content_candidates": config["models"]["content"]["candidates"],
            "als": parameters,
            "hybrid": config["models"]["hybrid"],
            "language": {
                "history_boost": float(lang_cfg.get("history_boost", 0.20)),
                "browser_boost": float(lang_cfg.get("browser_boost", 0.10)),
                "min_books": min_lang_books,
            },
            "available_languages": available_languages,
        },
    )
    update_manifest(run_dir, serving="serving/manifest.json")
    return destination
