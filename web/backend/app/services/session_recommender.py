"""Session recommender adapter: ordered event log (MySQL) -> model service -> catalog books.

The web stores an ORDERED log in ``session_events`` (not the aggregated ``browsing_history``).
For logged-in readers their reviews (the only other timestamped signal) are merged into it.
Sessionization mirrors training: walk backwards from the newest event while consecutive events
are at most ``SESSION_GAP_HOURS`` apart, and require the newest event to be that recent as well.
Wire format with the model is ``book_id_csv`` (= ``books.goodreads_id``); web ids are translated here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import delete, desc, func, or_, select, union_all
from sqlalchemy.orm import Session

import app.repositories.book_repo as repo
from app.core.config import settings
from app.core.database import get_conn
from app.db.models import NotInterestedBook, RecommendationFeedback, Review, SessionEvent, UserBook
from app.services import ml_client
from app.services.book_service import format_book
from app.services.swr import swr_or_compute

logger = logging.getLogger(__name__)

EVENT_TYPES = {"weak", "medium", "strong"}
DEBOUNCE_TYPES = {"weak", "medium"}
DEBOUNCE_SECONDS = 30
_PURGE_INTERVAL_SECONDS = 3600.0
_last_purge = 0.0
_ml_down_until = 0.0
_gap_warned = False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _clean(value: Optional[str]) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _owner_filter(user_id: Optional[str], session_id: Optional[str]):
    clauses = []
    if user_id:
        clauses.append(SessionEvent.user_id == user_id)
    if session_id:
        clauses.append(SessionEvent.session_id == session_id)
    return or_(*clauses) if clauses else None


def purge_old_events(db: Session, now: Optional[datetime] = None, force: bool = False) -> int:
    """Delete events older than the retention window (throttled to once per hour)."""
    global _last_purge
    clock = time.monotonic()
    if not force and clock - _last_purge < _PURGE_INTERVAL_SECONDS:
        return 0
    _last_purge = clock
    days = max(1, int(settings.SESSION_EVENT_RETENTION_DAYS))
    cutoff = (now or _now()) - timedelta(days=days)
    result = db.execute(delete(SessionEvent).where(SessionEvent.created_at < cutoff))
    db.commit()
    return int(result.rowcount or 0)


def append_event(
    db: Session,
    user_id: Optional[str],
    session_id: Optional[str],
    book_id: Any,
    event_type: str = "weak",
    now: Optional[datetime] = None,
) -> bool:
    """Append one event; a repeat of the same weak event within 30 s (page reload) is ignored."""
    uid, sid = _clean(user_id), _clean(session_id)
    bid = str(book_id).strip() if book_id is not None else ""
    kind = event_type if event_type in EVENT_TYPES else "weak"
    owner = _owner_filter(uid, sid)
    if not bid or owner is None:
        return False
    clock = now or _now()
    if kind in DEBOUNCE_TYPES:
        last = (
            db.query(SessionEvent)
            .filter(owner, SessionEvent.book_id == bid, SessionEvent.event_type == kind)
            .order_by(desc(SessionEvent.created_at), desc(SessionEvent.id))
            .first()
        )
        if last is not None and (clock - _aware(last.created_at)).total_seconds() < DEBOUNCE_SECONDS:
            return False
    db.add(SessionEvent(user_id=uid, session_id=sid, book_id=bid, event_type=kind, created_at=clock))
    db.commit()
    # Retention runs at startup / hourly in the background (see main.py),
    # not on this hot path: the first view after an hour must not pay
    # for a DELETE scan.
    return True


def _review_events(
    db: Session, user_id: str, since: datetime, limit: int
) -> list[tuple[datetime, str, str]]:
    rows = db.execute(
        select(Review.created_at, Review.book_id, Review.rating)
        .where(Review.user_id == user_id, Review.created_at >= since)
        .order_by(desc(Review.created_at))
        .limit(limit)
    ).all()
    return [
        (_aware(when), str(book_id), "strong" if (rating or 0) >= 5 else "medium")
        for when, book_id, rating in rows
        if when is not None
    ]


def history_size(db: Session, user_id: Optional[str], session_id: Optional[str]) -> int:
    """Distinct books in the reader's whole retained history (the model's ``hist_len``)."""
    uid = _clean(user_id)
    owner = _owner_filter(uid, _clean(session_id))
    if owner is None:
        return 0
    books = select(SessionEvent.book_id).where(owner)
    if uid:
        books = books.union(select(Review.book_id).where(Review.user_id == uid))
    else:
        books = books.distinct()
    return int(db.execute(select(func.count()).select_from(books.subquery())).scalar() or 0)


def load_sequence(
    db: Session,
    user_id: Optional[str],
    session_id: Optional[str],
    now: Optional[datetime] = None,
    gap_hours: Optional[float] = None,
    max_events: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Recent reading chain as ``[{book_id, event_type, ts}]``, oldest first.

    One entry per book (its first occurrence, as in training); empty when the newest event is
    older than the gap."""
    owner = _owner_filter(_clean(user_id), _clean(session_id))
    if owner is None:
        return []
    gap = timedelta(hours=float(gap_hours if gap_hours is not None else settings.SESSION_GAP_HOURS))
    limit = int(max_events or settings.SESSION_MAX_EVENTS)
    clock = now or _now()
    rows = (
        db.query(SessionEvent)
        .filter(owner, SessionEvent.created_at >= clock - gap * 20)
        .order_by(desc(SessionEvent.created_at), desc(SessionEvent.id))
        .limit(limit * 8)
        .all()
    )
    events = [(_aware(r.created_at), r.book_id, r.event_type) for r in rows]
    uid = _clean(user_id)
    if uid:
        events += _review_events(db, uid, clock - gap * 20, limit * 2)
        events.sort(key=lambda e: e[0], reverse=True)
    if not events or clock - events[0][0] > gap:
        return []
    chain = [events[0]]
    for event in events[1:]:
        if chain[-1][0] - event[0] > gap:
            break
        chain.append(event)
    first: dict[str, dict[str, Any]] = {}
    for when, book_id, kind in reversed(chain):
        first.setdefault(book_id, {"book_id": book_id, "event_type": kind, "ts": when.timestamp()})
    return list(first.values())[-limit:]


def _csv_map(web_ids: list[str]) -> dict[str, str]:
    """web books.id -> book_id_csv (stored in ``books.goodreads_id``)."""
    numeric = [int(v) for v in dict.fromkeys(web_ids) if str(v).isdecimal()]
    if not numeric:
        return {}
    db_type, conn = get_conn()
    try:
        rows = repo.get_id_map(conn, db_type, numeric[:500])
    finally:
        conn.close()
    return {str(r["id"]): str(r["goodreads_id"]) for r in rows if r.get("goodreads_id") is not None}


def _excluded_web_ids(db: Session, user_id: Optional[str]) -> list[str]:
    if not user_id:
        return []
    # One UNION ALL round-trip instead of 4 sequential queries.
    stmt = union_all(
        select(NotInterestedBook.book_id).where(NotInterestedBook.user_id == user_id),
        select(RecommendationFeedback.book_id).where(
            RecommendationFeedback.user_id == user_id,
            RecommendationFeedback.feedback == "not_for_me",
        ),
        select(UserBook.book_id).where(UserBook.user_id == user_id, UserBook.status == "read"),
        select(Review.book_id).where(Review.user_id == user_id),
    )
    ids = [str(b) for (b,) in db.execute(stmt).all()]
    return list(dict.fromkeys(ids))[:500]


def _hydrate(model_books: list[dict[str, Any]], exclude_web_ids: set[str], limit: int) -> list[dict[str, Any]]:
    csv_ids = [int(b["id"]) for b in model_books if str(b.get("id", "")).isdecimal()]
    if not csv_ids:
        return []
    db_type, conn = get_conn()
    try:
        rows = repo.get_books_by_goodreads_ids(conn, db_type, csv_ids)
    finally:
        conn.close()
    by_csv = {str(r["goodreads_id"]): r for r in rows if r.get("goodreads_id") is not None}
    books: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in model_books:
        row = by_csv.get(str(item.get("id")))
        if not row:
            continue
        book = format_book(row)
        book["id"] = str(book.get("id"))
        if book["id"] in seen or book["id"] in exclude_web_ids:
            continue
        seen.add(book["id"])
        books.append(
            {
                **book,
                "score": float(item.get("score") or 0.0),
                "why": str(item.get("reason") or "Recommended for your reading session."),
                "source": item.get("source"),
            }
        )
        if len(books) >= limit:
            break
    return books


def _cache_key(
    sequence: list[dict[str, Any]], excluded: list[str], limit: int, hist_total: int
) -> str:
    payload = json.dumps([sequence, sorted(excluded), limit, hist_total], sort_keys=True)
    return f"session-rec:{hashlib.sha256(payload.encode()).hexdigest()[:20]}"


def _compute_session_payload(
    db: Session,
    sequence: list[dict[str, Any]],
    excluded_web: list[str],
    safe_limit: int,
    meta: dict[str, Any],
    hist_total: int,
) -> dict[str, Any]:
    """Model call + hydration for one captured sequence (no caching)."""
    global _ml_down_until, _gap_warned
    id_map = _csv_map([e["book_id"] for e in sequence] + excluded_web)
    events = [
        {"book_id": id_map[e["book_id"]], "event_type": e["event_type"], "ts": e["ts"]}
        for e in sequence
        if e["book_id"] in id_map
    ]
    if not events:
        return {"books": [], "meta": {**meta, "mode": "unmapped"}}

    if time.monotonic() < _ml_down_until:
        return {"books": [], "meta": {**meta, "mode": "unavailable"}}
    response = ml_client.session_recommend_from_model(
        {
            "events": events,
            "exclude": [id_map[w] for w in excluded_web if w in id_map],
            "limit": max(40, safe_limit * 2),
            "hist_total": hist_total,
        }
    )
    if not response or not isinstance(response.get("books"), list):
        _ml_down_until = time.monotonic() + 30.0
        return {"books": [], "meta": {**meta, "mode": "unavailable"}}

    model_gap = response.get("session_gap_hours")
    if model_gap is not None and abs(float(model_gap) - float(settings.SESSION_GAP_HOURS)) > 1e-6 and not _gap_warned:
        _gap_warned = True
        logger.warning(
            "SESSION_GAP_HOURS=%s differs from the model bundle's session_gap_hours=%s",
            settings.SESSION_GAP_HOURS,
            model_gap,
        )

    seen_web = {e["book_id"] for e in sequence}
    books = _hydrate(response["books"], seen_web | set(excluded_web), safe_limit)
    return {
        "books": books,
        "meta": {
            "sequence_length": len(sequence),
            "mode": response.get("mode", "stacking"),
            "degraded": bool(response.get("degraded", False)),
            "run_id": response.get("run_id"),
        },
    }


def _fresh_session_payload(
    sequence: list[dict[str, Any]],
    excluded_web: list[str],
    safe_limit: int,
    meta: dict[str, Any],
    hist_total: int,
) -> dict[str, Any]:
    from app.db.session import SessionLocal

    fresh_db = SessionLocal()
    try:
        return _compute_session_payload(
            fresh_db, sequence, excluded_web, safe_limit, meta, hist_total
        )
    finally:
        fresh_db.close()


def recommend_for_session(
    db: Session,
    user_id: Optional[str],
    session_id: Optional[str],
    limit: int = 20,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Top-``limit`` books for the current session; ``books == []`` when nothing is available."""
    safe_limit = max(1, min(int(limit), 50))
    sequence = load_sequence(db, user_id, session_id, now=now)
    meta: dict[str, Any] = {"sequence_length": len(sequence), "mode": "empty", "degraded": False}
    if not sequence:
        return {"books": [], "meta": meta}

    excluded_web = _excluded_web_ids(db, _clean(user_id))
    # Key on web ids before the csv_map round-trip: same sequence => same result.
    hist_total = history_size(db, user_id, session_id)
    key = _cache_key(sequence, excluded_web, safe_limit, hist_total)
    hard_ttl = int(settings.SESSION_RECOMMENDATION_CACHE_TTL_SECONDS or 0)
    if hard_ttl <= 0:
        return _compute_session_payload(db, sequence, excluded_web, safe_limit, meta, hist_total)
    payload, _state = swr_or_compute(
        key,
        lambda: _compute_session_payload(
            db, sequence, excluded_web, safe_limit, meta, hist_total
        ),
        soft_seconds=min(settings.SESSION_SWR_SOFT_SECONDS, max(1, hard_ttl // 2)),
        hard_ttl=hard_ttl,
        is_valid=lambda p: isinstance(p, dict) and bool(p.get("books")),
        background_compute=lambda: _fresh_session_payload(
            sequence, excluded_web, safe_limit, meta, hist_total
        ),
    )
    return payload
