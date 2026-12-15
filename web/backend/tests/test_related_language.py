"""Related products follow the viewer's languages."""

from __future__ import annotations

from types import SimpleNamespace

import app.services.amazon_recommender as svc

BOOKS = {
    2: {"id": 2, "title": "Chamber", "language": "en-US", "author_name": "A"},
    3: {"id": 3, "title": "حجرة", "language": "ara", "author_name": "A"},
    4: {"id": 4, "title": "Goblet", "language": "eng", "author_name": "A"},
    5: {"id": 5, "title": "Бийдъл", "language": "bg", "author_name": "A"},
}


class _Conn:
    def close(self):
        pass


def _patch(monkeypatch, ml_ids, seen):
    def ml(seed_ids, **kwargs):
        seen.append(kwargs.get("languages"))
        return ml_ids

    monkeypatch.setattr(svc, "_ml_candidates", ml)
    monkeypatch.setattr(svc, "_catalog_similar_ids", lambda target, limit=24: [5, 4])
    monkeypatch.setattr(svc, "get_books_by_ids_cached", lambda ids: {i: BOOKS[i] for i in ids if i in BOOKS})
    monkeypatch.setattr(svc, "cache_get_json", lambda key: None)
    monkeypatch.setattr(svc, "cache_set_json", lambda *a, **k: None)
    monkeypatch.setattr(svc, "get_conn", lambda: ("sqlite", _Conn()))
    monkeypatch.setattr(svc.repo, "get_trending_books", lambda conn, db_type, limit: [BOOKS[3], BOOKS[5]])


def _related(**kwargs):
    books = svc.get_related_products(None, 1, limit=4, _target={"id": 1}, _ml_ids=[3, 5], **kwargs)
    return [int(b["id"]) for b in books]


def test_related_products_keep_only_viewer_languages(monkeypatch):
    seen: list = []
    _patch(monkeypatch, [3, 2], seen)

    # model, then catalog, then trending are all filtered
    assert _related(languages=["en"]) == [2, 4]
    assert seen == [["en"]]


def test_related_products_without_language_are_unfiltered(monkeypatch):
    seen: list = []
    _patch(monkeypatch, [], seen)

    assert _related()[:2] == [3, 5]  # the shared ml_ids are reused as before
    assert seen == []


def test_ml_candidates_prefers_the_edition_in_the_viewer_language(monkeypatch):
    monkeypatch.setattr(svc, "_ml_down_until", 0.0)
    monkeypatch.setattr(svc, "cache_get_json", lambda key: None)
    monkeypatch.setattr(svc, "cache_set_json", lambda *a, **k: None)
    monkeypatch.setattr(svc, "get_conn", lambda: ("sqlite", _Conn()))
    monkeypatch.setattr(svc.repo, "get_id_map", lambda *a: [])
    monkeypatch.setattr(svc.repo, "get_ids_by_goodreads_ids", lambda conn, db_type, ids: {i: i for i in ids})
    sent: list = []

    def recommend(payload):
        sent.append(payload["preferences"]["languages"])
        return {"books": [{"id": "3", "edition_id": "2"}], "id_namespace": "book_id_csv"}

    monkeypatch.setattr(svc, "ml_client", SimpleNamespace(recommend_from_model=recommend))

    assert svc._ml_candidates([1], languages=["en"]) == [2]
    assert svc._ml_candidates([1]) == [3]
    assert sent == [["en"], []]


def test_viewer_languages_prefers_saved_profile_over_browser():
    from app.core.deps import viewer_languages

    request = SimpleNamespace(headers={"accept-language": "vi,en;q=0.8"})

    def db(saved):
        return SimpleNamespace(get=lambda model, key: SimpleNamespace(preferred_languages=saved))

    user = SimpleNamespace(id="u1")
    assert viewer_languages(request, db(["eng"]), user) == ["en"]
    assert viewer_languages(request, db([]), user) == ["vi", "en"]
    assert viewer_languages(request, db(["eng"]), None) == ["vi", "en"]


def test_localize_books_swaps_editions_and_drops_unavailable_works(monkeypatch):
    monkeypatch.setattr(svc, "get_books_by_ids_cached", lambda ids: {i: BOOKS[i] for i in ids})
    monkeypatch.setattr(svc, "_editions_in_languages", lambda ids, languages: {3: 2})

    books = [{**BOOKS[3], "score": 0.9}, BOOKS[4], BOOKS[5]]
    out = svc.localize_books(books, ["en"])

    assert [(b["id"], b["title"]) for b in out] == [(2, "Chamber"), (4, "Goblet")]
    assert out[0]["score"] == 0.9
    assert svc.localize_books(books, []) == books
