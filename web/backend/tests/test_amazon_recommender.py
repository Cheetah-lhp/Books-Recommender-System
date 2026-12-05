import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.db.models import Base, User
from app.db.session import get_db
from app.main import app
import app.routers.books as books_router
import app.routers.users as users_router
import app.services.amazon_recommender as amazon_svc


def _seed_catalog_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS books (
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
            price REAL,
            format TEXT,
            is_ebook INTEGER
        );
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            slug TEXT,
            count INTEGER
        );
        CREATE TABLE IF NOT EXISTS book_categories (
            book_id INTEGER,
            category TEXT
        );
        CREATE TABLE IF NOT EXISTS reviews (
            review_id TEXT PRIMARY KEY,
            book_id INTEGER,
            user_id INTEGER,
            rating INTEGER,
            review_text TEXT,
            date_added TEXT
        );
        """
    )
    books_data = [
        (
            1,
            1001,
            "Dune (Dune #1)",
            "Frank Herbert",
            "Desert planet epic",
            "https://img/1.jpg",
            "0441172717",
            "9780441172719",
            1965,
            688,
            "eng",
            4.8,
            90000,
            "Ace",
            '["sci-fi", "classic", "fantasy"]',
            1,
            14.99,
            "paperback",
            0,
        ),
        (
            2,
            1002,
            "Dune Messiah (Dune #2)",
            "Frank Herbert",
            "Second Dune novel",
            "https://img/2.jpg",
            "0441172695",
            "9780441172696",
            1969,
            336,
            "eng",
            4.4,
            45000,
            "Ace",
            '["sci-fi", "classic"]',
            2,
            12.99,
            "ebook",
            1,
        ),
        (
            3,
            1003,
            "Children of Dune (Dune #3)",
            "Frank Herbert",
            "Third Dune novel",
            "https://img/3.jpg",
            "0441104029",
            "9780441104024",
            1976,
            444,
            "eng",
            4.3,
            30000,
            "Ace",
            '["sci-fi", "space"]',
            5,
            13.99,
            "hardcover",
            0,
        ),
        (
            4,
            1004,
            "Foundation",
            "Isaac Asimov",
            "Galactic empire saga",
            "https://img/4.jpg",
            "0553293354",
            "9780553293357",
            1951,
            255,
            "eng",
            4.7,
            75000,
            "Bantam",
            '["sci-fi", "classic"]',
            3,
            11.99,
            "audiobook",
            0,
        ),
        (
            5,
            1005,
            "Hyperion",
            "Dan Simmons",
            "Pilgrimage to the Time Tombs",
            "https://img/5.jpg",
            "0553283685",
            "9780553283686",
            1989,
            482,
            "eng",
            4.6,
            60000,
            "Spectra",
            '["sci-fi", "fantasy"]',
            4,
            15.99,
            "paperback",
            0,
        ),
        (
            6,
            1006,
            "Project Hail Mary",
            "Andy Weir",
            "Lone astronaut mission",
            "https://img/6.jpg",
            "0593135202",
            "9780593135204",
            2021,
            496,
            "eng",
            4.9,
            120000,
            "Ballantine",
            '["sci-fi", "space"]',
            1,
            18.99,
            "hardcover",
            0,
        ),
        # Multiple editions of the same work — must not flood "similar" also-bought.
        (
            10,
            1010,
            "To Kill a Mockingbird",
            "Harper Lee",
            "Classic novel",
            "https://img/10.jpg",
            "0061120081",
            "9780061120084",
            2006,
            324,
            "eng",
            4.3,
            90000,
            "Harper",
            '["fiction", "classic"]',
            1,
            21.99,
            "paperback",
            0,
        ),
        (
            11,
            1011,
            "To Kill a Mockingbird",
            "Harper Lee",
            "Another edition",
            "https://img/11.jpg",
            "0446310786",
            "9780446310789",
            1988,
            376,
            "eng",
            4.3,
            80000,
            "Grand Central",
            '["fiction", "classic"]',
            2,
            13.99,
            "paperback",
            0,
        ),
        (
            12,
            1012,
            "To Kill a Mocking Bird",
            "Harper Lee",
            "Spelling variant edition",
            "https://img/12.jpg",
            "0099419785",
            "9780099419785",
            2010,
            309,
            "eng",
            4.3,
            70000,
            "Arrow",
            '["fiction", "classic"]',
            3,
            25.99,
            "paperback",
            0,
        ),
        (
            13,
            1013,
            "Go Set a Watchman",
            "Harper Lee",
            "Sequel / related novel",
            "https://img/13.jpg",
            "0062409859",
            "9780062409850",
            2015,
            288,
            "eng",
            3.3,
            50000,
            "Harper",
            '["fiction", "classic"]',
            4,
            18.99,
            "hardcover",
            0,
        ),
        (
            14,
            1014,
            "1984",
            "George Orwell",
            "Dystopian classic",
            "https://img/14.jpg",
            "0451524934",
            "9780451524935",
            1950,
            328,
            "eng",
            4.2,
            60000,
            "Signet",
            '["fiction", "classic"]',
            5,
            9.99,
            "paperback",
            0,
        ),
        (
            15,
            1015,
            "Matar a un ruiseñor",
            "Harper Lee",
            "Spanish translation of TKAM",
            "https://img/15.jpg",
            None,
            None,
            2015,
            320,
            "es",
            4.3,
            55000,
            "Harper",
            '["fiction", "classic"]',
            6,
            16.99,
            "paperback",
            0,
        ),
        (
            16,
            1016,
            "Giết con chim nhại",
            "Harper Lee",
            "Vietnamese translation of TKAM",
            "https://img/16.jpg",
            None,
            None,
            2016,
            330,
            "vi",
            4.3,
            54000,
            "Harper",
            '["fiction", "classic"]',
            7,
            17.99,
            "paperback",
            0,
        ),
        (
            17,
            1017,
            "Ne tirez pas sur l'oiseau moqueur",
            "Harper Lee",
            "French translation of TKAM",
            "https://img/17.jpg",
            None,
            None,
            2014,
            340,
            "fr",
            4.3,
            53000,
            "Harper",
            '["fiction", "classic"]',
            8,
            18.49,
            "paperback",
            0,
        ),
    ]
    cur.executemany(
        """
        INSERT INTO books (
            id, goodreads_id, title, author_name, description, cover_url,
            isbn, isbn13, published_year, pages, language, rating,
            ratings_count, publisher, tags, trending_rank, price, format, is_ebook
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        books_data,
    )
    cur.executemany(
        "INSERT INTO book_categories (book_id, category) VALUES (?, ?)",
        [
            (1001, "sci-fi"),
            (1001, "classic"),
            (1002, "sci-fi"),
            (1003, "sci-fi"),
            (1004, "sci-fi"),
            (1004, "classic"),
            (1005, "sci-fi"),
            (1006, "sci-fi"),
            (1010, "fiction"),
            (1010, "classic"),
            (1011, "fiction"),
            (1011, "classic"),
            (1012, "fiction"),
            (1012, "classic"),
            (1013, "fiction"),
            (1013, "classic"),
            (1014, "fiction"),
            (1014, "classic"),
            (1015, "fiction"),
            (1015, "classic"),
            (1016, "fiction"),
            (1016, "classic"),
            (1017, "fiction"),
            (1017, "classic"),
        ],
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "test_amazon.db"
    _seed_catalog_sqlite(db_path)

    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    TestingSessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    Base.metadata.create_all(bind=engine)

    def _override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    def _sqlite_get_conn():
        c = sqlite3.connect(str(db_path), check_same_thread=False)
        c.row_factory = sqlite3.Row
        return "sqlite", c

    monkeypatch.setattr(settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(books_router, "get_conn", _sqlite_get_conn)
    monkeypatch.setattr(users_router, "get_conn", _sqlite_get_conn)
    monkeypatch.setattr(amazon_svc, "get_conn", _sqlite_get_conn)
    monkeypatch.setattr("app.services.book_service.get_conn", _sqlite_get_conn)
    monkeypatch.setattr(amazon_svc, "_ml_candidates", lambda *a, **kw: [])

    app.dependency_overrides[get_db] = _override_get_db

    db = TestingSessionLocal()
    user1 = User(id="user-1", email="u1@example.com", password_hash=hash_password("pass1234"))
    user2 = User(id="user-2", email="u2@example.com", password_hash=hash_password("pass1234"))
    db.add_all([user1, user2])
    db.commit()
    db.close()

    try:
        with TestClient(app) as client:
            yield {
                "client": client,
                "SessionLocal": TestingSessionLocal,
                "token1": create_access_token("user-1", "u1@example.com"),
                "token2": create_access_token("user-2", "u2@example.com"),
            }
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_books_format_filter_sort_and_popular_authors(api_env):
    client: TestClient = api_env["client"]

    # Popular authors must be routed before /{book_id} (must not 422)
    r_authors = client.get("/api/books/popular-authors?limit=5")
    assert r_authors.status_code == 200
    items = r_authors.json()["items"]
    assert len(items) >= 3
    names = [a["author_name"] for a in items]
    assert "Frank Herbert" in names
    herbert = next(a for a in items if a["author_name"] == "Frank Herbert")
    assert herbert["book_count"] == 3
    assert herbert["top_book"] is not None

    # Format filter: ebook
    r_ebook = client.get("/api/books?format=ebook&sort=bestsellers&limit=10")
    assert r_ebook.status_code == 200
    ebook_data = r_ebook.json()["data"]
    assert len(ebook_data) == 1
    assert ebook_data[0]["id"] == 2
    assert ebook_data[0]["series_name"] == "Dune"
    assert len(ebook_data[0]["formats"]) == 4

    # Format filter: audiobook
    r_audio = client.get("/api/books?format=audiobook&limit=10")
    assert r_audio.status_code == 200
    assert [b["id"] for b in r_audio.json()["data"]] == [4]

    # Sort: new_releases
    r_new = client.get("/api/books?sort=new_releases&limit=2")
    assert r_new.status_code == 200
    assert r_new.json()["data"][0]["id"] == 6  # 2021

    # Sort: bestsellers
    r_best = client.get("/api/books?sort=bestsellers&limit=2")
    assert r_best.status_code == 200
    assert r_best.json()["data"][0]["id"] == 6  # 120000 ratings


def test_browsing_history_guest_and_user(api_env):
    client: TestClient = api_env["client"]
    token1: str = api_env["token1"]

    # Without user or X-Session-ID: untracked and empty history
    r_anon = client.post("/api/recommendations/events/view", json={"book_id": "1"})
    assert r_anon.status_code == 200
    assert r_anon.json() == {"ok": True, "tracked": False, "view_count": 0}

    r_anon_hist = client.get("/api/recommendations/browsing-history")
    assert r_anon_hist.status_code == 200
    assert r_anon_hist.json() == {"keep_browsing": [], "inspired_by_history": []}

    # Guest with X-Session-ID
    guest_headers = {"X-Session-ID": "guest-sess-123"}
    r1 = client.post("/api/recommendations/events/view", json={"book_id": "1"}, headers=guest_headers)
    assert r1.status_code == 200
    assert r1.json() == {"ok": True, "tracked": True, "view_count": 1}

    r2 = client.post("/api/recommendations/events/view", json={"book_id": "1"}, headers=guest_headers)
    assert r2.status_code == 200
    assert r2.json()["view_count"] == 2

    r_hist = client.get("/api/recommendations/browsing-history?limit=6", headers=guest_headers)
    assert r_hist.status_code == 200
    hist = r_hist.json()
    assert [b["id"] for b in hist["keep_browsing"]] == [1]
    assert len(hist["inspired_by_history"]) >= 1
    assert all(b["id"] != 1 for b in hist["inspired_by_history"])

    # Authenticated user
    auth_headers = {"Authorization": f"Bearer {token1}"}
    ru = client.post("/api/recommendations/events/view", json={"book_id": "6"}, headers=auth_headers)
    assert ru.status_code == 200
    assert ru.json() == {"ok": True, "tracked": True, "view_count": 1}

    ru_hist = client.get("/api/recommendations/browsing-history?limit=6", headers=auth_headers)
    assert ru_hist.status_code == 200
    assert [b["id"] for b in ru_hist.json()["keep_browsing"]] == [6]


def test_amazon_recs_layers_and_filter_pills(api_env):
    client: TestClient = api_env["client"]
    token1: str = api_env["token1"]

    # Create an order with books 1 and 5 so FBT picks up book 5 via co-purchase
    r_order = client.post(
        "/api/users/me/orders",
        headers={"Authorization": f"Bearer {token1}"},
        json={
            "shipping_address": "123 Arrakis Way",
            "items": [
                {"book_id": "1", "format": "paperback", "quantity": 1, "price_at_purchase": 14.99},
                {"book_id": "5", "format": "paperback", "quantity": 1, "price_at_purchase": 15.99},
            ],
        },
    )
    assert r_order.status_code == 201

    # Record co-views in the same session for book 1 and book 6 -> customers_also_viewed
    sess = {"X-Session-ID": "coview-sess-1"}
    client.post("/api/recommendations/events/view", json={"book_id": "1"}, headers=sess)
    client.post("/api/recommendations/events/view", json={"book_id": "6"}, headers=sess)

    # Check all 4 filter pills on /api/books/1/amazon-recs
    for fkey in ("similar", "series", "author", "categories"):
        r = client.get(f"/api/books/1/amazon-recs?also_bought_filter={fkey}&limit=12")
        assert r.status_code == 200
        body = r.json()
        assert body["customers_also_bought"]["filter"] == fkey
        avail_keys = {f["key"] for f in body["customers_also_bought"]["available_filters"]}
        assert len(avail_keys) >= 4
        assert {"similar", "series", "author", "categories"}.issubset(avail_keys)

        fbt_ids = [b["id"] for b in body["frequently_bought_together"]["books"]]
        assert 5 in fbt_ids
        assert body["frequently_bought_together"]["total_price"] > 0

        viewed_ids = [b["id"] for b in body["customers_also_viewed"]]
        assert 6 in viewed_ids

        bought_ids = [b["id"] for b in body["customers_also_bought"]["books"]]
        assert 1 not in bought_ids
        if fkey in ("series", "author"):
            assert any(bid in bought_ids for bid in (2, 3))

    # 404 on missing book
    r_missing = client.get("/api/books/999999/amazon-recs")
    assert r_missing.status_code == 404


def _work_key(title: str) -> str:
    """Test helper: alphanumeric-only casefold title (matches production work key)."""
    return "".join(ch for ch in str(title).casefold() if ch.isalnum())


def test_also_bought_similar_collapses_same_work_editions(api_env):
    """Same-title editions must not fill the Similar carousel."""
    client: TestClient = api_env["client"]

    r = client.get("/api/books/10/amazon-recs?also_bought_filter=similar&limit=12")
    assert r.status_code == 200
    books = r.json()["customers_also_bought"]["books"]
    assert books, "expected similar recommendations for book 10"

    ids = [b["id"] for b in books]
    assert 10 not in ids

    from collections import Counter

    work_keys = [_work_key(b["title"]) for b in books]
    counts = Counter(work_keys)
    seed_key = _work_key("To Kill a Mockingbird")
    assert counts[seed_key] == 0, (
        "seed work editions must be excluded from similar also-bought"
    )
    assert max(counts.values()) == 1, f"duplicate works in also-bought: {counts}"

    # Distinct related titles should still surface (sequel / same-category).
    titles = {b["title"] for b in books}
    assert "Go Set a Watchman" in titles or "1984" in titles

    # Similar carousel must not be dominated by the seed author (editions/translations).
    seed_author = "Harper Lee"
    same_author = sum(
        1
        for b in books
        if seed_author.casefold() in str(b.get("author_name") or "").casefold()
    )
    assert same_author <= 1, f"too many seed-author rows in similar: {same_author}"
    assert any(
        seed_author.casefold() not in str(b.get("author_name") or "").casefold()
        for b in books
    ), "expected at least one different-author recommendation"

    primary_authors = [
        str(b.get("author_name") or "").split(",")[0].strip().casefold()
        for b in books
        if str(b.get("author_name") or "").strip()
    ]
    author_counts = Counter(primary_authors)
    assert author_counts, "expected authors on similar recommendations"
    assert max(author_counts.values()) == 1, f"author flood in similar: {author_counts}"


def test_orders_crud_and_isolation(api_env):
    client: TestClient = api_env["client"]
    token1: str = api_env["token1"]
    token2: str = api_env["token2"]

    assert client.get("/api/users/me/orders").status_code == 401
    assert client.post("/api/users/me/orders", json={"shipping_address": "x", "items": []}).status_code == 401

    # Validation: empty items -> 422
    r_bad = client.post(
        "/api/users/me/orders",
        headers={"Authorization": f"Bearer {token1}"},
        json={"shipping_address": "42 Galaxy Rd", "items": []},
    )
    assert r_bad.status_code == 422

    # Create order for user-1
    r_create = client.post(
        "/api/users/me/orders",
        headers={"Authorization": f"Bearer {token1}"},
        json={
            "shipping_address": "42 Galaxy Rd",
            "items": [
                {"book_id": "1", "format": "hardcover", "quantity": 2, "price_at_purchase": 20.0},
                {"book_id": "4", "format": "ebook", "quantity": 1, "price_at_purchase": 9.99},
            ],
        },
    )
    assert r_create.status_code == 201
    created = r_create.json()
    assert created["id"].startswith("ord-")
    assert created["user_id"] == "user-1"
    assert created["status"] == "pending"
    assert created["total_amount"] == 49.99
    assert len(created["items"]) == 2
    assert created["items"][0]["book"]["id"] == 1

    # User-1 sees their order; user-2 does not
    r_u1 = client.get("/api/users/me/orders", headers={"Authorization": f"Bearer {token1}"})
    assert r_u1.status_code == 200
    assert len(r_u1.json()) == 1
    assert r_u1.json()[0]["id"] == created["id"]
    assert r_u1.json()[0]["items"][0]["book"]["id"] == 1

    r_u2 = client.get("/api/users/me/orders", headers={"Authorization": f"Bearer {token2}"})
    assert r_u2.status_code == 200
    assert r_u2.json() == []

    # Create order without price_at_purchase (server-side price resolution)
    r_no_price = client.post(
        "/api/users/me/orders",
        headers={"Authorization": f"Bearer {token2}"},
        json={
            "shipping_address": "100 Trantor Blvd",
            "items": [{"book_id": "2", "format": "ebook", "quantity": 2}],
        },
    )
    assert r_no_price.status_code == 201
    no_price_data = r_no_price.json()
    assert no_price_data["total_amount"] > 0
    assert no_price_data["items"][0]["price_at_purchase"] > 0


def test_author_follows_crud(api_env):
    client: TestClient = api_env["client"]
    token1: str = api_env["token1"]
    headers = {"Authorization": f"Bearer {token1}"}

    assert client.get("/api/users/me/followed-authors").status_code == 401

    r_post1 = client.post(
        "/api/users/me/followed-authors",
        headers=headers,
        json={"author_name": "Frank Herbert"},
    )
    assert r_post1.status_code == 200
    first_id = r_post1.json()["id"]

    # Idempotent follow
    r_post2 = client.post(
        "/api/users/me/followed-authors",
        headers=headers,
        json={"author_name": "Frank Herbert"},
    )
    assert r_post2.status_code == 200
    assert r_post2.json()["id"] == first_id

    r_list = client.get("/api/users/me/followed-authors", headers=headers)
    assert r_list.status_code == 200
    assert [a["author_name"] for a in r_list.json()] == ["Frank Herbert"]

    r_del = client.delete("/api/users/me/followed-authors/Frank%20Herbert", headers=headers)
    assert r_del.status_code == 200
    assert r_del.json() == {"ok": True, "author_name": "Frank Herbert"}

    r_del_missing = client.delete("/api/users/me/followed-authors/Frank%20Herbert", headers=headers)
    assert r_del_missing.status_code == 200
    assert r_del_missing.json() == {"ok": False, "author_name": "Frank Herbert"}

    r_list_after = client.get("/api/users/me/followed-authors", headers=headers)
    assert r_list_after.status_code == 200
    assert r_list_after.json() == []
