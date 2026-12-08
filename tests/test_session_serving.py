"""The main recommendation and optional Session endpoints keep separate contracts."""

import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.serving.api import (  # noqa: E402
    RecommendationRequest,
    SessionRequest,
    create_app,
)


class FakeEngine:
    manifest = {"run_id": "remote-demo"}
    ranker = "rrf"
    available_languages = ["en", "vi"]

    def recommend(self, payload, mapping, limit):
        return {"books": [{"id": "1", "work_id": "10"}], "ranking": self.ranker}


class FakeSession:
    def recommend(self, events, limit, exclude_book_ids):
        return {"books": [], "events": events, "exclude": list(exclude_book_ids)}


class FakeResolver:
    def resolve(self, ids):
        return {}

    def close(self):
        pass


def _endpoint(app, path):
    return next(route.endpoint for route in app.routes if route.path == path)


def test_model_serves_rrf_and_separate_session_endpoint(tmp_path):
    app = create_app(
        tmp_path, engine=FakeEngine(), resolver=FakeResolver(),
        session_engine=FakeSession(), api_key="secret",
    )
    app.state.engine = FakeEngine()
    app.state.resolver = FakeResolver()
    app.state.session = FakeSession()
    health = _endpoint(app, "/health")()
    assert health["run_id"] == "remote-demo"
    assert health["ranking"] == "rrf"
    result = _endpoint(app, "/recommend")(
        RecommendationRequest(), authorization="Bearer secret", accept_language=None
    )
    assert result["ranking"] == "rrf"
    session = _endpoint(app, "/session/recommend")(
        SessionRequest(events=[{"book_id": "123", "event_type": "weak"}], exclude=["2"]),
        authorization="Bearer secret",
    )
    assert session["events"][0]["book_id"] == "123"
    assert session["exclude"] == ["2"]
    with pytest.raises(HTTPException) as denied:
        _endpoint(app, "/session/recommend")(
            SessionRequest(), authorization=None
        )
    assert denied.value.status_code == 401


def test_missing_session_bundle_returns_503(tmp_path):
    app = create_app(tmp_path, engine=FakeEngine(), resolver=FakeResolver())
    app.state.session = None
    with pytest.raises(HTTPException) as unavailable:
        _endpoint(app, "/session/recommend")(
            SessionRequest(), authorization=None
        )
    assert unavailable.value.status_code == 503
