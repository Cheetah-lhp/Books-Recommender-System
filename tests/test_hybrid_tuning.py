"""Validation tuning guards that do not require Spark or the full catalog."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.cli import build_parser  # noqa: E402
from books_recommender.evaluation.hybrid_tuning import (  # noqa: E402
    WEIGHT_GRID,
    _selection_key,
    _spec,
    tune_hybrid,
)


class HybridTuningTests(unittest.TestCase):
    def test_grid_has_valid_weights_and_validation_ranking_uses_ndcg_first(self):
        self.assertEqual(WEIGHT_GRID[0], (0.70, 0.25, 0.05))
        self.assertTrue(all(abs(sum(weights) - 1.0) < 1e-9 for weights in WEIGHT_GRID))
        high_recall = {"index": 0, "metrics": {"ndcg@10": 0.1, "recall@10": 0.3, "recall@20": 0.4}}
        high_ndcg = {"index": 1, "metrics": {"ndcg@10": 0.2, "recall@10": 0.2, "recall@20": 0.3}}
        self.assertIs(max([high_recall, high_ndcg], key=_selection_key), high_ndcg)
        tied = {"index": 2, "metrics": high_ndcg["metrics"]}
        self.assertIs(max([high_ndcg, tied], key=_selection_key), high_ndcg)

    def test_cache_spec_is_bound_to_prepared_data_and_validation_user_count(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            processed = root / "processed"
            processed.mkdir()
            (processed / "manifest.json").write_text(
                json.dumps({"seed": 42, "mode": "full", "books": 10}), encoding="utf-8"
            )
            config = {
                "seed": 42,
                "mode": "full",
                "paths": {"processed": str(processed)},
                "models": {
                    "als": {"candidates": 300},
                    "content": {"candidates": 300, "max_history": 50},
                    "hybrid": {"popularity_candidates": 100},
                },
            }
            spec = _spec(config, root / "artifacts" / "run-1", 500, "validation")
            self.assertEqual(
                (spec["run_id"], spec["max_users"], spec["catalog_size"]), ("run-1", 500, 10)
            )
            with self.assertRaisesRegex(ValueError, "max_users"):
                _spec(config, root / "run-1", 0, "validation")
            (processed / "manifest.json").write_text(
                json.dumps({"seed": 99, "mode": "full", "books": 10}), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "Prepared data"):
                _spec(config, root / "run-1", 500, "validation")

    def test_tuner_refuses_test_labels_before_spark_work(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "spec.json").write_text(
                json.dumps({"run_id": "run-1", "split": "test"}), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "requires validation"):
                tune_hybrid(None, {}, root.parent / "run-1", root)

    def test_cli_exposes_cache_and_tune_without_training(self):
        parser = build_parser()
        cache = parser.parse_args(
            ["cache-candidates", "--run-id", "run-1", "--cache-dir", "cache", "--source", "als"]
        )
        tune = parser.parse_args(["tune-hybrid", "--run-id", "run-1", "--cache-dir", "cache"])
        self.assertEqual((cache.split, cache.max_users, cache.source), ("validation", 500, "als"))
        self.assertEqual(tune.command, "tune-hybrid")

    def test_kaggle_tuning_notebook_never_calls_train_or_test_evaluation(self):
        notebook = json.loads(
            (
                Path(__file__).resolve().parents[1] / "notebooks/kaggle_hybrid_tuning.ipynb"
            ).read_text(encoding="utf-8")
        )
        code = "\n".join(
            "".join(cell["source"]) for cell in notebook["cells"] if cell["cell_type"] == "code"
        )
        self.assertNotIn('run_cli("train"', code)
        self.assertNotIn('run_cli("evaluate"', code)
        self.assertEqual(code.count('"cache-candidates"'), 3)
        self.assertEqual(code.count('"tune-hybrid"'), 1)


if __name__ == "__main__":
    unittest.main()
