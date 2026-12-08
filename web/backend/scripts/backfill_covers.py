"""Backfill effective cover URLs for books with dead/missing covers.

Modes:
  popular: scan most-rated books (indexed ratings_count order, pages of 100).
  full:    scan the whole catalog by book_id cursor (PK range scans, no
           filesort). Safe to run in chunks via --start-after.

Only missing/nophoto/Open-Library primaries are resolved over the network.
Canonical ``images.gr-assets.com`` and already-persisted fallback CDNs are
treated as healthy and skipped without any request, so a full sweep is
mostly DB-local work. Fallback URLs are verified to load as images before
any UPDATE; UPDATEs are guarded by the old value (``WHERE ... image_url =
:old``) so a concurrent write can never be clobbered, and only image_url
is touched (never title/ISBN/rating, never deletes).

Examples (inside the backend container; needs DB + Redis env):
  # Recommended feasible pass: only faulty books among the most-rated
  # (healthy gr-assets skipped without network; minutes-to-hours, not days):
  docker compose exec -T -e PYTHONPATH=/app backend python scripts/backfill_covers.py --mode popular --limit 10000 --dry-run
  docker compose exec -T -e PYTHONPATH=/app backend python scripts/backfill_covers.py --mode popular --limit 10000
  # Read-only audit of the whole catalog (no network, no writes):
  docker compose exec -T -e PYTHONPATH=/app backend python scripts/backfill_covers.py --mode full --audit
  # Full-catalog sweep is resumable but takes weeks (460k suspects x ~4s);
  # run it detached only if completeness matters more than time:
  docker compose exec -T -e PYTHONPATH=/app backend python scripts/backfill_covers.py --mode full --dry-run --limit 20
  docker compose exec -T -e PYTHONPATH=/app backend python scripts/backfill_covers.py --mode full --limit 5000 --start-after 100000

After a real run, stale ``book:detail:{id}`` entries from before the run
still hold old URLs. Flush them once (they re-warm on next detail view):
  docker compose exec -T backend python -c "from app.core.redis_client import cache_delete_prefix; print(cache_delete_prefix('book:detail:'))"
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import settings
from app.core.database import get_conn
from app.core.redis_client import cache_delete
from app.services.cover_fallback import (
    check_image,
    is_placeholder_cover,
    normalize_gr_assets,
    normalize_isbn,
    resolve_cover,
    resolve_google_by_title,
    resolve_goodreads,
)
import app.repositories.book_repo as repo

logging.basicConfig(level=logging.INFO, format="%(asctime)s [backfill] %(levelname)s %(message)s")
logger = logging.getLogger("brs.backfill")

_PAGE_SIZE = 100
_AUDIT_PAGE_SIZE = 5000


def _is_full_schema(cur: Any, db_type: str) -> bool:
    if db_type == "mysql":
        cur.execute("SHOW COLUMNS FROM `books` LIKE 'book_id'")
        return cur.fetchone() is not None
    cur.execute("PRAGMA table_info(books)")
    cols = {str(r["name"] if isinstance(r, dict) else r[1]).lower() for r in cur.fetchall()}
    return "book_id" in cols


def _host(url: str | None) -> str:
    if not url:
        return ""
    try:
        return (urlparse(str(url)).hostname or "").lower()
    except Exception:
        return ""


def needs_resolve(primary: str | None) -> bool:
    """True when a bulk pass should attempt an external resolve.

    Canonical gr-assets and already-persisted fallback CDNs are left alone
    (their health rate is very high; re-checking 1.3M URLs over the network
    is infeasible and only adds risk). Everything missing, nophoto,
    Open-Library-hosted, or unknown is a suspect.
    """
    if is_placeholder_cover(primary):
        return True
    h = _host(primary)
    if h == "covers.openlibrary.org":
        return True
    if h in ("images.gr-assets.com", "s.gr-assets.com"):
        return False
    if h in ("m.media-amazon.com", "images-na.ssl-images-amazon.com", "books.google.com", "lh3.googleusercontent.com"):
        return False
    return True


def bucket(primary: str | None) -> str:
    if not primary or not str(primary).strip():
        return "null_empty"
    if "nophoto" in str(primary).lower():
        return "nophoto"
    h = _host(primary)
    if h == "covers.openlibrary.org":
        return "ol_covers"
    if h == "images.gr-assets.com":
        return "gr_assets_images"
    if h == "s.gr-assets.com":
        return "gr_assets_s"
    if h in ("m.media-amazon.com", "images-na.ssl-images-amazon.com"):
        return "amazon_cdn"
    if h in ("books.google.com", "lh3.googleusercontent.com"):
        return "google_cdn"
    return "other"


def _fetch_popular_page(conn: Any, db_type: str, is_full: bool, min_ratings: int, offset: int) -> list[dict]:
    id_col, img_col = ("book_id", "image_url") if is_full else ("id", "cover_url")
    # Order must follow idx_books_ratings_avg column order exactly, otherwise
    # MySQL filesorts 1.3M rows and exceeds the 5s cloud read_timeout.
    order = (
        "ratings_count DESC, average_rating DESC, book_id ASC"
        if is_full
        else "ratings_count DESC, rating DESC, id ASC"
    )
    force = " FORCE INDEX (idx_books_ratings_avg)" if (db_type == "mysql" and is_full) else ""
    where = ""
    params: list[Any] = []
    if min_ratings > 0:
        where = " WHERE ratings_count >= %s"
        params.append(min_ratings)
    sql = (
        f"SELECT {id_col} AS book_id, {img_col} AS image_url, isbn, isbn13, ratings_count "
        f"FROM books{force}{where} ORDER BY {order} LIMIT %s OFFSET %s"
    )
    cur = conn.cursor()
    try:
        cur.execute(sql, [*params, _PAGE_SIZE, offset])
        rows = cur.fetchall()
        return [dict(r) if not isinstance(r, dict) else r for r in rows]
    finally:
        cur.close()


def _fetch_full_page(conn: Any, is_full: bool, start_after: int, batch: int) -> list[dict]:
    # PK range scan: no filesort, each page stays well under 5s.
    sql = (
        "SELECT book_id, image_url, isbn, isbn13 FROM books "
        "WHERE book_id > %s ORDER BY book_id ASC LIMIT %s"
        if is_full
        else "SELECT id AS book_id, cover_url AS image_url, isbn, isbn13 FROM books WHERE id > %s ORDER BY id ASC LIMIT %s"
    )
    cur = conn.cursor()
    try:
        cur.execute(sql, [start_after, batch])
        rows = cur.fetchall()
        return [dict(r) if not isinstance(r, dict) else r for r in rows]
    finally:
        cur.close()


def _update_cover(conn: Any, is_full: bool, book_id: int, old_url: Any, url: str) -> int:
    """Update only image_url, and only if the stored value is still old_url."""
    id_col, img_col = ("book_id", "image_url") if is_full else ("id", "cover_url")
    cur = conn.cursor()
    try:
        cur.execute(
            f"UPDATE books SET {img_col} = %s WHERE {id_col} = %s AND {img_col} <=> %s",
            [url, book_id, old_url],
        )
        return int(cur.rowcount or 0)
    finally:
        cur.close()


_SKIPPED = object()


def _resolve_for_row(conn: Any, db_type: str, bid: int, row: dict, primary: str | None):
    """Resolve the effective cover for one suspect row.

    ISBN-less books used to be skipped outright: every ISBN-based resolver
    needs an ISBN, so the only hot-linkable source left is Google Books
    title search (requires ``GOOGLE_BOOKS_API_KEY``). Returns a verified
    image URL, ``None`` (miss), or ``_SKIPPED`` (nothing can be tried).
    """
    if not normalize_isbn(row.get("isbn13")) and not normalize_isbn(row.get("isbn")):
        if not (settings.GOOGLE_BOOKS_API_KEY or "").strip():
            return _SKIPPED
        hydrated = repo.get_book_by_id(conn, db_type, bid) or {}
        title = hydrated.get("title")
        if not title:
            return _SKIPPED
        return resolve_google_by_title(
            title,
            hydrated.get("author_name"),
            hydrated.get("language"),
        )
    # Bulk fast path: Open Library times out from VN, so try Goodreads
    # first and only fall back to full resolve_cover (Open Library -> ...
    # -> Google) when it misses. This avoids ~6s of dead-host timeouts
    # per suspect book.
    effective = resolve_goodreads(row.get("isbn13"), row.get("isbn"))
    if effective is None:
        effective = resolve_cover(
            bid, isbn13=row.get("isbn13"), isbn=row.get("isbn"), primary_url=primary
        )
    return effective


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Backfill effective book cover URLs.")
    p.add_argument("--mode", choices=["popular", "full"], default="popular")
    p.add_argument("--limit", type=int, default=500, help="Max books to scan (0 = until end for --audit)")
    p.add_argument("--offset", type=int, default=0, help="Start offset in the popular ratings order")
    p.add_argument("--start-after", type=int, default=-1, help="Full mode: start after this book_id (resume cursor; -1 includes book_id 0)")
    p.add_argument("--min-ratings", type=int, default=0, help="Popular mode: only books with at least this ratings_count")
    p.add_argument("--delay", type=float, default=0.5, help="Delay in seconds between network resolves")
    p.add_argument("--only-nophoto", action="store_true", help="Only replace null/nophoto placeholder covers (skip slow-but-working hosts)")
    p.add_argument("--dry-run", action="store_true", help="Resolve/report only; do not update DB or Redis")
    p.add_argument("--audit", action="store_true", help="Read-only pattern counts (no network, no writes); implies dry-run")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    dry_run = bool(args.dry_run or args.audit)
    limit = max(1, int(args.limit)) if int(args.limit) > 0 else None
    conn_db_type, conn = get_conn()
    stats = {"scanned": 0, "updated": 0, "unchanged": 0, "missed": 0, "skipped_no_isbn": 0, "guarded": 0}
    buckets: dict[str, int] = {}
    try:
        cur = conn.cursor()
        is_full = _is_full_schema(cur, conn_db_type)
        cur.close()
        logger.info(
            "Starting cover backfill: db=%s full=%s mode=%s limit=%s start_after=%d audit=%s dry_run=%s",
            conn_db_type, is_full, args.mode, limit, args.start_after, args.audit, dry_run,
        )
        if args.mode == "full":
            cursor = max(0, int(args.start_after))
            while limit is None or stats["scanned"] < limit:
                batch = _AUDIT_PAGE_SIZE if args.audit else _PAGE_SIZE
                page = _fetch_full_page(conn, is_full, cursor, batch)
                if not page:
                    break
                for row in page:
                    if limit is not None and stats["scanned"] >= limit:
                        break
                    bid = int(row["book_id"])
                    cursor = bid
                    primary = row.get("image_url")
                    if args.audit:
                        buckets[bucket(primary)] = buckets.get(bucket(primary), 0) + 1
                        stats["scanned"] += 1
                        continue
                    if not needs_resolve(primary):
                        stats["scanned"] += 1
                        stats["unchanged"] += 1
                        continue
                    if args.only_nophoto and not is_placeholder_cover(primary):
                        stats["scanned"] += 1
                        stats["unchanged"] += 1
                        continue
                    effective = _resolve_for_row(conn, conn_db_type, bid, row, primary)
                    if effective is _SKIPPED:
                        stats["scanned"] += 1
                        stats["skipped_no_isbn"] += 1
                        continue
                    stats["scanned"] += 1
                    if effective is None or effective == normalize_gr_assets(primary):
                        stats["missed" if effective is None else "unchanged"] += 1
                        continue
                    # Persist only what we have verified loads as an image.
                    if not check_image(effective):
                        stats["missed"] += 1
                        continue
                    if dry_run:
                        stats["updated"] += 1
                        logger.info("would-update book %s: %r -> %r", bid, str(primary)[:90], effective[:120])
                    else:
                        changed = _update_cover(conn, is_full, bid, primary, effective)
                        if changed:
                            stats["updated"] += 1
                            cache_delete(f"book:detail:{bid}")
                            logger.info("book %s: %r -> %r", bid, str(primary)[:90], effective[:120])
                        else:
                            stats["guarded"] += 1
                    if args.delay > 0:
                        time.sleep(args.delay)
                if len(page) < batch:
                    break
            if args.audit:
                logger.info("Audit buckets: %s", json.dumps(buckets, sort_keys=True))
                print(json.dumps({"scanned": stats["scanned"], "buckets": buckets}, ensure_ascii=False))
                return 0
        else:
            offset = max(0, int(args.offset))
            while limit is None or stats["scanned"] < limit:
                page = _fetch_popular_page(conn, conn_db_type, is_full, args.min_ratings, offset)
                if not page:
                    break
                for row in page:
                    if limit is not None and stats["scanned"] >= limit:
                        break
                    bid = int(row["book_id"])
                    primary = row.get("image_url")
                    if not needs_resolve(primary):
                        stats["scanned"] += 1
                        stats["unchanged"] += 1
                        continue
                    if args.only_nophoto and not is_placeholder_cover(primary):
                        stats["scanned"] += 1
                        stats["unchanged"] += 1
                        continue
                    effective = _resolve_for_row(conn, conn_db_type, bid, row, primary)
                    if effective is _SKIPPED:
                        stats["scanned"] += 1
                        stats["skipped_no_isbn"] += 1
                        continue
                    stats["scanned"] += 1
                    if effective is None or effective == normalize_gr_assets(primary):
                        stats["missed" if effective is None else "unchanged"] += 1
                        continue
                    if not check_image(effective):
                        stats["missed"] += 1
                        continue
                    if dry_run:
                        stats["updated"] += 1
                        logger.info("would-update book %s: %r -> %r", bid, str(primary)[:90], effective[:120])
                    else:
                        changed = _update_cover(conn, is_full, bid, primary, effective)
                        if changed:
                            stats["updated"] += 1
                            cache_delete(f"book:detail:{bid}")
                            logger.info("book %s: %r -> %r", bid, str(primary)[:90], effective[:120])
                        else:
                            stats["guarded"] += 1
                    if args.delay > 0:
                        time.sleep(args.delay)
                offset += _PAGE_SIZE
                if len(page) < _PAGE_SIZE:
                    break
    finally:
        conn.close()
    logger.info(
        "Done: scanned=%d updated=%d unchanged=%d missed=%d skipped_no_isbn=%d guarded=%d dry_run=%s",
        stats["scanned"], stats["updated"], stats["unchanged"], stats["missed"],
        stats["skipped_no_isbn"], stats["guarded"], dry_run,
    )
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())