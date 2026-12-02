"""Resume a completed model without launching Spark or redoing prior work."""

import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.config import load_config  # noqa: E402
from books_recommender import training  # noqa: E402


class TrainingResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = load_config(Path(__file__).resolve().parents[1] / "model/configs/demo.yaml")
        self.config["paths"]["processed"] = str(root / "processed")
        self.config["paths"]["artifacts"] = str(root / "artifacts")
        self.config.setdefault("serving", {})["enabled"] = False
        processed = root / "processed"
        processed.mkdir()
        (processed / "manifest.json").write_text("{}", encoding="utf-8")
        self.run_dir = root / "artifacts" / "resume-test"
        self.calls = []

    def popularity(self, _spark, _config, run_dir):
        self.calls.append("popularity")
        for marker in training.MODEL_MARKERS["popularity"]:
            path = run_dir / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def als(self, _spark, _config, run_dir):
        self.calls.append("als")
        path = run_dir / training.MODEL_MARKERS["als"][0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")

    def manifest(self):
        return json.loads((self.run_dir / "manifest.json").read_text(encoding="utf-8"))

    def content(self, _spark, _config, run_dir):
        self.calls.append("content")
        path = run_dir / training.MODEL_MARKERS["content"][0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def test_resume_skips_complete_model_and_retries_failed_model(self):
        with patch.object(training, "train_popularity", self.popularity):
            training.train_models(None, self.config, ["popularity"], "resume-test")

        with patch.object(training, "train_als", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                training.train_models(None, self.config, ["als"], "resume-test", resume=True)
        self.assertEqual(self.manifest()["completed_models"], ["popularity"])
        self.assertEqual(self.manifest()["current_model"], "als")

        with patch.object(training, "train_popularity", self.popularity), patch.object(
            training, "train_als", self.als
        ):
            training.train_models(None, self.config, ["popularity", "als"], "resume-test", resume=True)
        self.assertEqual(self.calls, ["popularity", "als"])
        self.assertEqual(self.manifest()["completed_models"], ["popularity", "als"])
        self.assertEqual(self.manifest()["status"], "trained")
        self.assertEqual(self.manifest()["models"], ["popularity", "als"])

    def test_hybrid_resume_reuses_three_saved_models(self):
        with patch.object(training, "train_popularity", self.popularity), patch.object(
            training, "train_als", self.als
        ), patch.object(training, "train_content", self.content):
            training.train_models(None, self.config, ["popularity"], "resume-test")
            training.train_models(None, self.config, ["als"], "resume-test", resume=True)
            training.train_models(None, self.config, ["content"], "resume-test", resume=True)
            training.train_models(None, self.config, ["hybrid"], "resume-test", resume=True)
        self.assertEqual(self.calls, ["popularity", "als", "content"])
        self.assertEqual(
            self.manifest()["completed_models"], ["popularity", "als", "content", "hybrid"]
        )
        self.assertEqual(self.manifest()["status"], "trained")
        self.assertEqual(self.manifest()["models"], ["popularity", "als", "content", "hybrid"])

    def test_legacy_run_infers_only_finished_artifacts_and_checks_config(self):
        with patch.object(training, "train_popularity", self.popularity):
            training.train_models(None, self.config, ["popularity"], "resume-test")
        legacy = self.manifest()
        del legacy["completed_models"]
        legacy["models"] = list(training.AVAILABLE_MODELS)  # Old all-model run stopped in item-item.
        (self.run_dir / "manifest.json").write_text(json.dumps(legacy), encoding="utf-8")

        changed = deepcopy(self.config)
        changed["seed"] = 99
        with self.assertRaisesRegex(ValueError, "Resume config differs"):
            training.train_models(None, changed, ["als"], "resume-test", resume=True)

        with patch.object(training, "train_als", self.als):
            training.train_models(None, self.config, ["als"], "resume-test", resume=True)
        self.assertEqual(self.manifest()["completed_models"], ["popularity", "als"])
        self.assertEqual(self.manifest()["models"], ["popularity", "als"])
        self.assertEqual(self.calls, ["popularity", "als"])


if __name__ == "__main__":
    unittest.main()
