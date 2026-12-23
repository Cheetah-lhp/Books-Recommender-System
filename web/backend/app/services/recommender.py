"""Hybrid recommender adapter: signals from MySQL, ranking from demo-ete models."""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from sqlalchemy import literal, select, union_all
from sqlalchemy.orm import Session

from app.core.database import get_conn
from app.core.languages import normalize_language_code, normalize_language_list
from app.core.redis_client import cache_bump_version, cache_delete_prefix
from app.db.models import (
    NotInterestedBook,
    RecommendationFeedback,
    RecommendationProfile,
    Review,
    UserBook,
)
from app.services import ml_client
from app.services.book_service import format_book
import app.repositories.book_repo as repo

logger = logging.getLogger(__name__)

_ml_down_until = 0.0  # circuit breaker: skip the ML call briefly after a failure

def _ml_available() -> bool:
    return time.monotonic() >= _ml_down_until

def _trip_breaker() -> None:
    global _ml_down_until
    _ml_down_until = time.monotonic() + 30.0


@dataclass
class Signals:
    genres: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)
    mood: Optional[str] = None
    frequency: Optional[str] = None
    length: Optional[str] = None
    favorite_book_ids: list[str] = field(default_factory=list)
    preferred_languages: list[str] = field(default_factory=list)
    temporary_languages: list[str] = field(default_factory=list)
    browser_languages: list[str] = field(default_factory=list)
    shelves: list[dict[str, str]] = field(default_factory=list)
    ratings: list[dict[str, Any]] = field(default_factory=list)
    positive_book_ids: list[str] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)
    disliked_book_ids: list[str] = field(default_factory=list)
    liked_book_ids: list[str] = field(default_factory=list)


def _parse_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except Exception:
            return [t.strip() for t in raw.split(",") if t.strip()]
    return []


def collect_signals(db: Session, user_id: str) -> Signals:
    started = time.perf_counter()
    profile = db.get(RecommendationProfile, user_id)
    # Single UNION ALL round-trip across user_books, user_reviews,
    # not_interested_books, and recommendation_feedback (instead of 4
    # sequential cloud-MySQL queries).
    stmt = union_all(
        select(
            literal("shelf").label("src"),
            UserBook.book_id.label("book_id"),
            UserBook.status.label("val"),
            literal(0.0).label("num"),
        ).where(UserBook.user_id == user_id),
        select(
            literal("review").label("src"),
            Review.book_id.label("book_id"),
            literal("").label("val"),
            Review.rating.label("num"),
        ).where(Review.user_id == user_id),
        select(
            literal("hidden").label("src"),
            NotInterestedBook.book_id.label("book_id"),
            literal("").label("val"),
            literal(0.0).label("num"),
        ).where(NotInterestedBook.user_id == user_id),
        select(
            literal("feedback").label("src"),
            RecommendationFeedback.book_id.label("book_id"),
            RecommendationFeedback.feedback.label("val"),
            literal(0.0).label("num"),
        ).where(RecommendationFeedback.user_id == user_id),
    )
    rows = db.execute(stmt).all()

    shelves: list[dict[str, str]] = []
    ratings: list[dict[str, Any]] = []
    positive: list[str] = []
    hidden: list[str] = []
    disliked: list[str] = []
    liked: list[str] = []
    for src, book_id, val, num in rows:
        bid = str(book_id)
        if src == "shelf":
            shelves.append({"book_id": bid, "status": str(val or "")})
        elif src == "review":
            r_val = float(num or 0)
            ratings.append({"book_id": bid, "rating": r_val, "body": None})
            if r_val >= 4:
                positive.append(bid)
        elif src == "hidden":
            hidden.append(bid)
        elif src == "feedback":
            if val == "not_for_me":
                disliked.append(bid)
            elif val == "good":
                liked.append(bid)

    logger.debug("collect_signals user=%s took %.1fms", user_id, (time.perf_counter() - started) * 1000.0)
    return Signals(
        genres=list(profile.genres or []) if profile else [],
        themes=list(profile.themes or []) if profile else [],
        mood=profile.reading_mood if profile else None,
        frequency=profile.reading_frequency if profile else None,
        length=profile.preferred_book_length if profile else None,
        favorite_book_ids=[str(x) for x in (profile.favorite_books or [])] if profile else [],
        preferred_languages=normalize_language_list(getattr(profile, "preferred_languages", None) or []) if profile else [],
        shelves=shelves,
        ratings=ratings,
        positive_book_ids=positive,
        hidden=hidden,
        disliked_book_ids=disliked,
        liked_book_ids=liked,
    )


def signals_to_dict(signals: Signals) -> dict[str, Any]:
    return asdict(signals)


def signals_from_dict(data: dict[str, Any]) -> Signals:
    known = {f for f in Signals.__dataclass_fields__}
    return Signals(**{k: v for k, v in (data or {}).items() if k in known})


def invalidate_user_recommendations(user_id: Optional[str]) -> None:
    """Drop a user's ranked recommendations after their signals change.

    Bumps the version counter (new requests read the new key) and deletes
    legacy keys; never raises, so signal writes cannot fail because of it.
    """
    if not user_id:
        return
    try:
        cache_bump_version(f"recver:{user_id}")
        cache_delete_prefix(f"rec:{user_id}:")
    except Exception:
        logger.exception("recommendation invalidation failed for user=%s", user_id)


def signals_from_answers(answers: dict[str, Any]) -> Signals:
    return Signals(
        genres=list(answers.get("genres") or answers.get("categories") or []),
        themes=list(answers.get("themes") or []),
        mood=answers.get("mood") or answers.get("reading_mood"),
        frequency=answers.get("frequency") or answers.get("reading_frequency"),
        length=answers.get("length") or answers.get("preferred_book_length"),
        favorite_book_ids=[str(x) for x in (answers.get("favorite_books") or [])],
        preferred_languages=normalize_language_list(
            answers.get("preferred_languages") or answers.get("languages") or []
        ),
        temporary_languages=normalize_language_list(answers.get("temporary_languages") or []),
        browser_languages=normalize_language_list(answers.get("browser_languages") or []),
    )


def _web_ids_from_signals(signals: Signals) -> list[str]:
    return list(
        dict.fromkeys(
            [
                *signals.favorite_book_ids,
                *[s["book_id"] for s in signals.shelves],
                *[r["book_id"] for r in signals.ratings],
                *signals.liked_book_ids,
                *signals.disliked_book_ids,
                *signals.hidden,
            ]
        )
    )


def _resolve_id_map(
    web_ids: list[str],
    conn: Any = None,
    db_type: Optional[str] = None,
) -> dict[str, str]:
    """Map application book IDs -> goodreads_id locally (no HTTP to self)."""
    numeric = [int(value) for value in web_ids if str(value).isdecimal()]
    if not numeric:
        return {}
    own_conn = conn is None
    if own_conn:
        db_type, conn = get_conn()
    try:
        rows = repo.get_id_map(conn, db_type, numeric)
    finally:
        if own_conn:
            conn.close()
    return {
        str(row["id"]): str(row["goodreads_id"])
        for row in rows
        if row.get("goodreads_id") is not None
    }


def _payload_from_signals(
    signals: Signals,
    user_id: Optional[str],
    limit: int,
    conn: Any = None,
    db_type: Optional[str] = None,
) -> dict[str, Any]:
    web_ids = _web_ids_from_signals(signals)
    return {
        "userId": user_id,
        "preferences": {
            "genres": signals.genres,
            "favorite_books": signals.favorite_book_ids,
            "languages": signals.preferred_languages,
        },
        "history": signals.shelves,
        "ratings": [{"book_id": r["book_id"], "rating": r["rating"]} for r in signals.ratings],
        "feedback": {
            "liked": signals.liked_book_ids,
            "disliked": signals.disliked_book_ids,
            "hidden": signals.hidden,
        },
        "candidates": [],
        "temporary_languages": signals.temporary_languages,
        "browser_languages": signals.browser_languages,
        "limit": limit,
        "id_map": _resolve_id_map(web_ids, conn=conn, db_type=db_type),
    }


def _normalize_book(row: dict[str, Any]) -> dict[str, Any]:
    book = format_book(row)
    book["tags"] = _parse_tags(book.get("tags"))
    book["categories"] = book.get("categories") or book.get("tags") or []
    if not isinstance(book["categories"], list):
        book["categories"] = _parse_tags(book["categories"])
    book["id"] = str(book.get("id"))
    return book


_BOOK_CACHE_TTL_SECONDS = 600.0
_book_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
_book_cache_lock = threading.Lock()


def _book_cache_get(namespace: str, raw_id: int) -> Optional[dict[str, Any]]:
    with _book_cache_lock:
        hit = _book_cache.get((namespace, raw_id))
    if hit and (time.monotonic() - hit[0] < _BOOK_CACHE_TTL_SECONDS):
        return dict(hit[1])
    return None


def _book_cache_put(namespace: str, raw_id: int, book: dict[str, Any]) -> None:
    with _book_cache_lock:
        if len(_book_cache) > 5000:
            _book_cache.clear()
        _book_cache[(namespace, raw_id)] = (time.monotonic(), book)


def _hydrate_model_books(
    model_books: list[dict[str, Any]],
    id_namespace: str,
    conn: Any = None,
    db_type: Optional[str] = None,
) -> list[dict[str, Any]]:
    if not model_books:
        return []

    raw_ids: list[int] = []
    for item in model_books:
        value = str(item.get("id", ""))
        if value.isdecimal():
            raw_ids.append(int(value))

    if not raw_ids:
        return []

    # Catalog rows change rarely; serve repeat hydrations from memory
    # instead of re-running the author/genre hydration queries per request.
    by_key: dict[str, dict[str, Any]] = {}
    normalized_cache: dict[int, dict[str, Any]] = {}
    missing: list[int] = []
    for raw_id in raw_ids:
        cached = _book_cache_get(id_namespace, raw_id)
        if cached is not None:
            normalized_cache[raw_id] = cached
        elif raw_id not in missing:
            missing.append(raw_id)

    if missing:
        own_conn = conn is None
        if own_conn:
            db_type, conn = get_conn()
        try:
            if id_namespace == "web":
                rows = repo.get_books_batch(conn, db_type, missing)
            else:
                rows = repo.get_books_by_goodreads_ids(conn, db_type, missing)
        finally:
            if own_conn:
                conn.close()
        for row in rows:
            key = str(row["id"]) if id_namespace == "web" else str(row.get("goodreads_id"))
            if key.isdecimal():
                normalized_cache[int(key)] = _normalize_book(row)
        for raw_id in missing:
            book = normalized_cache.get(raw_id)
            if book is not None:
                _book_cache_put(id_namespace, raw_id, book)
    by_key = {str(k): v for k, v in normalized_cache.items()}

    hydrated: list[dict[str, Any]] = []
    seen_web_ids: set[str] = set()
    for item in model_books:
        book = by_key.get(str(item.get("id")))
        if not book:
            continue
        book = dict(book)
        if book["id"] in seen_web_ids:
            continue
        seen_web_ids.add(book["id"])
        hydrated.append(
            {
                **book,
                "score": float(item.get("score") or 0),
                "why": str(item.get("reason") or "Recommended by the hybrid model."),
            }
        )
    return hydrated


def _history_language_distribution(
    signals: Signals,
    conn: Any = None,
    db_type: Optional[str] = None,
) -> dict[str, float]:
    positive_ids: dict[int, float] = {}
    for bid in [*signals.favorite_book_ids, *signals.liked_book_ids]:
        if str(bid).isdecimal():
            positive_ids[int(bid)] = max(positive_ids.get(int(bid), 0.0), 8.0)
    for r in signals.ratings:
        bid = r.get("book_id")
        if str(bid).isdecimal() and float(r.get("rating") or 0) >= 3:
            positive_ids[int(bid)] = max(positive_ids.get(int(bid), 0.0), float(r["rating"]) + 3.0)
    for s in signals.shelves:
        bid = s.get("book_id")
        if str(bid).isdecimal():
            weight = 3.0 if s.get("status") in {"read", "reading"} else 1.0
            positive_ids[int(bid)] = max(positive_ids.get(int(bid), 0.0), weight)
    if not positive_ids:
        return {}
    own_conn = conn is None
    if own_conn:
        db_type, conn = get_conn()
    try:
        rows = repo.get_books_batch(conn, db_type, list(positive_ids.keys()))
    finally:
        if own_conn:
            conn.close()
    lang_weights: dict[str, float] = {}
    for row in rows:
        bid = row.get("id")
        code = normalize_language_code(row.get("language"))
        if bid is not None and code:
            w = positive_ids.get(int(bid), 1.0)
            lang_weights[code] = lang_weights.get(code, 0.0) + w
    total = sum(lang_weights.values())
    return {code: w / total for code, w in lang_weights.items()} if total > 0 else {}


def _rank_via_model(
    signals: Signals,
    user_id: Optional[str],
    limit: int,
) -> list[dict[str, Any]]:
    if not _ml_available():
        return []
    hard_langs = normalize_language_list(signals.temporary_languages) or normalize_language_list(
        signals.preferred_languages
    )
    fetch_limit = min(200, max(limit * 4, 100)) if hard_langs else max(limit, 48)
    # One pooled connection for the whole request: id_map, hydration and
    # the legacy language boost used to check out (and ping) three
    # separate connections per call.
    db_type, conn = get_conn()
    try:
        response = ml_client.recommend_from_model(
            _payload_from_signals(signals, user_id, limit=fetch_limit, conn=conn, db_type=db_type)
        )
        if not response:
            _trip_breaker()
            return []
        books = response.get("books") or []
        if not isinstance(books, list):
            return []
        namespace = str(response.get("id_namespace") or "book_id_csv")
        hydrated = _hydrate_model_books(books, namespace, conn=conn, db_type=db_type)
        if hard_langs:
            hard_set = set(hard_langs)
            hydrated = [
                book for book in hydrated if normalize_language_code(book.get("language")) in hard_set
            ]
        elif hydrated and not any("language" in item for item in books if isinstance(item, dict)):
            # Legacy bundle without language metadata: apply soft boost at hydration time.
            hist_dist = _history_language_distribution(signals, conn=conn, db_type=db_type)
            if hist_dist:
                for book in hydrated:
                    code = normalize_language_code(book.get("language"))
                    if code and code in hist_dist:
                        book["score"] = float(book.get("score") or 0) + 0.20 * hist_dist[code]
                hydrated.sort(key=lambda b: float(b.get("score") or 0), reverse=True)
            elif signals.browser_languages:
                browser_set = set(normalize_language_list(signals.browser_languages))
                for book in hydrated:
                    if normalize_language_code(book.get("language")) in browser_set:
                        book["score"] = float(book.get("score") or 0) + 0.10
                hydrated.sort(key=lambda b: float(b.get("score") or 0), reverse=True)
    finally:
        conn.close()
    return hydrated[:limit]


def _resolve_signals(
    db: Optional[Session],
    user_id: Optional[str],
    answers: Optional[dict[str, Any]],
    temporary_languages: Optional[list[str]],
    browser_languages: Optional[list[str]],
) -> Signals:
    if answers:
        signals = signals_from_answers(answers)
    elif db is not None and user_id:
        signals = collect_signals(db, user_id)
    else:
        signals = Signals()

    if temporary_languages:
        signals.temporary_languages = normalize_language_list(temporary_languages)
    if browser_languages and not signals.browser_languages:
        signals.browser_languages = normalize_language_list(browser_languages)
    return signals


def ranked_books(
    db: Optional[Session],
    user_id: Optional[str] = None,
    answers: Optional[dict[str, Any]] = None,
    limit: int = 48,
    *,
    temporary_languages: Optional[list[str]] = None,
    browser_languages: Optional[list[str]] = None,
) -> tuple[Signals, list[dict[str, Any]]]:
    """Signals plus the shared 48-book ranking behind / and /sections."""
    signals = _resolve_signals(db, user_id, answers, temporary_languages, browser_languages)
    return signals, _rank_via_model(signals, user_id, limit)


def recommend(
    db: Optional[Session],
    user_id: Optional[str] = None,
    answers: Optional[dict[str, Any]] = None,
    limit: int = 12,
    *,
    temporary_languages: Optional[list[str]] = None,
    browser_languages: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    signals = _resolve_signals(db, user_id, answers, temporary_languages, browser_languages)
    return _rank_via_model(signals, user_id, limit)


def sections_from_ranked(
    signals: Signals, ranked_books_list: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Derive Discover sections from an already-ranked list (no model call)."""
    has_taste = bool(
        signals.ratings or signals.genres or any(s.get("status") == "read" for s in signals.shelves)
    )
    if not has_taste or not ranked_books_list:
        return []

    ranked = [{"book": {k: v for k, v in b.items() if k not in {"score", "why"}}, "score": b["score"], "why": b["why"]} for b in ranked_books_list]

    sections: list[dict[str, Any]] = []
    if signals.ratings or any(s.get("status") == "read" for s in signals.shelves):
        sections.append({"key": "based-on-read", "title": "Based on Your Read Shelf", "books": ranked[:12]})
    elif ranked:
        sections.append({"key": "based-on-genres", "title": "Based on Your Favorite Genres", "books": ranked[:12]})

    for genre in signals.genres[:3]:
        g_needle = genre.lower()
        scored_in_genre: list[tuple[float, dict[str, Any]]] = []
        for r in ranked:
            book_obj = r["book"]
            g_shares = book_obj.get("genre_shares") or {}
            g_weights = book_obj.get("genre_weights") or {}
            if g_shares:
                matched_share = max(
                    (float(s) for k, s in g_shares.items() if g_needle in str(k).lower()),
                    default=0.0,
                )
                if matched_share < 0.15:
                    continue
                matched_weight = max(
                    (float(w) for k, w in g_weights.items() if g_needle in str(k).lower()),
                    default=matched_share,
                )
                scored_in_genre.append((float(r["score"]) * (0.5 + 0.5 * matched_weight), r))
            elif any(
                g_needle in str(v).lower()
                for v in (book_obj.get("categories") or []) + (book_obj.get("tags") or [])
            ):
                scored_in_genre.append((float(r["score"]), r))
        if scored_in_genre:
            scored_in_genre.sort(key=lambda pair: pair[0], reverse=True)
            in_genre = [r for _, r in scored_in_genre]
            sections.append(
                {
                    "key": f"genre-{genre.lower().replace(' ', '-')}",
                    "title": f"Because You Like {genre}",
                    "books": in_genre[:6],
                }
            )
    gems = [
        r
        for r in ranked
        if float(r["book"].get("rating") or 0) >= 4.2 and float(r["book"].get("ratings_count") or 0) < 40000
    ][:6]
    if gems:
        sections.append({"key": "gems", "title": "Hidden Gems", "books": gems})
    return [s for s in sections if s["books"]]


def build_sections(
    db: Session,
    user_id: Optional[str],
    *,
    temporary_languages: Optional[list[str]] = None,
    browser_languages: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    signals, ranked = ranked_books(
        db,
        user_id,
        limit=48,
        temporary_languages=temporary_languages,
        browser_languages=browser_languages,
    )
    return sections_from_ranked(signals, ranked)
