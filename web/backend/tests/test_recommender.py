import threading
import time

import pytest

import app.services.swr as swr
from app.services.recommender import (
    Signals,
    build_sections_from_payload,
    invalidate_user_recommendations,
    signals_from_dict,
    signals_to_dict,
)


def _book(book_id, rating=4.5, ratings_count=1000, tags=None):
    return {
        "id": str(book_id),
        "title": f"Book {book_id}",
        "author_name": "A",
        "rating": rating,
        "ratings_count": ratings_count,
        "tags": tags or ["fantasy"],
        "categories": tags or ["fantasy"],
        "score": 0.9,
        "why": "Because you read it",
    }


def test_signals_dict_roundtrip():
    signals = Signals(
        genres=["Fantasy"],
        ratings=[{"book_id": "7", "rating": 5.0}],
        shelves=[{"book_id": "7", "status": "read"}],
    )
    restored = signals_from_dict(signals_to_dict(signals))
    assert restored == signals
    # Unknown keys are ignored instead of raising.
    assert signals_from_dict({"genres": ["Sci-Fi"], "bogus": 1}).genres == ["Sci-Fi"]


def test_sections_derived_from_cached_ranked_payload():
    signals = Signals(genres=["Fantasy"], ratings=[{"book_id": "1", "rating": 5.0}])
    payload = {
        "ranked": [_book(1), _book(2, rating=4.8, ratings_count=100)],
        "signals": signals_to_dict(signals),
    }
    sections = build_sections_from_payload(payload)
    assert sections[0]["key"] == "based-on-read"
    assert sections[0]["title"] == "Based on Your Read Shelf"
    # Section books drop score/why into the wrapper shape.
    first = sections[0]["books"][0]
    assert first["score"] == 0.9
    assert first["why"] == "Because you read it"
    assert "score" not in first["book"]
    # Genre section is built from the same ranked list (no second model call).
    assert any(s["key"] == "genre-fantasy" for s in sections)
    assert any(s["key"] == "gems" for s in sections)


def test_sections_empty_without_taste_or_ranked():
    assert build_sections_from_payload({"ranked": [], "signals": signals_to_dict(Signals())}) == []
    signals = Signals(genres=["Fantasy"])
    assert build_sections_from_payload({"ranked": [], "signals": signals_to_dict(signals)}) == []


def test_invalidate_bumps_version_and_deletes_legacy_keys(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.services.recommender.cache_bump_version", lambda key: calls.append(("bump", key)) or 1
    )
    monkeypatch.setattr(
        "app.services.recommender.cache_delete_prefix", lambda prefix: calls.append(("del", prefix)) or 0
    )
    invalidate_user_recommendations("user-42")
    assert calls == [("bump", "recver:user-42"), ("del", "rec:user-42:")]
    # Anonymous users are a no-op and never raise.
    invalidate_user_recommendations(None)
    assert len(calls) == 2


class _FakeRedis:
    def __init__(self):
        self.store = {}
        self.lock = threading.Lock()

    def get_swr(self, key):
        # Mirror the real cache_get_swr contract: (payload, age_seconds).
        with self.lock:
            entry = self.store.get(key)
        if entry is None:
            return None
        value, stored_at = entry
        return value, max(0.0, time.time() - stored_at)

    def set_swr(self, key, value, ttl):
        with self.lock:
            self.store[key] = (value, time.time())
        return True


@pytest.fixture()
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(swr, "cache_get_swr", fake.get_swr)
    monkeypatch.setattr(swr, "cache_set_swr", fake.set_swr)
    swr._flights.clear()
    yield fake
    swr._flights.clear()


def test_swr_miss_then_fresh(fake_redis):
    calls = []
    payload, state = swr.swr_or_compute(
        "k1", lambda: calls.append(1) or {"books": [1]}, soft_seconds=60, hard_ttl=600
    )
    assert state == "miss"
    payload, state = swr.swr_or_compute(
        "k1", lambda: calls.append(1) or {"books": [2]}, soft_seconds=60, hard_ttl=600
    )
    assert state == "fresh"
    assert payload == {"books": [1]}
    assert len(calls) == 1


def test_swr_stale_returns_old_and_refreshes_in_background(fake_redis):
    swr.swr_or_compute("k2", lambda: {"books": [1]}, soft_seconds=0, hard_ttl=600)
    # Age the entry beyond the soft window but within the hard cap.
    fake_redis.store["k2"] = ({"books": [1]}, time.time() - 300)
    payload, state = swr.swr_or_compute(
        "k2", lambda: {"books": [2]}, soft_seconds=60, hard_ttl=600
    )
    assert state == "stale"
    assert payload == {"books": [1]}
    # Background refresh replaces the entry without blocking the caller.
    for _ in range(50):
        current, _age = fake_redis.get_swr("k2")
        if current == {"books": [2]}:
            break
        time.sleep(0.02)
    assert fake_redis.get_swr("k2")[0] == {"books": [2]}


def test_swr_singleflight_coalesces_concurrent_misses(fake_redis):
    calls = []

    def slow_compute():
        calls.append(1)
        time.sleep(0.2)
        return {"books": [9]}

    results = []

    def worker():
        results.append(
            swr.swr_or_compute("k3", slow_compute, soft_seconds=60, hard_ttl=600)[0]
        )

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(calls) == 1
    assert all(r == {"books": [9]} for r in results)


def test_swr_invalid_payload_is_never_cached(fake_redis):
    payload, state = swr.swr_or_compute(
        "k4",
        lambda: {"books": []},
        soft_seconds=60,
        hard_ttl=600,
        is_valid=lambda p: bool(p.get("books")),
    )
    assert state == "miss"
    assert fake_redis.get_swr("k4") is None
