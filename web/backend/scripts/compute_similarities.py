"""Offline job: precompute book_similarity from tag/category overlap and behavioral co-occurrence."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from itertools import combinations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.database import get_conn  # noqa: E402
import app.repositories.book_repo as repo  # noqa: E402


def _tags(raw) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, list):
        return {str(x).strip().lower() for x in raw if str(x).strip()}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return {str(x).strip().lower() for x in parsed if str(x).strip()}
        except Exception:
            return {t.strip().lower() for t in raw.split(",") if t.strip()}
    return set()


def cosine(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / math.sqrt(len(a) * len(b))


def _to_int(val) -> int | None:
    if val is None:
        return None
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


def _load_books(conn, db_type: str, limit: int) -> list[dict]:
    books: list[dict] = []
    chunk_size = min(500, max(1, limit))
    offset = 0
    while len(books) < limit:
        batch_limit = min(chunk_size, limit - len(books))
        _, rows = repo.get_books_paginated(
            conn, db_type, limit=batch_limit, offset=offset, sort="ratings_count"
        )
        if not rows:
            break
        for r in rows:
            bid = _to_int(r.get("id"))
            if bid is None:
                continue
            books.append(
                {
                    "id": bid,
                    "tags": _tags(r.get("tags")),
                    "author": (r.get("author_name") or "").strip() or None,
                }
            )
        if len(rows) < batch_limit:
            break
        offset += len(rows)
    return books


def _add_cooccurrence(
    co_scores: dict[int, dict[int, float]],
    grouped_books: dict[str, set[int]],
    weight: float,
) -> None:
    for bids in grouped_books.values():
        if len(bids) < 2:
            continue
        for a, b in combinations(sorted(bids), 2):
            co_scores[a][b] += weight
            co_scores[b][a] += weight


def _load_behavioral_cooccurrence(conn, valid_ids: set[int]) -> dict[int, dict[int, float]]:
    co_scores: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))

    # 1. Co-purchased items in order_items
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT order_id, book_id FROM order_items LIMIT 20000")
            orders_map: dict[str, set[int]] = defaultdict(set)
            for row in cur.fetchall():
                oid = repo._row_val(row, "order_id", 0)
                bid = _to_int(repo._row_val(row, "book_id", 1))
                if oid is not None and bid is not None and bid in valid_ids:
                    orders_map[str(oid)].add(bid)
            _add_cooccurrence(co_scores, orders_map, 0.40)
    except Exception:
        pass

    # 2. Co-reviewed positively in user_reviews
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, book_id FROM user_reviews WHERE rating >= 4 LIMIT 20000")
            reviews_map: dict[str, set[int]] = defaultdict(set)
            for row in cur.fetchall():
                uid = repo._row_val(row, "user_id", 0)
                bid = _to_int(repo._row_val(row, "book_id", 1))
                if uid is not None and bid is not None and bid in valid_ids:
                    reviews_map[str(uid)].add(bid)
            _add_cooccurrence(co_scores, reviews_map, 0.25)
    except Exception:
        pass

    # 3. Co-viewed in browsing_history
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, session_id, book_id FROM browsing_history LIMIT 20000")
            views_map: dict[str, set[int]] = defaultdict(set)
            for row in cur.fetchall():
                uid = repo._row_val(row, "user_id", 0)
                sid = repo._row_val(row, "session_id", 1)
                bid = _to_int(repo._row_val(row, "book_id", 2))
                actor = f"u:{uid}" if uid else (f"s:{sid}" if sid else None)
                if actor and bid is not None and bid in valid_ids:
                    views_map[actor].add(bid)
            _add_cooccurrence(co_scores, views_map, 0.15)
    except Exception:
        pass

    return co_scores


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=5000)
    parser.add_argument("--top-k", type=int, default=12)
    args = parser.parse_args()

    db_type, conn = get_conn()
    try:
        books = _load_books(conn, db_type, args.limit)
        id_to_idx = {b["id"]: i for i, b in enumerate(books)}
        valid_ids = set(id_to_idx.keys())
        co_scores = _load_behavioral_cooccurrence(conn, valid_ids)

        # Inverted index for candidate generation
        tag_index: dict[str, list[int]] = defaultdict(list)
        author_index: dict[str, list[int]] = defaultdict(list)
        for i, b in enumerate(books):
            for t in b["tags"]:
                tag_index[t].append(i)
            if b["author"] and b["author"] != "Unknown Author":
                author_index[b["author"]].append(i)

        pairs: list[tuple[int, int, float]] = []
        for i, b in enumerate(books):
            bid = b["id"]
            candidates: set[int] = set()
            for t in b["tags"]:
                for j in tag_index[t]:
                    if j != i:
                        candidates.add(j)
            if b["author"] and b["author"] in author_index:
                for j in author_index[b["author"]]:
                    if j != i:
                        candidates.add(j)
            for other_id in co_scores.get(bid, {}):
                j = id_to_idx.get(other_id)
                if j is not None and j != i:
                    candidates.add(j)

            scored: list[tuple[int, float]] = []
            for j in candidates:
                other = books[j]
                other_id = other["id"]
                score = cosine(b["tags"], other["tags"])
                if b["author"] and b["author"] != "Unknown Author" and b["author"] == other["author"]:
                    score += 0.15
                score += co_scores.get(bid, {}).get(other_id, 0.0)
                if score > 0:
                    scored.append((other_id, round(float(score), 6)))
            scored.sort(key=lambda x: x[1], reverse=True)
            for sim_id, score in scored[: args.top_k]:
                pairs.append((bid, sim_id, score))

        with conn.cursor() as cur:
            cur.execute("DELETE FROM book_similarity")
            if pairs:
                sql = (
                    "INSERT INTO book_similarity (book_id, similar_book_id, score) VALUES (%s, %s, %s)"
                    if db_type == "mysql"
                    else "INSERT INTO book_similarity (book_id, similar_book_id, score) VALUES (?, ?, ?)"
                )
                cur.executemany(sql, pairs)
            if hasattr(conn, "commit"):
                conn.commit()
        print(f"[similarity] wrote {len(pairs)} edges for {len(books)} books")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
