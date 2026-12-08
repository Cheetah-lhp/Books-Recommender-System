"""Verify the deployment gate and live fallback without Torch or Docker."""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.serving.api import (  # noqa: E402
    _fuse_live_results,
    _load_session_gate,
    create_app,
)


class FakeEngine:
    manifest = {"run_id": "long-run"}
    aliases = {"1": 0, "2": 1, "3": 2}
    items = [{"work_id": "10"}, {"work_id": "20"}, {"work_id": "30"}]

    def recommend(self, payload, mapping, limit):
        return {
            "books": [
                {"id": "1", "work_id": "10", "score": 0.9, "reason": "long term"},
                {"id": "2", "work_id": "20", "score": 0.8, "reason": "long term"},
            ],
            "id_namespace": "book_id_csv",
        }


class FakeSession:
    sasrec = object()

    def recommend(self, events, limit):
        return {
            "books": [
                {"id": "3", "score": 0.9, "reason": "recent"},
                {"id": "2", "score": 0.8, "reason": "recent"},
            ],
        }


class FakeResolver:
    def resolve(self, ids):
        return {}

    def close(self):
        pass


def _write_gate(root, *, long_run="long-run"):
    bundle = root / "bundle"
    bundle.mkdir()
    (bundle / "manifest.json").write_text(
        json.dumps({
            "run_id": "session-run",
            "vocab_hash": "abc",
            "book_id_namespace": "book_id_csv",
        }),
        encoding="utf-8",
    )
    gate = root / "session_gate.json"
    gate.write_text(
        json.dumps({
            "enabled": True,
            "long_term_run_id": long_run,
            "session_run_id": "session-run",
            "session_vocab_hash": "abc",
            "session_weight": 0.75,
            "rank_constant": 60,
        }),
        encoding="utf-8",
    )
    return bundle, gate


def test_session_fusion_uses_gate_and_falls_back_on_run_mismatch():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        bundle, gate = _write_gate(root)
        valid = _load_session_gate(gate, "long-run", bundle)
        assert valid["enabled"] is True
        base = FakeEngine().recommend({}, {}, 50)
        result = _fuse_live_results(
            base,
            FakeSession().recommend([], 50),
            FakeEngine(),
            valid,
            [{"book_id": "1", "event_type": "weak"}],
            3,
        )
        assert result["mode"] == "session_fusion"
        assert [row["work_id"] for row in result["books"]] == ["20", "30"]
        assert result["id_namespace"] == "book_id_csv"

        web_base = {**base, "id_namespace": "web", "books": [{
            "id": "777", "work_id": "20", "score": 0.8, "reason": "long term"
        }]}
        web_result = _fuse_live_results(
            web_base, FakeSession().recommend([], 50), FakeEngine(), valid, [], 3,
            {"777": "2"},
        )
        assert web_result["id_namespace"] == "book_id_csv"
        assert next(row for row in web_result["books"] if row["work_id"] == "20")["id"] == "2"

        app = create_app(
            root,
            engine=FakeEngine(),
            resolver=FakeResolver(),
            session_engine=FakeSession(),
            session_bundle=bundle,
            session_gate_file=gate,
        )
        assert {route.path for route in app.routes} >= {"/health", "/recommend"}

        gate.write_text(
            gate.read_text(encoding="utf-8").replace("long-run", "different-run"),
            encoding="utf-8",
        )
        assert _load_session_gate(gate, "long-run", bundle)["enabled"] is False
