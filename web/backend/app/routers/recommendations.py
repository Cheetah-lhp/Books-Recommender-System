import hashlib
import json
import time
from typing import Annotated, Any, Optional, Union

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import get_current_user, get_optional_user
from app.core.languages import normalize_language_list, parse_accept_language
from app.core.redis_client import cache_get_json, cache_header, cache_set_json
from app.db.models import User
from app.db.session import get_db
from app.services.amazon_recommender import get_browsing_recommendations, record_book_view
from app.services.recommender import build_sections, recommend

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


def _cache_key(user_id: Optional[str], payload: dict[str, Any]) -> str:
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return f"rec:{user_id or 'anon'}:{digest}"


@router.get("")
def get_recommendations(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
    language: Optional[List[str]] = Query(default=None),
):
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"rec:{client}", settings.RATE_LIMIT_RECOMMEND_PER_MIN):
        return {"books": []}

    temp_langs = normalize_language_list(language)
    browser_langs = parse_accept_language(request.headers.get("accept-language"))
    key = _cache_key(
        user.id,
        {"mode": "get", "temporary_languages": temp_langs, "browser_languages": browser_langs},
    )
    cached = cache_get_json(key)
    response.headers["X-Cache"] = cache_header(cached is not None)
    if cached is not None:
        return cached

    books = recommend(
        db,
        user_id=user.id,
        limit=12,
        temporary_languages=temp_langs,
        browser_languages=browser_langs,
    )
    payload = {"books": books}
    cache_set_json(key, payload, settings.RECOMMENDATION_CACHE_TTL_SECONDS)
    return payload


@router.post("")
def post_recommendations(
    body: Answers,
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
):
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"rec:{client}", settings.RATE_LIMIT_RECOMMEND_PER_MIN):
        return {"books": []}

    browser_langs = parse_accept_language(request.headers.get("accept-language"))
    answers = body.model_dump()
    answers["browser_languages"] = browser_langs
    key = _cache_key(user.id, answers)
    cached = cache_get_json(key)
    response.headers["X-Cache"] = cache_header(cached is not None)
    if cached is not None:
        return cached

    books = recommend(
        db,
        user_id=user.id,
        answers=answers,
        limit=12,
        browser_languages=browser_langs,
    )
    payload = {"books": books}
    cache_set_json(key, payload, settings.RECOMMENDATION_CACHE_TTL_SECONDS)
    return payload


@router.get("/sections")
def get_sections(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
    language: Optional[List[str]] = Query(default=None),
):
    return {
        "sections": build_sections(
            db,
            user.id,
            temporary_languages=normalize_language_list(language),
            browser_languages=parse_accept_language(request.headers.get("accept-language")),
        )
    }


class BookViewEventIn(BaseModel):
    book_id: Union[str, int]


@router.post("/events/view")
def post_view_event(
    body: BookViewEventIn,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[Optional[User], Depends(get_optional_user)],
    x_session_id: Annotated[Optional[str], Header(alias="X-Session-ID")] = None,
):
    return record_book_view(
        db=db,
        user_id=user.id if user else None,
        session_id=x_session_id,
        book_id=body.book_id,
    )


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
