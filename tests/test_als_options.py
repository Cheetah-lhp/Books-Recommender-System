"""Check ALS block sizing for the large Parquet dataset without starting Spark."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.models.als import _training_options  # noqa: E402


class ALSOptionsTests(unittest.TestCase):
    def test_full_uses_more_blocks_without_changing_model_rank(self):
        config = {"mode": "full", "models": {"als": {"rank": 64, "max_iter": 15}}}
        options = _training_options(config)
        self.assertEqual(options["num_user_blocks"], 64)
        self.assertEqual(options["num_item_blocks"], 64)
        self.assertEqual(options["rank"], 64)
        self.assertEqual(options["max_iter"], 15)
        self.assertEqual(config["models"]["als"], {"rank": 64, "max_iter": 15})

    def test_sample_keeps_spark_default_and_explicit_override_wins(self):
        sample = {"mode": "sample", "models": {"als": {}}}
        self.assertEqual(_training_options(sample)["num_user_blocks"], 10)
        full = {
            "mode": "full",
            "models": {"als": {"num_user_blocks": 32, "num_item_blocks": 48}},
        }
        self.assertEqual(_training_options(full)["num_user_blocks"], 32)
        self.assertEqual(_training_options(full)["num_item_blocks"], 48)


if __name__ == "__main__":
    unittest.main()
