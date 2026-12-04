import hashlib
import json
import logging
import time
from typing import Annotated, Any, Optional, Union

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import get_current_user, get_optional_user
from app.core.redis_client import cache_version
from app.db.models import User
from app.db.session import SessionLocal, get_db
from app.services.amazon_recommender import get_browsing_recommendations, record_book_view
from app.services.recommender import build_sections_from_payload, compute_ranked_payload, recommend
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


def _cache_key(user_id: Optional[str], payload: dict[str, Any]) -> str:
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return f"rec:{user_id or 'anon'}:{digest}"


def _ranked_key(user_id: str) -> str:
    """Shared cache key for GET / and GET /sections (versioned per user)."""
    return f"rec:{user_id}:v{cache_version(f'recver:{user_id}')}"


def _valid_ranked(payload: Any) -> bool:
    return isinstance(payload, dict) and bool(payload.get("ranked"))


def _fresh_ranked_payload(user_id: str) -> dict[str, Any]:
    """Background-refresh compute: owns its session (request session is closed)."""
    db = SessionLocal()
    try:
        return compute_ranked_payload(db, user_id)
    finally:
        db.close()


def _get_ranked_payload(
    db: Session, user_id: str
) -> tuple[dict[str, Any], str]:
    return swr_or_compute(
        _ranked_key(user_id),
        lambda: compute_ranked_payload(db, user_id),
        soft_seconds=settings.RECOMMENDATION_SWR_SOFT_SECONDS,
        hard_ttl=settings.RECOMMENDATION_CACHE_TTL_SECONDS,
        is_valid=_valid_ranked,
        background_compute=lambda: _fresh_ranked_payload(user_id),
    )


def _set_cache_headers(response: Response, started: float, state: str) -> None:
    response.headers["X-Cache"] = cache_state_header(state)
    response.headers["Server-Timing"] = timing_header(started)


@router.get("")
def get_recommendations(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
):
    started = time.perf_counter()
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"rec:{client}", settings.RATE_LIMIT_RECOMMEND_PER_MIN):
        return {"books": []}

    payload, state = _get_ranked_payload(db, user.id)
    _set_cache_headers(response, started, state)
    return {"books": (payload or {}).get("ranked", [])[:12]}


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

    answers = body.model_dump()
    key = _cache_key(user.id, answers)

    def _fresh_answers_books() -> list[dict[str, Any]]:
        fresh_db = SessionLocal()
        try:
            return recommend(fresh_db, user_id=user.id, answers=answers, limit=12)
        finally:
            fresh_db.close()

    books, state = swr_or_compute(
        key,
        lambda: recommend(db, user_id=user.id, answers=answers, limit=12),
        soft_seconds=settings.RECOMMENDATION_SWR_SOFT_SECONDS,
        hard_ttl=settings.RECOMMENDATION_CACHE_TTL_SECONDS,
        is_valid=lambda p: bool(p),
        background_compute=_fresh_answers_books,
    )
    _set_cache_headers(response, started, state)
    return {"books": books or []}


@router.get("/sections")
def get_sections(
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
):
    started = time.perf_counter()
    payload, state = _get_ranked_payload(db, user.id)
    _set_cache_headers(response, started, state)
    return {"sections": build_sections_from_payload(payload or {})}


class BookViewEventIn(BaseModel):
    book_id: Union[str, int]


@router.post("/events/weak")
@router.post("/events/view", include_in_schema=False)  # legacy alias: a page view logs a weak event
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
    response.headers["Cache-Control"] = "no-store"
    result = recommend_for_session(
        db,
        user.id if user else None,
        x_session_id,
        limit=max(1, min(body.limit, 50)),
    )
    response.headers["Server-Timing"] = timing_header(started)
    return result


@router.get("/browsing-history")
def get_browsing_history(
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[Optional[User], Depends(get_optional_user)],
    x_session_id: Annotated[Optional[str], Header(alias="X-Session-ID")] = None,
    limit: int = Query(12, ge=1, le=50),
):
    return get_browsing_recommendations(
        db=db,
        user_id=user.id if user else None,
        session_id=x_session_id,
        limit=limit,
    )
