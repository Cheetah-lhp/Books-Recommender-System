import threading
import time
from typing import Annotated, Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.security import decode_token
from app.db.models import User
from app.db.session import get_db

bearer = HTTPBearer(auto_error=False)

# Short-lived in-process cache of verified user ids keyed by (bind_id, user_id).
# Saves one cloud-MySQL round-trip (~80ms) on every authenticated request
# (including Redis cache HITs on /api/recommendations*).
_USER_CACHE_TTL_SECONDS = 60.0
_user_cache_lock = threading.Lock()
_user_cache: dict[tuple[int, str], tuple[float, str]] = {}


def _resolve_user(db: Session, user_id: str) -> Optional[User]:
    bind_id = id(db.get_bind())
    now = time.monotonic()
    with _user_cache_lock:
        hit = _user_cache.get((bind_id, user_id))
    if hit and (now - hit[0] < _USER_CACHE_TTL_SECONDS):
        return User(id=user_id, email=hit[1], password_hash="")

    user = db.get(User, user_id)
    if not user:
        return None
    with _user_cache_lock:
        if len(_user_cache) > 2000:
            _user_cache.clear()
        _user_cache[(bind_id, user_id)] = (now, user.email)
    return user


def get_current_user(
    creds: Annotated[Optional[HTTPAuthorizationCredentials], Depends(bearer)],
    db: Annotated[Session, Depends(get_db)],
) -> User:
    if not creds or not creds.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    payload = decode_token(creds.credentials)
    if not payload or payload.get("type") != "access" or not payload.get("sub"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    user = _resolve_user(db, payload["sub"])
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return user


def get_optional_user(
    creds: Annotated[Optional[HTTPAuthorizationCredentials], Depends(bearer)],
    db: Annotated[Session, Depends(get_db)],
) -> Optional[User]:
    if not creds or not creds.credentials:
        return None
    payload = decode_token(creds.credentials)
    if not payload or payload.get("type") != "access" or not payload.get("sub"):
        return None
    return _resolve_user(db, payload["sub"])
