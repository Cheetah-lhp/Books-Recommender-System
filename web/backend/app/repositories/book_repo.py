from contextlib import contextmanager
from datetime import date, datetime
import math
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from app.core.languages import (
    language_label,
    language_variants,
    normalize_language_code,
    normalize_language_list,
)


@contextmanager
def _cursor(conn):
    cur = conn.cursor()
    try:
        yield cur
    finally:
        if hasattr(cur, "close"):
            cur.close()


_SCHEMA_CACHE_LOCK = threading.Lock()
_FULL_SCHEMA_CACHE: Dict[Tuple[str, str, str], bool] = {}
_FORMAT_COLS_CACHE: Dict[Tuple[str, str, str], Tuple[bool, bool]] = {}
_REVIEWS_USER_IDX_CACHE: Dict[Tuple[str, str, str], bool] = {}
_DISTINCT_GENRES_CACHE: Dict[Tuple[str, str, str], List[str]] = {}
_TTL_CACHE_LOCK = threading.Lock()
_CATEGORIES_SUMMARY_CACHE: Dict[Tuple[str, str, str], Tuple[float, List[Dict[str, Any]]]] = {}
_GENRE_FILTER_COUNT_CACHE: Dict[Tuple[str, str, str, Tuple[str, ...]], Tuple[float, int]] = {}
_TOTAL_COUNT_CACHE: Dict[Tuple[str, str, str], Tuple[float, int]] = {}
_STATS_CACHE: Dict[Tuple[str, str, str], Tuple[float, Dict[str, Any]]] = {}
_POPULAR_AUTHORS_CACHE: Dict[Tuple[str, str, str], Tuple[float, List[Dict[str, Any]]]] = {}
_LANGUAGES_SUMMARY_CACHE: Dict[Tuple[str, str, str, int], Tuple[float, List[Dict[str, Any]]]] = {}
_BOOK_ROW_CACHE: Dict[Tuple[str, str, str, int], Tuple[float, Dict[str, Any]]] = {}
_MYSQL_CATALOG_CACHE_TTL = 600.0
_BOOK_ROW_CACHE_MAX = 4000

_EN_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from",
    "in", "into", "is", "it", "no", "not", "of", "on", "or", "such", "that",
    "the", "their", "then", "there", "these", "they", "this", "to", "was",
    "will", "with",
}

_FULL_BOOK_SELECT = """
    SELECT
        b.book_id AS id,
        b.book_id AS goodreads_id,
        b.title AS title,
        NULL AS author_name,
        b.description AS description,
        b.image_url AS cover_url,
        b.isbn AS isbn,
        b.isbn13 AS isbn13,
        b.publication_year AS published_year,
        b.num_pages AS pages,
        b.language_code AS language,
        b.average_rating AS rating,
        b.ratings_count AS ratings_count,
        b.publisher AS publisher,
        NULL AS tags,
        NULL AS trending_rank,
        NULL AS price
    FROM books b
"""

# List queries don't need description (LONGTEXT) for cards: smaller payload per row.
_LIGHT_BOOK_SELECT = _FULL_BOOK_SELECT.replace("b.description AS description,", "'' AS description,")


_LEGACY_BOOK_COLUMNS = """
    id, goodreads_id, title, author_name, description, cover_url,
    isbn, isbn13, published_year, pages, language, rating,
    ratings_count, publisher, tags, trending_rank, price
"""


_FULLTEXT_CACHE: Dict[Tuple[str, str, str, str, str], bool] = {}


def _has_fulltext(conn, db_type: str, table: str, column: str) -> bool:
    """True when `table.column` has a FULLTEXT index (cached; MATCH() errors without one)."""
    key = _conn_cache_key(conn, db_type)
    if key is None:
        return False
    ck = (*key, table, column)
    with _SCHEMA_CACHE_LOCK:
        hit = _FULLTEXT_CACHE.get(ck)
    if hit is not None:
        return hit
    found = False
    try:
        with _cursor(conn) as cur:
            cur.execute(
                "SELECT 1 FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s "
                "AND index_type = 'FULLTEXT' LIMIT 1",
                [table, column],
            )
            found = cur.fetchone() is not None
    except Exception:
        found = False
    with _SCHEMA_CACHE_LOCK:
        _FULLTEXT_CACHE[ck] = found
    return found


def _prepare_sql(sql: str, db_type: str) -> str:
    """Chuyen %s thanh ? khi su dung SQLite."""
    if db_type == "sqlite":
        return sql.replace("%s", "?")
    return sql


def _conn_cache_key(conn, db_type: str) -> Optional[Tuple[str, str, str]]:
    if db_type != "mysql":
        return None
    host = str(getattr(conn, "host", "") or "")
    db = str(getattr(conn, "db", b"") or "")
    return (db_type, host, db)


def _row_val(row: Any, key: str, idx: int = 0) -> Any:
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]
    except Exception:
        return row[idx]


def _normalize_row(row: Any) -> Dict[str, Any]:
    return dict(row) if not isinstance(row, dict) else dict(row)


def _is_full_schema(conn, db_type: str) -> bool:
    """Phat hien schema Goodreads day du (books co cot book_id thay vi goodreads_id)."""
    key = _conn_cache_key(conn, db_type)
    if key is not None:
        with _SCHEMA_CACHE_LOCK:
            cached = _FULL_SCHEMA_CACHE.get(key)
        if cached is not None:
            return cached

    is_full = False
    with _cursor(conn) as cur:
        if db_type == "mysql":
            cur.execute("SHOW COLUMNS FROM `books` LIKE 'book_id'")
            is_full = cur.fetchone() is not None
        else:
            cur.execute("PRAGMA table_info(books)")
            cols = {_row_val(r, "name", 1) for r in cur.fetchall()}
            is_full = "book_id" in cols

    if key is not None:
        with _SCHEMA_CACHE_LOCK:
            _FULL_SCHEMA_CACHE[key] = is_full
    return is_full


def _get_books_format_columns(conn, db_type: str) -> Tuple[bool, bool]:
    """Check whether books table has optional format / is_ebook columns."""
    key = _conn_cache_key(conn, db_type)
    if key is not None:
        with _SCHEMA_CACHE_LOCK:
            cached = _FORMAT_COLS_CACHE.get(key)
        if cached is not None:
            return cached

    has_format = False
    has_is_ebook = False
    with _cursor(conn) as cur:
        if db_type == "mysql":
            cur.execute("SHOW COLUMNS FROM `books`")
            cols = {str(_row_val(r, "Field", 0)).lower() for r in cur.fetchall()}
        else:
            cur.execute("PRAGMA table_info(books)")
            cols = {str(_row_val(r, "name", 1)).lower() for r in cur.fetchall()}
        has_format = "format" in cols
        has_is_ebook = "is_ebook" in cols

    result = (has_format, has_is_ebook)
    if key is not None:
        with _SCHEMA_CACHE_LOCK:
            _FORMAT_COLS_CACHE[key] = result
    return result


def _build_format_where(
    conn, db_type: str, fmt: Optional[str], alias: str = ""
) -> Tuple[Optional[str], List[Any]]:
    norm = (fmt or "all").strip().lower()
    if norm in ("", "all"):
        return None, []
    has_format, has_is_ebook = _get_books_format_columns(conn, db_type)
    if not has_format and not has_is_ebook:
        return None, []

    col_fmt = f"{alias}format" if alias else "format"
    col_ebook = f"{alias}is_ebook" if alias else "is_ebook"

    if norm == "ebook":
        parts: List[str] = []
        params: List[Any] = []
        if has_is_ebook:
            parts.append(f"COALESCE({col_ebook}, 0) = 1")
        if has_format:
            parts.append(
                f"(LOWER(COALESCE({col_fmt}, '')) LIKE %s "
                f"OR LOWER(COALESCE({col_fmt}, '')) LIKE %s)"
            )
            params.extend(["%ebook%", "%kindle%"])
        return "(" + " OR ".join(parts) + ")", params
    if norm == "audiobook":
        if has_format:
            return f"LOWER(COALESCE({col_fmt}, '')) LIKE %s", ["%audio%"]
        return None, []
    if norm == "print":
        parts = []
        params = []
        if has_is_ebook:
            parts.append(f"COALESCE({col_ebook}, 0) = 0")
        if has_format:
            parts.append(
                f"(LOWER(COALESCE({col_fmt}, '')) NOT LIKE %s "
                f"AND LOWER(COALESCE({col_fmt}, '')) NOT LIKE %s "
                f"AND LOWER(COALESCE({col_fmt}, '')) NOT LIKE %s)"
            )
            params.extend(["%ebook%", "%kindle%", "%audio%"])
        return "(" + " AND ".join(parts) + ")", params
    return None, []


def _build_language_where(
    languages: Optional[List[str]], col_expr: str
) -> Tuple[Optional[str], List[Any]]:
    norm_langs = normalize_language_list(languages)
    if not norm_langs:
        return None, []
    exact_values: List[str] = []
    like_clauses: List[str] = []
    params: List[Any] = []
    expr = f"LOWER(TRIM(COALESCE({col_expr}, '')))"
    for code in norm_langs:
        for variant in language_variants(code):
            if variant not in exact_values:
                exact_values.append(variant)
        like_clauses.append(f"{expr} LIKE %s")
        params.append(f"{code}-%")
    parts: List[str] = []
    all_params: List[Any] = []
    if exact_values:
        ph = ", ".join(["%s"] * len(exact_values))
        parts.append(f"{expr} IN ({ph})")
        all_params.extend(exact_values)
    parts.extend(like_clauses)
    all_params.extend(params)
    return "(" + " OR ".join(parts) + ")", all_params


def get_available_languages(
    conn, db_type: str, min_books: int = 20
) -> List[Dict[str, Any]]:
    """Return languages with enough books in the catalog, sorted by book count descending."""
    threshold = max(1, int(min_books))
    key = _conn_cache_key(conn, db_type)
    cache_key = (*key, threshold) if key is not None else None
    if cache_key is not None:
        with _TTL_CACHE_LOCK:
            hit = _LANGUAGES_SUMMARY_CACHE.get(cache_key)
        if hit and (time.monotonic() - hit[0] < _MYSQL_CATALOG_CACHE_TTL):
            return hit[1]
        try:
            from app.core.redis_client import cache_get_json
            rcached = cache_get_json(f"catalog:languages:{key}:{threshold}")
            if isinstance(rcached, list) and rcached:
                with _TTL_CACHE_LOCK:
                    _LANGUAGES_SUMMARY_CACHE[cache_key] = (time.monotonic(), rcached)
                return rcached
        except Exception:
            pass

    is_full = _is_full_schema(conn, db_type)
    col = "language_code" if is_full else "language"
    counts: Dict[str, int] = {}
    with _cursor(conn) as cur:
        if is_full and db_type == "mysql":
            # Full-table GROUP BY over 1.3M rows exceeds the 5s cloud read_timeout.
            # Sampling the top 30k most-rated books via idx_books_ratings_avg runs
            # in <400ms and covers every language that has meaningful catalog depth.
            cur.execute(
                """
                SELECT language_code AS lang, COUNT(*) AS cnt
                FROM (
                    SELECT language_code
                    FROM books FORCE INDEX (idx_books_ratings_avg)
                    ORDER BY ratings_count DESC
                    LIMIT 30000
                ) t
                GROUP BY language_code
                """
            )
        else:
            cur.execute(f"SELECT {col} AS lang, COUNT(*) AS cnt FROM books GROUP BY {col}")
        for r in cur.fetchall():
            code = normalize_language_code(_row_val(r, "lang", 0))
            cnt = int(_row_val(r, "cnt", 1) or 0)
            if code and cnt > 0:
                counts[code] = counts.get(code, 0) + cnt

    sorted_langs = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    filtered = [
        {"code": code, "label": language_label(code), "count": cnt}
        for code, cnt in sorted_langs
        if cnt >= threshold
    ]
    if not filtered and sorted_langs:
        if "en" in counts:
            filtered = [{"code": "en", "label": language_label("en"), "count": counts["en"]}]
        else:
            top_code, top_cnt = sorted_langs[0]
            filtered = [{"code": top_code, "label": language_label(top_code), "count": top_cnt}]

    if cache_key is not None and filtered:
        with _TTL_CACHE_LOCK:
            _LANGUAGES_SUMMARY_CACHE[cache_key] = (time.monotonic(), filtered)
        try:
            from app.core.redis_client import cache_set_json
            cache_set_json(f"catalog:languages:{key}:{threshold}", filtered, 86400)
        except Exception:
            pass
    return filtered


def _get_distinct_genres(conn, db_type: str) -> List[str]:
    key = _conn_cache_key(conn, db_type)
    if key is not None:
        with _SCHEMA_CACHE_LOCK:
            cached = _DISTINCT_GENRES_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            from app.core.redis_client import cache_get_json
            rcached = cache_get_json(f"catalog:distinct_genres:{key}")
            if isinstance(rcached, list) and rcached:
                with _SCHEMA_CACHE_LOCK:
                    _DISTINCT_GENRES_CACHE[key] = rcached
                return rcached
        except Exception:
            pass

    if db_type == "mysql" and _is_full_schema(conn, db_type):
        summary = get_categories_summary(conn, db_type, limit=50)
        genres = [str(r["category"]) for r in summary if r.get("category")]
    else:
        with _cursor(conn) as cur:
            cur.execute("SELECT DISTINCT genres FROM genres")
            genres = [
                str(_row_val(r, "genres", 0))
                for r in cur.fetchall()
                if _row_val(r, "genres", 0)
            ]

    if key is not None and genres:
        with _SCHEMA_CACHE_LOCK:
            _DISTINCT_GENRES_CACHE[key] = genres
        try:
            from app.core.redis_client import cache_set_json
            cache_set_json(f"catalog:distinct_genres:{key}", genres, 86400)
        except Exception:
            pass
    return genres


def _normalize_slug(text: str) -> str:
    return re.sub(r"[\s,_-]+", " ", (text or "").strip().lower()).strip()


GENRE_MIN_SHARE = 0.05
GENRE_CATEGORY_MIN_SHARE = 0.15
GENRE_SMOOTHING_VOTES = 10.0
BROAD_GENRE_LABELS = frozenset({"fiction", "non-fiction"})


def _compute_genre_distribution(
    entries: List[Tuple[int, str]],
    *,
    min_share: float = GENRE_MIN_SHARE,
    smoothing_votes: float = GENRE_SMOOTHING_VOTES,
) -> Tuple[List[str], Dict[str, float], Dict[str, float]]:
    """Denoise positive genre votes by internal share and apply Bayesian confidence shrinkage."""
    aggregated: Dict[str, float] = {}
    canonical_label: Dict[str, str] = {}
    for raw_votes, raw_name in entries:
        if not raw_name:
            continue
        name = str(raw_name).strip()
        key = name.lower()
        if not key or raw_votes is None or int(raw_votes) <= 0:
            continue
        canonical_label.setdefault(key, name)
        aggregated[key] = aggregated.get(key, 0.0) + float(raw_votes)

    if not aggregated:
        return [], {}, {}

    total_votes = sum(aggregated.values())
    max_vote = max(aggregated.values())
    threshold = max(0.0, float(min_share))
    kept = [
        (key, vote)
        for key, vote in aggregated.items()
        if (vote / total_votes) >= threshold or vote >= max_vote
    ]
    kept.sort(key=lambda pair: (-pair[1], pair[0]))

    kept_total = sum(vote for _, vote in kept)
    m = max(0.0, float(smoothing_votes))
    confidence = total_votes / (total_votes + m) if (total_votes + m) > 0.0 else 1.0

    ordered_labels: List[str] = []
    shares: Dict[str, float] = {}
    weights: Dict[str, float] = {}
    for key, vote in kept:
        label = canonical_label[key]
        share = vote / kept_total
        ordered_labels.append(label)
        shares[label] = round(share, 6)
        weights[label] = round(share * confidence, 6)
    return ordered_labels, shares, weights


def _genre_idf_map(conn, db_type: str) -> Dict[str, float]:
    """Compute smooth IDF weights per genre from cached category counts (zero extra DB scans)."""
    try:
        summary = get_categories_summary(conn, db_type, limit=50)
    except Exception:
        summary = []
    if not summary:
        return {}
    max_df = max((int(r.get("count") or 0) for r in summary), default=1)
    # Approximate document universe from the largest genre count (fiction ~55% of catalog).
    n_docs = max(int(max_df * 1.8), max_df, 1)
    idf: Dict[str, float] = {}
    for row in summary:
        cat = str(row.get("category") or "").strip()
        if not cat:
            continue
        df = max(int(row.get("count") or 0), 0)
        val = math.log((n_docs + 1.0) / (df + 1.0)) + 1.0
        idf[cat] = val
        idf[cat.lower()] = val
    return idf


def _match_genre_labels(terms: List[str], available_genres: List[str]) -> List[str]:
    """Anh xa slug/ten the loai tu frontend sang gia tri chinh xac trong bang genres."""
    matched: List[str] = []
    seen = set()
    for term in terms:
        norm_term = _normalize_slug(term)
        if not norm_term:
            continue
        term_tokens = set(norm_term.split())
        for g in available_genres:
            if g in seen:
                continue
            norm_g = _normalize_slug(g)
            g_parts = [_normalize_slug(p) for p in g.split(",")]
            if (
                norm_term == norm_g
                or norm_term in g_parts
                or norm_term in norm_g
                or term_tokens.issubset(set(norm_g.split()))
            ):
                seen.add(g)
                matched.append(g)
    return matched


def _ft_boolean_query(q: str) -> str:
    """Tao chuoi tim kiem MySQL FULLTEXT BOOLEAN MODE tu cac tu khoa hop le."""
    words = re.findall(r"[0-9A-Za-z_]+", (q or "").strip())
    tokens = [w for w in words if len(w) >= 3 and w.lower() not in _EN_STOPWORDS]
    if not tokens:
        return ""
    return " ".join(f"+{w}*" if len(w) >= 4 else f"+{w}" for w in tokens[:6])


def _find_book_ids_by_author_query(cur, db_type: str, q: str, limit_authors: int = 80, limit_books: int = 800) -> List[int]:
    if not q or not q.strip():
        return []
    author_ids: List[str] = []
    if db_type == "mysql":
        ft_q = _ft_boolean_query(q) if _has_fulltext(cur.connection, db_type, "authors", "name") else ""
        if ft_q:
            cur.execute(
                "SELECT author_id FROM authors WHERE MATCH(name) AGAINST(%s IN BOOLEAN MODE) LIMIT %s",
                [ft_q, limit_authors],
            )
            author_ids = [str(_row_val(r, "author_id", 0)) for r in cur.fetchall() if _row_val(r, "author_id", 0)]
        if not author_ids and _has_fulltext(cur.connection, db_type, "authors", "name"):
            # Prefix LIKE on `authors.name` has no index and scans the whole table (~4s);
            # only run it when the FULLTEXT path is available as a cheap complement.
            cur.execute(
                "SELECT author_id FROM authors WHERE name LIKE %s LIMIT %s",
                [f"{q.strip()}%", limit_authors],
            )
            author_ids = [str(_row_val(r, "author_id", 0)) for r in cur.fetchall() if _row_val(r, "author_id", 0)]
    else:
        cur.execute(
            "SELECT author_id FROM authors WHERE LOWER(name) LIKE LOWER(?) LIMIT ?",
            [f"%{q.strip()}%", limit_authors],
        )
        author_ids = [str(_row_val(r, "author_id", 0)) for r in cur.fetchall() if _row_val(r, "author_id", 0)]

    if not author_ids:
        return []
    ph = ", ".join(["%s"] * len(author_ids))
    sql = _prepare_sql(
        f"SELECT DISTINCT book_id FROM book_authors_map WHERE author_id IN ({ph}) LIMIT %s",
        db_type,
    )
    cur.execute(sql, [*author_ids, limit_books])
    return [int(_row_val(r, "book_id", 0)) for r in cur.fetchall() if _row_val(r, "book_id", 0) is not None]


def _find_book_ids_by_exact_author(cur, db_type: str, author_name: str, limit_books: int = 1000) -> List[int]:
    name = (author_name or "").strip()
    if not name:
        return []
    if db_type == "mysql":
        cur.execute(
            "SELECT author_id FROM authors WHERE name = %s OR name LIKE %s LIMIT 50",
            [name, f"{name},%"],
        )
    else:
        cur.execute(
            "SELECT author_id FROM authors WHERE LOWER(TRIM(name)) = LOWER(?) LIMIT 50",
            [name],
        )
    author_ids = [str(_row_val(r, "author_id", 0)) for r in cur.fetchall() if _row_val(r, "author_id", 0)]
    if not author_ids:
        return []
    ph = ", ".join(["%s"] * len(author_ids))
    sql = _prepare_sql(
        f"SELECT DISTINCT book_id FROM book_authors_map WHERE author_id IN ({ph}) LIMIT %s",
        db_type,
    )
    cur.execute(sql, [*author_ids, limit_books])
    return [int(_row_val(r, "book_id", 0)) for r in cur.fetchall() if _row_val(r, "book_id", 0) is not None]


def _hydrate_full_books(cur, db_type: str, rows: List[Any]) -> List[Dict[str, Any]]:
    """Bo sung author_name va tags cho danh sach sach da truy van tu schema Goodreads."""
    normalized = [_normalize_row(r) for r in rows]
    book_ids = [r["id"] for r in normalized if r.get("id") is not None]
    if not book_ids:
        return normalized

    ph = ", ".join(["%s"] * len(book_ids))
    # Single JOIN query instead of separate book_authors_map + authors round-trips.
    author_sql = _prepare_sql(
        f"""
        SELECT bam.book_id, bam.role, a.name
        FROM book_authors_map bam
        JOIN authors a ON a.author_id = bam.author_id
        WHERE bam.book_id IN ({ph})
        """,
        db_type,
    )
    cur.execute(author_sql, book_ids)
    book_to_authors: Dict[int, List[Tuple[int, str]]] = {}
    for r in cur.fetchall():
        bid = _row_val(r, "book_id", 0)
        role = (_row_val(r, "role", 1) or "").strip()
        name_val = _row_val(r, "name", 2)
        if bid is None or not name_val:
            continue
        priority = 0 if role == "" else 1
        book_to_authors.setdefault(int(bid), []).append((priority, str(name_val)))

    # Fetch genres without SQL filesort and order by votes DESC in Python.
    genre_sql = _prepare_sql(
        f"SELECT book_id, genres, votes FROM genres WHERE book_id IN ({ph})",
        db_type,
    )
    cur.execute(genre_sql, book_ids)
    raw_genres: Dict[int, List[Tuple[int, str]]] = {}
    for gr in cur.fetchall():
        bid = _row_val(gr, "book_id", 0)
        gname = _row_val(gr, "genres", 1)
        votes = _row_val(gr, "votes", 2)
        if bid is None or not gname:
            continue
        raw_genres.setdefault(int(bid), []).append((int(votes) if votes is not None else 0, str(gname)))

    for b in normalized:
        bid = b.get("id")
        if bid is None:
            continue
        bid_int = int(bid)
        links = sorted(book_to_authors.get(bid_int, []), key=lambda x: x[0])
        names: List[str] = []
        for _, nm in links:
            if nm not in names:
                names.append(nm)
        b["authors"] = names
        b["author_name"] = ", ".join(names) if names else "Unknown Author"

        ordered_tags, genre_shares, genre_weights = _compute_genre_distribution(
            raw_genres.get(bid_int, [])
        )
        b["tags"] = ordered_tags
        b["genre_shares"] = genre_shares
        b["genre_weights"] = genre_weights
    return normalized


def get_total_count(conn, db_type: str) -> int:
    # Dem tong so sach trong database
    key = _conn_cache_key(conn, db_type)
    if key is not None:
        with _TTL_CACHE_LOCK:
            hit = _TOTAL_COUNT_CACHE.get(key)
        if hit and (time.monotonic() - hit[0] < _MYSQL_CATALOG_CACHE_TTL):
            return hit[1]

    with _cursor(conn) as cur:
        cur.execute("SELECT COUNT(*) AS total FROM books;")
        res = cur.fetchone()
        total = int(res["total"] if isinstance(res, dict) else res[0])

    if key is not None:
        with _TTL_CACHE_LOCK:
            _TOTAL_COUNT_CACHE[key] = (time.monotonic(), total)
    return total


def get_books_paginated(
    conn,
    db_type: str,
    limit: int,
    offset: int,
    q: Optional[str] = None,
    category: Optional[List[str]] = None,
    min_rating: Optional[float] = None,
    sort: str = "rating",
    author: Optional[str] = None,
    format: str = "all",
    language: Optional[List[str]] = None,
    skip_total: bool = False,
) -> Tuple[int, List[Dict[str, Any]]]:
    if _is_full_schema(conn, db_type):
        return _get_books_paginated_full(
            conn, db_type, limit, offset, q=q, category=category,
            min_rating=min_rating, sort=sort, author=author, format=format,
            language=language, skip_total=skip_total,
        )

    # Truy van danh sach sach co loc va phan trang (schema legacy)
    params: List[Any] = []
    where_clauses: List[str] = []

    if q:
        where_clauses.append("(title LIKE %s OR author_name LIKE %s)")
        params.extend([f"%{q}%", f"%{q}%"])

    if author:
        name = author.strip()
        if name:
            where_clauses.append(
                "("
                "LOWER(TRIM(author_name)) = LOWER(%s) "
                "OR LOWER(author_name) LIKE LOWER(%s) "
                "OR LOWER(author_name) LIKE LOWER(%s) "
                "OR LOWER(author_name) LIKE LOWER(%s)"
                ")"
            )
            params.extend([name, f"{name},%", f"%, {name}", f"%, {name},%"])

    if category:
        category_matches = []
        for term in category:
            normalized_term = term.strip().lower().replace(" ", "%").replace("-", "%")
            if normalized_term:
                category_matches.append("LOWER(category) LIKE %s")
                params.append(f"%{normalized_term}%")
        if category_matches:
            where_clauses.append(
                "goodreads_id IN (SELECT book_id FROM book_categories WHERE "
                + " OR ".join(category_matches)
                + ")"
            )

    if min_rating is not None:
        where_clauses.append("rating >= %s")
        params.append(min_rating)

    format_clause, format_params = _build_format_where(conn, db_type, format)
    if format_clause:
        where_clauses.append(format_clause)
        params.extend(format_params)

    lang_clause, lang_params = _build_language_where(language, "language")
    if lang_clause:
        where_clauses.append(lang_clause)
        params.extend(lang_params)

    if sort == "bayesian":
        # Chi xep hang sach co du luot danh gia; quet ca 1,3 trieu dong se qua thoi gian doc DB.
        where_clauses.append("ratings_count >= 500")
    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    sort_map = {
        "rating": "rating DESC, ratings_count DESC",
        "bayesian": (
            f"(ratings_count * rating + {TOP_RATED_MIN_VOTES * TOP_RATED_PRIOR_MEAN}) "
            f"/ (ratings_count + {TOP_RATED_MIN_VOTES}) DESC, ratings_count DESC"
        ),
        "ratings_count": "ratings_count DESC",
        "bestsellers": "ratings_count DESC, rating DESC",
        "trending": "trending_rank IS NULL, trending_rank ASC, rating DESC",
        "title": "title ASC",
        "published_year": "published_year IS NULL, published_year DESC",
        "new_releases": "published_year IS NULL, published_year DESC, ratings_count DESC",
    }
    order_sql = sort_map.get(sort, "rating DESC")

    with _cursor(conn) as cur:
        count_sql = _prepare_sql(f"SELECT COUNT(*) AS total FROM books {where_sql}", db_type)
        cur.execute(count_sql, params)
        res = cur.fetchone()
        total = int(res["total"] if isinstance(res, dict) else res[0])

        query_sql = _prepare_sql(
            f"""
            SELECT {_LEGACY_BOOK_COLUMNS}
            FROM books {where_sql}
            ORDER BY {order_sql}
            LIMIT %s OFFSET %s
            """,
            db_type,
        )
        cur.execute(query_sql, [*params, limit, offset])
        rows = [_normalize_row(r) for r in cur.fetchall()]

    return total, rows


def _get_books_paginated_full(
    conn,
    db_type: str,
    limit: int,
    offset: int,
    q: Optional[str] = None,
    category: Optional[List[str]] = None,
    min_rating: Optional[float] = None,
    sort: str = "rating",
    author: Optional[str] = None,
    format: str = "all",
    language: Optional[List[str]] = None,
    skip_total: bool = False,
) -> Tuple[int, List[Dict[str, Any]]]:
    params: List[Any] = []
    where_clauses: List[str] = []

    with _cursor(conn) as cur:
        if q:
            q_clean = q.strip()
            author_book_ids = _find_book_ids_by_author_query(cur, db_type, q_clean)
            title_clause = ""
            title_params: List[Any] = []
            if db_type == "mysql":
                ft_q = _ft_boolean_query(q_clean) if _has_fulltext(conn, db_type, "books", "title") else ""
                if ft_q:
                    title_clause = "MATCH(b.title) AGAINST(%s IN BOOLEAN MODE)"
                    title_params.append(ft_q)
                else:
                    title_clause = "b.title LIKE %s"
                    title_params.append(f"%{q_clean}%")
            else:
                title_clause = "LOWER(b.title) LIKE LOWER(%s)"
                title_params.append(f"%{q_clean}%")

            if author_book_ids:
                a_ph = ", ".join(["%s"] * len(author_book_ids))
                where_clauses.append(f"({title_clause} OR b.book_id IN ({a_ph}))")
                params.extend(title_params)
                params.extend(author_book_ids)
            else:
                where_clauses.append(title_clause)
                params.extend(title_params)

        if author and author.strip():
            exact_book_ids = _find_book_ids_by_exact_author(cur, db_type, author)
            if not exact_book_ids:
                return 0, []
            e_ph = ", ".join(["%s"] * len(exact_book_ids))
            where_clauses.append(f"b.book_id IN ({e_ph})")
            params.extend(exact_book_ids)

        if category:
            available_genres = _get_distinct_genres(conn, db_type)
            matched_genres = _match_genre_labels(category, available_genres)
            if not matched_genres:
                return 0, []
            g_ph = ", ".join(["%s"] * len(matched_genres))
            where_clauses.append(
                f"EXISTS (SELECT 1 FROM genres g WHERE g.book_id = b.book_id "
                f"AND g.genres IN ({g_ph}) AND g.votes > 0 "
                f"AND g.votes >= %s * COALESCE(("
                f"SELECT SUM(g2.votes) FROM genres g2 "
                f"WHERE g2.book_id = b.book_id AND g2.votes > 0), 0))"
            )
            params.extend(matched_genres)
            params.append(GENRE_CATEGORY_MIN_SHARE)

        if min_rating is not None:
            where_clauses.append("b.average_rating >= %s")
            params.append(min_rating)

        format_clause, format_params = _build_format_where(conn, db_type, format, alias="b.")
        if format_clause:
            where_clauses.append(format_clause)
            params.extend(format_params)

        lang_capped = False
        lang_dense = False
        bayes_lang = None  # (clause, params) applied after the top-N Bayesian pool is picked
        norm_langs = normalize_language_list(language)
        if sort == "bayesian" and norm_langs and db_type == "mysql":
            # Ordering by the Bayesian expression already needs the pool of well-rated books;
            # filtering language_code (unindexed, needs a row lookup per book) before ranking
            # makes MySQL read too much. Rank first, then filter the pool by language.
            bayes_lang = _build_language_where(norm_langs, "b.language_code")
        elif norm_langs and "en" not in norm_langs and db_type == "mysql":
            # language_code has no index, so a rare-language filter (e.g. Arabic, ~0.1% of rows)
            # scans all 1.3M books and exceeds the 5s cloud read timeout. Look only inside the
            # most-rated books, which idx_books_ratings_avg walks in index order (~0.8s).
            # English matches almost every row, so it keeps the plain filter below.
            inner_clause, inner_params = _build_language_where(norm_langs, "x.language_code")
            where_clauses.append(
                "b.book_id IN (SELECT x.book_id FROM (SELECT book_id, language_code "
                f"FROM books FORCE INDEX (idx_books_ratings_avg) ORDER BY ratings_count DESC LIMIT {_LANGUAGE_SCAN_CAP}) x "
                f"WHERE {inner_clause})"
            )
            params.extend(inner_params)
            lang_capped = True
        else:
            lang_clause, lang_params = _build_language_where(language, "b.language_code")
            if lang_clause:
                where_clauses.append(lang_clause)
                params.extend(lang_params)
                lang_dense = True  # English-like filter: matches most rows, exact COUNT(*) times out

        if sort == "bayesian":
            # Chi xep hang sach co du luot danh gia; quet ca 1,3 trieu dong se qua thoi gian doc DB.
            where_clauses.append("b.ratings_count >= 500")
        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        sort_map = {
            "rating": ("b.average_rating DESC, b.ratings_count DESC, b.book_id ASC", "idx_books_avg_ratings"),
            "ratings_count": ("b.ratings_count DESC, b.average_rating DESC, b.book_id ASC", "idx_books_ratings_avg"),
            "bestsellers": ("b.ratings_count DESC, b.average_rating DESC, b.book_id ASC", "idx_books_ratings_avg"),
            "trending": ("b.ratings_count DESC, b.average_rating DESC, b.book_id ASC", "idx_books_ratings_avg"),
            "title": ("b.title ASC, b.book_id ASC", ""),
            "bayesian": (
                f"(b.ratings_count * b.average_rating + {TOP_RATED_MIN_VOTES * TOP_RATED_PRIOR_MEAN}) "
                f"/ (b.ratings_count + {TOP_RATED_MIN_VOTES}) DESC, b.ratings_count DESC, b.book_id ASC",
                "",
            ),
            "published_year": ("b.publication_year DESC, b.ratings_count DESC, b.book_id ASC", "idx_books_pub_year"),
            "new_releases": ("b.publication_year DESC, b.ratings_count DESC, b.book_id ASC", "idx_books_pub_year"),
        }
        order_sql, preferred_idx = sort_map.get(sort, ("b.average_rating DESC, b.ratings_count DESC, b.book_id ASC", "idx_books_avg_ratings"))
        if lang_capped:
            preferred_idx = ""  # forcing a rating index would walk the whole table and probe the subquery

        key = _conn_cache_key(conn, db_type)
        only_category = bool(
            category and not q and not (author and author.strip()) and min_rating is None and not format_clause
        )
        no_filters = not where_clauses

        if skip_total:
            total = 0  # caller discards it (search); skip the expensive COUNT entirely
        elif no_filters and key is not None:
            total = get_total_count(conn, db_type)
        elif only_category and key is not None:
            g_tuple = tuple(sorted(matched_genres))
            g_cache_key = (*key, g_tuple)
            with _TTL_CACHE_LOCK:
                hit = _GENRE_FILTER_COUNT_CACHE.get(g_cache_key)
            if hit and (time.monotonic() - hit[0] < _MYSQL_CATALOG_CACHE_TTL):
                total = hit[1]
            else:
                # Exact COUNT(*) over EXISTS(genres) on 1.3M books exceeds the 5s read
                # timeout on Aiven; use the cached category summary (upper bound for
                # multi-genre filters) instead of scanning.
                summary_rows = get_categories_summary(conn, db_type, limit=50)
                counts_map = {str(r["category"]): int(r["count"]) for r in summary_rows}
                total = sum(counts_map.get(g, 0) for g in matched_genres)
                if total <= 0:
                    total = max(limit + offset, limit)
                with _TTL_CACHE_LOCK:
                    _GENRE_FILTER_COUNT_CACHE[g_cache_key] = (time.monotonic(), total)
        elif bayes_lang is not None:
            total = -1  # exact count would need the language filter over the whole catalog
        elif category and not only_category and db_type == "mysql":
            total = -1  # avoid correlated genre-share COUNT(*) over 1.3M rows on cloud MySQL
        elif lang_dense and db_type == "mysql" and not (q or category or min_rating is not None or format_clause):
            # COUNT(*) with LOWER(TRIM(language_code)) over 1.3M rows exceeds the read timeout;
            # derive the total from the fetched page (set after the SELECT) like free-text search.
            total = -1
        elif q and db_type == "mysql" and not _has_fulltext(conn, db_type, "books", "title"):
            # Free-text LIKE count over 1.3M rows exceeds the read timeout; derive an
            # approximate total from the fetched page instead (set after the SELECT).
            total = -1
        else:
            count_sql = _prepare_sql(f"SELECT COUNT(*) AS total FROM books b {where_sql}", db_type)
            cur.execute(count_sql, params)
            res = cur.fetchone()
            total = int(res["total"] if isinstance(res, dict) else res[0])

        use_force_idx = (
            db_type == "mysql"
            and preferred_idx
            and not q
            and not (author and author.strip())
        )
        from_clause = f"FROM books b FORCE INDEX ({preferred_idx})" if use_force_idx else "FROM books b"
        select_head = _LIGHT_BOOK_SELECT.replace("FROM books b", from_clause)

        exec_params = [*params, limit, offset]
        if sort == "bayesian":
            # Two-step: pick the page's book ids with the ORDER BY expression on a narrow
            # subquery, then join the full columns. A single query with the joins plus
            # the expression ordering makes MySQL scan too much and hit the read timeout.
            if bayes_lang is not None:
                pool = f"(SELECT b.book_id FROM books b {where_sql} ORDER BY {order_sql} LIMIT {_BAYES_LANGUAGE_POOL}) p"
                query_sql = _prepare_sql(
                    f"""
                    {select_head.replace("FROM books b", f"FROM {pool} JOIN books b ON b.book_id = p.book_id")}
                    WHERE {bayes_lang[0]}
                    ORDER BY {order_sql}
                    LIMIT %s OFFSET %s
                    """,
                    db_type,
                )
                exec_params = [*params, *bayes_lang[1], limit, offset]
            else:
                paged = f"(SELECT b.book_id FROM books b {where_sql} ORDER BY {order_sql} LIMIT %s OFFSET %s) p"
                query_sql = _prepare_sql(
                    f"""
                    {select_head.replace("FROM books b", f"FROM {paged} JOIN books b ON b.book_id = p.book_id")}
                    ORDER BY {order_sql}
                    """,
                    db_type,
                )
        else:
            query_sql = _prepare_sql(
                f"""
                {select_head}
                {where_sql}
                ORDER BY {order_sql}
                LIMIT %s OFFSET %s
                """,
                db_type,
            )
        cur.execute(query_sql, exec_params)
        rows = _hydrate_full_books(cur, db_type, cur.fetchall())
        if total < 0:
            total = offset + len(rows) + (1 if len(rows) >= limit else 0)

    return total, rows


def get_trending_books(conn, db_type: str, limit: int) -> List[Dict[str, Any]]:
    # Lay danh sach sach trending
    is_full = _is_full_schema(conn, db_type)
    with _cursor(conn) as cur:
        if is_full:
            sql = _prepare_sql(
                f"""
                {_FULL_BOOK_SELECT}
                ORDER BY b.ratings_count DESC, b.average_rating DESC
                LIMIT %s
                """,
                db_type,
            )
            cur.execute(sql, [limit])
            return _hydrate_full_books(cur, db_type, cur.fetchall())

        sql = _prepare_sql(
            f"""
            SELECT {_LEGACY_BOOK_COLUMNS}
            FROM books
            ORDER BY trending_rank IS NULL, trending_rank ASC, ratings_count DESC
            LIMIT %s
            """,
            db_type,
        )
        cur.execute(sql, [limit])
        return [_normalize_row(r) for r in cur.fetchall()]


# How many of the most-rated books a rare-language filter searches (see _get_books_paginated_full).
_LANGUAGE_SCAN_CAP = 100_000
# For sort=bayesian + language: language is filtered inside this many top-ranked candidates.
_BAYES_LANGUAGE_POOL = 30_000

# C (Wikipedia): so luot danh gia gia dinh, cung la nguong toi thieu de duoc xep hang.
# Voi 1.3M sach, m=5000 con ~21k ung vien (nhanh, dung index); m=1000 cham gioi han doc 5s.
TOP_RATED_MIN_VOTES = 5000
# m (Wikipedia): diem trung binh tien nghiem = diem trung binh toan catalog, do duoc ~4.00.
TOP_RATED_PRIOR_MEAN = 4.0


def get_top_rated_books(conn, db_type: str, limit: int) -> List[Dict[str, Any]]:
    # Diem trung binh Bayes (Wikipedia): x = (C*m + n*R) / (C + n).
    # m = diem trung binh tiem nghiem (TOP_RATED_PRIOR_MEAN), C = so luot gia (TOP_RATED_MIN_VOTES),
    # n = so luot that, R = diem that. Sach it luot bi keo ve m; sach nhieu luot giu gan R.
    is_full = _is_full_schema(conn, db_type)
    with _cursor(conn) as cur:
        if is_full:
            # Catalog nho (du lieu mau) co the khong du sach dat nguong: ha nguong xuong 50.
            for min_votes in (TOP_RATED_MIN_VOTES, 50):
                sql = _prepare_sql(
                    f"""
                    {_FULL_BOOK_SELECT}
                    WHERE b.ratings_count >= {min_votes}
                    ORDER BY (b.ratings_count * b.average_rating + {min_votes * TOP_RATED_PRIOR_MEAN})
                             / (b.ratings_count + {min_votes}) DESC, b.ratings_count DESC
                    LIMIT %s
                    """,
                    db_type,
                )
                cur.execute(sql, [limit])
                rows = cur.fetchall()
                if len(rows) >= limit:
                    break
            return _hydrate_full_books(cur, db_type, rows)

        # Du lieu mau rat nho nen nguong luot danh gia thap hon.
        sql = _prepare_sql(
            f"""
            SELECT {_LEGACY_BOOK_COLUMNS}
            FROM books
            WHERE ratings_count >= 50
            ORDER BY (ratings_count * rating + {50 * TOP_RATED_PRIOR_MEAN}) / (ratings_count + 50) DESC,
                     ratings_count DESC
            LIMIT %s
            """,
            db_type,
        )
        cur.execute(sql, [limit])
        return [_normalize_row(r) for r in cur.fetchall()]


def search_books(conn, db_type: str, q: str, limit: int) -> List[Dict[str, Any]]:
    # Tim kiem sach theo ten hoac tac gia
    if _is_full_schema(conn, db_type):
        _, rows = _get_books_paginated_full(
            conn, db_type, limit=limit, offset=0, q=q, sort="ratings_count", skip_total=True
        )
        return rows

    with _cursor(conn) as cur:
        sql = _prepare_sql(
            f"""
            SELECT {_LEGACY_BOOK_COLUMNS}
            FROM books
            WHERE title LIKE %s OR author_name LIKE %s
            ORDER BY rating DESC, ratings_count DESC
            LIMIT %s
            """,
            db_type,
        )
        cur.execute(sql, [f"%{q}%", f"%{q}%", limit])
        return [_normalize_row(r) for r in cur.fetchall()]


def get_id_map(conn, db_type: str, ids: List[int]) -> List[Dict[str, Any]]:
    """Light id->goodreads_id map in ONE query (no author/genre hydration).

    Hot path for the ML clients: callers only need the mapping, not full books.
    On the full Goodreads MySQL schema, ``books.book_id`` IS ``goodreads_id``,
    so we can return the identity map without a cloud round-trip.
    """
    ids = [int(i) for i in ids if i is not None]
    if not ids:
        return []
    is_full = _is_full_schema(conn, db_type)
    if is_full and db_type == "mysql":
        return [{"id": i, "goodreads_id": i} for i in dict.fromkeys(ids)]
    placeholders = ", ".join(["%s"] * len(ids))
    with _cursor(conn) as cur:
        if is_full:
            cur.execute(_prepare_sql(f"SELECT book_id AS id, book_id AS goodreads_id FROM books WHERE book_id IN ({placeholders})", db_type), ids)
        else:
            cur.execute(_prepare_sql(f"SELECT id, goodreads_id FROM books WHERE id IN ({placeholders})", db_type), ids)
        return [_normalize_row(r) for r in cur.fetchall()]


def get_ids_by_goodreads_ids(conn, db_type: str, goodreads_ids: List[int]) -> Dict[int, int]:
    """Light goodreads_id -> web id map without hydrating full book rows."""
    gids = [int(i) for i in goodreads_ids if i is not None]
    if not gids:
        return {}
    is_full = _is_full_schema(conn, db_type)
    if is_full and db_type == "mysql":
        return {i: i for i in gids}
    placeholders = ", ".join(["%s"] * len(gids))
    with _cursor(conn) as cur:
        if is_full:
            cur.execute(_prepare_sql(f"SELECT book_id AS id, book_id AS goodreads_id FROM books WHERE book_id IN ({placeholders})", db_type), gids)
        else:
            cur.execute(_prepare_sql(f"SELECT id, goodreads_id FROM books WHERE goodreads_id IN ({placeholders})", db_type), gids)
        out: Dict[int, int] = {}
        for r in cur.fetchall():
            gid = _row_val(r, "goodreads_id", 1)
            wid = _row_val(r, "id", 0)
            if gid is not None and wid is not None:
                out[int(gid)] = int(wid)
        return out


def _book_row_cache_get(key: Tuple[str, str, str], book_id: int) -> Optional[Dict[str, Any]]:
    now = time.monotonic()
    with _TTL_CACHE_LOCK:
        hit = _BOOK_ROW_CACHE.get((*key, book_id))
    if hit and (now - hit[0] < _MYSQL_CATALOG_CACHE_TTL):
        return dict(hit[1])
    return None


def _book_row_cache_put(key: Tuple[str, str, str], row: Dict[str, Any]) -> None:
    bid = row.get("id")
    if bid is None:
        return
    now = time.monotonic()
    with _TTL_CACHE_LOCK:
        if len(_BOOK_ROW_CACHE) >= _BOOK_ROW_CACHE_MAX:
            _BOOK_ROW_CACHE.clear()
        _BOOK_ROW_CACHE[(*key, int(bid))] = (now, dict(row))


def get_books_batch(conn, db_type: str, ids: List[int]) -> List[Dict[str, Any]]:
    # Lay danh sach sach theo danh sach ID
    if not ids:
        return []
    is_full = _is_full_schema(conn, db_type)
    key = _conn_cache_key(conn, db_type) if is_full else None

    cached_rows: Dict[int, Dict[str, Any]] = {}
    missing_ids: List[int] = []
    if key is not None:
        for raw_id in ids:
            bid = int(raw_id)
            hit = _book_row_cache_get(key, bid)
            if hit is not None:
                cached_rows[bid] = hit
            elif bid not in missing_ids:
                missing_ids.append(bid)
    else:
        missing_ids = [int(i) for i in ids]

    if missing_ids:
        placeholders = ", ".join(["%s"] * len(missing_ids))
        with _cursor(conn) as cur:
            if is_full:
                sql = _prepare_sql(
                    f"{_FULL_BOOK_SELECT} WHERE b.book_id IN ({placeholders})",
                    db_type,
                )
                cur.execute(sql, missing_ids)
                fetched = _hydrate_full_books(cur, db_type, cur.fetchall())
            else:
                sql = _prepare_sql(
                    f"SELECT {_LEGACY_BOOK_COLUMNS} FROM books WHERE id IN ({placeholders})",
                    db_type,
                )
                cur.execute(sql, missing_ids)
                fetched = [_normalize_row(r) for r in cur.fetchall()]
        if key is not None:
            for row in fetched:
                _book_row_cache_put(key, row)
                if row.get("id") is not None:
                    cached_rows[int(row["id"])] = row
        else:
            return fetched

    if key is not None:
        result: List[Dict[str, Any]] = []
        seen: set[int] = set()
        for raw_id in ids:
            bid = int(raw_id)
            if bid in cached_rows and bid not in seen:
                seen.add(bid)
                result.append(cached_rows[bid])
        return result
    return []


def get_books_by_goodreads_ids(conn, db_type: str, goodreads_ids: List[int]) -> List[Dict[str, Any]]:
    """Hydrate catalog rows for hybrid-model edition IDs (book_id_csv / goodreads_id)."""
    if not goodreads_ids:
        return []
    if _is_full_schema(conn, db_type):
        return get_books_batch(conn, db_type, goodreads_ids)

    placeholders = ", ".join(["%s"] * len(goodreads_ids))
    sql = _prepare_sql(
        f"SELECT {_LEGACY_BOOK_COLUMNS} FROM books WHERE goodreads_id IN ({placeholders})",
        db_type,
    )
    with _cursor(conn) as cur:
        cur.execute(sql, goodreads_ids)
        return [_normalize_row(r) for r in cur.fetchall()]


def get_book_by_id(conn, db_type: str, book_id: int) -> Optional[Dict[str, Any]]:
    # Lay thong tin chi tiet mot cuon sach
    is_full = _is_full_schema(conn, db_type)
    key = _conn_cache_key(conn, db_type) if is_full else None
    if key is not None:
        hit = _book_row_cache_get(key, int(book_id))
        if hit is not None:
            return hit
    with _cursor(conn) as cur:
        if is_full:
            sql = _prepare_sql(
                f"{_FULL_BOOK_SELECT} WHERE b.book_id = %s LIMIT 1",
                db_type,
            )
            cur.execute(sql, [book_id])
            row = cur.fetchone()
            if not row:
                return None
            hydrated = _hydrate_full_books(cur, db_type, [row])[0]
            if key is not None:
                _book_row_cache_put(key, hydrated)
            return hydrated

        sql = _prepare_sql(
            f"""
            SELECT {_LEGACY_BOOK_COLUMNS}
            FROM books
            WHERE id = %s OR goodreads_id = %s
            ORDER BY CASE WHEN id = %s THEN 0 ELSE 1 END
            LIMIT 1
            """,
            db_type,
        )
        cur.execute(sql, [book_id, book_id, book_id])
        row = cur.fetchone()
        return _normalize_row(row) if row else None


def get_target_book_categories(conn, db_type: str, goodreads_id: int) -> List[str]:
    # Lay the loai cua cuon sach muc tieu
    is_full = _is_full_schema(conn, db_type)
    with _cursor(conn) as cur:
        if is_full:
            sql = _prepare_sql(
                "SELECT genres, votes FROM genres WHERE book_id = %s AND votes > 0 ORDER BY votes DESC",
                db_type,
            )
            cur.execute(sql, [goodreads_id])
            rows = cur.fetchall()
            entries = [
                (int(_row_val(r, "votes", 1) or 0), str(_row_val(r, "genres", 0)))
                for r in rows
                if _row_val(r, "genres", 0)
            ]
            ordered_tags, _, _ = _compute_genre_distribution(entries)
            return ordered_tags

        sql = _prepare_sql("SELECT category FROM book_categories WHERE book_id = %s", db_type)
        cur.execute(sql, [goodreads_id])
        return [str(_row_val(r, "category", 0)) for r in cur.fetchall() if _row_val(r, "category", 0)]


def _collapse_similar_by_work(
    rows: List[Dict[str, Any]],
    *,
    target_title: str,
    limit: int,
    max_per_author: int = 1,
) -> List[Dict[str, Any]]:
    """Drop seed-work editions and keep one row per work title / author surname."""
    import re

    try:
        from app.services.book_service import normalize_work_title
    except ImportError:
        _series_re = re.compile(
            r"\(([^()]+?)(?:,\s*|\s+)(?:#|Book\s+|Vol\.?\s+|Part\s+)\d+(?:[.\-]\d+)?\s*\)",
            re.IGNORECASE,
        )

        def normalize_work_title(title: Optional[str]) -> str:
            if not title:
                return ""
            s = _series_re.sub("", str(title))
            s = re.sub(r"\([^)]*\)", " ", s)
            return "".join(ch for ch in s.casefold() if ch.isalnum())

    def _surnames(author_name: Any) -> set[str]:
        out: set[str] = set()
        for part in re.split(r"[,;/&]+", str(author_name or "")):
            words = [
                w
                for w in re.findall(r"\w+", part.casefold(), flags=re.UNICODE)
                if len(w) > 2
            ]
            if words:
                out.add(words[-1])
        return out

    seed_key = normalize_work_title(target_title)
    seen: set[str] = {seed_key} if seed_key else set()
    seen_surnames: set[str] = set()
    out: List[Dict[str, Any]] = []
    for row in rows:
        raw_title = str(row.get("title") or "")
        key = normalize_work_title(raw_title)
        if key:
            if key in seen:
                continue
            if (
                seed_key
                and (" / " in raw_title or " | " in raw_title)
                and seed_key in key
            ):
                continue
            seen.add(key)
        surnames = _surnames(row.get("author_name"))
        if max_per_author > 0 and surnames:
            if surnames & seen_surnames:
                continue
            if max_per_author <= 1:
                seen_surnames |= surnames
        out.append(row)
        if len(out) >= limit:
            break
    return out


def get_similar_books(
    conn,
    db_type: str,
    target_id: int,
    author_name: str,
    language: str,
    book_tag_terms: List[str],
    preferred_tag_terms: List[str],
    normalized_tags: List[str],
    limit: int,
    target_title: str = "",
) -> List[Dict[str, Any]]:
    if _is_full_schema(conn, db_type):
        return _get_similar_books_full(
            conn, db_type, target_id, author_name, language,
            book_tag_terms, preferred_tag_terms, normalized_tags, limit,
            target_title=target_title,
        )

    # Tim cac cuon sach tuong dong theo the loai hoac tac gia (legacy)
    fetch_cap = max(limit * 6, limit)
    with _cursor(conn) as cur:
        if normalized_tags:
            placeholders = ", ".join(["%s"] * len(normalized_tags))
            score_parts = []
            score_params: List[Any] = []
            if book_tag_terms:
                b_placeholders = ", ".join(["%s"] * len(book_tag_terms))
                score_parts.append(
                    f"2 * (SELECT COUNT(DISTINCT c.category) FROM book_categories c "
                    f"WHERE c.book_id = b.goodreads_id "
                    f"AND LOWER(REPLACE(c.category, ' ', '-')) IN ({b_placeholders}))"
                )
                score_params.extend(book_tag_terms)
            if preferred_tag_terms:
                p_placeholders = ", ".join(["%s"] * len(preferred_tag_terms))
                score_parts.append(
                    f"(SELECT COUNT(DISTINCT c.category) FROM book_categories c "
                    f"WHERE c.book_id = b.goodreads_id "
                    f"AND LOWER(REPLACE(c.category, ' ', '-')) IN ({p_placeholders}))"
                )
                score_params.extend(preferred_tag_terms)
            match_score = " + ".join(score_parts) or "0"
            sql = f"""
                SELECT b.id, b.goodreads_id, b.title, b.author_name, b.description,
                       b.cover_url, b.isbn, b.isbn13, b.published_year, b.pages,
                       b.language, b.rating, b.ratings_count, b.publisher, b.tags,
                       b.trending_rank, b.price,
                       ({match_score}) AS matched_tag_score
                FROM books b
                WHERE b.id <> %s
                  AND EXISTS (
                      SELECT 1 FROM book_categories c
                      WHERE c.book_id = b.goodreads_id
                        AND LOWER(REPLACE(c.category, ' ', '-')) IN ({placeholders})
                  )
                ORDER BY matched_tag_score DESC, b.rating DESC, b.ratings_count DESC
                LIMIT %s
            """
            cur.execute(_prepare_sql(sql, db_type), [*score_params, target_id, *normalized_tags, fetch_cap])
        else:
            sql = f"""
                SELECT {_LEGACY_BOOK_COLUMNS}
                FROM books
                WHERE id <> %s AND (author_name = %s OR language = %s)
                ORDER BY CASE WHEN author_name = %s THEN 0 ELSE 1 END,
                         rating DESC, ratings_count DESC
                LIMIT %s
            """
            cur.execute(_prepare_sql(sql, db_type), [target_id, author_name, language, author_name, fetch_cap])
        rows = [_normalize_row(r) for r in cur.fetchall()]
        return _collapse_similar_by_work(rows, target_title=target_title, limit=limit)


def _get_similar_books_full(
    conn,
    db_type: str,
    target_id: int,
    author_name: str,
    language: str,
    book_tag_terms: List[str],
    preferred_tag_terms: List[str],
    normalized_tags: List[str],
    limit: int,
    target_title: str = "",
) -> List[Dict[str, Any]]:
    available_genres = _get_distinct_genres(conn, db_type)
    exact_book_genres = set(_match_genre_labels(book_tag_terms, available_genres))
    exact_pref_genres = set(_match_genre_labels(preferred_tag_terms, available_genres))
    matched_targets = list(dict.fromkeys(_match_genre_labels(normalized_tags, available_genres)))
    # Retrieve specific genres before broad umbrella genres ("fiction"/"non-fiction")
    # so mega-bestsellers in "fiction" do not crowd out true sub-genre neighbors.
    all_target_genres = [
        g for g in matched_targets if g.strip().lower() not in BROAD_GENRE_LABELS
    ] + [g for g in matched_targets if g.strip().lower() in BROAD_GENRE_LABELS]

    candidate_ids: List[int] = []
    seen_ids = {int(target_id)}
    same_author_ids: set = set()
    target_genre_weights: Dict[str, float] = {}

    def _add_candidate(bid: Any) -> None:
        if bid is None:
            return
        bid_int = int(bid)
        if bid_int not in seen_ids:
            seen_ids.add(bid_int)
            candidate_ids.append(bid_int)

    with _cursor(conn) as cur:
        cur.execute(
            _prepare_sql(
                "SELECT genres, votes FROM genres WHERE book_id = %s AND votes > 0 ORDER BY votes DESC",
                db_type,
            ),
            [target_id],
        )
        t_entries = [
            (int(_row_val(r, "votes", 1) or 0), str(_row_val(r, "genres", 0)))
            for r in cur.fetchall()
            if _row_val(r, "genres", 0)
        ]
        _, _, target_genre_weights = _compute_genre_distribution(t_entries)

        # 1. Track same-author IDs for scoring, but only keep a small slice in the
        # candidate pool so edition/translation floods do not crowd out genre neighbors.
        cur.execute(
            _prepare_sql("SELECT author_id FROM book_authors_map WHERE book_id = %s", db_type),
            [target_id],
        )
        target_aids = [str(_row_val(r, "author_id", 0)) for r in cur.fetchall() if _row_val(r, "author_id", 0)]
        same_author_cap = max(limit, 8)
        if target_aids:
            a_ph = ", ".join(["%s"] * len(target_aids))
            cur.execute(
                _prepare_sql(
                    f"SELECT book_id FROM book_authors_map WHERE author_id IN ({a_ph}) LIMIT %s",
                    db_type,
                ),
                [*target_aids, max(limit * 4, 40)],
            )
            same_author_added = 0
            for r in cur.fetchall():
                bid = _row_val(r, "book_id", 0)
                if bid is not None and int(bid) != int(target_id):
                    same_author_ids.add(int(bid))
                    if same_author_added < same_author_cap:
                        _add_candidate(bid)
                        same_author_added += 1

        # 2. Ung vien theo tung genre su dung idx_genres_genre_votes (genres, votes).
        # Over-fetch heavily: many top-voted rows are editions/translations of the
        # same few works and get collapsed later. Specific genres get full quota;
        # broad umbrella genres get a smaller quota when specific genres exist.
        per_genre_cap = max(limit * 12, 120)
        has_specific = any(g.strip().lower() not in BROAD_GENRE_LABELS for g in all_target_genres[:6])
        for gname in all_target_genres[:6]:
            g_cap = (
                max(limit * 4, 40)
                if (has_specific and gname.strip().lower() in BROAD_GENRE_LABELS)
                else per_genre_cap
            )
            cur.execute(
                _prepare_sql(
                    "SELECT book_id FROM genres WHERE genres = %s AND votes > 0 ORDER BY votes DESC LIMIT %s",
                    db_type,
                ),
                [gname, g_cap],
            )
            for r in cur.fetchall():
                _add_candidate(_row_val(r, "book_id", 0))

        # 3. Fallback theo language neu it ung vien
        if len(candidate_ids) < max(limit * 4, 40) and language:
            cur.execute(
                _prepare_sql(
                    "SELECT book_id FROM books WHERE book_id <> %s AND language_code = %s "
                    "ORDER BY ratings_count DESC LIMIT %s",
                    db_type,
                ),
                [target_id, language, max(limit * 12, 120)],
            )
            for r in cur.fetchall():
                _add_candidate(_row_val(r, "book_id", 0))

        if not candidate_ids:
            return []

        capped_ids = candidate_ids[: max(limit * 20, 240)]
        ph = ", ".join(["%s"] * len(capped_ids))
        cur.execute(
            _prepare_sql(f"{_FULL_BOOK_SELECT} WHERE b.book_id IN ({ph})", db_type),
            capped_ids,
        )
        hydrated = _hydrate_full_books(cur, db_type, cur.fetchall())

    idf_map = _genre_idf_map(conn, db_type)
    effective_target_weights = dict(target_genre_weights)
    for g in exact_book_genres:
        effective_target_weights.setdefault(g, 1.0 / max(len(exact_book_genres), 1))

    target_idf_vec: Dict[str, float] = {}
    t_norm_sq = 0.0
    for g, w in effective_target_weights.items():
        if w > 0:
            val = float(w) * float(idf_map.get(g, 1.0))
            target_idf_vec[g] = val
            t_norm_sq += val * val
    t_norm = math.sqrt(t_norm_sq) if t_norm_sq > 1e-12 else 0.0

    def _score(book: Dict[str, Any]) -> Tuple[float, int, float, float, int]:
        cand_weights: Dict[str, float] = dict(book.get("genre_weights") or {})
        if not cand_weights:
            b_tags = [str(t) for t in (book.get("tags") or []) if t]
            cand_weights = {g: 1.0 / len(b_tags) for g in b_tags} if b_tags else {}

        dot = 0.0
        c_norm_sq = 0.0
        pref_affinity = 0.0
        for g, w in cand_weights.items():
            if w <= 0:
                continue
            val = float(w) * float(idf_map.get(g, 1.0))
            c_norm_sq += val * val
            if g in target_idf_vec:
                dot += target_idf_vec[g] * val
            if g in exact_pref_genres:
                pref_affinity += val

        cosine_sim = (
            dot / (t_norm * math.sqrt(c_norm_sq))
            if (t_norm > 0.0 and c_norm_sq > 1e-12)
            else 0.0
        )
        tag_score = round(2.0 * cosine_sim + 0.5 * pref_affinity, 4)
        # Prefer different authors so Similar is not all editions/translations.
        other_author = 0 if int(book["id"]) in same_author_ids else 1
        rating = float(book.get("rating") or 0)
        rc = int(book.get("ratings_count") or 0)
        pop_genre_score = round(math.log1p(max(rc, 0)) * rating * max(cosine_sim, 0.05), 4)
        return (tag_score, other_author, pop_genre_score, rating, rc)

    hydrated.sort(key=_score, reverse=True)
    return _collapse_similar_by_work(hydrated, target_title=target_title, limit=limit)


def get_sample_reviews(conn, db_type: str, goodreads_id: int, limit: int) -> List[Dict[str, Any]]:
    # Lay cac review mau cho cuon sach
    is_full = _is_full_schema(conn, db_type)
    table_name = "reviews" if is_full else "sample_reviews"
    if is_full and db_type == "mysql":
        # Popular books can have 30k+ rows in `reviews`; ORDER BY date_added
        # forces a filesort that exceeds the 5s read timeout. Fetch a bounded
        # slice via idx_reviews_book_id (~90ms) and sort in Python.
        fetch_cap = max(int(limit) * 4, 48)
        sql = _prepare_sql(
            f"""
            SELECT review_id, user_id, rating, review_text, date_added
            FROM {table_name}
            WHERE book_id = %s
            LIMIT %s
            """,
            db_type,
        )
        with _cursor(conn) as cur:
            cur.execute(sql, [goodreads_id, fetch_cap])
            rows = [_normalize_row(r) for r in cur.fetchall()]
        rows.sort(key=lambda r: str(r.get("date_added") or ""), reverse=True)
        rows = rows[:limit]
    else:
        sql = _prepare_sql(
            f"""
            SELECT review_id, user_id, rating, review_text, date_added
            FROM {table_name}
            WHERE book_id = %s
            ORDER BY date_added DESC
            LIMIT %s
            """,
            db_type,
        )
        with _cursor(conn) as cur:
            cur.execute(sql, [goodreads_id, limit])
            rows = [_normalize_row(r) for r in cur.fetchall()]
    for r in rows:
        dt = r.get("date_added")
        if isinstance(dt, (datetime, date)):
            r["date_added"] = dt.isoformat(sep=" ")
        elif dt is not None and not isinstance(dt, str):
            r["date_added"] = str(dt)
    return rows


def get_categories_summary(conn, db_type: str, limit: int = 50) -> List[Dict[str, Any]]:
    # Lay thong ke top the loai
    is_full = _is_full_schema(conn, db_type)
    key = _conn_cache_key(conn, db_type)
    if is_full and key is not None:
        with _TTL_CACHE_LOCK:
            hit = _CATEGORIES_SUMMARY_CACHE.get(key)
        if hit and (time.monotonic() - hit[0] < _MYSQL_CATALOG_CACHE_TTL):
            return hit[1][:limit]
        try:
            from app.core.redis_client import cache_get_json
            rcached = cache_get_json(f"catalog:categories_summary:{key}")
            if isinstance(rcached, list) and rcached:
                with _TTL_CACHE_LOCK:
                    _CATEGORIES_SUMMARY_CACHE[key] = (time.monotonic(), rcached)
                with _SCHEMA_CACHE_LOCK:
                    if key not in _DISTINCT_GENRES_CACHE:
                        _DISTINCT_GENRES_CACHE[key] = [str(r["category"]) for r in rcached if r.get("category")]
                return rcached[:limit]
        except Exception:
            pass

    if is_full and db_type == "mysql":
        # Full-table GROUP BY over 3.4M rows in `genres` exceeds the 5s read_timeout.
        # Aggregate genres over the top 20k most-rated books via idx_books_ratings_avg
        # + PRIMARY(book_id, genres); fast (<500ms) and cached in Redis for 24h.
        sql = _prepare_sql(
            """
            SELECT g.genres AS category, COUNT(*) AS count
            FROM (
                SELECT book_id
                FROM books FORCE INDEX (idx_books_ratings_avg)
                ORDER BY ratings_count DESC
                LIMIT 20000
            ) b
            JOIN genres g ON g.book_id = b.book_id
            WHERE g.votes > 0
            GROUP BY g.genres
            ORDER BY count DESC
            LIMIT %s
            """,
            db_type,
        )
    elif is_full:
        sql = _prepare_sql(
            """
            SELECT genres AS category, COUNT(*) AS count
            FROM genres
            WHERE votes > 0
            GROUP BY genres
            ORDER BY count DESC
            LIMIT %s
            """,
            db_type,
        )
    else:
        sql = _prepare_sql(
            """
            SELECT category, COUNT(*) AS count
            FROM book_categories
            GROUP BY category
            ORDER BY count DESC
            LIMIT %s
            """,
            db_type,
        )
    with _cursor(conn) as cur:
        cur.execute(sql, [50 if (is_full and key is not None) else limit])
        rows = [_normalize_row(r) for r in cur.fetchall()]

    if is_full and key is not None:
        with _TTL_CACHE_LOCK:
            _CATEGORIES_SUMMARY_CACHE[key] = (time.monotonic(), rows)
        with _SCHEMA_CACHE_LOCK:
            if key not in _DISTINCT_GENRES_CACHE and rows:
                _DISTINCT_GENRES_CACHE[key] = [str(r["category"]) for r in rows if r.get("category")]
        try:
            from app.core.redis_client import cache_set_json
            cache_set_json(f"catalog:categories_summary:{key}", rows, 86400)
        except Exception:
            pass
        return rows[:limit]
    return rows


def get_database_stats(conn, db_type: str) -> Dict[str, Any]:
    # Lay thong ke tong quat ve CSDL
    is_full = _is_full_schema(conn, db_type)
    key = _conn_cache_key(conn, db_type)
    if is_full and key is not None:
        with _TTL_CACHE_LOCK:
            hit = _STATS_CACHE.get(key)
        if hit and (time.monotonic() - hit[0] < _MYSQL_CATALOG_CACHE_TTL):
            return hit[1]

    with _cursor(conn) as cur:
        cur.execute("SELECT COUNT(*) AS total FROM books;")
        r1 = cur.fetchone()
        total = int(r1["total"] if isinstance(r1, dict) else r1[0])

        if is_full:
            cur.execute("SELECT COUNT(*) AS total FROM genres;")
            r2 = cur.fetchone()
            cat_total = int(r2["total"] if isinstance(r2, dict) else r2[0])
            cur.execute("SELECT AVG(average_rating) AS avg_rating FROM books WHERE ratings_count > 0;")
        else:
            cur.execute("SELECT COUNT(*) AS total FROM book_categories;")
            r2 = cur.fetchone()
            cat_total = int(r2["total"] if isinstance(r2, dict) else r2[0])
            cur.execute("SELECT AVG(rating) AS avg_rating FROM books WHERE ratings_count > 0;")

        r3 = cur.fetchone()
        avg_rating = r3["avg_rating"] if isinstance(r3, dict) else r3[0]

    stats = {
        "total_books": total,
        "total_category_tags": cat_total,
        "avg_rating": round(float(avg_rating or 0), 2),
    }
    if is_full and key is not None:
        with _TTL_CACHE_LOCK:
            _STATS_CACHE[key] = (time.monotonic(), stats)
    return stats


def get_popular_authors(conn, db_type: str, limit: int = 12) -> List[Dict[str, Any]]:
    """Return popular authors with book counts, ratings totals, top_book, and sample_books."""
    safe_limit = max(1, min(int(limit), 50))
    is_full = _is_full_schema(conn, db_type)
    key = _conn_cache_key(conn, db_type)
    if key is not None:
        with _TTL_CACHE_LOCK:
            hit = _POPULAR_AUTHORS_CACHE.get(key)
        if hit and (time.monotonic() - hit[0] < _MYSQL_CATALOG_CACHE_TTL):
            return hit[1][:safe_limit]

    fetch_limit = 24 if key is not None else safe_limit
    items: List[Dict[str, Any]] = []

    with _cursor(conn) as cur:
        if is_full:
            force_idx = "FORCE INDEX (idx_books_ratings_avg)" if db_type == "mysql" else ""
            sql = _prepare_sql(
                f"""
                SELECT a.author_id, a.name AS author_name,
                       COUNT(DISTINCT b.book_id) AS book_count,
                       COALESCE(SUM(b.ratings_count), 0) AS total_ratings,
                       COALESCE(AVG(b.average_rating), 0) AS avg_rating
                FROM (
                    SELECT book_id, ratings_count, average_rating
                    FROM books {force_idx}
                    ORDER BY ratings_count DESC, average_rating DESC
                    LIMIT 500
                ) b
                JOIN book_authors_map bam ON bam.book_id = b.book_id
                JOIN authors a ON a.author_id = bam.author_id
                WHERE COALESCE(bam.role, '') = ''
                GROUP BY a.author_id, a.name
                HAVING COUNT(DISTINCT b.book_id) >= 1
                ORDER BY total_ratings DESC, avg_rating DESC
                LIMIT %s
                """,
                db_type,
            )
            cur.execute(sql, [fetch_limit])
            author_rows = [_normalize_row(r) for r in cur.fetchall()]
            if not author_rows:
                sql_any = _prepare_sql(
                    f"""
                    SELECT a.author_id, a.name AS author_name,
                           COUNT(DISTINCT b.book_id) AS book_count,
                           COALESCE(SUM(b.ratings_count), 0) AS total_ratings,
                           COALESCE(AVG(b.average_rating), 0) AS avg_rating
                    FROM (
                        SELECT book_id, ratings_count, average_rating
                        FROM books {force_idx}
                        ORDER BY ratings_count DESC, average_rating DESC
                        LIMIT 500
                    ) b
                    JOIN book_authors_map bam ON bam.book_id = b.book_id
                    JOIN authors a ON a.author_id = bam.author_id
                    GROUP BY a.author_id, a.name
                    ORDER BY total_ratings DESC, avg_rating DESC
                    LIMIT %s
                    """,
                    db_type,
                )
                cur.execute(sql_any, [fetch_limit])
                author_rows = [_normalize_row(r) for r in cur.fetchall()]

            # Batch: fetch every author's books in ONE JOIN query, group in Python.
            author_ids = [
                str(ar.get("author_id") or "").strip()
                for ar in author_rows
                if str(ar.get("author_id") or "").strip() and str(ar.get("author_name") or "").strip()
            ]
            by_author: dict[str, list] = {aid: [] for aid in author_ids}
            if author_ids:
                a_ph = ", ".join(["%s"] * len(author_ids))
                # Top-4 books per author via window function over the 2000 most-rated
                # books: avoids scanning/hydrating every book of prolific authors.
                top_sql = _prepare_sql(
                    f"""
                    SELECT t.author_id, t.book_id
                    FROM (
                        SELECT bam.author_id AS author_id, b.book_id AS book_id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY bam.author_id
                                   ORDER BY b.ratings_count DESC, b.average_rating DESC
                               ) AS rn
                        FROM (
                            SELECT book_id, ratings_count, average_rating
                            FROM books {force_idx}
                            ORDER BY ratings_count DESC, average_rating DESC
                            LIMIT 2000
                        ) b
                        JOIN book_authors_map bam ON bam.book_id = b.book_id
                        WHERE bam.author_id IN ({a_ph})
                    ) t
                    WHERE t.rn <= 4
                    """,
                    db_type,
                )
                cur.execute(top_sql, author_ids)
                links = [
                    (str(_row_val(r, "author_id", 0) or "").strip(), _row_val(r, "book_id", 1))
                    for r in cur.fetchall()
                ]
                top_book_ids = list({int(b) for _, b in links if b is not None})
                if top_book_ids:
                    b_ph = ", ".join(["%s"] * len(top_book_ids))
                    book_sql = _prepare_sql(
                        f"""
                        SELECT b.book_id AS id, b.book_id AS goodreads_id, b.title AS title,
                               NULL AS author_name, '' AS description, b.image_url AS cover_url,
                               b.isbn AS isbn, b.isbn13 AS isbn13, b.publication_year AS published_year,
                               b.num_pages AS pages, b.language_code AS language, b.average_rating AS rating,
                               b.ratings_count AS ratings_count, b.publisher AS publisher, NULL AS tags,
                               NULL AS trending_rank, NULL AS price
                        FROM books b
                        WHERE b.book_id IN ({b_ph})
                        """,
                        db_type,
                    )
                    cur.execute(book_sql, top_book_ids)
                    row_by_id = {
                        int(r["id"]): r
                        for r in _hydrate_full_books(cur, db_type, cur.fetchall())
                        if r.get("id") is not None
                    }
                    for aid, bid in links:
                        row = row_by_id.get(int(bid)) if bid is not None else None
                        if row is not None and aid in by_author and len(by_author[aid]) < 4:
                            by_author[aid].append(row)
            for ar in author_rows:
                aid = str(ar.get("author_id") or "").strip()
                aname = str(ar.get("author_name") or "").strip()
                if not aid or not aname:
                    continue
                sample_books = by_author.get(aid, [])
                items.append(
                    {
                        "author_name": aname,
                        "book_count": int(ar.get("book_count") or 0),
                        "total_ratings": int(ar.get("total_ratings") or 0),
                        "avg_rating": round(float(ar.get("avg_rating") or 0), 2),
                        "top_book": sample_books[0] if sample_books else None,
                        "sample_books": sample_books,
                    }
                )
        else:
            sql = _prepare_sql(
                """
                SELECT author_name,
                       COUNT(*) AS book_count,
                       COALESCE(SUM(ratings_count), 0) AS total_ratings,
                       COALESCE(AVG(rating), 0) AS avg_rating
                FROM books
                WHERE author_name IS NOT NULL AND TRIM(author_name) <> ''
                GROUP BY author_name
                ORDER BY total_ratings DESC, avg_rating DESC
                LIMIT %s
                """,
                db_type,
            )
            cur.execute(sql, [fetch_limit])
            author_rows = [_normalize_row(r) for r in cur.fetchall()]
            for ar in author_rows:
                aname = str(ar.get("author_name") or "").strip()
                if not aname:
                    continue
                cur.execute(
                    _prepare_sql(
                        f"""
                        SELECT {_LEGACY_BOOK_COLUMNS}
                        FROM books
                        WHERE author_name = %s
                        ORDER BY ratings_count DESC, rating DESC
                        LIMIT 4
                        """,
                        db_type,
                    ),
                    [aname],
                )
                sample_books = [_normalize_row(r) for r in cur.fetchall()]
                items.append(
                    {
                        "author_name": aname,
                        "book_count": int(ar.get("book_count") or 0),
                        "total_ratings": int(ar.get("total_ratings") or 0),
                        "avg_rating": round(float(ar.get("avg_rating") or 0), 2),
                        "top_book": sample_books[0] if sample_books else None,
                        "sample_books": sample_books,
                    }
                )

    if key is not None and items:
        with _TTL_CACHE_LOCK:
            _POPULAR_AUTHORS_CACHE[key] = (time.monotonic(), items)
    return items[:safe_limit]


def _has_reviews_user_index(conn, db_type: str) -> bool:
    if db_type != "mysql":
        return True
    key = _conn_cache_key(conn, db_type)
    if key is not None:
        with _SCHEMA_CACHE_LOCK:
            cached = _REVIEWS_USER_IDX_CACHE.get(key)
        if cached is not None:
            return cached
    has_idx = False
    try:
        with _cursor(conn) as cur:
            cur.execute("SHOW INDEX FROM `reviews` WHERE Column_name = 'user_id'")
            has_idx = cur.fetchone() is not None
    except Exception:
        has_idx = False
    if key is not None:
        with _SCHEMA_CACHE_LOCK:
            _REVIEWS_USER_IDX_CACHE[key] = has_idx
    return has_idx


def get_co_reviewed_book_ids(conn, db_type: str, goodreads_id: int, limit: int = 24) -> List[int]:
    """Return book IDs reviewed by the same reviewers as goodreads_id."""
    if goodreads_id is None:
        return []
    safe_limit = max(1, min(int(limit), 100))
    is_full = _is_full_schema(conn, db_type)
    if is_full and db_type == "mysql" and not _has_reviews_user_index(conn, db_type):
        return []
    table_name = "reviews" if is_full else "sample_reviews"
    try:
        with _cursor(conn) as cur:
            cur.execute(
                _prepare_sql(
                    f"""
                    SELECT DISTINCT user_id
                    FROM {table_name}
                    WHERE book_id = %s AND rating >= 4
                    LIMIT 15
                    """,
                    db_type,
                ),
                [goodreads_id],
            )
            user_ids = [
                _row_val(r, "user_id", 0)
                for r in cur.fetchall()
                if _row_val(r, "user_id", 0) is not None
            ]
            if not user_ids:
                return []
            ph = ", ".join(["%s"] * len(user_ids))
            cur.execute(
                _prepare_sql(
                    f"""
                    SELECT book_id
                    FROM {table_name}
                    WHERE user_id IN ({ph}) AND book_id <> %s AND rating >= 4
                    LIMIT 200
                    """,
                    db_type,
                ),
                [*user_ids, goodreads_id],
            )
            counts: Dict[int, int] = {}
            for r in cur.fetchall():
                bid = _row_val(r, "book_id", 0)
                if bid is not None:
                    bid_int = int(bid)
                    counts[bid_int] = counts.get(bid_int, 0) + 1
            raw_gids = [
                bid for bid, _ in sorted(counts.items(), key=lambda x: x[1], reverse=True)
            ][:safe_limit]
            if not raw_gids:
                return []
            if is_full:
                return raw_gids
            rows = get_books_by_goodreads_ids(conn, db_type, raw_gids)
            return [int(r["id"]) for r in rows if r.get("id") is not None][:safe_limit]
    except Exception:
        return []
