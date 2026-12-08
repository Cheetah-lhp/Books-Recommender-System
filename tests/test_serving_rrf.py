"""RRF serving matches the selected offline formula and tie behavior."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.serving.rrf import reciprocal_rank_scores  # noqa: E402


def test_selected_weights_sum_source_ranks():
    scores = reciprocal_rank_scores({
        "als": [10, 20], "content": [20, 30], "popularity": [30, 20],
    })
    assert scores[20] == pytest.approx(0.35 / 62 + 0.25 / 61 + 0.40 / 62)
    assert scores[20] > scores[30] > scores[10]


def test_duplicate_source_item_is_counted_once():
    scores = reciprocal_rank_scores({"als": [10, 10], "content": [], "popularity": []})
    assert scores == {10: pytest.approx(0.35 / 61)}
