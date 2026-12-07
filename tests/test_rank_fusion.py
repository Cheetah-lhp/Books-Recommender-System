"""Guard the Kaggle RRF workflow without loading the Goodreads data."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.cli import build_parser  # noqa: E402
from books_recommender.evaluation.hybrid_tuning import _spec  # noqa: E402
from books_recommender.evaluation.rank_fusion import (  # noqa: E402
    RRF_GRID,
    _validate_params,
    evaluate_rrf,
    tune_rrf,
)


class RankFusionTests(unittest.TestCase):
    def test_grid_and_selected_parameters(self):
        self.assertEqual(len(RRF_GRID), 7)
        for constant, als, content, popularity in RRF_GRID:
            params = {
                "rank_constant": constant,
                "weights": {"als": als, "content": content, "popularity": popularity},
            }
            self.assertEqual(_validate_params(params), params)
        with self.assertRaisesRegex(ValueError, "sum to 1"):
            _validate_params({"rank_constant": 60, "weights": {
                "als": 0.5, "content": 0.5, "popularity": 0.5,
            }})

    def test_offset_is_recorded_without_changing_existing_validation_spec(self):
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
            validation = _spec(config, root / "run", 500, "validation")
            self.assertNotIn("user_offset", validation)
            fresh = _spec(config, root / "run", 200, "test", 200)
            self.assertEqual(fresh["user_offset"], 200)
            with self.assertRaisesRegex(ValueError, "nonnegative"):
                _spec(config, root / "run", 200, "test", -1)

    def test_cli_and_notebook_keep_test_separate(self):
        parser = build_parser()
        cache = parser.parse_args([
            "cache-candidates", "--run-id", "run", "--cache-dir", "cache",
            "--source", "als", "--user-offset", "200",
        ])
        self.assertEqual(cache.user_offset, 200)
        self.assertEqual(parser.parse_args([
            "tune-rrf", "--run-id", "run", "--cache-dir", "cache",
        ]).command, "tune-rrf")
        notebook = json.loads((
            Path(__file__).resolve().parents[1] / "notebooks/kaggle_rrf_experiment.ipynb"
        ).read_text(encoding="utf-8"))
        code = "\n".join(
            "".join(cell["source"]) for cell in notebook["cells"] if cell["cell_type"] == "code"
        )
        for cell in notebook["cells"]:
            if cell["cell_type"] == "code":
                compile("".join(cell["source"]), cell["id"], "exec")
        self.assertNotIn('run_cli("train"', code)
        self.assertEqual(code.count('"cache-candidates"'), 6)
        self.assertEqual(code.count('"--user-offset"'), 3)
        self.assertEqual(code.count('"tune-rrf", "--run-id"'), 1)
        self.assertEqual(code.count('"evaluate-rrf", "--run-id"'), 1)

    def test_tune_and_test_reject_wrong_splits_before_spark(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            (cache / "spec.json").write_text(json.dumps({"split": "test"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "validation candidate cache"):
                tune_rrf(None, {}, cache / "run", cache)
            (cache / "spec.json").write_text(
                json.dumps({"split": "validation"}), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "test candidate cache"):
                evaluate_rrf(None, {}, cache / "run", cache, cache / "rrf", cache / "hybrid")

    def test_fresh_test_rejects_users_overlapping_first_200(self):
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
            run = root / "run"
            cache = root / "cache"
            cache.mkdir()
            (cache / "spec.json").write_text(
                json.dumps(_spec(config, run, 200, "test", 100)), encoding="utf-8"
            )
            for name in ("truth", "popularity", "als", "content"):
                (cache / name).mkdir()
                (cache / name / "_SUCCESS").touch()
            with self.assertRaisesRegex(ValueError, "must not overlap"):
                evaluate_rrf(None, config, run, cache, cache / "rrf", cache / "hybrid")


if __name__ == "__main__":
    unittest.main()
