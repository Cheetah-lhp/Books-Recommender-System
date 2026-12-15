"""Unit tests for prewarm_cache related-ID parsing helpers."""

import json
import sys
from pathlib import Path

# scripts/ is not a package; load module by path for tests.
_SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import prewarm_cache  # noqa: E402


def test_parse_related_ids_from_amazon_recs_order():
    payload = {
        "customers_also_bought": {"books": [{"id": 10}, {"id": 11}]},
    }
    body = json.dumps(payload).encode("utf-8")
    assert prewarm_cache.parse_related_ids_from_amazon_recs(body) == [10, 11]


def test_parse_related_ids_from_similar_list():
    body = json.dumps([{"id": 5}, {"id": 6}]).encode("utf-8")
    assert prewarm_cache.parse_related_ids_from_similar(body) == [5, 6]


def test_merge_related_ids_prefers_amazon_then_similar():
    assert prewarm_cache.merge_related_ids([1, 2], [2, 3]) == [1, 2, 3]


def test_accumulate_neighbor_ids_respects_root_and_cap():
    neighbors: list[int] = []
    seen: set[int] = set()
    roots = {1, 2}
    full = prewarm_cache.accumulate_neighbor_ids(neighbors, seen, roots, [1, 3, 4], 2)
    assert neighbors == [3, 4]
    assert full is True


def test_collect_neighbor_ids_from_roots_follows_popular_rank():
    book_ids = [100, 200, 300]
    related_by_root = {
        300: [3001, 3002],
        100: [1001, 1002],
        200: [2001],
    }
    neighbors = prewarm_cache.collect_neighbor_ids_from_roots(
        book_ids,
        related_by_root,
        set(book_ids),
        related_limit=2,
    )
    assert neighbors == [1001, 1002]