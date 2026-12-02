"""Small, dataset-free checks for the three reported offline metrics."""

import importlib.util
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.evaluation.metrics import (  # noqa: E402
    catalog_coverage_at_k,
    ndcg_at_k,
    recall_at_k,
)


class TopKMetricTests(unittest.TestCase):
    def test_one_held_out_work_and_its_rank(self):
        ranking = [10, 20, 30]
        relevant = {20}
        self.assertEqual(recall_at_k(ranking, relevant, 1), 0.0)
        self.assertEqual(recall_at_k(ranking, relevant, 3), 1.0)
        self.assertAlmostEqual(ndcg_at_k(ranking, relevant, 3), 1 / math.log2(3))

    def test_multiple_relevant_works_use_all_test_positives(self):
        ranking = [1, 4, 2]
        relevant = {2, 4, 5}
        self.assertAlmostEqual(recall_at_k(ranking, relevant, 3), 2 / 3)
        ideal = 1 + 1 / math.log2(3) + 1 / math.log2(4)
        actual = 1 / math.log2(3) + 1 / math.log2(4)
        self.assertAlmostEqual(ndcg_at_k(ranking, relevant, 3), actual / ideal)

    def test_catalog_coverage_counts_distinct_valid_works_across_users(self):
        rankings = [[1, 2], [2, 3], [999, 3]]
        catalog = [1, 2, 3, 4, 5]
        self.assertAlmostEqual(catalog_coverage_at_k(rankings, catalog, 1), 2 / 5)
        self.assertAlmostEqual(catalog_coverage_at_k(rankings, catalog, 2), 3 / 5)
        self.assertEqual(catalog_coverage_at_k(rankings, [], 2), 0.0)


@unittest.skipUnless(importlib.util.find_spec("pyspark"), "PySpark is not installed")
class SmallSparkIntegrationTests(unittest.TestCase):
    def test_evaluator_writes_only_three_metrics_and_keeps_smoke_separate(self):
        from pyspark.sql import SparkSession

        from books_recommender.evaluation.evaluator import evaluate_run

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spark = (
                SparkSession.builder.master("local[1]")
                .appName("topk-metrics-tiny-test")
                .config("spark.ui.enabled", "false")
                .config("spark.sql.shuffle.partitions", "1")
                .config("spark.sql.parquet.compression.codec", "uncompressed")
                .config("spark.local.dir", str(root / "spark-temp"))
                .getOrCreate()
            )
            try:
                processed = root / "processed"
                run_dir = root / "run"
                spark.createDataFrame(
                    [(1, 1, "train"), (1, 2, "test"), (2, 3, "train"), (2, 5, "test")],
                    ["user_id", "item_idx", "split"],
                ).write.parquet(str(processed / "interactions"))
                spark.createDataFrame([(i,) for i in range(1, 6)], ["item_idx"]).write.parquet(
                    str(processed / "books")
                )
                spark.createDataFrame(
                    [(2, 10.0), (4, 9.0), (5, 8.0)], ["item_idx", "score"]
                ).write.parquet(str(run_dir / "models" / "popularity" / "global"))
                (run_dir / "manifest.json").write_text('{"status":"trained"}')
                config = {
                    "seed": 42,
                    "paths": {"processed": str(processed)},
                    "evaluation": {"split": "test", "ks": [1, 2]},
                    "models": {"hybrid": {"popularity_candidates": 2}},
                }
                full = evaluate_run(spark, config, run_dir)
                self.assertEqual(full["models"]["popularity"], {
                    "recall@1": 0.5,
                    "ndcg@1": 0.5,
                    "catalog_coverage@1": 0.2,
                    "recall@2": 0.5,
                    "ndcg@2": 0.5,
                    "catalog_coverage@2": 0.4,
                })
                self.assertTrue((run_dir / "metrics.json").is_file())

                config["evaluation"]["max_users"] = 1
                smoke = evaluate_run(spark, config, run_dir)
                self.assertEqual(smoke["scope"], "smoke")
                self.assertEqual(smoke["users"], 1)
                self.assertTrue((run_dir / "evaluation" / "smoke-1" / "metrics.json").is_file())
                self.assertEqual(json.loads((run_dir / "metrics.json").read_text())["users"], 2)
            finally:
                spark.stop()


if __name__ == "__main__":
    unittest.main()
