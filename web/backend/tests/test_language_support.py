import sqlite3

from app.core.languages import (
    language_variants,
    normalize_language_code,
    normalize_language_list,
    parse_accept_language,
)
from app.repositories import book_repo
from app.services import ml_client
from app.services.recommender import Signals, recommend


def _make_legacy_lang_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE books (
            id INTEGER PRIMARY KEY,
            goodreads_id INTEGER UNIQUE,
            title TEXT,
            author_name TEXT,
            description TEXT,
            cover_url TEXT,
            isbn TEXT,
            isbn13 TEXT,
            published_year INTEGER,
            pages INTEGER,
            language TEXT,
            rating REAL,
            ratings_count INTEGER,
            publisher TEXT,
            tags TEXT,
            trending_rank INTEGER,
            price REAL
        );
        """
    )
    rows = [
        (1, 101, "Harry Potter EN", "J.K. Rowling", "", "", "", "", 1997, 300, "eng", 4.8, 1000, "", "[]", 1, 10.0),
        (2, 102, "Harry Potter VI", "J.K. Rowling", "", "", "", "", 2000, 320, "vi", 4.9, 500, "", "[]", 2, 10.0),
        (3, 201, "Russian Classic", "Tolstoy", "", "", "", "", 1869, 900, "rus", 4.7, 900, "", "[]", 3, 12.0),
        (4, 301, "Spanish Novel", "Cervantes", "", "", "", "", 1605, 800, "es-MX", 4.5, 400, "", "[]", 4, 11.0),
    ]
    cur.executemany(
        "INSERT INTO books VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return conn


def test_backend_language_helpers():
    assert normalize_language_code("eng") == "en"
    assert normalize_language_code("es-MX") == "es"
    assert normalize_language_code("mul") is None
    assert normalize_language_list(["eng", "vi", "en-US"]) == ["en", "vi"]
    assert parse_accept_language("vi-VN,vi;q=0.9,en-US;q=0.8") == ["vi", "en"]
    assert set(language_variants("es")) >= {"es", "spa"}


def test_repo_available_languages_and_filter():
    conn = _make_legacy_lang_conn()
    langs = book_repo.get_available_languages(conn, "sqlite", min_books=1)
    assert [item["code"] for item in langs] == ["en", "es", "ru", "vi"]

    # When threshold exceeds all counts, fallback returns English first.
    fallback = book_repo.get_available_languages(conn, "sqlite", min_books=100)
    assert [item["code"] for item in fallback] == ["en"]

    total_es, rows_es = book_repo.get_books_paginated(
        conn, "sqlite", limit=20, offset=0, language=["es"]
    )
    assert total_es == 1
    assert rows_es[0]["goodreads_id"] == 301

    total_en, rows_en = book_repo.get_books_paginated(
        conn, "sqlite", limit=20, offset=0, language=["en"]
    )
    assert total_en == 1
    assert rows_en[0]["goodreads_id"] == 101
    conn.close()


def test_recommender_adapter_hard_filter_and_temp_override(monkeypatch):
    conn = _make_legacy_lang_conn()

    class _NoCloseConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            pass

    monkeypatch.setattr(
        "app.services.recommender.get_conn",
        lambda: ("sqlite", _NoCloseConn(conn)),
    )

    captured_payloads = []

    def fake_model(payload):
        captured_payloads.append(payload)
        return {
            "id_namespace": "book_id_csv",
                "books": [
                    {"id": "201", "score": 0.85, "reason": "Popular"},
                    {"id": "102", "score": 0.80, "reason": "Match"},
                    {"id": "101", "score": 0.70, "reason": "Match"},
                ],
        }

    monkeypatch.setattr(ml_client, "recommend_from_model", fake_model)

    # Hard saved filter: Vietnamese -> excludes Russian (201) and English (101)
    vi_books = recommend(
        db=None,
        answers={"preferred_languages": ["vi"]},
        limit=10,
    )
    assert [b["goodreads_id"] for b in vi_books] == [102]
    assert captured_payloads[-1]["preferences"]["languages"] == ["vi"]

    # Temporary English override takes priority over saved Vietnamese
    en_books = recommend(
        db=None,
        answers={"preferred_languages": ["vi"], "temporary_languages": ["en"]},
        limit=10,
    )
    assert [b["goodreads_id"] for b in en_books] == [101]
    assert captured_payloads[-1]["temporary_languages"] == ["en"]

    # Soft browser preference: keeps Russian (201) while boosting Vietnamese (102)
    soft_books = recommend(
        db=None,
        answers={"genres": ["Fantasy"]},
        browser_languages=["vi"],
        limit=10,
    )
    assert {b["goodreads_id"] for b in soft_books} == {101, 102, 201}
    assert soft_books[0]["goodreads_id"] == 102
    assert isinstance(Signals(), Signals)
    conn.close()
