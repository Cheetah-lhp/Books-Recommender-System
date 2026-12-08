"""Guard the shared-benchmark adoption decision without large Kaggle data."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.evaluation.session_fusion import (  # noqa: E402
    evaluate,
    fuse_cohort,
    release_gate,
    tune_on_validation,
)
from books_recommender.evaluation.session_joint import (  # noqa: E402
    _user_contexts,
    compare_cached_runs,
    load_rrf_cache,
)
from books_recommender.session.data import SessionData  # noqa: E402
from books_recommender.session.hybrid import rrf_fuse  # noqa: E402


class SessionFusionTests(unittest.TestCase):
    def test_session_package_imports_without_training_modules(self):
        self.assertTrue(callable(rrf_fuse))
        self.assertTrue(callable(SessionData))

    def test_validation_selection_and_common_test_gate(self):
        truth = {"u1": "a", "u2": "b"}
        incumbent = {"u1": ["x", "a"], "u2": ["x"]}
        session = {"u1": ["a"], "u2": ["b"]}
        selected = tune_on_validation(
            incumbent, session, truth, weights=(0.25, 0.75), k=2
        )["selected"]
        self.assertEqual(selected["session_weight"], 0.75)
        fused = fuse_cohort(
            incumbent, session, truth, session_weight=selected["session_weight"], k=2
        )
        baseline_metrics = evaluate(incumbent, truth, k=2)
        candidate_metrics = evaluate(fused, truth, k=2)
        self.assertTrue(
            release_gate(
                baseline_metrics,
                candidate_metrics,
                k=2,
                min_users=2,
                same_cohort=True,
                leakage_audit_passed=True,
            )["enabled"]
        )
        self.assertFalse(
            release_gate(baseline_metrics, candidate_metrics, k=2, min_users=2)["enabled"]
        )
        self.assertFalse(
            release_gate(
                baseline_metrics,
                candidate_metrics,
                k=2,
                min_users=3,
                same_cohort=True,
                leakage_audit_passed=True,
            )["enabled"]
        )

    def test_seen_works_and_held_out_target(self):
        truth = {"u": "target"}
        ranked = fuse_cohort(
            {"u": ["seen", "other"]},
            {"u": ["seen", "target"]},
            truth,
            seen={"u": ["seen"]},
            session_weight=0.5,
        )
        self.assertNotIn("seen", ranked["u"])
        with self.assertRaisesRegex(ValueError, "held-out target"):
            fuse_cohort(
                {"u": ["target"]},
                {},
                truth,
                seen={"u": ["target"]},
                session_weight=0.5,
            )

    def test_no_session_history_preserves_existing_ranking(self):
        truth = {"u": "a"}
        fused = fuse_cohort(
            {"u": ["a", "b"]}, {}, truth, session_weight=0.75, k=2
        )
        self.assertEqual(fused["u"], ["a", "b"])

    def test_session_context_excludes_held_out_events(self):
        class Tiny:
            user = np.array([2, 2, 2, 1, 1])
            item = np.array([11, 12, 99, 20, 98])
            etype = np.array([1, 2, 2, 1, 2])
            region = np.array([0, 0, 2, 0, 1])
            sess_start = np.array([0, 0, 0, 3, 3])
            max_len = 30

        contexts = _user_contexts(Tiny(), {"1", "2"})
        self.assertEqual(contexts["2"]["items"].tolist(), [11, 12])
        self.assertEqual(contexts["2"]["seen"], {11, 12})
        self.assertEqual(contexts["2"]["observed"], {11, 12, 99})
        self.assertEqual(contexts["1"]["items"].tolist(), [20])

    def test_rrf_cache_reconstruction_uses_same_truth_and_numeric_tie_break(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            (cache / "spec.json").write_text('{"split":"test"}', encoding="utf-8")
            rows = {
                "truth": {"user_id": [7], "item_idx": [10]},
                "als": {"user_id": [7], "item_idx": [10], "rank": [1]},
                "content": {"user_id": [7], "item_idx": [20], "rank": [1]},
                "popularity": {"user_id": [7], "item_idx": [10], "rank": [2]},
            }
            for name, columns in rows.items():
                folder = cache / name
                folder.mkdir()
                pq.write_table(pa.table(columns), folder / "part-0.parquet")
                (folder / "_SUCCESS").touch()
            spec, truth, ranking = load_rrf_cache(
                cache,
                {
                    "rank_constant": 60,
                    "weights": {"als": 0.35, "content": 0.25, "popularity": 0.40},
                },
                "test",
            )
            self.assertEqual(spec["split"], "test")
            self.assertEqual(truth, {"7": "10"})
            self.assertEqual(ranking["7"][0], "10")

    def test_joint_report_requires_verified_old_baseline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            caches = []
            for split, folder_name, user, target in (
                ("validation", "validation-500", 7, 10),
                ("test", "fresh-test-200-after-200", 7, 11),
            ):
                cache = root / folder_name
                cache.mkdir()
                (cache / "spec.json").write_text(
                    '{"split":"' + split + '","run_id":"run","prepared_manifest_sha256":"hash"}',
                    encoding="utf-8",
                )
                rows = {
                    "truth": {"user_id": [user], "item_idx": [target]},
                    "als": {"user_id": [user], "item_idx": [20], "rank": [1]},
                    "content": {"user_id": [user], "item_idx": [21], "rank": [1]},
                    "popularity": {"user_id": [user], "item_idx": [22], "rank": [1]},
                }
                for name, columns in rows.items():
                    directory = cache / name
                    directory.mkdir()
                    pq.write_table(pa.table(columns), directory / "part.parquet")
                    (directory / "_SUCCESS").touch()
                caches.append(cache)
            selected = root / "selected_rrf.json"
            selected.write_text(
                '{"selected_on":"validation","run_id":"run","params":'
                '{"rank_constant":60,"weights":{"als":0.35,"content":0.25,"popularity":0.40}}}',
                encoding="utf-8",
            )
            bundle = root / "bundle"
            bundle.mkdir()
            pq.write_table(
                pa.table({"work_id": ["10", "11"]}), bundle / "vocab_items.parquet"
            )
            fake_session = (
                {"7": ["10", "11"]},
                {"7": []},
                {"7": []},
                {"7"},
                {"run_id": "session", "vocab_hash": "vocab"},
            )
            with patch(
                "books_recommender.evaluation.session_joint.session_rankings",
                return_value=fake_session,
            ):
                first = compare_cached_runs(
                    caches[0], caches[1], selected, root, bundle, min_test_users=1
                )
                self.assertFalse(first["release_gate"]["enabled"])
                (caches[1] / "rrf_fresh_test_report.json").write_text(
                    '{"rrf_hybrid":{"metrics":{"ndcg@10":0.0}}}', encoding="utf-8"
                )
                verified = compare_cached_runs(
                    caches[0], caches[1], selected, root, bundle, min_test_users=1
                )
                self.assertTrue(verified["baseline_reconstruction_verified"])
                self.assertTrue(verified["release_gate"]["enabled"])


if __name__ == "__main__":
    unittest.main()
