import json
import re
import threading
import time
from typing import Any, List, Optional

from app.core.config import settings
from app.core.database import get_conn
from app.core.redis_client import (
    cache_get_json,
    cache_mget_json,
    cache_mset_json,
    cache_set_json,
)
from app.schemas.book import Book
import app.repositories.book_repo as repo

_trending_cache_lock = threading.Lock()
_trending_cache: dict[int, tuple[float, list[Book]]] = {}

_SERIES_RE = re.compile(
    r"\(([^()]+?)(?:,\s*|\s+)(?:#|Book\s+|Vol\.?\s+|Part\s+)\d+(?:[.\-]\d+)?\s*\)",
    re.IGNORECASE,
)

_VALID_FORMATS = ("paperback", "hardcover", "ebook", "audiobook")
_FORMAT_LABELS = {
    "paperback": "Paperback",
    "hardcover": "Hardcover",
    "ebook": "Kindle eBook",
    "audiobook": "Audiobook",
}


def _round2(value: float) -> float:
    return round(float(value), 2)


def compute_deterministic_base_price(book_id: Any, raw_price: Any = None) -> float:
    """Compute a deterministic fallback base price matching frontend api.ts."""
    if raw_price is not None:
        try:
            parsed = float(raw_price)
            if parsed > 0:
                return _round2(parsed)
        except (TypeError, ValueError):
            pass
    if book_id is None:
        return 14.99
    try:
        num = int(str(book_id).strip())
    except (TypeError, ValueError):
        return 14.99
    if num < 0:
        return 14.99
    return _round2(((num * 37) % 30) + 9.99)


def build_fallback_formats(base_price: float) -> list[dict[str, Any]]:
    """Build deterministic multi-format pricing options when DB lacks them."""
    paperback = _round2(base_price if base_price > 0 else 14.99)
    hardcover = _round2(paperback * 1.45)
    ebook = _round2(max(4.99, paperback * 0.65))
    audiobook = _round2(paperback * 1.25)
    prices = {
        "paperback": paperback,
        "hardcover": hardcover,
        "ebook": ebook,
        "audiobook": audiobook,
    }
    return [
        {
            "format": fmt,
            "label": _FORMAT_LABELS[fmt],
            "price": prices[fmt],
            "list_price": _round2(prices[fmt] * 1.25),
            "in_stock": True,
        }
        for fmt in _VALID_FORMATS
    ]


def extract_series_name(title: Optional[str]) -> Optional[str]:
    """Extract series name from Goodreads-style titles like 'Title (Series, #1)'."""
    if not title:
        return None
    match = _SERIES_RE.search(str(title))
    if not match:
        return None
    series = match.group(1).strip(" ,:-")
    return series or None


def normalize_work_title(title: Optional[str]) -> str:
    """Collapse edition/spelling variants of the same work into one key.

    Strips series parentheticals, other parentheticals, and non-alphanumeric
    characters so \"To Kill a Mockingbird\" and \"To Kill a Mocking Bird\" match.
    """
    if not title:
        return ""
    s = _SERIES_RE.sub("", str(title))
    s = re.sub(r"\([^)]*\)", " ", s)
    return "".join(ch for ch in s.casefold() if ch.isalnum())


def _normalize_formats(raw_formats: Any, base_price: float) -> list[dict[str, Any]]:
    if not isinstance(raw_formats, list) or not raw_formats:
        return build_fallback_formats(base_price)

    normalized: list[dict[str, Any]] = []
    for item in raw_formats:
        if not isinstance(item, dict):
            continue
        fmt = str(item.get("format") or "").strip().lower()
        if fmt not in _VALID_FORMATS:
            continue
        try:
            opt_price = float(item.get("price") or 0)
        except (TypeError, ValueError):
            opt_price = 0.0
        price_val = _round2(opt_price) if opt_price > 0 else base_price
        raw_lp = item.get("list_price")
        list_price_val: Optional[float] = None
        if raw_lp is not None:
            try:
                lp = float(raw_lp)
                if lp > 0:
                    list_price_val = _round2(lp)
            except (TypeError, ValueError):
                pass
        if list_price_val is None:
            list_price_val = _round2(price_val * 1.25)
        normalized.append(
            {
                "format": fmt,
                "label": str(item.get("label") or _FORMAT_LABELS[fmt]),
                "price": price_val,
                "list_price": list_price_val,
                "in_stock": item.get("in_stock", True) is not False,
            }
        )
    return normalized or build_fallback_formats(base_price)


def _compute_deal_badge(
    book_id: Any,
    price: float,
    list_price: float,
    rating: float,
    ratings_count: int,
    trending_rank: Optional[int],
) -> Optional[str]:
    if (trending_rank is not None and 1 <= trending_rank <= 20) or (
        ratings_count >= 5000 and rating >= 4.0
    ):
        return "Best Seller"
    return None


def format_book(row: Any) -> dict[str, Any]:
    """Normalize a DB book row into a dict matching the Book Pydantic schema."""
    b = dict(row)
    book_id = b.get("id")
    if book_id is None:
        book_id = b.get("book_id")
    if book_id is not None:
        b["id"] = int(book_id)

    rating = float(b.get("rating") or 0)
    ratings_count = int(b.get("ratings_count") or 0)
    b["rating"] = rating
    b["ratings_count"] = ratings_count

    price = compute_deterministic_base_price(book_id, b.get("price"))
    b["price"] = price

    raw_lp = b.get("list_price")
    list_price: Optional[float] = None
    if raw_lp is not None:
        try:
            lp = float(raw_lp)
            if lp > 0:
                list_price = _round2(lp)
        except (TypeError, ValueError):
            pass
    if list_price is None:
        list_price = _round2(price * 1.25)
    b["list_price"] = list_price

    raw_fmt = b.get("format")
    b["format"] = str(raw_fmt) if raw_fmt is not None and str(raw_fmt).strip() else None

    if b.get("is_ebook") is not None:
        b["is_ebook"] = bool(b.get("is_ebook"))
    elif b["format"] and ("ebook" in b["format"].lower() or "kindle" in b["format"].lower()):
        b["is_ebook"] = True
    else:
        b["is_ebook"] = None

    b["formats"] = _normalize_formats(b.get("formats"), price)

    if not b.get("series_name"):
        b["series_name"] = extract_series_name(b.get("title"))

    if not b.get("deal_badge"):
        trending_rank = b.get("trending_rank")
        b["deal_badge"] = _compute_deal_badge(
            book_id=book_id,
            price=price,
            list_price=list_price,
            rating=rating,
            ratings_count=ratings_count,
            trending_rank=int(trending_rank) if trending_rank is not None else None,
        )

    tags_raw = b.get("tags")
    if isinstance(tags_raw, str):
        try:
            parsed = json.loads(tags_raw)
            b["tags"] = parsed if isinstance(parsed, list) else [str(parsed)]
        except Exception:
            b["tags"] = [t.strip() for t in tags_raw.split(",") if t.strip()]
    elif isinstance(tags_raw, list):
        b["tags"] = tags_raw
    else:
        b["tags"] = []

    authors_raw = b.get("authors")
    if isinstance(authors_raw, list):
        b["authors"] = [str(a) for a in authors_raw if a]
    elif authors_raw is None:
        b["authors"] = []
    else:
        b["authors"] = [str(authors_raw)]

    return b


def get_cached_trending(limit: int) -> Optional[List[Book]]:
    """Redis first, then in-process memory."""
    if settings.TRENDING_CACHE_TTL_SECONDS <= 0:
        return None
    redis_hit = cache_get_json(f"trending:{limit}")
    if redis_hit is not None:
        return [Book(**item) for item in redis_hit]
    with _trending_cache_lock:
        now = time.monotonic()
        cached = _trending_cache.get(limit)
        if cached and (now - cached[0] < settings.TRENDING_CACHE_TTL_SECONDS):
            return cached[1]
    return None


def set_cached_trending(limit: int, books: List[Book]) -> None:
    payload = [b.model_dump() for b in books]
    cache_set_json(f"trending:{limit}", payload, settings.TRENDING_CACHE_TTL_SECONDS)
    with _trending_cache_lock:
        _trending_cache[limit] = (time.monotonic(), books)


def get_books_by_ids_cached(book_ids: List[int]) -> dict[int, dict[str, Any]]:
    """Fetch formatted book dicts for numeric IDs, reading Redis book:detail:{id} first.

    Only cache-missed IDs hit MySQL (in chunks of 100); newly fetched books are
    written back to Redis in a single pipelined batch.
    """
    unique_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in book_ids:
        try:
            bid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if bid < 0 or bid in seen:
            continue
        seen.add(bid)
        unique_ids.append(bid)

    if not unique_ids:
        return {}

    ttl = settings.BOOK_DETAIL_CACHE_TTL_SECONDS
    by_id: dict[int, dict[str, Any]] = {}
    missing_ids: list[int] = []

    if ttl > 0:
        keys = [f"book:detail:{bid}" for bid in unique_ids]
        cached_map = cache_mget_json(keys)
        for bid, key in zip(unique_ids, keys):
            val = cached_map.get(key)
            if isinstance(val, dict) and val.get("id") is not None:
                by_id[bid] = val
            else:
                missing_ids.append(bid)
    else:
        missing_ids = unique_ids

    if missing_ids:
        rows: list[dict[str, Any]] = []
        db_type, conn = get_conn()
        try:
            for i in range(0, len(missing_ids), 100):
                chunk = missing_ids[i : i + 100]
                rows.extend(repo.get_books_batch(conn, db_type, chunk))
        finally:
            conn.close()

        to_cache: dict[str, Any] = {}
        for row in rows:
            try:
                formatted = Book(**format_book(row)).model_dump()
            except Exception:
                formatted = format_book(row)
            rid = formatted.get("id")
            if rid is None:
                continue
            rid_int = int(rid)
            by_id[rid_int] = formatted
            if ttl > 0:
                to_cache[f"book:detail:{rid_int}"] = formatted

        if to_cache and ttl > 0:
            cache_mset_json(to_cache, ttl)

    return by_id


def get_book_by_id_cached(book_id: int) -> Optional[dict[str, Any]]:
    """Fetch a single formatted book dict using the shared book:detail:{id} cache."""
    return get_books_by_ids_cached([book_id]).get(int(book_id))
