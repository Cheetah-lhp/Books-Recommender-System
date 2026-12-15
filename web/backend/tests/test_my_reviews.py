from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.core.deps import get_current_user
from app.db.session import get_db
from app.main import app


def test_my_reviews_returns_only_the_callers_rows():
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [
        SimpleNamespace(id=1, book_id="941", rating=4.0, body=None)
    ]
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1")
    app.dependency_overrides[get_db] = lambda: db
    try:
        res = TestClient(app).get("/api/reviews/me")
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 200
    assert res.json() == [{"id": 1, "book_id": "941", "rating": 4.0, "body": None}]
    assert "user_reviews.user_id" in str(db.query.return_value.filter.call_args.args[0])


def test_my_reviews_requires_login():
    assert TestClient(app).get("/api/reviews/me").status_code == 401
