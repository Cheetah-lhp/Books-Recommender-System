import hashlib
import json
import logging
import time
from typing import Annotated, Any, List, Optional, Union

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import get_current_user, get_optional_user, reject_stale_token, viewer_languages
from app.core.languages import normalize_language_list, parse_accept_language
from app.services.amazon_recommender import localize_books
from app.core.redis_client import cache_version
from app.db.models import User
from app.db.session import SessionLocal, get_db
from app.services.amazon_recommender import get_browsing_recommendations, record_book_view
from app.services.recommender import (
    ranked_books,
    sections_from_ranked,
    signals_from_dict,
    signals_to_dict,
)
from app.services.session_recommender import append_event as append_session_event
from app.services.session_recommender import recommend_for_session
from app.services.swr import cache_state_header, swr_or_compute, timing_header

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/recommendations", tags=["recommendations"])

_rate: dict[str, list[float]] = {}


class Answers(BaseModel):
    genres: list[str] = []
    themes: list[str] = []
    mood: Optional[str] = None
    frequency: Optional[str] = None
    length: Optional[str] = None
    favorite_books: list[str] = []
    preferred_languages: list[str] = []
    temporary_languages: list[str] = []
    categories: list[str] = []
    reading_mood: Optional[str] = None
    preferred_book_length: Optional[str] = None


def _rate_limit(key: str, limit: int) -> bool:
    now = time.time()
    window = _rate.setdefault(key, [])
    _rate[key] = [t for t in window if now - t < 60]
    if len(_rate[key]) >= limit:
        return False
    _rate[key].append(now)
    return True


def _ranked_key(user_id: Optional[str], fingerprint: dict[str, Any]) -> str:
    """One shared ranked list per user + signals fingerprint.

    The per-user version (bumped by invalidate_user_recommendations on
    every signal write) is part of the key so invalidation takes effect
    immediately instead of waiting out the SWR hard TTL.
    """
    digest = hashlib.sha256(json.dumps(fingerprint, sort_keys=True, default=str).encode()).hexdigest()[:16]
    version = cache_version(f"recver:{user_id or 'anon'}")
    return f"rec:{user_id or 'anon'}:v{version}:{digest}"


def _compute_ranked_payload(
    db: Optional[Session],
    user_id: Optional[str],
    answers: Optional[dict[str, Any]],
    temp_langs: list[str],
    browser_langs: list[str],
) -> dict[str, Any]:
    signals, books = ranked_books(
        db,
        user_id,
        answers=answers,
        limit=48,
        temporary_languages=temp_langs,
        browser_languages=browser_langs,
    )
    return {"signals": signals_to_dict(signals), "books": books}


def _fresh_ranked_payload(
    user_id: Optional[str],
    answers: Optional[dict[str, Any]],
    temp_langs: list[str],
    browser_langs: list[str],
) -> dict[str, Any]:
    if answers:
        return _compute_ranked_payload(None, user_id, answers, temp_langs, browser_langs)
    fresh_db = SessionLocal()
    try:
        return _compute_ranked_payload(fresh_db, user_id, answers, temp_langs, browser_langs)
    finally:
        fresh_db.close()


def _ranked_via_swr(
    db: Session,
    user_id: str,
    answers: Optional[dict[str, Any]],
    fingerprint: dict[str, Any],
    temp_langs: list[str],
    browser_langs: list[str],
) -> tuple[dict[str, Any], str]:
    hard_ttl = settings.RECOMMENDATION_CACHE_TTL_SECONDS
    key = _ranked_key(user_id, fingerprint)
    payload, state = swr_or_compute(
        key,
        lambda: _compute_ranked_payload(db, user_id, answers, temp_langs, browser_langs),
        soft_seconds=min(settings.RECOMMENDATION_SWR_SOFT_SECONDS, max(1, hard_ttl // 2)) if hard_ttl > 0 else 0,
        hard_ttl=hard_ttl,
        is_valid=lambda p: isinstance(p, dict) and bool(p.get("books")),
        background_compute=lambda: _fresh_ranked_payload(user_id, answers, temp_langs, browser_langs),
    )
    return payload, state


def _db_fingerprint(temp_langs: list[str], browser_langs: list[str]) -> dict[str, Any]:
    return {"mode": "db", "temporary_languages": temp_langs, "browser_languages": browser_langs}


@router.get("")
def get_recommendations(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
    language: Optional[List[str]] = Query(default=None),
):
    started = time.perf_counter()
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"rec:{client}", settings.RATE_LIMIT_RECOMMEND_PER_MIN):
        return {"books": []}

    temp_langs = normalize_language_list(language)
    browser_langs = parse_accept_language(request.headers.get("accept-language"))
    payload, state = _ranked_via_swr(
        db, user.id, None, _db_fingerprint(temp_langs, browser_langs), temp_langs, browser_langs
    )
    response.headers["X-Cache"] = cache_state_header(state)
    response.headers["Server-Timing"] = timing_header(started)
    return {"books": (payload.get("books") or [])[:12]}


@router.post("")
def post_recommendations(
    body: Answers,
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
):
    started = time.perf_counter()
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"rec:{client}", settings.RATE_LIMIT_RECOMMEND_PER_MIN):
        return {"books": []}

    browser_langs = parse_accept_language(request.headers.get("accept-language"))
    answers = body.model_dump()
    answers["browser_languages"] = browser_langs
    fingerprint = {"mode": "answers", "answers": answers}
    payload, state = _ranked_via_swr(db, user.id, answers, fingerprint, [], browser_langs)
    response.headers["X-Cache"] = cache_state_header(state)
    response.headers["Server-Timing"] = timing_header(started)
    return {"books": (payload.get("books") or [])[:12]}


@router.get("/sections")
def get_sections(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
    language: Optional[List[str]] = Query(default=None),
):
    started = time.perf_counter()
    temp_langs = normalize_language_list(language)
    browser_langs = parse_accept_language(request.headers.get("accept-language"))
    payload, state = _ranked_via_swr(
        db, user.id, None, _db_fingerprint(temp_langs, browser_langs), temp_langs, browser_langs
    )
    response.headers["X-Cache"] = cache_state_header(state)
    response.headers["Server-Timing"] = timing_header(started)
    signals = signals_from_dict(payload.get("signals") or {})
    return {"sections": sections_from_ranked(signals, payload.get("books") or [])}


class BookViewEventIn(BaseModel):
    book_id: Union[str, int]


@router.post("/events/weak")
def post_view_event(
    body: BookViewEventIn,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[Optional[User], Depends(get_optional_user)],
    x_session_id: Annotated[Optional[str], Header(alias="X-Session-ID")] = None,
):
    result = record_book_view(
        db=db,
        user_id=user.id if user else None,
        session_id=x_session_id,
        book_id=body.book_id,
    )
    # Ordered log for the session recommender (the aggregated browsing_history loses order).
    try:
        append_session_event(db, user.id if user else None, x_session_id, body.book_id, "weak")
    except Exception:  # logging must never fail the page view
        db.rollback()
        logger.exception("session event append failed")
    return result


@router.post("/events/medium")
def post_medium_event(
    body: BookViewEventIn,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[Optional[User], Depends(get_optional_user)],
    x_session_id: Annotated[Optional[str], Header(alias="X-Session-ID")] = None,
):
    """Log a medium-intent session event (e.g. add to cart / wishlist)."""
    try:
        recorded = append_session_event(
            db, user.id if user else None, x_session_id, body.book_id, "medium"
        )
    except Exception:
        db.rollback()
        logger.exception("session medium-event append failed")
        recorded = False
    return {"ok": True, "recorded": recorded}


class SessionRecommendIn(BaseModel):
    limit: int = 20


@router.post("/session")
def post_session_recommendations(
    body: SessionRecommendIn,
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[Optional[User], Depends(get_optional_user)],
    x_session_id: Annotated[Optional[str], Header(alias="X-Session-ID")] = None,
):
    """'Next in your session': Co-visitation + SASRec (RRF) over the current ordered session.

    Always HTTP 200: an empty ``books`` list means no session yet or the model is unavailable.
    """
    started = time.perf_counter()
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"session-rec:{client}", settings.RATE_LIMIT_RECOMMEND_PER_MIN):
        return {"books": [], "meta": {"mode": "rate_limited"}}
    reject_stale_token(request, user)
    response.headers["Cache-Control"] = "no-store"
    wanted = max(1, min(body.limit, 50))
    languages = viewer_languages(request, db, user)
    result = recommend_for_session(
        db,
        user.id if user else None,
        x_session_id,
        limit=min(50, wanted * 2) if languages else wanted,
    )
    if languages:
        # A new dict: ``result`` may be the cached, language-neutral payload.
        result = {**result, "books": localize_books(result["books"], languages)[:wanted]}
    response.headers["Server-Timing"] = timing_header(started)
    return result


@router.get("/browsing-history")
def get_browsing_history(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[Optional[User], Depends(get_optional_user)],
    x_session_id: Annotated[Optional[str], Header(alias="X-Session-ID")] = None,
    limit: int = Query(12, ge=1, le=50),
):
    reject_stale_token(request, user)
    return get_browsing_recommendations(
        languages=viewer_languages(request, db, user),
        db=db,
        user_id=user.id if user else None,
        session_id=x_session_id,
        limit=limit,
    )
