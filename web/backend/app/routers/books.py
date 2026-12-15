import math
import re
import time
from typing import Annotated, Any, Optional, List, Literal
from fastapi import APIRouter, Depends, Query, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.core.database import get_conn
from app.core.deps import get_optional_user, reject_stale_token, viewer_languages
from app.db.models import User
from app.core.config import settings
from app.core.redis_client import cache_get_json, cache_header, cache_set_json
from app.db.session import SessionLocal, get_db
from app.schemas.book import (
    AmazonRecsResponse,
    BatchBookRequest,
    Book,
    LanguageOption,
    PaginatedBooks,
    PopularAuthor,
    PopularAuthorsResponse,
    SampleReview,
)
from app.services.amazon_recommender import (
    _collapse_same_work_books,
    _ml_candidates,
    get_customers_also_bought_or_read,
    get_related_products,
)
from app.services.book_service import (
    format_book,
    get_book_by_id_cached,
    get_books_by_ids_cached,
    get_cached_trending,
    set_cached_trending,
)
from app.services.cover_fallback import _resolve_key, resolve_cover
from app.services.swr import cache_state_header, swr_or_compute, timing_header
import app.repositories.book_repo as repo

router = APIRouter(prefix="/api/books", tags=["books"])

@router.get("", response_model=PaginatedBooks)
def list_books(
    page: int = Query(1, ge=1, le=500),
    limit: int = Query(20, ge=1, le=100),
    q: Optional[str] = None,
    category: Optional[List[str]] = Query(default=None),
    author: Optional[str] = Query(default=None, min_length=1, max_length=200),
    min_rating: Optional[float] = None,
    format: Literal["all", "print", "ebook", "audiobook"] = "all",
    language: Optional[List[str]] = Query(default=None),
    sort: Literal[
        "rating",
        "bayesian",
        "ratings_count",
        "trending",
        "title",
        "published_year",
        "bestsellers",
        "new_releases",
    ] = "rating",
):
    # Lay danh sach sach co phan trang va bo loc
    offset = (page - 1) * limit
    db_type, conn = get_conn()
    try:
        total, rows = repo.get_books_paginated(
            conn, db_type, limit, offset, q, category, min_rating, sort, author=author, format=format,
            language=language,
        )
    finally:
        conn.close()

    books = [Book(**format_book(r)) for r in rows]
    return PaginatedBooks(
        data=books,
        total=total,
        page=page,
        limit=limit,
        pages=math.ceil(total / limit) if total > 0 else 1,
    )

@router.get("/trending", response_model=List[Book])
def trending_books(response: Response, limit: int = Query(10, ge=1, le=50)):
    # Danh sach sach dang thinh hanh
    cache_control_ttl = min(settings.TRENDING_CACHE_TTL_SECONDS, 60)
    if cache_control_ttl:
        response.headers["Cache-Control"] = (
            f"public, max-age={cache_control_ttl}, s-maxage={cache_control_ttl}, "
            "stale-while-revalidate=300"
        )
    else:
        response.headers["Cache-Control"] = "no-store"

    cached = get_cached_trending(limit)
    if cached is not None:
        return cached

    db_type, conn = get_conn()
    try:
        rows = repo.get_trending_books(conn, db_type, limit)
    finally:
        conn.close()

    books = [Book(**format_book(r)) for r in rows]
    set_cached_trending(limit, books)
    return books

# Bo hop / tuyen tap nhieu tap (vd "#1-7") chu yeu do fan cham diem, lam lech bang xep hang.
_BUNDLE_TITLE = re.compile(r"box(?:ed)?\s*set|#\d+(?:\.\d+)?\s*-\s*\d+", re.IGNORECASE)

@router.get("/top-rated", response_model=List[Book])
def top_rated_books(limit: int = Query(20, ge=1, le=100)):
    # Xep theo diem co trong so; moi tac pham 1 an ban, 1 sach / tac gia
    cache_key = f"books:top-rated:v3:{limit}"
    cached = cache_get_json(cache_key)
    if isinstance(cached, list) and cached:
        return cached
    db_type, conn = get_conn()
    try:
        rows = repo.get_top_rated_books(conn, db_type, limit * 8)
    finally:
        conn.close()
    candidates = [format_book(r) for r in rows]
    candidates = [b for b in candidates if not _BUNDLE_TITLE.search(str(b.get("title") or ""))]
    books = [Book(**b) for b in _collapse_same_work_books(candidates, limit=limit, max_per_author=1)]
    cache_set_json(cache_key, [b.model_dump() for b in books], 300)
    return books

@router.get("/search", response_model=List[Book])
def search_books(q: str = Query(..., min_length=2), limit: int = Query(30, ge=1, le=100)):
    # Tim kiem sach theo tieu de hoac tac gia
    db_type, conn = get_conn()
    try:
        rows = repo.search_books(conn, db_type, q, limit)
    finally:
        conn.close()
    return [Book(**format_book(r)) for r in rows]

@router.post("/batch", response_model=List[Book])
def get_books_batch(payload: BatchBookRequest):
    # Lay thong tin nhieu sach theo danh sach ID
    if not payload.ids:
        return []
    by_id = get_books_by_ids_cached(payload.ids)
    return [Book(**by_id[bid]) for bid in payload.ids if bid in by_id]

@router.get("/popular-authors", response_model=PopularAuthorsResponse)
def popular_authors(limit: int = Query(12, ge=1, le=50)):
    db_type, conn = get_conn()
    try:
        raw_items = repo.get_popular_authors(conn, db_type, limit)
    finally:
        conn.close()

    items: List[PopularAuthor] = []
    for item in raw_items:
        top_raw = item.get("top_book")
        sample_raw = item.get("sample_books") or []
        items.append(
            PopularAuthor(
                author_name=item["author_name"],
                book_count=int(item.get("book_count") or 0),
                total_ratings=int(item.get("total_ratings") or 0),
                avg_rating=float(item.get("avg_rating") or 0),
                top_book=Book(**format_book(top_raw)) if top_raw else None,
                sample_books=[Book(**format_book(b)) for b in sample_raw],
            )
        )
    return PopularAuthorsResponse(items=items)


@router.get("/languages", response_model=List[LanguageOption])
def available_languages(min_books: int = Query(20, ge=1, le=10000)):
    """Return catalog languages that have at least `min_books` books."""
    db_type, conn = get_conn()
    try:
        items = repo.get_available_languages(conn, db_type, min_books=min_books)
    finally:
        conn.close()
    return [LanguageOption(**item) for item in items]


@router.get("/{book_id}", response_model=Book)
def get_book(book_id: int, response: Response):
    # Chi tiet mot cuon sach
    cache_key = f"book:detail:{book_id}"
    ttl = settings.BOOK_DETAIL_CACHE_TTL_SECONDS
    cached = cache_get_json(cache_key) if ttl > 0 else None
    response.headers["X-Cache"] = cache_header(cached is not None)
    if cached is not None:
        # Hot path must stay network-free: only patch from a previously
        # computed cover verdict, never fetch external sources here.
        verdict = cache_get_json(_resolve_key(book_id))
        if isinstance(verdict, dict) and "cover_url" in verdict:
            patched = dict(cached)
            patched["cover_url"] = verdict.get("cover_url")
            return patched
        return cached
    db_type, conn = get_conn()
    try:
        row = repo.get_book_by_id(conn, db_type, book_id)
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Book not found")
    formatted = format_book(row)
    # Effective cover: healthy primary, else Open Library -> Goodreads ->
    # Google Books (ISBN, then title+author for editions without an ISBN).
    # Runs outside the DB transaction and is cached, so a dead external
    # host only costs one short-timeout attempt per book.
    formatted["cover_url"] = resolve_cover(
        book_id,
        isbn13=formatted.get("isbn13"),
        isbn=formatted.get("isbn"),
        primary_url=formatted.get("cover_url"),
        title=formatted.get("title"),
        author=formatted.get("author_name"),
        language=formatted.get("language"),
    )
    book = Book(**formatted)
    if ttl > 0:
        cache_set_json(cache_key, book.model_dump(), ttl)
    return book


def _compute_similar_payload(
    book_id: int, limit: int, preferred_tags: List[str]
) -> list[dict[str, Any]]:
    # Heuristic the loai/tag
    db_type, conn = get_conn()
    try:
        target = repo.get_book_by_id(conn, db_type, book_id)
        if not target:
            raise HTTPException(status_code=404, detail="Book not found")

        book_tags = repo.get_target_book_categories(conn, db_type, target["goodreads_id"])

        def normalize_tag(tag: str) -> str:
            return tag.strip().lower().replace(" ", "-").replace("_", "-")

        book_tag_terms = list(dict.fromkeys(
            normalize_tag(tag) for tag in book_tags if tag and tag.strip()
        ))
        preferred_tag_terms = list(dict.fromkeys(
            normalize_tag(tag) for tag in preferred_tags[:20] if tag and tag.strip()
        ))
        normalized_tags = list(dict.fromkeys([*book_tag_terms, *preferred_tag_terms]))

        rows = repo.get_similar_books(
            conn=conn,
            db_type=db_type,
            target_id=target["id"],
            author_name=target["author_name"],
            language=target["language"],
            book_tag_terms=book_tag_terms,
            preferred_tag_terms=preferred_tag_terms,
            normalized_tags=normalized_tags,
            limit=limit,
            target_title=str(target.get("title") or ""),
        )
    finally:
        conn.close()

    return [Book(**format_book(row)).model_dump() for row in rows]


@router.get("/{book_id}/similar", response_model=List[Book])
def similar_books(
    book_id: int,
    response: Response,
    limit: int = Query(8, ge=1, le=24),
    preferred_tags: List[str] = Query(default=[]),
):
    started = time.monotonic()
    tags_slice = list(preferred_tags[:20])
    cache_key = f"similar:{book_id}:{limit}:{','.join(tags_slice)}"
    hard_ttl = settings.BOOK_SIMILAR_CACHE_TTL_SECONDS
    if hard_ttl <= 0:
        payload = _compute_similar_payload(book_id, limit, tags_slice)
        response.headers["X-Cache"] = cache_header(False)
        response.headers["Server-Timing"] = timing_header(started)
        return payload

    payload, state = swr_or_compute(
        cache_key,
        lambda: _compute_similar_payload(book_id, limit, tags_slice),
        soft_seconds=min(settings.BOOK_SIMILAR_SWR_SOFT_SECONDS, max(1, hard_ttl // 2)),
        hard_ttl=hard_ttl,
        is_valid=lambda p: isinstance(p, list) and len(p) > 0,
    )
    response.headers["X-Cache"] = cache_state_header(state)
    response.headers["Server-Timing"] = timing_header(started)
    return payload

def _compute_amazon_payload(
    db: Session, book_id: int, also_bought_filter: str, limit: int, languages: list[str]
) -> dict[str, Any]:
    target = get_book_by_id_cached(book_id)
    if not target:
        raise HTTPException(status_code=404, detail="Book not found")

    # ML candidates are computed once and shared by the sections below.
    ml_ids = _ml_candidates([book_id], limit=min(48, max(limit * 2, 36)))
    also_bought = get_customers_also_bought_or_read(
        db, book_id, filter_key=also_bought_filter, limit=limit, _target=target, _ml_ids=ml_ids,
        languages=languages,
    )

    exclude_ids = {book_id}
    for b in also_bought.get("books", []):
        if isinstance(b, dict) and b.get("id") is not None:
            exclude_ids.add(int(b["id"]))

    related = get_related_products(
        db, book_id, exclude_ids=exclude_ids, limit=limit, _target=target, _ml_ids=ml_ids, languages=languages
    )
    if not related:
        related = get_related_products(
            db, book_id, exclude_ids={book_id}, limit=limit, _target=target, _ml_ids=ml_ids, languages=languages
        )
    return AmazonRecsResponse(
        customers_also_bought=also_bought,
        related_products=related,
    ).model_dump()


def _fresh_amazon_payload(
    book_id: int, also_bought_filter: str, limit: int, languages: list[str]
) -> dict[str, Any]:
    fresh_db = SessionLocal()
    try:
        return _compute_amazon_payload(fresh_db, book_id, also_bought_filter, limit, languages)
    finally:
        fresh_db.close()


@router.get("/{book_id}/amazon-recs", response_model=AmazonRecsResponse)
def amazon_recommendations(
    book_id: int,
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[Optional[User], Depends(get_optional_user)],
    also_bought_filter: str = Query(default="", max_length=100),
    limit: int = Query(24, ge=1, le=24),
):
    reject_stale_token(request, user)
    started = time.monotonic()
    languages = viewer_languages(request, db, user)
    response.headers["Vary"] = "Accept-Language, Authorization"
    cache_key = f"amazon:recs:v3:{book_id}:{also_bought_filter}:{limit}:{','.join(languages)}"
    hard_ttl = settings.AMAZON_CACHE_TTL_SECONDS
    if hard_ttl <= 0:
        return _compute_amazon_payload(db, book_id, also_bought_filter, limit, languages)

    def _valid(payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False
        return bool(
            payload.get("related_products")
            or (payload.get("customers_also_bought") or {}).get("books")
        )

    payload, state = swr_or_compute(
        cache_key,
        lambda: _compute_amazon_payload(db, book_id, also_bought_filter, limit, languages),
        soft_seconds=min(settings.AMAZON_SWR_SOFT_SECONDS, max(1, hard_ttl // 2)),
        hard_ttl=hard_ttl,
        is_valid=_valid,
        background_compute=lambda: _fresh_amazon_payload(book_id, also_bought_filter, limit, languages),
    )
    response.headers["X-Cache"] = cache_state_header(state)
    response.headers["Server-Timing"] = timing_header(started)
    return payload


@router.get("/{book_id}/sample-reviews", response_model=List[SampleReview])
def sample_reviews(book_id: int, limit: int = Query(12, ge=1, le=50)):
    # Lay danh sach danh gia mau cua sach
    db_type, conn = get_conn()
    try:
        target = repo.get_book_by_id(conn, db_type, book_id)
        if not target:
            raise HTTPException(status_code=404, detail="Book not found")
        rows = repo.get_sample_reviews(conn, db_type, target["goodreads_id"], limit)
    finally:
        conn.close()
    return [SampleReview(**dict(row)) for row in rows]

