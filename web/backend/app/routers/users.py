import logging
from datetime import datetime
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, selectinload

from app.core.database import get_conn
from app.core.deps import get_current_user
from app.core.languages import normalize_language_list
import app.repositories.book_repo as book_repo
from app.services.session_recommender import append_event as append_session_event
from app.services.book_service import (
    build_fallback_formats,
    compute_deterministic_base_price,
    format_book,
)
from app.db.models import (
    AuthorFollow,
    NotInterestedBook,
    Order,
    OrderItem,
    Profile,
    RecommendationFeedback,
    RecommendationProfile,
    User,
    UserRole,
)
from app.db.session import get_db
from app.schemas.auth import FeedbackIn, ProfileUpdate, RecommendationProfileIn
from app.services.recommender import invalidate_user_recommendations

router = APIRouter(prefix="/api/users", tags=["users"])


class ProfileOut(BaseModel):
    id: str
    full_name: str
    bio: Optional[str] = None
    avatar_url: Optional[str] = None
    is_admin: bool = False


@router.get("/me/profile", response_model=ProfileOut)
def get_profile(user: Annotated[User, Depends(get_current_user)], db: Annotated[Session, Depends(get_db)]):
    profile = db.get(Profile, user.id)
    roles = db.query(UserRole).filter(UserRole.user_id == user.id).all()
    return ProfileOut(
        id=user.id,
        full_name=profile.full_name if profile else "",
        bio=profile.bio if profile else None,
        avatar_url=profile.avatar_url if profile else None,
        is_admin=any(r.role == "admin" for r in roles),
    )


@router.patch("/me/profile", response_model=ProfileOut)
def patch_profile(
    body: ProfileUpdate,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    profile = db.get(Profile, user.id)
    if not profile:
        profile = Profile(user_id=user.id, full_name="")
        db.add(profile)
    if body.full_name is not None:
        profile.full_name = body.full_name
    if body.bio is not None:
        profile.bio = body.bio
    if body.avatar_url is not None:
        profile.avatar_url = body.avatar_url
    db.commit()
    return get_profile(user, db)


@router.get("/me/recommendation-profile")
def get_rec_profile(user: Annotated[User, Depends(get_current_user)], db: Annotated[Session, Depends(get_db)]):
    row = db.get(RecommendationProfile, user.id)
    if not row:
        return RecommendationProfileIn().model_dump()
    return {
        "genres": row.genres or [],
        "themes": row.themes or [],
        "reading_mood": row.reading_mood,
        "reading_frequency": row.reading_frequency,
        "preferred_book_length": row.preferred_book_length,
        "favorite_books": row.favorite_books or [],
        "preferred_languages": normalize_language_list(getattr(row, "preferred_languages", None) or []),
        "reading_goal_yearly": row.reading_goal_yearly,
    }


@router.put("/me/recommendation-profile")
def put_rec_profile(
    body: RecommendationProfileIn,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    row = db.get(RecommendationProfile, user.id)
    if not row:
        row = RecommendationProfile(user_id=user.id)
        db.add(row)
    row.genres = body.genres
    row.themes = body.themes
    row.reading_mood = body.reading_mood
    row.reading_frequency = body.reading_frequency
    row.preferred_book_length = body.preferred_book_length
    row.favorite_books = body.favorite_books
    row.preferred_languages = normalize_language_list(body.preferred_languages)
    if body.reading_goal_yearly is None:
        row.reading_goal_yearly = None
    else:
        row.reading_goal_yearly = max(1, min(500, int(body.reading_goal_yearly)))
    db.commit()
    invalidate_user_recommendations(user.id)
    return {
        "genres": row.genres or [],
        "themes": row.themes or [],
        "reading_mood": row.reading_mood,
        "reading_frequency": row.reading_frequency,
        "preferred_book_length": row.preferred_book_length,
        "favorite_books": row.favorite_books or [],
        "preferred_languages": normalize_language_list(getattr(row, "preferred_languages", None) or []),
        "reading_goal_yearly": row.reading_goal_yearly,
    }


@router.post("/me/recommendation-feedback")
def post_feedback(
    body: FeedbackIn,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    row = (
        db.query(RecommendationFeedback)
        .filter(RecommendationFeedback.user_id == user.id, RecommendationFeedback.book_id == body.book_id)
        .first()
    )
    if row:
        row.feedback = body.feedback
    else:
        db.add(RecommendationFeedback(user_id=user.id, book_id=body.book_id, feedback=body.feedback))
    if body.feedback == "not_for_me":
        exists = (
            db.query(NotInterestedBook)
            .filter(NotInterestedBook.user_id == user.id, NotInterestedBook.book_id == body.book_id)
            .first()
        )
        if not exists:
            db.add(NotInterestedBook(user_id=user.id, book_id=body.book_id))
    db.commit()
    invalidate_user_recommendations(user.id)
    return {"ok": True}


class OrderItemIn(BaseModel):
    book_id: str = Field(min_length=1, max_length=64)
    format: str = Field(default="paperback", max_length=32)
    quantity: int = Field(default=1, ge=1, le=100)
    price_at_purchase: Optional[float] = Field(default=None, ge=0)


class OrderCreateIn(BaseModel):
    shipping_address: str = Field(min_length=1, max_length=1000)
    items: List[OrderItemIn] = Field(min_length=1)


class OrderItemOut(BaseModel):
    id: int
    order_id: str
    book_id: str
    format: str
    quantity: int
    price_at_purchase: float
    book: Optional[dict] = None


class OrderOut(BaseModel):
    id: str
    user_id: str
    status: str
    total_amount: float
    shipping_address: str
    created_at: datetime
    updated_at: datetime
    items: List[OrderItemOut] = []


class AuthorFollowIn(BaseModel):
    author_name: str = Field(min_length=1, max_length=255)


class AuthorFollowOut(BaseModel):
    id: int
    author_name: str
    created_at: datetime


def _hydrate_books_map(book_ids: List[str]) -> dict[str, dict]:
    numeric_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in book_ids:
        try:
            nid = int(str(raw_id).strip())
        except (TypeError, ValueError):
            continue
        if nid >= 0 and nid not in seen:
            seen.add(nid)
            numeric_ids.append(nid)
    if not numeric_ids:
        return {}

    result: dict[str, dict] = {}
    try:
        for i in range(0, len(numeric_ids), 100):
            chunk = numeric_ids[i : i + 100]
            db_type, conn = get_conn()
            try:
                rows = book_repo.get_books_batch(conn, db_type, chunk)
            finally:
                conn.close()
            for row in rows:
                formatted = format_book(row)
                if formatted.get("id") is not None:
                    result[str(formatted["id"])] = formatted
    except Exception:
        pass
    return result


def _serialize_order(order: Order, books_map: Optional[dict[str, dict]] = None) -> OrderOut:
    lookup = books_map if books_map is not None else {}
    return OrderOut(
        id=order.id,
        user_id=order.user_id,
        status=order.status,
        total_amount=order.total_amount,
        shipping_address=order.shipping_address,
        created_at=order.created_at,
        updated_at=order.updated_at,
        items=[
            OrderItemOut(
                id=item.id,
                order_id=item.order_id,
                book_id=item.book_id,
                format=item.format,
                quantity=item.quantity,
                price_at_purchase=item.price_at_purchase,
                book=lookup.get(str(item.book_id)),
            )
            for item in order.items
        ],
    )


@router.get("/me/orders", response_model=List[OrderOut])
def list_orders(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    orders = (
        db.query(Order)
        .options(selectinload(Order.items))
        .filter(Order.user_id == user.id)
        .order_by(Order.created_at.desc())
        .all()
    )
    all_book_ids = [item.book_id for o in orders for item in o.items]
    books_map = _hydrate_books_map(all_book_ids)
    return [_serialize_order(o, books_map) for o in orders]


def _resolve_item_price(book_id_str: str, fmt: str, raw_price: Optional[float]) -> float:
    if raw_price is not None:
        return round(float(raw_price), 2)

    formats: list[dict] = []
    fallback_price: Optional[float] = None
    try:
        numeric_id = int(book_id_str)
    except (TypeError, ValueError):
        numeric_id = None

    if numeric_id is not None and numeric_id >= 0:
        try:
            db_type, conn = get_conn()
            try:
                row = book_repo.get_book_by_id(conn, db_type, numeric_id)
            finally:
                conn.close()
            if row:
                formatted = format_book(row)
                formats = formatted.get("formats") or []
                fallback_price = float(formatted.get("price") or 0) or None
        except Exception:
            pass

    if not formats:
        base = compute_deterministic_base_price(book_id_str)
        formats = build_fallback_formats(base)
        fallback_price = base

    for opt in formats:
        if isinstance(opt, dict) and str(opt.get("format") or "").lower() == fmt:
            return round(float(opt.get("price") or fallback_price or 14.99), 2)
    return round(float(fallback_price or 14.99), 2)


@router.post("/me/orders", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
def create_order(
    body: OrderCreateIn,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    x_session_id: Annotated[Optional[str], Header(alias="X-Session-ID")] = None,
):
    address = body.shipping_address.strip()
    if not address:
        raise HTTPException(status_code=422, detail="Shipping address cannot be empty")

    resolved_items = []
    total_amount = 0.0
    for item in body.items:
        bid = item.book_id.strip()
        fmt = (item.format or "paperback").strip().lower() or "paperback"
        unit_price = _resolve_item_price(bid, fmt, item.price_at_purchase)
        total_amount += item.quantity * unit_price
        resolved_items.append((bid, fmt, item.quantity, unit_price))

    order = Order(
        user_id=user.id,
        status="pending",
        total_amount=round(total_amount, 2),
        shipping_address=address,
    )
    for bid, fmt, qty, unit_price in resolved_items:
        order.items.append(
            OrderItem(
                book_id=bid,
                format=fmt,
                quantity=qty,
                price_at_purchase=unit_price,
            )
        )
    db.add(order)
    db.commit()
    db.refresh(order)
    # Ordered `strong` events feed the session recommender; never fail checkout because of them.
    try:
        for bid in dict.fromkeys(b for b, *_ in resolved_items):
            append_session_event(db, user.id, x_session_id, bid, "strong")
    except Exception:
        db.rollback()
        logging.getLogger(__name__).exception("session strong-event append failed")
    books_map = _hydrate_books_map([item.book_id for item in order.items])
    return _serialize_order(order, books_map)


@router.get("/me/followed-authors", response_model=List[AuthorFollowOut])
def list_followed_authors(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    rows = (
        db.query(AuthorFollow)
        .filter(AuthorFollow.user_id == user.id)
        .order_by(AuthorFollow.created_at.desc(), AuthorFollow.id.desc())
        .all()
    )
    return [
        AuthorFollowOut(id=r.id, author_name=r.author_name, created_at=r.created_at)
        for r in rows
    ]


@router.post("/me/followed-authors", response_model=AuthorFollowOut)
def follow_author(
    body: AuthorFollowIn,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    author_name = body.author_name.strip()
    if not author_name:
        raise HTTPException(status_code=422, detail="author_name cannot be empty")

    existing = (
        db.query(AuthorFollow)
        .filter(AuthorFollow.user_id == user.id, AuthorFollow.author_name == author_name)
        .first()
    )
    if existing:
        return AuthorFollowOut(
            id=existing.id, author_name=existing.author_name, created_at=existing.created_at
        )

    row = AuthorFollow(user_id=user.id, author_name=author_name)
    db.add(row)
    db.commit()
    db.refresh(row)
    return AuthorFollowOut(id=row.id, author_name=row.author_name, created_at=row.created_at)


@router.delete("/me/followed-authors/{author_name}")
def unfollow_author(
    author_name: str,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    normalized = author_name.strip()
    row = (
        db.query(AuthorFollow)
        .filter(AuthorFollow.user_id == user.id, AuthorFollow.author_name == normalized)
        .first()
    )
    if row:
        db.delete(row)
        db.commit()
        return {"ok": True, "author_name": normalized}
    return {"ok": False, "author_name": normalized}
