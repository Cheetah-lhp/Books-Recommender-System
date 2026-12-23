"""Unit tests for vote-weighted genre denoising, Bayesian shrinkage, IDF, and SQLite book_repo."""

from __future__ import annotations

import math
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "model"))
sys.path.insert(0, str(ROOT / "web" / "backend"))

from books_recommender.data.genres import (  # noqa: E402
    compute_genre_distribution,
    compute_idf_weights,
    l2_normalize_genre_vector,
    select_primary_genre,
)
from app.repositories import book_repo  # noqa: E402


class GenreDistributionTests(unittest.TestCase):
    def test_filters_non_positive_and_crowd_noise_while_renormalizing(self):
        # Real Goodreads pattern: 266 non-fiction votes + tiny 3-vote crowd noise + negative vote
        raw = {
            "non-fiction": 266,
            "fiction": 33,
            "poetry": 3,
            "children": 3,
            "romance": -4,
            "young-adult": 0,
        }
        shares, weights = compute_genre_distribution(raw, min_share=0.05, smoothing_votes=10.0)
        self.assertEqual(list(shares.keys()), ["non-fiction", "fiction"])
        self.assertNotIn("poetry", shares)
        self.assertNotIn("romance", shares)
        self.assertAlmostEqual(sum(shares.values()), 1.0, places=6)
        # Confidence factor uses total positive votes (266 + 33 + 3 + 3 = 305): 305 / 315
        expected_conf = 305.0 / 315.0
        self.assertAlmostEqual(sum(weights.values()), expected_conf, places=6)
        self.assertGreater(weights["non-fiction"], weights["fiction"] * 7)

    def test_niche_low_vote_books_retain_legitimate_genres_with_shrinkage(self):
        _, w_single = compute_genre_distribution({"poetry": 1}, smoothing_votes=10.0)
        _, w_strong = compute_genre_distribution({"poetry": 200}, smoothing_votes=10.0)
        self.assertAlmostEqual(w_single["poetry"], 1.0 / 11.0, places=6)
        self.assertAlmostEqual(w_strong["poetry"], 200.0 / 210.0, places=6)
        self.assertLess(w_single["poetry"], 0.15)
        self.assertGreater(w_strong["poetry"], 0.90)

    def test_primary_genre_promotes_specific_subgenre_over_broad_fiction(self):
        shares, _ = compute_genre_distribution(
            {"fiction": 120, "mystery, thriller, crime": 65, "romance": 15}
        )
        # mystery share = 65 / 200 = 0.325 >= 0.20 -> promoted ahead of broad 'fiction'
        self.assertEqual(select_primary_genre(shares, promote_share=0.20), "mystery, thriller, crime")

        pure_fiction_shares, _ = compute_genre_distribution({"fiction": 180, "romance": 15})
        # romance share = 15 / 195 = 0.077 < 0.20 -> remains 'fiction'
        self.assertEqual(select_primary_genre(pure_fiction_shares, promote_share=0.20), "fiction")

    def test_idf_downweights_broad_fiction_and_l2_normalizes(self):
        idf = compute_idf_weights({"fiction": 5500, "poetry": 350}, total_docs=10000)
        self.assertGreater(idf["poetry"], idf["fiction"] * 2.0)
        vec = l2_normalize_genre_vector({"fiction": 0.5, "poetry": 0.5}, idf)
        norm = math.sqrt(sum(v * v for v in vec.values()))
        self.assertAlmostEqual(norm, 1.0, places=6)
        self.assertGreater(vec["poetry"], vec["fiction"])


class BookRepoVoteWeightingTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE books (
                book_id INTEGER PRIMARY KEY,
                title TEXT,
                description TEXT,
                image_url TEXT,
                isbn TEXT,
                isbn13 TEXT,
                publication_year INTEGER,
                num_pages INTEGER,
                language_code TEXT,
                average_rating REAL,
                ratings_count INTEGER,
                publisher TEXT
            );
            CREATE TABLE authors (author_id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE book_authors_map (
                _row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id INTEGER,
                author_id TEXT,
                role TEXT
            );
            CREATE TABLE genres (
                book_id INTEGER,
                genres TEXT,
                votes INTEGER,
                PRIMARY KEY (book_id, genres)
            );
            CREATE TABLE reviews (
                review_id TEXT PRIMARY KEY,
                book_id INTEGER,
                user_id INTEGER,
                rating INTEGER,
                review_text TEXT,
                date_added TEXT
            );
            """
        )
        cur.executemany(
            "INSERT INTO books VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                # Target book: Poetry + Fiction
                (1, "Autumn Verses", "Poems", "u1", "1", "9781", 2020, 120, "en", 4.4, 900, "P1"),
                # Mega-bestseller Non-Fiction with 3 noisy Poetry votes (3/303 < 1%)
                (2, "Mega History Bestseller", "History", "u2", "2", "9782", 2019, 500, "en", 4.8, 90000, "P2"),
                # True Poetry peer
                (3, "Moonlight Sonnets", "Poems", "u3", "3", "9783", 2021, 140, "en", 4.3, 1200, "P3"),
                # Generic Fiction bestseller with no Poetry
                (4, "Generic Novel", "Story", "u4", "4", "9784", 2018, 350, "en", 4.5, 50000, "P4"),
            ],
        )
        cur.executemany(
            "INSERT INTO authors VALUES (?, ?)",
            [("a1", "Poet One"), ("a2", "Historian"), ("a3", "Poet Two"), ("a4", "Novelist")],
        )
        cur.executemany(
            "INSERT INTO book_authors_map (book_id, author_id, role) VALUES (?, ?, ?)",
            [(1, "a1", ""), (2, "a2", ""), (3, "a3", ""), (4, "a4", "")],
        )
        cur.executemany(
            "INSERT INTO genres VALUES (?, ?, ?)",
            [
                (1, "poetry", 120),
                (1, "fiction", 30),
                (1, "comics, graphic", 1),  # < 5% noise on target
                (2, "non-fiction", 300),
                (2, "poetry", 3),  # < 1% noise on bestseller
                (3, "poetry", 95),
                (3, "fiction", 20),
                (4, "fiction", 600),
                (4, "romance", -2),
            ],
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_hydration_and_category_filter_drop_noisy_votes(self):
        b2 = book_repo.get_book_by_id(self.conn, "sqlite", 2)
        self.assertEqual(b2["tags"], ["non-fiction"])
        self.assertNotIn("poetry", b2["tags"])

        # Category browsing for 'poetry' requires >= 15% vote share -> excludes book 2
        total, rows = book_repo.get_books_paginated(
            self.conn, "sqlite", limit=10, offset=0, category=["poetry"], sort="ratings_count"
        )
        self.assertEqual(total, 2)
        self.assertEqual({r["id"] for r in rows}, {1, 3})

    def test_similar_books_ranks_true_genre_peer_above_broad_fiction_bestseller(self):
        target_cats = book_repo.get_target_book_categories(self.conn, "sqlite", 1)
        self.assertEqual(target_cats, ["poetry", "fiction"])  # 'comics, graphic' (1 vote) dropped

        sim = book_repo.get_similar_books(
            self.conn,
            "sqlite",
            target_id=1,
            author_name="Poet One",
            language="en",
            book_tag_terms=target_cats,
            preferred_tag_terms=[],
            normalized_tags=target_cats,
            limit=5,
        )
        # True poetry peer (3) ranks ahead of mega-bestseller fiction (4) and noisy non-fiction (2)
        self.assertGreaterEqual(len(sim), 1)
        self.assertEqual(sim[0]["id"], 3)


class SessionGenreProfileTests(unittest.TestCase):
    def test_decayed_genre_profile_cosine_similarity(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")

        # Manually import genre_profile_similarity formulas without requiring scipy if absent
        # Item 1: [0.8, 0.6, 0.0], Item 2: [0.0, 0.0, 1.0], Candidate 3: [0.8, 0.6, 0.0], Candidate 4: [0.0, 0.0, 1.0]
        genre_vec = np.array(
            [
                [0.0, 0.0, 0.0],
                [0.8, 0.6, 0.0],
                [0.0, 0.0, 1.0],
                [0.8, 0.6, 0.0],
                [0.0, 0.0, 1.0],
            ],
            dtype=np.float32,
        )
        # Context = [item 1 (older, decay=0.5), item 2 (newest, weight=1.0)]
        context = np.array([1, 2], dtype=np.int64)
        pool = np.array([3, 4], dtype=np.int64)
        w = np.power(0.5, np.arange(len(context))[::-1]).astype(np.float32)  # [0.5, 1.0]
        profile = w @ genre_vec[context]  # [0.4, 0.3, 1.0], norm = sqrt(0.16+0.09+1.0) = sqrt(1.25)
        profile /= np.linalg.norm(profile)
        expected = genre_vec[pool] @ profile

        from books_recommender.session_hybrid.features import genre_profile_similarity

        got = genre_profile_similarity(
            pool, context, {"genre_vec": genre_vec, "genre_idx": np.array([0, 1, 2, 1, 2])}, decay=0.5
        )
        np.testing.assert_allclose(got, expected, rtol=1e-5, atol=1e-5)
        self.assertGreater(float(got[1]), float(got[0]))
        self.assertGreater(float(got[0]), 0.0)

    def test_init_sample_data_denoised_tags_by_book(self):
        try:
            import pandas as pd
        except ImportError:
            self.skipTest("pandas not installed")

        from init_sample_data import _denoised_tags_by_book

        df = pd.DataFrame(
            {
                "book_id": [10, 10, 10, 10, 20, 20],
                "genres": ["Fantasy", "Romance", "Poetry", "Horror", "Non-Fiction", "Fiction"],
                "votes": [180, 20, 2, -3, 2, 0],
            }
        )
        tags = _denoised_tags_by_book(df, min_share=0.05)
        self.assertEqual(tags[10], ["fantasy", "romance"])
        self.assertEqual(tags[20], ["non-fiction"])


if __name__ == "__main__":
    unittest.main()
