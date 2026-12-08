import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import app.services.session_recommender as sess_svc
from app.core.config import settings
from app.db.models import SessionEvent
from tests.test_amazon_recommender import api_env  # noqa: F401  (shared fixture)


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def session_env(api_env, monkeypatch):  # noqa: F811
    db_path = api_env["SessionLocal"].kw["bind"].url.database

    def _conn():
        c = sqlite3.connect(db_path, check_same_thread=False)
        c.row_factory = sqlite3.Row
        return "sqlite", c

    monkeypatch.setattr(sess_svc, "get_conn", _conn)
    monkeypatch.setattr(sess_svc, "_ml_down_until", 0.0)
    monkeypatch.setattr(sess_svc, "_last_purge", 0.0)
    return api_env


def _db(env):
    return env["SessionLocal"]()


def test_append_event_debounces_weak_but_not_strong(session_env):
    db = _db(session_env)
    assert sess_svc.append_event(db, None, "s1", 1, "weak", now=NOW)
    assert not sess_svc.append_event(db, None, "s1", 1, "weak", now=NOW + timedelta(seconds=5))
    assert sess_svc.append_event(db, None, "s1", 1, "weak", now=NOW + timedelta(seconds=60))
    assert sess_svc.append_event(db, None, "s1", 1, "strong", now=NOW + timedelta(seconds=61))
    assert not sess_svc.append_event(db, None, None, 1, "weak")  # no owner -> nothing stored
    assert db.query(SessionEvent).count() == 3
    db.close()


def test_load_sequence_cuts_on_time_gap_and_requires_recent_tail(session_env):
    db = _db(session_env)
    gap = settings.SESSION_GAP_HOURS
    old = NOW - timedelta(hours=gap * 3)
    sess_svc.append_event(db, None, "s1", 1, "weak", now=old)  # previous session
    sess_svc.append_event(db, None, "s1", 2, "weak", now=NOW - timedelta(hours=2))
    sess_svc.append_event(db, None, "s1", 3, "strong", now=NOW - timedelta(hours=1))
    seq = sess_svc.load_sequence(db, None, "s1", now=NOW)
    assert [e["book_id"] for e in seq] == ["2", "3"]
    assert seq[-1]["event_type"] == "strong"
    # newest event older than the gap -> a brand new (empty) session
    assert sess_svc.load_sequence(db, None, "s1", now=NOW + timedelta(hours=gap * 2)) == []
    db.close()


def test_purge_removes_only_expired_events(session_env):
    db = _db(session_env)
    days = settings.SESSION_EVENT_RETENTION_DAYS
    sess_svc.append_event(db, None, "s1", 1, "weak", now=NOW - timedelta(days=days + 1))
    sess_svc.append_event(db, None, "s1", 2, "weak", now=NOW)
    # append_event no longer purges on the hot path (retention runs at
    # startup / hourly in the background); both events are still present.
    assert sorted(e.book_id for e in db.query(SessionEvent).all()) == ["1", "2"]
    sess_svc.purge_old_events(db, now=NOW, force=True)
    ids = sorted(e.book_id for e in db.query(SessionEvent).all())
    assert ids == ["2"]
    db.close()


def test_session_endpoint_maps_ids_and_hydrates(session_env, monkeypatch):
    client = session_env["client"]
    captured = {}

    def fake_ml(payload):
        captured.update(payload)
        # ids on the wire are book_id_csv (= books.goodreads_id)
        return {
            "mode": "hybrid",
            "degraded": False,
            "session_gap_hours": settings.SESSION_GAP_HOURS,
            "books": [
                {"id": 1001, "score": 0.1, "reason": "Co-visited", "source": "both"},  # == seen book -> dropped
                {"id": 1004, "score": 0.09, "reason": "Readers continued here", "source": "covis"},
                {"id": 1005, "score": 0.08, "reason": "Sequence model", "source": "sasrec"},
            ],
        }

    monkeypatch.setattr(sess_svc.ml_client, "session_recommend_from_model", fake_ml)

    assert client.post("/api/recommendations/session", json={}, headers={"X-Session-ID": "g1"}).json()[
        "books"
    ] == []  # no events yet

    for web_id in (1, 2):
        r = client.post("/api/recommendations/events/weak", json={"book_id": web_id}, headers={"X-Session-ID": "g1"})
        assert r.status_code == 200

    r = client.post("/api/recommendations/session", json={"limit": 5}, headers={"X-Session-ID": "g1"})
    assert r.status_code == 200
    body = r.json()
    assert [e["event_type"] for e in captured["events"]] == ["weak", "weak"]
    assert all(isinstance(e["book_id"], str) for e in captured["events"])
    ids = [b["id"] for b in body["books"]]
    assert "1" not in ids and "2" not in ids
    assert body["books"][0]["why"] == "Readers continued here"
    assert body["meta"]["sequence_length"] == 2


def test_session_endpoint_degrades_to_empty_when_model_down(session_env, monkeypatch):
    client = session_env["client"]
    monkeypatch.setattr(sess_svc.ml_client, "session_recommend_from_model", lambda payload: None)
    client.post("/api/recommendations/events/weak", json={"book_id": 1}, headers={"X-Session-ID": "g2"})
    r = client.post("/api/recommendations/session", json={}, headers={"X-Session-ID": "g2"})
    assert r.status_code == 200
    assert r.json()["books"] == []
    assert r.json()["meta"]["mode"] == "unavailable"


def test_strong_event_logged_on_order(session_env):
    client = session_env["client"]
    headers = {"Authorization": f"Bearer {session_env['token1']}", "X-Session-ID": "g3"}
    r = client.post(
        "/api/users/me/orders",
        json={"shipping_address": "1 Main St", "items": [{"book_id": "4", "format": "paperback", "quantity": 1}]},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    db = _db(session_env)
    rows = db.query(SessionEvent).filter(SessionEvent.event_type == "strong").all()
    assert [(x.user_id, x.book_id) for x in rows] == [("user-1", "4")]
    db.close()
