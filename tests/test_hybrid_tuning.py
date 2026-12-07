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
    _selected_weights,
    _selection_key,
    _spec,
    evaluate_selected_hybrid,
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

    def test_selected_weights_must_come_from_validation_of_same_run(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "selected_hybrid.json"
            payload = {
                "run_id": "run-1",
                "selected_on": "validation",
                "weights": {
                    "als_weight": 0.35,
                    "content_weight": 0.25,
                    "popularity_weight": 0.40,
                },
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(_selected_weights(path, "run-1")[0], payload["weights"])
            with self.assertRaisesRegex(ValueError, "same run"):
                _selected_weights(path, "another-run")
            payload["selected_on"] = "test"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "validation"):
                _selected_weights(path, "run-1")
            payload["selected_on"] = "validation"
            payload["weights"]["popularity_weight"] = 0.5
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "sum to 1"):
                _selected_weights(path, "run-1")

    def test_selected_evaluation_rejects_validation_cache_before_spark(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            (cache / "spec.json").write_text(
                json.dumps({"run_id": "run-1", "split": "validation"}), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "requires a test cache"):
                evaluate_selected_hybrid(
                    None, {}, cache.parent / "run-1", cache, cache / "selected_hybrid.json"
                )

    def test_test_notebook_uses_frozen_weights_without_training(self):
        notebook = json.loads(
            (
                Path(__file__).resolve().parents[1] / "notebooks/kaggle_hybrid_test.ipynb"
            ).read_text(encoding="utf-8")
        )
        code = "\n".join(
            "".join(cell["source"]) for cell in notebook["cells"] if cell["cell_type"] == "code"
        )
        for cell in notebook["cells"]:
            if cell["cell_type"] == "code":
                compile("".join(cell["source"]), cell["id"], "exec")
        self.assertNotIn('run_cli("train"', code)
        self.assertNotIn('"tune-hybrid"', code)
        self.assertEqual(code.count('"cache-candidates"'), 3)
        self.assertEqual(code.count('"evaluate-selected", "--run-id"'), 1)
        parsed = build_parser().parse_args(
            ["evaluate-selected", "--run-id", "run-1", "--cache-dir", "cache",
             "--selected-file", "selected_hybrid.json"]
        )
        self.assertEqual(parsed.selected_file, "selected_hybrid.json")

    def test_test_notebook_finds_separate_artifact_and_selected_datasets(self):
        notebook = json.loads(
            (
                Path(__file__).resolve().parents[1] / "notebooks/kaggle_hybrid_test.ipynb"
            ).read_text(encoding="utf-8")
        )
        params = next(cell for cell in notebook["cells"] if cell["id"] == "test-params")
        code = "".join(params["source"]).split("cache_matches =", 1)[0]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_id = "kaggle-full-20261204T002229Z"
            artifact = root / "artifacts_hybrid_4_12" / run_id
            for part in ("models/als/model", "models/content/features", "models/popularity/global"):
                (artifact / part).mkdir(parents=True)
            (artifact / "manifest.json").write_text(
                json.dumps({"run_id": run_id}), encoding="utf-8"
            )
            (artifact / "config.yaml").write_text("seed: 42\n", encoding="utf-8")
            duplicate = root / "notebook3996781a3e" / "artifacts" / run_id
            for part in ("models/als/model", "models/content/features", "models/popularity/global"):
                (duplicate / part).mkdir(parents=True)
            (duplicate / "manifest.json").write_text(
                json.dumps({"run_id": run_id}), encoding="utf-8"
            )
            (duplicate / "config.yaml").write_text("seed: 42\n", encoding="utf-8")
            selected = root / "selected_hybrid" / "selected_hybrid.json"
            selected.parent.mkdir()
            selected.write_text(
                json.dumps({"run_id": run_id, "selected_on": "validation", "weights": {
                    "als_weight": 0.35, "content_weight": 0.25, "popularity_weight": 0.4,
                }}),
                encoding="utf-8",
            )
            code = code.replace('Path("/kaggle/input")', f"Path({str(root)!r})")
            namespace = {}
            exec(compile(code, "test-params", "exec"), namespace)
            self.assertEqual(namespace["RESUME_ARTIFACTS_FROM"], str(artifact.resolve()))
            self.assertEqual(namespace["SELECTED_FILE"], str(selected.resolve()))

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
