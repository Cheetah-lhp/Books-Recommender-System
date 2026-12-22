from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.dataset as ds
from scipy import sparse

from books_recommender.data.genres import compute_idf_weights
from books_recommender.data.languages import (
    normalize_language_code,
    normalize_language_list,
)
from books_recommender.serving.rrf import RANK_CONSTANT, reciprocal_rank_scores


def _normalize(values: np.ndarray, available: np.ndarray) -> np.ndarray:
    result = np.zeros(len(values), dtype=float)
    if available.any():
        selected = values[available]
        low, high = selected.min(), selected.max()
        result[available] = (selected - low) / (high - low) if high > low else 1.0
    return result


def _topk_indices(values: np.ndarray, k: int) -> np.ndarray:
    """Indices of the k largest values (unsorted pool use only)."""
    if k <= 0:
        return np.empty(0, dtype=int)
    if k >= len(values):
        return np.argsort(-values)
    idx = np.argpartition(-values, k - 1)[:k]
    return idx[np.argsort(-values[idx])]


_TERMS_CACHE: dict[str, set[str]] = {}


def _terms(value: str) -> set[str]:
    cached = _TERMS_CACHE.get(value)
    if cached is not None:
        return cached
    result = set(re.findall(r"\w+", value.lower().replace("non-fiction", "nonfiction"))) - {"and"}
    if len(_TERMS_CACHE) < 5000:
        _TERMS_CACHE[value] = result
    return result


class DemoRecommender:
    """Hybrid retriever using trained ALS factors, sparse TF-IDF, and popularity.

    Readora user IDs identify application accounts, not Goodreads training users.
    Live positive book signals are folded into the trained item-factor space.
    When ``candidates`` is empty, the model retrieves from its own item universe.
    """

    def __init__(self, bundle: Path, ranker: str = "weighted"):
        if ranker not in {"weighted", "rrf"}:
            raise ValueError("ranker must be weighted or rrf")
        self.ranker = ranker
        self.manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        if self.manifest.get("ranking") == "experiment_rrf":
            self.ranker = "experiment_rrf"
        self.neighbors = None
        if self.manifest.get("book_id_namespace") != "book_id_csv":
            raise ValueError("Unsupported serving ID namespace; re-export the model.")
        self.items = ds.dataset(bundle / "items", format="parquet").to_table().to_pylist()
        self.items.sort(key=lambda row: row["item_idx"])
        self.positions = {row["item_idx"]: i for i, row in enumerate(self.items)}
        self.aliases = {
            str(row["source_book_id"]): self.positions[row["item_idx"]]
            for row in ds.dataset(bundle / "aliases", format="parquet").to_table().to_pylist()
            if row["item_idx"] in self.positions
        }
        self.position_to_source: dict[int, str] = {}
        for source_id, position in self.aliases.items():
            self.position_to_source.setdefault(position, source_id)
        for position, item in enumerate(self.items):
            canonical = item.get("canonical_book_id")
            if canonical is not None:
                self.position_to_source[position] = str(canonical)

        self.item_languages: list[set[str]] = [set() for _ in self.items]
        self.work_lang_to_edition: dict[tuple[int, str], str] = {}
        self.primary_language: list[str | None] = [None for _ in self.items]
        for position, item in enumerate(self.items):
            norm = normalize_language_code(item.get("language_code"))
            if norm:
                self.item_languages[position].add(norm)
                self.primary_language[position] = norm
                source_id = self.position_to_source.get(position)
                if source_id is not None:
                    self.work_lang_to_edition[(position, norm)] = source_id

        work_languages_dir = bundle / "work_languages"
        if work_languages_dir.exists():
            for row in ds.dataset(work_languages_dir, format="parquet").to_table().to_pylist():
                position = self.positions.get(row["item_idx"])
                norm = normalize_language_code(row.get("language_code"))
                source_book_id = row.get("source_book_id")
                if position is not None and norm and source_book_id is not None:
                    self.item_languages[position].add(norm)
                    self.work_lang_to_edition[(position, norm)] = str(source_book_id)
                    if self.primary_language[position] is None:
                        self.primary_language[position] = norm

        self.has_language_metadata = any(self.item_languages)
        lang_cfg = self.manifest.get("language") or {}
        self.history_boost = float(lang_cfg.get("history_boost", 0.20))
        self.browser_boost = float(lang_cfg.get("browser_boost", 0.10))
        self.min_language_books = int(lang_cfg.get("min_books", 20))

        self.language_counts: dict[str, int] = {}
        for langs in self.item_languages:
            for code in langs:
                self.language_counts[code] = self.language_counts.get(code, 0) + 1

        manifest_langs = self.manifest.get("available_languages")
        if isinstance(manifest_langs, list) and manifest_langs:
            self.available_languages = [
                code
                for entry in manifest_langs
                if isinstance(entry, dict) and (code := normalize_language_code(entry.get("code")))
            ]
        else:
            sorted_langs = sorted(
                self.language_counts.items(), key=lambda pair: (-pair[1], pair[0])
            )
            self.available_languages = [
                code for code, count in sorted_langs if count >= self.min_language_books
            ]
            if not self.available_languages and sorted_langs:
                self.available_languages = [sorted_langs[0][0]]

        indices, values, offsets = [], [], [0]
        for item in self.items:
            vector = item.pop("features")
            vector_indices = vector["indices"]
            if vector_indices is None:  # Spark DenseVector
                vector_indices = list(range(len(vector["values"])))
            indices.extend(vector_indices)
            values.extend(vector["values"])
            offsets.append(len(indices))
        # float32 halves the memory bandwidth of every per-request
        # ``features @ profile`` / ``factors @ user`` matvec.
        self.features = sparse.csr_matrix(
            (values, indices, offsets),
            shape=(len(self.items), int(self.manifest["num_features"])),
        ).astype(np.float32, copy=False)
        rank = int(self.manifest["als"]["rank"])
        self.factors = np.zeros((len(self.items), rank), dtype=np.float32)
        self.has_factor = np.zeros(len(self.items), dtype=bool)
        for row in ds.dataset(bundle / "als_items", format="parquet").to_table().to_pylist():
            position = self.positions.get(row["id"])
            if position is not None:
                self.factors[position] = row["features"]
                self.has_factor[position] = True
        self.gram = self.factors.T @ self.factors
        self.popularity = np.array([row["popularity"] for row in self.items], dtype=float)
        hybrid = self.manifest["hybrid"]
        self.pop_candidate_count = int(hybrid.get("popularity_candidates", 100))
        self.content_candidate_count = int(self.manifest.get("content_candidates", 300))
        self.als_candidate_count = int(self.manifest.get("als_candidates", 300))
        self.pop_order = np.argsort(-self.popularity)  # precomputed, not per-request
        if (bundle / "item_neighbors").is_dir():
            table = ds.dataset(bundle / "item_neighbors", format="parquet")
            nr, nc, nv = [], [], []
            for batch in table.to_batches(
                columns=["item_idx", "neighbor_idx", "similarity"], batch_size=65536
            ):
                a = np.fromiter(
                    (self.positions.get(int(i), -1) for i in batch.column(0).to_numpy()),
                    dtype=np.int32,
                )
                b = np.fromiter(
                    (self.positions.get(int(i), -1) for i in batch.column(1).to_numpy()),
                    dtype=np.int32,
                )
                keep = (a >= 0) & (b >= 0)
                nr.append(a[keep])
                nc.append(b[keep])
                nv.append(batch.column(2).to_numpy().astype(np.float32)[keep])
            self.neighbors = sparse.csr_matrix(
                (np.concatenate(nv), (np.concatenate(nr), np.concatenate(nc))),
                shape=(len(self.items), len(self.items)),
                dtype=np.float32,
            )
            del nr, nc, nv
        genre_doc_freqs: dict[str, int] = {}
        raw_item_genre_Maps: list[dict[str, float]] = []
        for row in self.items:
            raw_gw = row.get("genre_weights")
            gw_map = {
                str(k).strip().lower(): float(v)
                for k, v in (dict(raw_gw).items() if raw_gw else ())
                if k and v is not None and float(v) > 0.0
            }
            raw_item_genre_Maps.append(gw_map)
            seen_g = {str(g).strip().lower() for g in (row.get("genres") or []) if g} | set(gw_map)
            for g in seen_g:
                genre_doc_freqs[g] = genre_doc_freqs.get(g, 0) + 1

        self.genre_idf = compute_idf_weights(genre_doc_freqs, max(len(self.items), 1))
        self.item_genres: list[list[set[str]]] = []
        self.item_genre_weights: list[list[float]] = []
        for row, gw_map in zip(self.items, raw_item_genre_Maps):
            tags: list[set[str]] = []
            weights_list: list[float] = []
            row_genres = list(row.get("genres") or [])
            if gw_map and not row_genres:
                row_genres = list(gw_map.keys())
            for g in row_genres:
                g_norm = str(g).strip().lower()
                base_w = gw_map.get(g_norm, 1.0 if not gw_map else 0.0)
                if base_w <= 0.0:
                    continue
                tags.append(_terms(g))
                weights_list.append(base_w * self.genre_idf.get(g_norm, 1.0))
            self.item_genres.append(tags)
            self.item_genre_weights.append(weights_list)

        # Inverted index term -> item positions so the no-seed genre
        # path only touches matching items instead of scanning all items.
        self.genre_positions: dict[str, list[int]] = {}
        for position, tag_sets in enumerate(self.item_genres):
            for tag_set in tag_sets:
                for term in tag_set:
                    self.genre_positions.setdefault(term, []).append(position)

    def _resolve_browser_languages(self, browser_langs: list[str]) -> list[str]:
        if not self.available_languages:
            return browser_langs
        available_set = set(self.available_languages)
        matched = [lang for lang in browser_langs if lang in available_set]
        if matched:
            return matched
        if "en" in available_set:
            return ["en"]
        return self.available_languages[:1]

    def _select_edition(
        self, position: int, preferred_langs: list[str]
    ) -> tuple[str | None, str | None]:
        for lang in preferred_langs:
            edition_id = self.work_lang_to_edition.get((position, lang))
            if edition_id is not None:
                return edition_id, lang
        return self.position_to_source.get(position), self.primary_language[position]

    def rerank(self, payload: dict[str, Any], id_map: dict[str, str]) -> dict[str, Any]:
        """Backward-compatible entrypoint; retrieves when candidates are absent."""
        return self.recommend(payload, id_map)

    def recommend(
        self, payload: dict[str, Any], id_map: dict[str, str], limit: int = 50
    ) -> dict[str, Any]:
        def position(web_id: Any) -> int | None:
            return self.aliases.get(id_map.get(str(web_id), ""))

        feedback = payload.get("feedback") or {}
        preferences = payload.get("preferences") or {}
        ratings = payload.get("ratings") or []
        history = payload.get("history") or []

        temporary_langs = normalize_language_list(payload.get("temporary_languages"))
        saved_langs = normalize_language_list(preferences.get("languages"))
        browser_langs = normalize_language_list(payload.get("browser_languages"))
        hard_langs = temporary_langs if temporary_langs else saved_langs
        hard_set = set(hard_langs)

        excluded_ids = [*feedback.get("disliked", []), *feedback.get("hidden", [])]
        excluded_ids += [r["book_id"] for r in ratings if 0 < r["rating"] <= 2]
        excluded_ids += [r["book_id"] for r in history if r.get("status") == "read"]
        excluded = {p for value in excluded_ids if (p := position(value)) is not None}
        seeds: dict[int, float] = {}

        def seed(web_id: Any, weight: float) -> None:
            p = position(web_id)
            if p is not None:
                seeds[p] = max(seeds.get(p, 0.0), weight)

        for value in [*preferences.get("favorite_books", []), *feedback.get("liked", [])]:
            seed(value, 8.0)
        for row in ratings:
            if row["rating"] >= 3:
                seed(row["book_id"], float(row["rating"]) + 3.0)
        for row in history:
            seed(row["book_id"], 3.0 if row.get("status") in {"read", "reading"} else 1.0)

        blocked_signals = {
            p
            for value in [
                *feedback.get("disliked", []),
                *feedback.get("hidden", []),
                *[r["book_id"] for r in ratings if 0 < r["rating"] <= 2],
            ]
            if (p := position(value)) is not None
        }
        seeds = {p: w for p, w in seeds.items() if p not in blocked_signals}
        excluded.update(seeds)
        seeds = dict(
            sorted(seeds.items(), key=lambda pair: (-pair[1], pair[0]))[
                : int(self.manifest["max_history"])
            ]
        )
        if self.manifest.get("training_policy") == "strong_1to3":
            seeds = {p: min(3.0, max(1.0, w - 5.0)) if w >= 6 else 1.0 for p, w in seeds.items()}

        # Compute empirical history language distribution for implicit preference.
        history_lang_raw: dict[str, float] = {}
        if self.has_language_metadata and seeds:
            for p, w in seeds.items():
                langs = self.item_languages[p]
                if not langs:
                    continue
                share = w / len(langs)
                for lang in langs:
                    history_lang_raw[lang] = history_lang_raw.get(lang, 0.0) + share
        total_lang_w = sum(history_lang_raw.values())
        history_lang_dist = (
            {lang: w / total_lang_w for lang, w in history_lang_raw.items()}
            if total_lang_w > 0
            else {}
        )
        effective_browser_langs = self._resolve_browser_languages(browser_langs)

        if hard_set and self.has_language_metadata:
            language_allowed = np.array(
                [bool(langs & hard_set) for langs in self.item_languages], dtype=bool
            )
        else:
            language_allowed = np.ones(len(self.items), dtype=bool)

        requested = payload.get("candidates") or []
        mapped_candidates = sum(position(value) is not None for value in requested)
        candidates: list[tuple[str, int, str]] = []
        unique_works: set[int] = set()

        for value in requested:
            web_id = str(value)
            p = position(web_id)
            if (
                p is not None
                and p not in excluded
                and p not in unique_works
                and language_allowed[p]
            ):
                candidates.append((web_id, p, "web"))
                unique_works.add(p)

        content_profile: np.ndarray | None = None
        user_als: np.ndarray | None = None
        item_only = self.manifest.get("experiment_weights") == {"item_item": 1.0}
        source_rankings: dict[str, list[int]] = {}
        if seeds:
            seed_positions = np.array(list(seeds))
            weights = np.array(list(seeds.values()), dtype=np.float64)
            profile = np.asarray(
                self.features[seed_positions].T @ weights.astype(np.float32)
            ).ravel()
            norm = np.linalg.norm(profile)
            if norm:
                content_profile = (profile / norm).astype(np.float32)
            factor_mask = self.has_factor[seed_positions]
            if factor_mask.any() and not item_only:
                factors = self.factors[seed_positions[factor_mask]].astype(np.float64)
                confidence_extra = float(self.manifest["als"]["alpha"]) * weights[factor_mask]
                reg = float(self.manifest["als"]["reg_param"]) * len(factors)
                matrix = self.gram.astype(np.float64) + (factors.T * confidence_extra) @ factors
                matrix += np.eye(matrix.shape[0]) * max(reg, 1e-6)
                rhs = factors.T @ (1.0 + confidence_extra)
                user_als = np.linalg.solve(matrix, rhs)

        if hard_langs:
            display_langs = hard_langs
        elif history_lang_dist:
            ordered_hist = [
                lang
                for lang, _ in sorted(
                    history_lang_dist.items(), key=lambda pair: (-pair[1], pair[0])
                )
            ]
            display_langs = ordered_hist + [
                lang for lang in effective_browser_langs if lang not in history_lang_dist
            ]
        else:
            display_langs = effective_browser_langs

        if not candidates:
            pool: set[int] = set()
            popularity_ranked: list[int] = []
            for p in self.pop_order:
                pos = int(p)
                if pos in excluded or not language_allowed[pos]:
                    continue
                pool.add(pos)
                popularity_ranked.append(pos)
                if len(pool) >= self.pop_candidate_count:
                    break
            source_rankings["popularity"] = popularity_ranked

            if content_profile is not None and not item_only:
                content_all = np.asarray(self.features @ content_profile).ravel()
                if excluded:
                    content_all[list(excluded)] = -np.inf
                content_all[~language_allowed] = -np.inf
                content_ranked = [
                    int(p)
                    for p in _topk_indices(content_all, self.content_candidate_count)
                    if np.isfinite(content_all[p]) and content_all[p] > 0
                ]
                source_rankings["content"] = content_ranked
                pool.update(content_ranked)

            if user_als is not None:
                als_all = self.factors @ user_als
                als_all[~self.has_factor] = -np.inf
                if excluded:
                    als_all[list(excluded)] = -np.inf
                als_all[~language_allowed] = -np.inf
                als_ranked = [
                    int(p)
                    for p in _topk_indices(als_all, self.als_candidate_count)
                    if np.isfinite(als_all[p])
                ]
                source_rankings["als"] = als_ranked
                pool.update(als_ranked)

            if self.neighbors is not None and seeds:
                profile = np.zeros(len(self.items), dtype=np.float32)
                for pos, strength in seeds.items():
                    profile[pos] = strength
                neighbor_scores = np.asarray(self.neighbors.T @ profile).ravel()
                neighbor_scores[~language_allowed] = -np.inf
                if excluded:
                    neighbor_scores[list(excluded)] = -np.inf
                neighbors = [
                    int(p)
                    for p in _topk_indices(neighbor_scores, self.content_candidate_count)
                    if np.isfinite(neighbor_scores[p]) and neighbor_scores[p] > 0
                ]
                source_rankings["item_item"] = neighbors
                pool.update(neighbors)

            if not seeds:
                desired = [_terms(g) for g in preferences.get("genres", [])]
                if desired:
                    # Same scoring as the old full scan (one point per
                    # desired-genre/tag-set pair sharing a term), but only
                    # items reachable through the inverted index can score
                    # above zero, so the rest are never touched.
                    genre_scores = np.zeros(len(self.items))
                    candidate_positions: set[int] = set()
                    for wanted in desired:
                        for term in wanted:
                            candidate_positions.update(self.genre_positions.get(term, ()))
                    for i in candidate_positions:
                        if i in excluded or not language_allowed[i]:
                            continue
                        genre_scores[i] = sum(
                            w
                            for wanted in desired
                            for tag, w in zip(self.item_genres[i], self.item_genre_weights[i])
                            if wanted & tag
                        )
                    for p in _topk_indices(genre_scores, self.content_candidate_count):
                        if genre_scores[p] > 0:
                            pool.add(int(p))

            for p in sorted(pool):
                source_id, _ = self._select_edition(p, display_langs)
                if source_id is None:
                    continue
                candidates.append((source_id, p, "book_id_csv"))

        if not candidates:
            return {
                "books": [],
                "run_id": self.manifest["run_id"],
                "mapped_candidates": mapped_candidates,
                "id_namespace": "book_id_csv",
                "mode": "retrieve",
                "ranking": "weighted",
                "language_filter": hard_langs,
            }

        candidate_positions = np.array([p for _, p, _ in candidates])
        content = np.zeros(len(candidates))
        als = np.zeros(len(candidates))
        has_als = False
        if content_profile is not None:
            content = np.asarray(self.features[candidate_positions] @ content_profile).ravel()
        if user_als is not None:
            als = self.factors[candidate_positions] @ user_als
            has_als = True
        elif not seeds:
            desired = [_terms(g) for g in preferences.get("genres", [])]
            for i, p in enumerate(candidate_positions):
                content[i] = sum(
                    w
                    for wanted in desired
                    for tag, w in zip(self.item_genres[p], self.item_genre_weights[p])
                    if wanted & tag
                )

        options = self.manifest["hybrid"]
        content_norm = _normalize(content, content > 0)
        pop_norm = _normalize(self.popularity[candidate_positions], np.ones(len(candidates), bool))
        experiment_rrf = (
            self.ranker == "experiment_rrf"
            and bool(seeds)
            and not requested
            and (not item_only or bool(source_rankings.get("item_item")))
        )
        use_rrf = experiment_rrf or (
            self.ranker == "rrf" and has_als and content_profile is not None and not requested
        )
        if use_rrf:
            if experiment_rrf:
                fused = {}
                for source, weight in self.manifest["experiment_weights"].items():
                    key = "als" if source.startswith("als") else source
                    for rank, pos in enumerate(source_rankings.get(key, []), 1):
                        fused[pos] = fused.get(pos, 0.0) + weight / (60 + rank)
            else:
                fused = reciprocal_rank_scores(source_rankings)
            scores = np.array([fused.get(int(p), 0.0) for p in candidate_positions])
        elif has_als:
            als_norm = _normalize(als, self.has_factor[candidate_positions])
            scores = (
                float(options["als_weight"]) * als_norm
                + float(options["content_weight"]) * content_norm
                + float(options["popularity_weight"]) * pop_norm
            )
        elif (content > 0).any():
            scores = (
                float(options["cold_content_weight"]) * content_norm
                + float(options["cold_popularity_weight"]) * pop_norm
            )
        else:
            scores = pop_norm

        # Language boosts were calibrated for scores in [0, 1]. RRF scores are
        # approximately 1/(k+rank), so keep the same relative boost strength.
        language_boost_scale = 1.0 / (RANK_CONSTANT + 1) if use_rrf else 1.0
        if not hard_langs and self.has_language_metadata and not experiment_rrf:
            if history_lang_dist:
                for i, p in enumerate(candidate_positions):
                    langs = self.item_languages[int(p)]
                    match = max((history_lang_dist.get(lang, 0.0) for lang in langs), default=0.0)
                    scores[i] += self.history_boost * match * language_boost_scale
            elif effective_browser_langs:
                browser_set = set(effective_browser_langs)
                for i, p in enumerate(candidate_positions):
                    if self.item_languages[int(p)] & browser_set:
                        scores[i] += self.browser_boost * language_boost_scale

        ranked = sorted(range(len(candidates)), key=lambda i: (-scores[i], candidates[i][0]))
        if experiment_rrf and item_only:
            ranked = [i for i in ranked if candidates[i][1] in fused]
        books = []
        namespaces = {ns for _, _, ns in candidates}
        id_namespace = "web" if namespaces == {"web"} else "book_id_csv"
        for i in ranked[: max(1, limit)]:
            pos = candidates[i][1]
            reason = (
                "Based on your reading history and trained collaborative/content models."
                if has_als
                else "Based on your favorite books or genres."
                if content[i] > 0
                else "Popular with readers in the training sample."
            )
            edition_id, chosen_lang = self._select_edition(pos, display_langs)
            entry = {
                "id": candidates[i][0],
                "score": float(scores[i]),
                "reason": reason,
                "work_id": self.items[pos]["work_id"],
            }
            if chosen_lang:
                entry["language"] = chosen_lang
            # Source edition written in ``language`` (same namespace as book_id_csv).
            if edition_id is not None:
                entry["edition_id"] = str(edition_id)
            books.append(entry)
        return {
            "books": books,
            "run_id": self.manifest["run_id"],
            "mapped_candidates": mapped_candidates,
            "id_namespace": id_namespace,
            "mode": "rerank" if requested else "retrieve",
            "ranking": self.ranker if use_rrf else "weighted",
            "language_filter": hard_langs,
        }
