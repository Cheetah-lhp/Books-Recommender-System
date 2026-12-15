import logging
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.db.models import Review, User
from app.db.session import get_db
from app.services.recommender import invalidate_user_recommendations
from app.services.session_recommender import append_event as append_session_event

router = APIRouter(prefix="/api/reviews", tags=["reviews"])


class ReviewIn(BaseModel):
    book_id: str
    rating: float = Field(ge=0, le=5)
    body: Optional[str] = None


class ReviewOut(BaseModel):
    id: int
    book_id: str
    rating: float
    body: Optional[str]


@router.get("/book/{book_id}", response_model=List[ReviewOut])
def list_book_reviews(book_id: str, db: Annotated[Session, Depends(get_db)]):
    rows = (
        db.query(Review)
        .filter(Review.book_id == book_id)
        .order_by(Review.created_at.desc())
        .limit(100)
        .all()
    )
    return [ReviewOut(id=r.id, book_id=r.book_id, rating=r.rating, body=r.body) for r in rows]


@router.get("/me", response_model=List[ReviewOut])
def list_my_reviews(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    rows = db.query(Review).filter(Review.user_id == user.id).order_by(Review.created_at.desc()).all()
    return [ReviewOut(id=r.id, book_id=r.book_id, rating=r.rating, body=r.body) for r in rows]


@router.post("", response_model=ReviewOut)
def upsert_review(
    body: ReviewIn,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    x_session_id: Annotated[Optional[str], Header(alias="X-Session-ID")] = None,
):
    row = db.query(Review).filter(Review.user_id == user.id, Review.book_id == body.book_id).first()
    if row:
        row.rating = body.rating
        row.body = body.body
    else:
        row = Review(user_id=user.id, book_id=body.book_id, rating=body.rating, body=body.body)
        db.add(row)
    db.commit()
    db.refresh(row)
    invalidate_user_recommendations(user.id)
    event_kind = {5: "strong", 4: "medium", 3: "weak"}.get(int(round(body.rating)))
    if event_kind:
        try:
            append_session_event(db, user.id, x_session_id, body.book_id, event_kind)
        except Exception:
            db.rollback()
            logging.getLogger(__name__).exception("session event append failed on review")
    return ReviewOut(id=row.id, book_id=row.book_id, rating=row.rating, body=row.body)


@router.delete("/{review_id}")
def delete_review(
    review_id: int,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
):
    row = db.query(Review).filter(Review.id == review_id, Review.user_id == user.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Review not found")
    db.delete(row)
    db.commit()
    invalidate_user_recommendations(user.id)
    return {"ok": True}
