"""Non-blocking Redis cache pre-warmer for popular books.

Fetches top popular books (paginated in chunks <= 100) and warms:
  - GET /api/books/{id}
  - GET /api/books/{id}/similar?limit=8
  - GET /api/books/{id}/amazon-recs?also_bought_filter=similar&limit=24

After root warming, optionally warms one related hop: neighbor IDs parsed from
amazon-recs and similar response bodies (capped by --related-limit).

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


def _book_ids_from_objects(items: Any) -> list[int]:
    if not isinstance(items, list):
        return []
    out: list[int] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if raw_id is None:
            continue
        try:
            out.append(int(raw_id))
        except (TypeError, ValueError):
            continue
    return out


def parse_related_ids_from_amazon_recs(body: bytes) -> list[int]:
    """Extract book IDs from customers_also_bought (the only related section left)."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return []
    if not isinstance(payload, dict):
        return []

    ids: list[int] = []
    seen: set[int] = set()

    def extend(source: list[int]) -> None:
        for bid in source:
            if bid not in seen:
                seen.add(bid)
                ids.append(bid)

    cab = payload.get("customers_also_bought")
    if isinstance(cab, dict):
        extend(_book_ids_from_objects(cab.get("books")))

    return ids


def parse_related_ids_from_similar(body: bytes) -> list[int]:
    """Extract book IDs from /similar JSON (list of books or {data: [...]})."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return []
    if isinstance(payload, list):
        return _book_ids_from_objects(payload)
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return _book_ids_from_objects(data)
    return []


def merge_related_ids(amazon_ids: list[int], similar_ids: list[int]) -> list[int]:
    """Prefer amazon-recs order, then append unique similar IDs."""
    out: list[int] = []
    seen: set[int] = set()
    for bid in amazon_ids + similar_ids:
        if bid not in seen:
            seen.add(bid)
            out.append(bid)
    return out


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
    collect_related: bool = False,
) -> dict[str, Any]:
    detail_url = f"{base_url}/api/books/{book_id}"
    similar_url = f"{base_url}/api/books/{book_id}/similar?limit=8"
    amazon_url = (
        f"{base_url}/api/books/{book_id}/amazon-recs?also_bought_filter=similar&limit=24"
    )

    counts = {"HIT": 0, "STALE": 0, "MISS": 0, "OTHER": 0, "errors": 0}
    similar_body: bytes | None = None
    amazon_body: bytes | None = None
    similar_ok = False
    amazon_ok = False

    requests_plan: list[tuple[str, str]] = [("detail", detail_url)]
    if include_similar:
        requests_plan.append(("similar", similar_url))
    if include_amazon:
        requests_plan.append(("amazon", amazon_url))

    for kind, url in requests_plan:
        try:
            status, x_cache, body = _http_get(url, timeout=timeout)
            if status >= 400:
                counts["errors"] += 1
            else:
                if kind == "similar":
                    similar_body = body
                    similar_ok = True
                elif kind == "amazon":
                    amazon_body = body
                    amazon_ok = True
                if x_cache in ("HIT", "STALE", "MISS"):
                    counts[x_cache] += 1
                else:
                    counts["OTHER"] += 1
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            counts["errors"] += 1
            logger.warning("Failed warming %s: %s", url, exc)

    related_ids: list[int] = []
    if collect_related:
        amazon_ids: list[int] = []
        similar_ids: list[int] = []
        if include_amazon and amazon_ok and amazon_body is not None:
            amazon_ids = parse_related_ids_from_amazon_recs(amazon_body)
        if include_similar and similar_ok and similar_body is not None:
            similar_ids = parse_related_ids_from_similar(similar_body)
        related_ids = merge_related_ids(amazon_ids, similar_ids)

    if delay > 0:
        time.sleep(delay)

    result: dict[str, Any] = {"book_id": book_id, **counts}
    if collect_related:
        result["related_ids"] = related_ids
    return result


def collect_neighbor_ids_from_roots(
    book_ids: list[int],
    related_by_root: dict[int, list[int]],
    root_set: set[int],
    related_limit: int,
) -> list[int]:
    """Accumulate related neighbors in popular-root rank order (deterministic under cap)."""
    neighbor_ids: list[int] = []
    neighbor_seen: set[int] = set()
    for bid in book_ids:
        related = related_by_root.get(bid, [])
        if accumulate_neighbor_ids(
            neighbor_ids,
            neighbor_seen,
            root_set,
            related,
            related_limit,
        ):
            break
    return neighbor_ids


def accumulate_neighbor_ids(
    neighbor_ids: list[int],
    neighbor_seen: set[int],
    root_set: set[int],
    new_ids: list[int],
    related_limit: int,
) -> bool:
    """Append unique neighbors not in root_set; return True when cap is reached."""
    for bid in new_ids:
        if bid in root_set or bid in neighbor_seen:
            continue
        neighbor_seen.add(bid)
        neighbor_ids.append(bid)
        if len(neighbor_ids) >= related_limit:
            return True
    return len(neighbor_ids) >= related_limit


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
        "--related-limit",
        type=int,
        default=600,
        help="Max neighbor book IDs to warm from related-hop expansion (default: 600)",
    )
    parser.add_argument(
        "--skip-related",
        action="store_true",
        help="Skip one-hop related book warming after roots",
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
        default=60.0,
        help="Per-request HTTP timeout in seconds (default: 60.0)",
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


def _run_warm_batch(
    pool: ThreadPoolExecutor,
    base_url: str,
    book_ids: list[int],
    timeout: float,
    delay: float,
    include_amazon: bool,
    include_similar: bool,
    collect_related: bool,
    progress_label: str,
    started: float,
    totals: dict[str, int],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    completed = 0
    total = len(book_ids)
    if total == 0:
        return results

    futures = [
        pool.submit(
            warm_book,
            base_url,
            bid,
            timeout,
            delay,
            include_amazon,
            include_similar,
            collect_related,
        )
        for bid in book_ids
    ]
    for fut in as_completed(futures):
        res = fut.result()
        results.append(res)
        for k in ("HIT", "STALE", "MISS", "OTHER", "errors"):
            totals[k] += int(res.get(k, 0))
        completed += 1
        if completed % 25 == 0 or completed == total:
            elapsed = time.monotonic() - started
            logger.info(
                "%s progress %d/%d (%.1fs): HIT=%d STALE=%d MISS=%d errors=%d",
                progress_label,
                completed,
                total,
                elapsed,
                totals["HIT"],
                totals["STALE"],
                totals["MISS"],
                totals["errors"],
            )
    return results


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    base_url = args.base_url.rstrip("/")
    limit = max(1, args.limit)
    related_limit = max(0, args.related_limit)
    concurrency = max(1, min(args.concurrency, 8))
    include_amazon = not args.skip_amazon
    include_similar = not args.skip_similar
    expand_related = (
        not args.skip_related
        and related_limit > 0
        and (include_amazon or include_similar)
    )

    started = time.monotonic()
    logger.info(
        "Starting cache pre-warm: base_url=%s limit=%d concurrency=%d related_limit=%d expand_related=%s",
        base_url,
        limit,
        concurrency,
        related_limit,
        expand_related,
    )

    try:
        book_ids = fetch_popular_book_ids(base_url, limit=limit, timeout=args.timeout)
    except Exception as exc:
        logger.error("Could not fetch popular book IDs: %s", exc)
        return 1

    if not book_ids:
        logger.warning("No books returned from catalog; nothing to warm.")
        return 0

    root_set = set(book_ids)
    logger.info("Fetched %d popular book IDs; warming root endpoints...", len(book_ids))
    totals = {"HIT": 0, "STALE": 0, "MISS": 0, "OTHER": 0, "errors": 0}

    neighbor_ids: list[int] = []

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        root_results = _run_warm_batch(
            pool,
            base_url,
            book_ids,
            args.timeout,
            args.delay,
            include_amazon,
            include_similar,
            collect_related=expand_related,
            progress_label="root",
            started=started,
            totals=totals,
        )

        if expand_related:
            related_by_root: dict[int, list[int]] = {}
            for res in root_results:
                raw_bid = res.get("book_id")
                if raw_bid is None:
                    continue
                related_by_root[int(raw_bid)] = list(res.get("related_ids") or [])
            neighbor_ids = collect_neighbor_ids_from_roots(
                book_ids,
                related_by_root,
                root_set,
                related_limit,
            )

            if neighbor_ids:
                logger.info(
                    "Collected %d related neighbor IDs (cap %d); warming neighbors...",
                    len(neighbor_ids),
                    related_limit,
                )
                _run_warm_batch(
                    pool,
                    base_url,
                    neighbor_ids,
                    args.timeout,
                    args.delay,
                    include_amazon,
                    include_similar,
                    collect_related=False,
                    progress_label="related",
                    started=started,
                    totals=totals,
                )
            else:
                logger.info("No related neighbor IDs collected from root responses.")

    elapsed = time.monotonic() - started
    warmed_count = len(book_ids) + (len(neighbor_ids) if expand_related else 0)
    logger.info(
        "Pre-warm finished in %.1fs: roots=%d related=%d total_books=%d HIT=%d STALE=%d MISS=%d errors=%d",
        elapsed,
        len(book_ids),
        len(neighbor_ids) if expand_related else 0,
        warmed_count,
        totals["HIT"],
        totals["STALE"],
        totals["MISS"],
        totals["errors"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())