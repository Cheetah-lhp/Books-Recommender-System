import sqlite3
from datetime import datetime

from app.db.models import Review
from app.repositories import book_repo
from app.services.book_service import format_book


def _make_full_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE books (
            book_id INTEGER PRIMARY KEY,
            title TEXT,
            description TEXT,
            image_url TEXT,
            isbn TEXT,
            isbn13 TEXT,
            publication_year INTEGER,
            num_pages INTEGER,
            language_code TEXT,
            average_rating REAL,
            ratings_count INTEGER,
            publisher TEXT
        );
        CREATE TABLE authors (
            author_id TEXT PRIMARY KEY,
            name TEXT
        );
        CREATE TABLE book_authors_map (
            _row_id INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id INTEGER,
            author_id TEXT,
            role TEXT
        );
        CREATE TABLE genres (
            book_id INTEGER,
            genres TEXT,
            votes INTEGER,
            PRIMARY KEY (book_id, genres)
        );
        CREATE TABLE reviews (
            review_id TEXT PRIMARY KEY,
            book_id INTEGER,
            user_id INTEGER,
            rating INTEGER,
            review_text TEXT,
            date_added TEXT
        );
        """
    )
    cur.executemany(
        "INSERT INTO books VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (0, "Zero Index Fantasy", "Desc 0", "https://img/0.jpg", "000", "978000", 2005, 320, "eng", 4.5, 1200, "Pub A"),
            (10, "Dragon Guild", "Desc 10", "https://img/10.jpg", "010", "978010", 2012, 410, "eng", 4.7, 5000, "Pub B"),
            (20, "Space Odyssey", "Desc 20", "https://img/20.jpg", "020", "978020", 1968, 290, "eng", 4.1, 800, "Pub C"),
            (30, "Hidden Gem", "Desc 30", "https://img/30.jpg", "030", "978030", 1995, 200, "eng", 4.9, 10, "Pub D"),
        ],
    )
    cur.executemany(
        "INSERT INTO authors VALUES (?, ?)",
        [("a1", "Alice Writer"), ("a2", "Bob Illustrator"), ("a3", "Arthur Clarke")],
    )
    cur.executemany(
        "INSERT INTO book_authors_map (book_id, author_id, role) VALUES (?, ?, ?)",
        [
            (0, "a1", ""),
            (0, "a2", "Illustrator"),
            (10, "a1", ""),
            (20, "a3", ""),
        ],
    )
    cur.executemany(
        "INSERT INTO genres VALUES (?, ?, ?)",
        [
            (0, "fantasy, paranormal", 150),
            (0, "fiction", 40),
            (10, "fantasy, paranormal", 300),
            (10, "young-adult", 80),
            (20, "fiction", 90),
            (20, "romance", -5),
        ],
    )
    cur.execute(
        "INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?)",
        ("rev-1", 0, 99, 5, "Great fantasy!", "2024-01-15 10:20:30"),
    )
    conn.commit()
    return conn


def _make_legacy_conn() -> sqlite3.Connection:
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
        CREATE TABLE book_categories (
            book_id INTEGER,
            category TEXT
        );
        CREATE TABLE sample_reviews (
            review_id TEXT PRIMARY KEY,
            book_id INTEGER,
            user_id INTEGER,
            rating INTEGER,
            review_text TEXT,
            date_added TEXT
        );
        """
    )
    cur.execute(
        "INSERT INTO books VALUES (1, 101, 'Legacy Title', 'Legacy Author', 'D', 'C', 'I', 'I13', 2001, 200, 'eng', 4.2, 100, 'P', '[\"fiction\"]', 1, 9.99)"
    )
    cur.execute("INSERT INTO book_categories VALUES (101, 'fiction')")
    cur.execute("INSERT INTO sample_reviews VALUES ('r1', 101, 7, 4, 'Nice', '2023-05-01')")
    conn.commit()
    return conn


def test_review_model_uses_user_reviews_table():
    assert Review.__tablename__ == "user_reviews"


def test_full_schema_book_repo_queries():
    conn = _make_full_conn()
    try:
        assert book_repo.get_total_count(conn, "sqlite") == 4

        zero = book_repo.get_book_by_id(conn, "sqlite", 0)
        assert zero is not None
        assert zero["id"] == 0
        assert zero["goodreads_id"] == 0
        assert zero["author_name"] == "Alice Writer, Bob Illustrator"
        assert zero["authors"] == ["Alice Writer", "Bob Illustrator"]
        assert zero["tags"] == ["fantasy, paranormal", "fiction"]
        assert format_book(zero)["tags"] == ["fantasy, paranormal", "fiction"]

        assert book_repo.get_book_by_id(conn, "sqlite", 999999) is None

        total, rows = book_repo.get_books_paginated(
            conn, "sqlite", limit=10, offset=0, category=["fantasy"], sort="ratings_count"
        )
        assert total == 2
        assert [r["id"] for r in rows] == [10, 0]

        _, author_rows = book_repo.get_books_paginated(
            conn, "sqlite", limit=10, offset=0, author="Alice Writer"
        )
        assert {r["id"] for r in author_rows} == {0, 10}

        search_res = book_repo.search_books(conn, "sqlite", "Clarke", limit=5)
        assert [r["id"] for r in search_res] == [20]

        clarke = book_repo.get_book_by_id(conn, "sqlite", 20)
        assert clarke is not None
        assert clarke["authors"] == ["Arthur Clarke"]
        assert clarke["author_name"] == "Arthur Clarke"

        trending = book_repo.get_trending_books(conn, "sqlite", limit=2)
        assert [r["id"] for r in trending] == [10, 0]

        top_rated = book_repo.get_top_rated_books(conn, "sqlite", limit=3)
        assert [r["id"] for r in top_rated] == [10, 0, 20]  # book 30 has ratings_count=10 < 50

        batch = book_repo.get_books_by_goodreads_ids(conn, "sqlite", [0, 20])
        assert {r["id"] for r in batch} == {0, 20}

        cats = book_repo.get_target_book_categories(conn, "sqlite", 0)
        assert cats == ["fantasy, paranormal", "fiction"]

        sim = book_repo.get_similar_books(
            conn,
            "sqlite",
            target_id=0,
            author_name="Alice Writer",
            language="eng",
            book_tag_terms=["fantasy, paranormal", "fiction"],
            preferred_tag_terms=[],
            normalized_tags=["fantasy-paranormal", "fiction"],
            limit=5,
        )
        assert [r["id"] for r in sim][0] == 10

        revs = book_repo.get_sample_reviews(conn, "sqlite", 0, limit=5)
        assert len(revs) == 1
        assert revs[0]["review_id"] == "rev-1"

        summary = book_repo.get_categories_summary(conn, "sqlite", limit=10)
        assert {s["category"]: s["count"] for s in summary} == {
            "fantasy, paranormal": 2,
            "fiction": 2,
            "young-adult": 1,
        }

        stats = book_repo.get_database_stats(conn, "sqlite")
        assert stats["total_books"] == 4
        assert stats["total_category_tags"] == 6
    finally:
        conn.close()


def test_sample_reviews_formats_datetime_objects(monkeypatch):
    class FakeCursor:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def execute(self, *args, **kwargs):
            pass
        def fetchall(self):
            return [{
                "review_id": "r-dt",
                "user_id": 1,
                "rating": 5,
                "review_text": "Ok",
                "date_added": datetime(2020, 5, 1, 12, 0, 0),
            }]

    class FakeConn:
        def cursor(self):
            return FakeCursor()

    monkeypatch.setattr(book_repo, "_is_full_schema", lambda c, d: True)
    rows = book_repo.get_sample_reviews(FakeConn(), "mysql", 0, 5)
    assert rows[0]["date_added"] == "2020-05-01 12:00:00"


def test_legacy_schema_compatibility():
    conn = _make_legacy_conn()
    try:
        total, rows = book_repo.get_books_paginated(conn, "sqlite", limit=10, offset=0, category=["fiction"])
        assert total == 1
        assert rows[0]["id"] == 1
        revs = book_repo.get_sample_reviews(conn, "sqlite", 101, limit=5)
        assert revs[0]["review_id"] == "r1"
        stats = book_repo.get_database_stats(conn, "sqlite")
        assert stats["total_books"] == 1
    finally:
        conn.close()
