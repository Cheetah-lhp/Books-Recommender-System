"""Regression checks for frozen selection, full denominators and portable checkpoints."""

import os

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from books_recommender.artifacts import write_json
from books_recommender.retraining import (
    SOURCES,
    cache,
    checkpoint,
    export,
    fused,
    metrics,
    read,
    report,
    strong_frame,
    train,
)


def tiny_cache(root, split, target):
    folder = root / "candidates" / split
    pq.write_table(
        pa.table(
            {
                "user_id": [1, 2],
                "item_idx": [target, target],
                "rating": [5, 0],
                "is_read": [True, False],
                "is_reviewed": [False, False],
            }
        ),
        _file(folder / "truth"),
    )
    for source in SOURCES:
        items = [target, 4] if source.startswith("als") else [4, 5]
        pq.write_table(
            pa.table({"user_id": [1, 1], "item_idx": items, "score": [2.0, 1.0], "rank": [1, 2]}),
            _file(folder / source),
        )


def _file(folder):
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "part.parquet"


def test_selection_test_and_missing_user_denominator(tmp_path):
    write_json(tmp_path / "base/manifest.json", {"books": 10})
    write_json(tmp_path / "experiment.json", {"seed": 42})
    tiny_cache(tmp_path, "validation", 3)
    tiny_cache(tmp_path, "test", 6)
    report(tmp_path, "validation")
    frozen = (tmp_path / "selected.json").read_bytes()
    report(tmp_path, "test")
    result = read(tmp_path / "test_report.json")
    assert result["trials"]["selected"]["metrics"]["recall@10"] == 0.5
    assert (tmp_path / "selected.json").read_bytes() == frozen
    assert result["strong_target_users"] == 1
    write_json(tmp_path / "experiment.json", {"seed": 99})
    with pytest.raises(ValueError, match="changed"):
        report(tmp_path, "test")


def test_rrf_and_checkpoint_only_after_success(tmp_path):
    ranking = {"a": {"u": [{"item_idx": 1, "rank": 1}]}}
    assert fused(ranking, {"a": 1}) == {"u": [1]}
    assert metrics({"u": [1]}, {"u": 1, "missing": 2}, 10)["recall@10"] == 0.5

    def fail():
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError):
        checkpoint(tmp_path, "model", fail)
    assert not (tmp_path / "completed/model.json").exists()
    checkpoint(tmp_path, "model", lambda: None)
    checkpoint(tmp_path, "model", fail)  # No re-training after completed marker.


@pytest.mark.skipif(os.environ.get("RUN_RETRAIN_SPARK") != "1", reason="Linux Spark gate")
def test_tiny_spark_training_cache_report(tmp_path):
    from books_recommender.config import load_config
    from pyspark.sql import SparkSession

    spark = (
        SparkSession.builder.master("local[2]")
        .appName("retrain-smoke")
        .config("spark.sql.shuffle.partitions", "2")
        .getOrCreate()
    )
    cfg = load_config("model/configs/full.yaml")
    cfg["mode"] = "sample"
    cfg["models"]["als"].update(max_iter=1, num_user_blocks=2, num_item_blocks=2)
    cfg["models"]["content"].update(num_features=128, min_doc_freq=1)
    cfg["models"]["item_item"].update(min_cooccurrence=1, max_history=5)
    cfg["models"]["popularity"]["top_n"] = 20
    write_json(
        tmp_path / "experiment.json",
        {"config": cfg, "candidates": 5, "validation_users": 4, "test_users": 4, "test_offset": 0},
    )
    try:
        events = []
        for user in range(1, 5):
            for item in range(1, 9):
                split = "validation" if item == 7 else "test" if item == 8 else "train"
                events.append(
                    (user, item, str(item), 5 if item != 6 else 0, item != 6, False, 4.0, split)
                )
        schema = (
            "user_id int,item_idx int,work_id string,rating int,"
            "is_read boolean,is_reviewed boolean,strength float,split string"
        )
        base = spark.createDataFrame(events, schema)
        strong = strong_frame(base.filter("split = 'train'"))
        assert strong.count() == 20
        assert strong.select("strength").first()[0] == 3.0
        books = spark.createDataFrame(
            [
                (
                    i,
                    str(i),
                    i,
                    "Book",
                    "Story adventure",
                    ["fiction"],
                    ["author"],
                    ["adventure"],
                    "en",
                    2000,
                )
                for i in range(1, 9)
            ],
            "item_idx int,work_id string,canonical_book_id int,title string,description string,"
            "genres array<string>,authors array<string>,shelves array<string>,"
            "language_code string,publication_year int",
        )
        for name, data in (
            ("base", base),
            ("strong", strong.unionByName(base.filter("split != 'train'"))),
        ):
            data.write.parquet(str(tmp_path / name / "interactions"))
            books.write.parquet(str(tmp_path / name / "books"))
            spark.createDataFrame(
                [(i, str(i), i) for i in range(1, 9)], "edition_id int,work_id string,item_idx int"
            ).write.parquet(str(tmp_path / name / "edition_to_work"))
            write_json(
                tmp_path / name / "manifest.json", {"books": 8, "book_id_namespace": "book_id_csv"}
            )
        for source in SOURCES:
            train(spark, tmp_path, source)
            cache(spark, tmp_path, "validation", source)
            cache(spark, tmp_path, "test", source)
        report(tmp_path, "validation")
        report(tmp_path, "test")
        assert read(tmp_path / "test_report.json")["trials"]["selected"]["metrics"]["users"] == 4
        # Seen weak item 6 must remain excluded for every model.
        for source in SOURCES:
            assert (
                not spark.read.parquet(str(tmp_path / "candidates/test" / source))
                .filter("item_idx = 6")
                .count()
            )
        # Force a gate only in this synthetic test to exercise export/load/inference.
        write_json(tmp_path / "test_report.json", {"release_gate": True})
        export(spark, tmp_path)
        from books_recommender.serving.runtime import DemoRecommender

        engine = DemoRecommender(tmp_path / "runs/content/serving")
        result = engine.recommend(
            {
                "preferences": {"favorite_books": ["1"]},
                "history": [],
                "ratings": [],
                "feedback": {},
                "candidates": [],
            },
            {"1": "1"},
            3,
        )
        assert result["ranking"] == "experiment_rrf"
        assert len({r["work_id"] for r in result["books"]}) == len(result["books"])
    finally:
        spark.stop()
