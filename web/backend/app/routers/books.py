import math
from typing import Annotated, Optional, List, Literal
from fastapi import APIRouter, Depends, Query, HTTPException, Response
from sqlalchemy.orm import Session

from app.core.database import get_conn
from app.core.config import settings
from app.core.redis_client import cache_get_json, cache_header, cache_set_json
from app.db.session import get_db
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
    get_customers_also_bought_or_read,
    get_customers_also_viewed,
    get_frequently_bought_together,
    get_related_products,
)
from app.services.book_service import format_book, get_cached_trending, set_cached_trending
import app.repositories.book_repo as repo

router = APIRouter(prefix="/api/books", tags=["books"])

@router.get("", response_model=PaginatedBooks)
def list_books(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    q: Optional[str] = None,
    category: Optional[List[str]] = Query(default=None),
    author: Optional[str] = Query(default=None, min_length=1, max_length=200),
    min_rating: Optional[float] = None,
    format: Literal["all", "print", "ebook", "audiobook"] = "all",
    language: Optional[List[str]] = Query(default=None),
    sort: Literal[
        "rating",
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

@router.get("/top-rated", response_model=List[Book])
def top_rated_books(limit: int = Query(20, ge=1, le=100)):
    # Danh sach sach co diem danh gia cao
    db_type, conn = get_conn()
    try:
        rows = repo.get_top_rated_books(conn, db_type, limit)
    finally:
        conn.close()
    return [Book(**format_book(r)) for r in rows]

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
    db_type, conn = get_conn()
    try:
        rows = repo.get_books_batch(conn, db_type, payload.ids)
    finally:
        conn.close()
    return [Book(**format_book(r)) for r in rows]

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
def get_book(book_id: int):
    # Chi tiet mot cuon sach
    db_type, conn = get_conn()
    try:
        row = repo.get_book_by_id(conn, db_type, book_id)
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Book not found")
    return Book(**format_book(row))

@router.get("/{book_id}/similar", response_model=List[Book])
def similar_books(
    book_id: int,
    limit: int = Query(8, ge=1, le=24),
    preferred_tags: List[str] = Query(default=[]),
):
    # Uu tien bang book_similarity (offline job); fallback heuristic the loai/tag
    db_type, conn = get_conn()
    try:
        target = repo.get_book_by_id(conn, db_type, book_id)
        if not target:
            raise HTTPException(status_code=404, detail="Book not found")

        precomputed = []
        try:
            with conn.cursor() as cur:
                sql = (
                    "SELECT similar_book_id FROM book_similarity "
                    "WHERE book_id = %s ORDER BY score DESC LIMIT %s"
                    if db_type == "mysql"
                    else "SELECT similar_book_id FROM book_similarity WHERE book_id = ? ORDER BY score DESC LIMIT ?"
                )
                cur.execute(sql, (book_id, limit))
                precomputed = [r["similar_book_id"] if isinstance(r, dict) else r[0] for r in cur.fetchall()]
        except Exception:
            precomputed = []

        if precomputed:
            rows = repo.get_books_batch(conn, db_type, precomputed)
            return [Book(**format_book(row)) for row in rows]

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
        )
    finally:
        conn.close()

    return [Book(**format_book(row)) for row in rows]

@router.get("/{book_id}/amazon-recs", response_model=AmazonRecsResponse)
def amazon_recommendations(
    book_id: int,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    also_bought_filter: str = Query(default="similar", max_length=100),
    limit: int = Query(24, ge=1, le=24),
):
    cache_key = f"amazon:recs:{book_id}:{also_bought_filter}:{limit}"
    cached = cache_get_json(cache_key)
    response.headers["X-Cache"] = cache_header(cached is not None)
    if cached is not None:
        return cached

    db_type, conn = get_conn()
    try:
        target = repo.get_book_by_id(conn, db_type, book_id)
    finally:
        conn.close()
    if not target:
        raise HTTPException(status_code=404, detail="Book not found")

    fbt = get_frequently_bought_together(db, book_id, limit=2)
    also_viewed = get_customers_also_viewed(db, book_id, limit=limit)
    also_bought = get_customers_also_bought_or_read(
        db, book_id, filter_key=also_bought_filter, limit=limit
    )

    also_viewed_ids = {book_id}
    for b in also_viewed:
        if isinstance(b, dict) and b.get("id") is not None:
            also_viewed_ids.add(int(b["id"]))

    exclude_ids = set(also_viewed_ids)
    for b in fbt.get("books", []):
        if isinstance(b, dict) and b.get("id") is not None:
            exclude_ids.add(int(b["id"]))
    for b in also_bought.get("books", []):
        if isinstance(b, dict) and b.get("id") is not None:
            exclude_ids.add(int(b["id"]))

    related = get_related_products(db, book_id, exclude_ids=exclude_ids, limit=limit)
    if not related:
        related = get_related_products(db, book_id, exclude_ids=also_viewed_ids, limit=limit)
    payload = AmazonRecsResponse(
        frequently_bought_together=fbt,
        customers_also_viewed=also_viewed,
        customers_also_bought=also_bought,
        related_products=related,
    ).model_dump()
    if settings.RECOMMENDATION_CACHE_TTL_SECONDS > 0:
        cache_set_json(cache_key, payload, settings.RECOMMENDATION_CACHE_TTL_SECONDS)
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

