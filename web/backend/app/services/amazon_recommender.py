"""Amazon-style multi-layer recommendation & browsing history service."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import desc, func, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_conn
from app.core.languages import normalize_language_code, normalize_language_list
from app.core.redis_client import cache_get_json, cache_set_json
from app.db.models import BrowsingHistory, OrderItem, Review, UserBook
from app.services import ml_client
from app.services.book_service import (
    format_book,
    get_book_by_id_cached,
    get_books_by_ids_cached,
    normalize_work_title,
)
from app.services.swr import swr_or_compute
import app.repositories.book_repo as repo

logger = logging.getLogger(__name__)

AVAILABLE_ALSO_BOUGHT_FILTERS: list[dict[str, str]] = [
    {"key": "series", "label": "Series"},
    {"key": "author", "label": "Author"},
    {"key": "categories", "label": "Categories"},
]
_VALID_ALSO_BOUGHT_FILTERS = {f["key"] for f in AVAILABLE_ALSO_BOUGHT_FILTERS}
_ml_down_until: float = 0.0


def _cache_ttl(default_max: int = 300) -> int:
    ttl = int(getattr(settings, "RECOMMENDATION_CACHE_TTL_SECONDS", 600) or 0)
    if ttl <= 0:
        return 0
    return min(ttl, default_max)


def _to_int(val: Any) -> Optional[int]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        n = int(s)
        return n if n >= 0 else None
    except (TypeError, ValueError):
        return None


def _primary_author_key(author_name: Any) -> str:
    return str(author_name or "").split(",")[0].strip().casefold()


def _author_surnames(author_name: Any) -> set[str]:
    """Last-token surnames across comma-separated author credits."""
    surnames: set[str] = set()
    for part in re.split(r"[,;/&]+", str(author_name or "")):
        words = [
            w
            for w in re.findall(r"\w+", part.casefold(), flags=re.UNICODE)
            if len(w) > 2
        ]
        if words:
            surnames.add(words[-1])
    return surnames


def _collapse_same_work_books(
    books: list[dict[str, Any]],
    *,
    exclude_work_keys: Optional[set[str]] = None,
    limit: int,
    seed_author: Optional[str] = None,
    max_seed_author: Optional[int] = None,
    max_per_author: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Keep first book per normalized work title; drop seed-work editions.

    ``max_seed_author`` caps rows sharing the seed book's primary author.
    ``max_per_author`` caps every author surname group (Similar: avoid diary floods).
    """
    blocked = {k for k in (exclude_work_keys or set()) if k}
    seen_works: set[str] = set(blocked)
    seed_primary = _primary_author_key(seed_author) if seed_author else ""
    seed_surnames = _author_surnames(seed_author) if seed_author else set()
    seed_author_count = 0
    seen_surnames: set[str] = set()
    result: list[dict[str, Any]] = []
    for book in books:
        raw_title = str(book.get("title") or "")
        key = normalize_work_title(raw_title)
        if key:
            if key in seen_works:
                continue
            # Omnibus / bundle titles that embed an excluded work ("A / B / C").
            if (" / " in raw_title or " | " in raw_title) and any(
                blocked_key and blocked_key in key for blocked_key in blocked
            ):
                continue
            seen_works.add(key)
        author_key = _primary_author_key(book.get("author_name"))
        surnames = _author_surnames(book.get("author_name"))
        if seed_primary and max_seed_author is not None:
            same_seed = author_key == seed_primary or bool(surnames & seed_surnames)
            if same_seed:
                if seed_author_count >= max_seed_author:
                    continue
                seed_author_count += 1
        if max_per_author is not None and surnames:
            if surnames & seen_surnames:
                continue
            # One slot per surname group.
            if max_per_author <= 1:
                seen_surnames |= surnames
        result.append(book)
        if len(result) >= limit:
            break
    return result


def _in_languages(book: dict[str, Any], languages: list[str]) -> bool:
    return normalize_language_code(book.get("language")) in languages


def _hydrate_ordered_ids(
    book_ids: list[int],
    exclude_ids: Optional[set[int]] = None,
    exclude_work_keys: Optional[set[str]] = None,
    limit: int = 24,
    seed_author: Optional[str] = None,
    max_seed_author: Optional[int] = None,
    max_per_author: Optional[int] = None,
    languages: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Fetch book rows for ordered numeric IDs, preserving order and formatting."""
    excluded = exclude_ids or set()
    ordered_unique: list[int] = []
    seen: set[int] = set()
    # Over-fetch IDs so work-title collapse can still fill ``limit``.
    fetch_cap = max(limit * 8, limit)
    for bid in book_ids:
        if bid is None or bid in excluded or bid in seen:
            continue
        seen.add(bid)
        ordered_unique.append(bid)
        if len(ordered_unique) >= fetch_cap:
            break

    if not ordered_unique:
        return []

    by_id = get_books_by_ids_cached(ordered_unique)

    ordered_books = [by_id[bid] for bid in ordered_unique if bid in by_id]
    if languages:
        ordered_books = [b for b in ordered_books if _in_languages(b, languages)]
    return _collapse_same_work_books(
        ordered_books,
        exclude_work_keys=exclude_work_keys,
        limit=limit,
        seed_author=seed_author,
        max_seed_author=max_seed_author,
        max_per_author=max_per_author,
    )


def _editions_in_languages(book_ids: list[int], languages: list[str]) -> dict[int, int]:
    """``{book_id: edition_id}`` for the works that exist in ``languages``, via the model.

    ``books.work_id`` has no index, so the model's work/language table answers this."""
    ids = list(dict.fromkeys(book_ids))[:200]
    if not ids or time.monotonic() < _ml_down_until:
        return {}
    db_type, conn = get_conn()
    try:
        rows = repo.get_id_map(conn, db_type, ids)
    finally:
        conn.close()
    response = ml_client.recommend_from_model(
        {
            "preferences": {"languages": languages},
            "candidates": [str(i) for i in ids],
            "limit": len(ids),
            "id_map": {str(r["id"]): str(r["goodreads_id"]) for r in rows if r.get("goodreads_id") is not None},
        }
    )
    if not response or not isinstance(response.get("books"), list):
        return {}
    editions: dict[int, int] = {}
    for item in response["books"]:
        source, edition = _to_int(item.get("id")), _to_int(item.get("edition_id"))
        if source is not None and edition is not None:
            editions[source] = edition
    return editions


def localize_books(books: list[dict[str, Any]], languages: Optional[list[str]]) -> list[dict[str, Any]]:
    """Swap books in other languages for the same work in ``languages``; drop those without one."""
    languages = normalize_language_list(languages)
    if not languages or not books:
        return books
    foreign = [int(b["id"]) for b in books if not _in_languages(b, languages)]
    editions = _editions_in_languages(foreign, languages) if foreign else {}
    replacements = get_books_by_ids_cached(list(editions.values())) if editions else {}
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for book in books:
        if not _in_languages(book, languages):
            swapped = replacements.get(editions.get(int(book["id"])))
            if swapped is None or not _in_languages(swapped, languages):
                continue
            book = {**book, **swapped}  # keeps ranking extras such as score/reason
        if str(book.get("id")) not in seen:
            seen.add(str(book.get("id")))
            result.append(book)
    return _collapse_same_work_books(result, limit=len(result))


def _ml_candidates(
    seed_book_ids: list[int],
    user_id: Optional[str] = None,
    genres: Optional[list[str]] = None,
    limit: int = 24,
    languages: Optional[list[str]] = None,
) -> list[int]:
    """Query ML recommender service (:8001) and return web book IDs, or [] if down.

    With ``languages`` the model keeps only works available in them and names the
    matching edition, which is returned instead of the work's default edition."""
    global _ml_down_until
    if time.monotonic() < _ml_down_until:
        return []
    if not seed_book_ids and not genres:
        return []

    ml_cache_key = None
    if len(seed_book_ids) == 1 and not genres and not user_id:
        ml_cache_key = f"ml:cands:{seed_book_ids[0]}:{limit}"
        if languages:
            ml_cache_key += ":" + ",".join(languages)
        cached_ml = cache_get_json(ml_cache_key)
        if isinstance(cached_ml, list):
            return cached_ml[:limit]

    id_map: dict[str, str] = {}
    if seed_book_ids:
        db_type, conn = get_conn()
        try:
            rows = repo.get_id_map(conn, db_type, seed_book_ids[:20])
        finally:
            conn.close()
        for row in rows:
            if row.get("id") is not None and row.get("goodreads_id") is not None:
                id_map[str(row["id"])] = str(row["goodreads_id"])

    payload = {
        "userId": user_id,
        "preferences": {
            "genres": genres or [],
            "favorite_books": [str(b) for b in seed_book_ids[:5]],
            "languages": languages or [],
        },
        "history": [{"book_id": str(b), "status": "read"} for b in seed_book_ids[:10]],
        "ratings": [],
        "feedback": {"liked": [], "disliked": [], "hidden": []},
        "candidates": [],
        "limit": max(1, min(limit, 48)),
        "id_map": id_map,
    }
    response = ml_client.recommend_from_model(payload)
    if not response or not isinstance(response.get("books"), list):
        _ml_down_until = time.monotonic() + 30.0
        return []

    namespace = str(response.get("id_namespace") or "book_id_csv")
    raw_ids: list[int] = []
    for item in response["books"]:
        if isinstance(item, dict):
            edition = item.get("edition_id") if languages and namespace != "web" else None
            parsed = _to_int(edition or item.get("id"))
            if parsed is not None:
                raw_ids.append(parsed)
    if not raw_ids:
        return []

    if namespace == "web":
        resolved = raw_ids[:limit]
    else:
        db_type, conn = get_conn()
        try:
            gid_to_id = repo.get_ids_by_goodreads_ids(conn, db_type, raw_ids[:100])
        finally:
            conn.close()
        resolved = []
        for gid in raw_ids:
            wid = gid_to_id.get(gid)
            if wid is not None:
                resolved.append(wid)
    if ml_cache_key and resolved:
        ttl = _cache_ttl(300)
        if ttl > 0:
            cache_set_json(ml_cache_key, resolved[:limit], ttl)
    return resolved[:limit]


def _catalog_similar_ids(target: dict[str, Any], limit: int = 24) -> list[int]:
    target_id = _to_int(target.get("id"))
    if target_id is None:
        return []
    gid = _to_int(target.get("goodreads_id"))
    existing_tags = [str(t).strip() for t in (target.get("tags") or []) if str(t).strip()]
    db_type, conn = get_conn()
    try:
        tags = existing_tags or repo.get_target_book_categories(conn, db_type, gid if gid is not None else target_id)
        norm_tags = list(dict.fromkeys(t.strip().lower().replace(" ", "-").replace("_", "-") for t in tags if t and t.strip()))
        rows = repo.get_similar_books(
            conn=conn,
            db_type=db_type,
            target_id=target_id,
            author_name=str(target.get("author_name") or ""),
            language=str(target.get("language") or "en"),
            book_tag_terms=norm_tags,
            preferred_tag_terms=[],
            normalized_tags=norm_tags,
            limit=max(1, min(limit, 100)),
            target_title=str(target.get("title") or ""),
        )
        return [int(r["id"]) for r in rows if r.get("id") is not None]
    finally:
        conn.close()


def _get_target_book(book_id: int) -> Optional[dict[str, Any]]:
    return get_book_by_id_cached(book_id)


def record_book_view(
    db: Session,
    user_id: Optional[str],
    session_id: Optional[str],
    book_id: str | int,
) -> dict[str, Any]:
    """Record or increment a book view for a logged-in user or guest session."""
    if book_id is None:
        return {"ok": False, "tracked": False, "view_count": 0}
    book_id_str = str(book_id).strip()
    if not book_id_str:
        return {"ok": False, "tracked": False, "view_count": 0}

    uid = user_id.strip() if isinstance(user_id, str) and user_id.strip() else None
    sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
    if not uid and not sid:
        return {"ok": True, "tracked": False, "view_count": 0}

    now = datetime.now(timezone.utc)
    existing: Optional[BrowsingHistory] = None
    if uid:
        existing = (
            db.query(BrowsingHistory)
            .filter(BrowsingHistory.user_id == uid, BrowsingHistory.book_id == book_id_str)
            .first()
        )
    if existing is None and sid:
        existing = (
            db.query(BrowsingHistory)
            .filter(BrowsingHistory.session_id == sid, BrowsingHistory.book_id == book_id_str)
            .first()
        )

    if existing is not None:
        existing.view_count = int(existing.view_count or 0) + 1
        existing.last_viewed_at = now
        if uid and not existing.user_id:
            existing.user_id = uid
        if sid and not existing.session_id:
            existing.session_id = sid
        row = existing
    else:
        row = BrowsingHistory(
            user_id=uid,
            session_id=sid,
            book_id=book_id_str,
            view_count=1,
            last_viewed_at=now,
        )
        db.add(row)

    db.commit()
    db.refresh(row)

    # No cache delete here: browsing recommendations are SWR-cached with
    # a short hard TTL, so a new view shows up within that window without
    # paying a SCAN + delete on every single page view.
    return {"ok": True, "tracked": True, "view_count": int(row.view_count)}


def _compute_browsing_recommendations(
    db: Session,
    uid: Optional[str],
    sid: Optional[str],
    safe_limit: int,
    languages: Optional[list[str]] = None,
) -> dict[str, Any]:
    query = db.query(BrowsingHistory)
    if uid and sid:
        query = query.filter(or_(BrowsingHistory.user_id == uid, BrowsingHistory.session_id == sid))
    elif uid:
        query = query.filter(BrowsingHistory.user_id == uid)
    else:
        query = query.filter(BrowsingHistory.session_id == sid)

    history_rows = (
        query.order_by(desc(BrowsingHistory.last_viewed_at), desc(BrowsingHistory.id))
        .limit(safe_limit * 2)
        .all()
    )

    viewed_ids: list[int] = []
    seen_viewed: set[int] = set()
    for hr in history_rows:
        bid = _to_int(hr.book_id)
        if bid is not None and bid not in seen_viewed:
            seen_viewed.add(bid)
            viewed_ids.append(bid)
            if len(viewed_ids) >= safe_limit:
                break

    if not viewed_ids:
        return {"keep_browsing": [], "inspired_by_history": []}

    keep_browsing = _hydrate_ordered_ids(viewed_ids, limit=safe_limit)

    inspired_candidates: list[int] = []
    inspired_candidates.extend(
        _ml_candidates(
            viewed_ids[:5],
            user_id=uid,
            limit=min(48, safe_limit * 2) if languages else safe_limit,
            languages=languages,
        )
    )

    if len(inspired_candidates) < safe_limit and keep_browsing:
        inspired_candidates.extend(_catalog_similar_ids(keep_browsing[0], limit=safe_limit * 2))

    inspired_by_history = _hydrate_ordered_ids(
        inspired_candidates,
        exclude_ids=seen_viewed,
        limit=len(inspired_candidates) if languages else safe_limit,
    )
    if languages:
        inspired_by_history = [
            b
            for b in localize_books(inspired_by_history, languages)
            if _to_int(b.get("id")) not in seen_viewed
        ][:safe_limit]

    return {
        "keep_browsing": keep_browsing,
        "inspired_by_history": inspired_by_history,
    }


def _fresh_browsing_recommendations(
    uid: Optional[str], sid: Optional[str], safe_limit: int, languages: list[str]
) -> dict[str, Any]:
    from app.db.session import SessionLocal

    fresh_db = SessionLocal()
    try:
        return _compute_browsing_recommendations(fresh_db, uid, sid, safe_limit, languages)
    finally:
        fresh_db.close()


def get_browsing_recommendations(
    db: Session,
    user_id: Optional[str],
    session_id: Optional[str],
    limit: int = 12,
    languages: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Return keep_browsing and inspired_by_history books for user/session.

    ``languages`` applies to the recommendations, not to the history itself."""
    languages = normalize_language_list(languages)
    safe_limit = max(1, min(int(limit), 50))
    uid = user_id.strip() if isinstance(user_id, str) and user_id.strip() else None
    sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
    if not uid and not sid:
        return {"keep_browsing": [], "inspired_by_history": []}

    cache_key = (
        f"amazon:browsing:u:{uid}:{safe_limit}"
        if uid
        else f"amazon:browsing:s:{sid}:{safe_limit}"
    )
    if languages:
        cache_key += ":" + ",".join(languages)
    hard_ttl = _cache_ttl(180)
    if hard_ttl <= 0:
        return _compute_browsing_recommendations(db, uid, sid, safe_limit, languages)
    payload, _state = swr_or_compute(
        cache_key,
        lambda: _compute_browsing_recommendations(db, uid, sid, safe_limit, languages),
        soft_seconds=min(settings.AMAZON_SWR_SOFT_SECONDS, max(1, hard_ttl // 2)),
        hard_ttl=hard_ttl,
        is_valid=lambda p: isinstance(p, dict)
        and bool(p.get("keep_browsing") or p.get("inspired_by_history")),
        background_compute=lambda: _fresh_browsing_recommendations(uid, sid, safe_limit, languages),
    )
    return payload


def _default_also_bought_filter(target: Optional[dict[str, Any]]) -> str:
    """First tab to show: the most specific relation the book actually has."""
    if target and target.get("series_name"):
        return "series"
    author = str((target or {}).get("author_name") or "").strip()
    if author and author != "Unknown Author":
        return "author"
    return "categories"


def _build_also_bought_filters(target: Optional[dict[str, Any]]) -> list[dict[str, str]]:
    # Series / Author / Categories only. The "Categories" tab already covers the
    # book's genre, so per-genre tabs (fantasy, young-adult, ...) would repeat it.
    return list(AVAILABLE_ALSO_BOUGHT_FILTERS)


def get_customers_also_bought_or_read(
    db: Session,
    book_id: int,
    filter_key: str = "",
    limit: int = 24,
    _target: Optional[dict[str, Any]] = None,
    _ml_ids: Optional[list[int]] = None,
    languages: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Return customers_also_bought section filtered by series|author|categories|category:<name>."""
    safe_limit = max(1, min(int(limit), 100))
    raw_filter = (filter_key or "").strip()
    is_cat_prefix = raw_filter.lower().startswith("category:") and len(raw_filter) > len("category:")
    if is_cat_prefix:
        cat_name = raw_filter.split(":", 1)[1].strip()
        norm_filter = f"category:{cat_name}"
    else:
        norm_filter = raw_filter.lower()
        if norm_filter not in _VALID_ALSO_BOUGHT_FILTERS:
            norm_filter = ""  # resolved from the target below

    target = _target if _target is not None else _get_target_book(book_id)
    if not norm_filter:
        norm_filter = _default_also_bought_filter(target)

    cache_key = f"amazon:also_bought:v3:{book_id}:{norm_filter}:{safe_limit}"
    languages = normalize_language_list(languages)
    if languages:
        cache_key += ":" + ",".join(languages)
    cached = cache_get_json(cache_key)
    if isinstance(cached, dict) and "books" in cached and "available_filters" in cached:
        return cached

    available_filters = _build_also_bought_filters(target)
    if not target:
        return {
            "filter": norm_filter,
            "available_filters": available_filters,
            "books": [],
        }

    seed_work_key = normalize_work_title(target.get("title"))
    exclude_works = {seed_work_key} if seed_work_key else set()
    seed_author = str(target.get("author_name") or "").strip() or None
    # Pull extra rows before work-collapse so the carousel still fills.
    fetch_limit = min(100, max(safe_limit * 6, safe_limit + 5))
    # Keep spares when a language filter may drop some of them.
    pool_limit = fetch_limit if languages else safe_limit

    books: list[dict[str, Any]] = []
    if is_cat_prefix:
        db_type, conn = get_conn()
        try:
            _, rows = repo.get_books_paginated(
                conn,
                db_type,
                limit=fetch_limit,
                offset=0,
                category=[cat_name],
                sort="bestsellers",
            )
        finally:
            conn.close()
        books = _collapse_same_work_books(
            [format_book(r) for r in rows if _to_int(r.get("id")) != book_id],
            exclude_work_keys=exclude_works,
            limit=pool_limit,
        )
    elif norm_filter == "author":
        author_name = str(target.get("author_name") or "").strip()
        if author_name and author_name != "Unknown Author":
            primary_author = author_name.split(",")[0].strip()
            db_type, conn = get_conn()
            try:
                _, rows = repo.get_books_paginated(
                    conn,
                    db_type,
                    limit=fetch_limit,
                    offset=0,
                    author=primary_author,
                    sort="bestsellers",
                )
            finally:
                conn.close()
            books = _collapse_same_work_books(
                [format_book(r) for r in rows if _to_int(r.get("id")) != book_id],
                exclude_work_keys=exclude_works,
                limit=pool_limit,
            )
    elif norm_filter == "series":
        series_name = target.get("series_name")
        if series_name:
            db_type, conn = get_conn()
            try:
                _, rows = repo.get_books_paginated(
                    conn,
                    db_type,
                    limit=fetch_limit,
                    offset=0,
                    q=str(series_name),
                    sort="published_year",
                )
            except Exception:
                # Free-text series lookup can hit the DB read timeout on the full
                # catalog; degrade to catalog-similar candidates below.
                rows = []
            finally:
                conn.close()
            books = _collapse_same_work_books(
                [format_book(r) for r in rows if _to_int(r.get("id")) != book_id],
                exclude_work_keys=exclude_works,
                limit=pool_limit,
            )
        if not books:
            candidate_ids = _catalog_similar_ids(target, limit=fetch_limit)
            books = _hydrate_ordered_ids(
                candidate_ids,
                exclude_ids={book_id},
                exclude_work_keys=exclude_works,
                limit=pool_limit,
                seed_author=seed_author,
                max_seed_author=1,
                max_per_author=1,
            )
    elif norm_filter == "categories":
        # Books sharing the most of THIS book's categories (all of them, not just the
        # first), ranked by number of shared categories, then rating. A single-genre
        # bestseller query on a broad genre such as "fiction" times out on the full catalog.
        books = _hydrate_ordered_ids(
            _catalog_similar_ids(target, limit=fetch_limit),
            exclude_ids={book_id},
            exclude_work_keys=exclude_works,
            limit=pool_limit,
            seed_author=seed_author,
            max_seed_author=1,
            max_per_author=1,
        )
    if languages:
        books = _collapse_same_work_books(
            [b for b in localize_books(books, languages) if _to_int(b.get("id")) != book_id],
            exclude_work_keys=exclude_works,
            limit=safe_limit,
        )
    payload = {
        "filter": norm_filter,
        "available_filters": available_filters,
        "books": books[:safe_limit],
    }
    ttl = _cache_ttl(300)
    if ttl > 0:
        cache_set_json(cache_key, payload, ttl)
    return payload


def get_related_products(
    db: Session,
    book_id: int,
    exclude_ids: Optional[Iterable[int | str]] = None,
    limit: int = 24,
    _target: Optional[dict[str, Any]] = None,
    _ml_ids: Optional[list[int]] = None,
    languages: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Return broader related products excluding target book_id and exclude_ids.

    ``languages`` restricts every source (model, catalog, trending) to those languages."""
    safe_limit = max(1, min(int(limit), 100))
    excluded: set[int] = {book_id}
    if exclude_ids is not None:
        for raw in exclude_ids:
            parsed = _to_int(raw)
            if parsed is not None:
                excluded.add(parsed)

    excl_key = hashlib.md5(
        ",".join(str(x) for x in sorted(excluded)).encode("utf-8")
    ).hexdigest()[:12]
    languages = normalize_language_list(languages)
    cache_key = f"amazon:related:{book_id}:{safe_limit}:{excl_key}"
    if languages:
        cache_key += ":" + ",".join(languages)
    cached = cache_get_json(cache_key)
    if isinstance(cached, list):
        return cached

    target = _target if _target is not None else _get_target_book(book_id)
    if not target:
        return []

    candidate_ids: list[int] = []
    need = safe_limit + len(excluded)
    if languages:
        # The shared ``_ml_ids`` were computed without a language filter.
        candidate_ids.extend(_ml_candidates([book_id], limit=48, languages=languages))
    elif _ml_ids is not None:
        candidate_ids.extend(_ml_ids[:need])
    else:
        candidate_ids.extend(_ml_candidates([book_id], limit=need))
    used_catalog = len([c for c in candidate_ids if c not in excluded]) < safe_limit
    if used_catalog:
        candidate_ids.extend(_catalog_similar_ids(target, limit=need))

    books = _hydrate_ordered_ids(
        candidate_ids, exclude_ids=excluded, limit=safe_limit, languages=languages
    )
    if languages and not used_catalog and len(books) < safe_limit:
        candidate_ids.extend(_catalog_similar_ids(target, limit=need))
        books = _hydrate_ordered_ids(
            candidate_ids, exclude_ids=excluded, limit=safe_limit, languages=languages
        )
    if len(books) < safe_limit:
        already = excluded | {_to_int(b.get("id")) for b in books if b.get("id") is not None}
        db_type, conn = get_conn()
        try:
            trending = repo.get_trending_books(conn, db_type, 100)
        finally:
            conn.close()
        for row in trending:
            rid = _to_int(row.get("id"))
            if rid is not None and rid not in already:
                if languages and not _in_languages(row, languages):
                    continue
                already.add(rid)
                books.append(format_book(row))
                if len(books) >= safe_limit:
                    break

    ttl = _cache_ttl(300)
    if ttl > 0:
        cache_set_json(cache_key, books, ttl)
    return books[:safe_limit]
