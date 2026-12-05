"""Non-blocking Redis cache pre-warmer for popular books.

Fetches top popular books (paginated in chunks <= 100) and warms:
  - GET /api/books/{id}
  - GET /api/books/{id}/similar?limit=8
  - GET /api/books/{id}/amazon-recs?also_bought_filter=similar&limit=24

Example (inside backend container, detached):
  docker compose exec -d backend python scripts/prewarm_cache.py --limit 300 --concurrency 1
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [prewarm] %(levelname)s %(message)s",
)
logger = logging.getLogger("brs.prewarm")


def _http_get(url: str, timeout: float) -> tuple[int, str, bytes]:
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "brs-prewarm/1.0"})
    with urlopen(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200))
        x_cache = str(resp.headers.get("X-Cache", "UNKNOWN")).upper()
        body = resp.read()
        return status, x_cache, body


def fetch_popular_book_ids(base_url: str, limit: int, timeout: float) -> list[int]:
    """Fetch top `limit` book IDs ordered by ratings_count DESC in pages of <= 100."""
    ids: list[int] = []
    seen: set[int] = set()
    page = 1
    page_size = min(100, max(1, limit))

    while len(ids) < limit:
        params = urlencode({"page": page, "limit": page_size, "sort": "ratings_count"})
        url = f"{base_url}/api/books?{params}"
        status, _, body = _http_get(url, timeout=timeout)
        if status != 200:
            raise RuntimeError(f"Failed to list popular books: HTTP {status}")
        payload: dict[str, Any] = json.loads(body.decode("utf-8"))
        rows = payload.get("data") or []
        if not rows:
            break
        for row in rows:
            raw_id = row.get("id")
            if raw_id is None:
                continue
            bid = int(raw_id)
            if bid not in seen:
                seen.add(bid)
                ids.append(bid)
                if len(ids) >= limit:
                    break
        total_pages = int(payload.get("pages") or 1)
        if page >= total_pages:
            break
        page += 1

    return ids


def warm_book(
    base_url: str,
    book_id: int,
    timeout: float,
    delay: float,
    include_amazon: bool,
    include_similar: bool,
) -> dict[str, Any]:
    endpoints = [f"{base_url}/api/books/{book_id}"]
    if include_similar:
        endpoints.append(f"{base_url}/api/books/{book_id}/similar?limit=8")
    if include_amazon:
        endpoints.append(
            f"{base_url}/api/books/{book_id}/amazon-recs?also_bought_filter=similar&limit=24"
        )

    counts = {"HIT": 0, "STALE": 0, "MISS": 0, "OTHER": 0, "errors": 0}
    for url in endpoints:
        try:
            status, x_cache, _ = _http_get(url, timeout=timeout)
            if status >= 400:
                counts["errors"] += 1
            elif x_cache in ("HIT", "STALE", "MISS"):
                counts[x_cache] += 1
            else:
                counts["OTHER"] += 1
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            counts["errors"] += 1
            logger.warning("Failed warming %s: %s", url, exc)
    if delay > 0:
        time.sleep(delay)
    return counts


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Pre-warm Redis caches for top popular books.")
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="Backend API base URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=300,
        help="Number of top popular books to pre-warm (default: 300)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Max concurrent worker threads (default: 1, keep low to protect Aiven MySQL)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Delay in seconds after each book per worker (default: 0.2)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Per-request HTTP timeout in seconds (default: 30.0)",
    )
    parser.add_argument(
        "--skip-amazon",
        action="store_true",
        help="Skip /amazon-recs warming (only warm detail + similar)",
    )
    parser.add_argument(
        "--skip-similar",
        action="store_true",
        help="Skip /similar warming",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    base_url = args.base_url.rstrip("/")
    limit = max(1, args.limit)
    concurrency = max(1, min(args.concurrency, 8))

    started = time.monotonic()
    logger.info(
        "Starting cache pre-warm: base_url=%s limit=%d concurrency=%d",
        base_url,
        limit,
        concurrency,
    )

    try:
        book_ids = fetch_popular_book_ids(base_url, limit=limit, timeout=args.timeout)
    except Exception as exc:
        logger.error("Could not fetch popular book IDs: %s", exc)
        return 1

    if not book_ids:
        logger.warning("No books returned from catalog; nothing to warm.")
        return 0

    logger.info("Fetched %d popular book IDs; warming endpoints...", len(book_ids))
    totals = {"HIT": 0, "STALE": 0, "MISS": 0, "OTHER": 0, "errors": 0}
    completed = 0

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [
            pool.submit(
                warm_book,
                base_url,
                bid,
                args.timeout,
                args.delay,
                not args.skip_amazon,
                not args.skip_similar,
            )
            for bid in book_ids
        ]
        for fut in as_completed(futures):
            res = fut.result()
            for k, v in res.items():
                totals[k] += v
            completed += 1
            if completed % 25 == 0 or completed == len(book_ids):
                elapsed = time.monotonic() - started
                logger.info(
                    "Progress %d/%d (%.1fs): HIT=%d STALE=%d MISS=%d errors=%d",
                    completed,
                    len(book_ids),
                    elapsed,
                    totals["HIT"],
                    totals["STALE"],
                    totals["MISS"],
                    totals["errors"],
                )

    elapsed = time.monotonic() - started
    logger.info(
        "Pre-warm finished in %.1fs: books=%d HIT=%d STALE=%d MISS=%d errors=%d",
        elapsed,
        len(book_ids),
        totals["HIT"],
        totals["STALE"],
        totals["MISS"],
        totals["errors"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
