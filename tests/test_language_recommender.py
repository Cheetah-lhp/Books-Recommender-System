from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

MODEL_ROOT = Path(__file__).resolve().parents[1] / "model"
if str(MODEL_ROOT) not in sys.path:
    sys.path.insert(0, str(MODEL_ROOT))

from books_recommender.data.languages import (  # noqa: E402
    language_variants,
    normalize_language_code,
    normalize_language_list,
    parse_accept_language,
)
from books_recommender.evaluation.metrics import (  # noqa: E402
    fulfillment_rate,
    language_evaluation_summary,
    wrong_language_rate,
)


def test_language_normalization_and_accept_language():
    assert normalize_language_code("eng") == "en"
    assert normalize_language_code("en-US") == "en"
    assert normalize_language_code("vie") == "vi"
    assert normalize_language_code("vi_VN") == "vi"
    assert normalize_language_code("spa") == "es"
    assert normalize_language_code("und") is None
    assert normalize_language_code("mul") is None
    assert normalize_language_code("en,fr") is None

    assert normalize_language_list(["eng", "en-GB", "vi-VN", "und", "vi"]) == ["en", "vi"]
    assert parse_accept_language("fr-FR;q=0.5, vi-VN,vi;q=0.9, en-US;q=0.8") == ["vi", "en", "fr"]
    assert "eng" in language_variants("en")
    assert "en" in language_variants("eng")


def test_language_evaluation_metrics():
    assert wrong_language_rate(["en", "eng", "vi"], ["en"]) == pytest.approx(1 / 3)
    assert fulfillment_rate([5, 3, 5, 0], k=5) == pytest.approx(0.5)

    summary = language_evaluation_summary(
        [
            {
                "allowed_languages": ["vi"],
                "primary_language": "vi",
                "recommended_languages": ["vi", "vi"],
            },
            {
                "allowed_languages": ["vi"],
                "primary_language": "vi",
                "recommended_languages": ["vi"],
            },
            {
                "allowed_languages": ["en"],
                "primary_language": "en",
                "recommended_languages": ["en", "ru"],
            },
        ],
        k=2,
    )
    assert summary["wrong_language_rate@2"] == pytest.approx(0.2)
    assert summary["language_match_rate@2"] == pytest.approx(0.8)
    assert summary["fulfillment_rate@2"] == pytest.approx(2 / 3)
    assert summary["language/vi/fulfillment_rate@2"] == pytest.approx(0.5)
    assert summary["language/vi/wrong_language_rate@2"] == pytest.approx(0.0)
    assert summary["language/en/fulfillment_rate@2"] == pytest.approx(1.0)
    assert summary["language/en/wrong_language_rate@2"] == pytest.approx(0.5)


def test_demo_recommender_language_mask_edition_and_soft_boost(tmp_path: Path):
    np = pytest.importorskip("numpy")
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    from books_recommender.serving.runtime import DemoRecommender

    bundle = tmp_path / "serving"
    for sub in ("items", "aliases", "als_items", "work_languages"):
        (bundle / sub).mkdir(parents=True, exist_ok=True)

    # 3 works:
    # - item_idx 1 (work w1): canonical English (101) + Vietnamese translation (102), high popularity
    # - item_idx 2 (work w2): Russian only (201), highest popularity
    # - item_idx 3 (work w3): English only (301), medium popularity
    items_table = pa.table(
        {
            "item_idx": [1, 2, 3],
            "work_id": ["w1", "w2", "w3"],
            "canonical_book_id": [101, 201, 301],
            "title": ["Harry Potter", "Russian Novel", "English Novel"],
            "genres": [["fantasy"], ["fiction"], ["fantasy"]],
            "language_code": ["en", "ru", "en"],
            "features": [
                {"type": 0, "size": 4, "indices": [0], "values": [1.0]},
                {"type": 0, "size": 4, "indices": [1], "values": [1.0]},
                {"type": 0, "size": 4, "indices": [0], "values": [1.0]},
            ],
            "popularity": [5.0, 10.0, 3.0],
        }
    )
    pq.write_table(items_table, bundle / "items" / "part-0.parquet")

    aliases_table = pa.table(
        {
            "source_book_id": ["101", "102", "201", "301"],
            "item_idx": [1, 1, 2, 3],
        }
    )
    pq.write_table(aliases_table, bundle / "aliases" / "part-0.parquet")

    work_langs_table = pa.table(
        {
            "item_idx": [1, 1, 2, 3],
            "language_code": ["en", "vi", "ru", "en"],
            "source_book_id": ["101", "102", "201", "301"],
        }
    )
    pq.write_table(work_langs_table, bundle / "work_languages" / "part-0.parquet")

    als_table = pa.table(
        {
            "id": [1, 2, 3],
            "features": [[1.0, 0.0], [1.0, 0.5], [0.5, 0.0]],
        }
    )
    pq.write_table(als_table, bundle / "als_items" / "part-0.parquet")

    manifest = {
        "version": 1,
        "run_id": "test-run",
        "book_id_namespace": "book_id_csv",
        "items": 3,
        "num_features": 4,
        "max_history": 10,
        "als_candidates": 10,
        "content_candidates": 10,
        "als": {"rank": 2, "reg_param": 0.05, "alpha": 20.0},
        "hybrid": {
            "als_weight": 0.70,
            "content_weight": 0.25,
            "popularity_weight": 0.05,
            "cold_content_weight": 0.90,
            "cold_popularity_weight": 0.10,
            "popularity_candidates": 10,
        },
        "language": {"history_boost": 0.20, "browser_boost": 0.10, "min_books": 1},
        "available_languages": [
            {"code": "en", "count": 2},
            {"code": "vi", "count": 1},
            {"code": "ru", "count": 1},
        ],
    }
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    engine = DemoRecommender(bundle)

    # Case 4: User selects Vietnamese -> Harry Potter returns edition 102 (vi), Russian Novel (201) is excluded.
    res_vi = engine.recommend({"preferences": {"languages": ["vi"]}}, {}, limit=10)
    assert [b["id"] for b in res_vi["books"]] == ["102"]
    assert res_vi["books"][0]["language"] == "vi"

    # Case 2: Temporary English overrides saved Vietnamese without mutating saved preference.
    res_temp_en = engine.recommend(
        {
            "preferences": {"languages": ["vi"]},
            "temporary_languages": ["en"],
        },
        {},
        limit=10,
    )
    assert [b["id"] for b in res_temp_en["books"]] == ["101", "301"]
    assert all(b["language"] == "en" for b in res_temp_en["books"])

    # Case 1 & 3: Browser language is soft preference only (does not exclude Russian Novel).
    res_browser = engine.recommend({"browser_languages": ["vi"]}, {}, limit=10)
    ids_browser = [b["id"] for b in res_browser["books"]]
    assert "201" in ids_browser
    assert "102" in ids_browser
    assert np.isfinite(res_browser["books"][0]["score"])
