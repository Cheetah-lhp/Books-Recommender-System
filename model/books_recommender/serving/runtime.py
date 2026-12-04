from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.dataset as ds
from scipy import sparse

from books_recommender.data.languages import (
    normalize_language_code,
    normalize_language_list,
)


def _normalize(values: np.ndarray, available: np.ndarray) -> np.ndarray:
    result = np.zeros(len(values), dtype=float)
    if available.any():
        selected = values[available]
        low, high = selected.min(), selected.max()
        result[available] = (selected - low) / (high - low) if high > low else 1.0
    return result


def _terms(value: str) -> set[str]:
    return set(re.findall(r"\w+", value.lower().replace("non-fiction", "nonfiction"))) - {"and"}


class DemoRecommender:
    """Hybrid retriever using trained ALS factors, sparse TF-IDF, and popularity.

    Readora user IDs identify application accounts, not Goodreads training users.
    Live positive book signals are folded into the trained item-factor space.
    When ``candidates`` is empty, the model retrieves from its own item universe.
    """

    def __init__(self, bundle: Path):
        self.manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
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
        self.features = sparse.csr_matrix(
            (values, indices, offsets),
            shape=(len(self.items), int(self.manifest["num_features"])),
        )
        rank = int(self.manifest["als"]["rank"])
        self.factors = np.zeros((len(self.items), rank), dtype=float)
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

    def _select_edition(self, position: int, preferred_langs: list[str]) -> tuple[str | None, str | None]:
        for lang in preferred_langs:
            edition_id = self.work_lang_to_edition.get((position, lang))
            if edition_id is not None:
                return edition_id, lang
        return self.position_to_source.get(position), self.primary_language[position]

    def rerank(self, payload: dict[str, Any], id_map: dict[str, str]) -> dict[str, Any]:
        """Backward-compatible entrypoint; retrieves when candidates are absent."""
        return self.recommend(payload, id_map)

    def recommend(self, payload: dict[str, Any], id_map: dict[str, str], limit: int = 50) -> dict[str, Any]:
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
        if seeds:
            seed_positions = np.array(list(seeds))
            weights = np.array(list(seeds.values()))
            profile = np.asarray(self.features[seed_positions].T @ weights).ravel()
            norm = np.linalg.norm(profile)
            if norm:
                content_profile = profile / norm
            factor_mask = self.has_factor[seed_positions]
            if factor_mask.any():
                factors = self.factors[seed_positions[factor_mask]]
                confidence_extra = float(self.manifest["als"]["alpha"]) * weights[factor_mask]
                reg = float(self.manifest["als"]["reg_param"]) * len(factors)
                matrix = self.gram + (factors.T * confidence_extra) @ factors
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
            pop_order = np.argsort(-self.popularity)
            for p in pop_order:
                pos = int(p)
                if pos in excluded or not language_allowed[pos]:
                    continue
                pool.add(pos)
                if len(pool) >= self.pop_candidate_count:
                    break

            if content_profile is not None:
                content_all = np.asarray(self.features @ content_profile).ravel().copy()
                if excluded:
                    content_all[list(excluded)] = -np.inf
                content_all[~language_allowed] = -np.inf
                for p in np.argsort(-content_all)[: self.content_candidate_count]:
                    if np.isfinite(content_all[p]):
                        pool.add(int(p))

            if user_als is not None:
                als_all = (self.factors @ user_als).copy()
                als_all[~self.has_factor] = -np.inf
                if excluded:
                    als_all[list(excluded)] = -np.inf
                als_all[~language_allowed] = -np.inf
                for p in np.argsort(-als_all)[: self.als_candidate_count]:
                    if np.isfinite(als_all[p]):
                        pool.add(int(p))

            if not seeds:
                desired = [_terms(g) for g in preferences.get("genres", [])]
                if desired:
                    genre_scores = np.zeros(len(self.items))
                    for i, item in enumerate(self.items):
                        if i in excluded or not language_allowed[i]:
                            continue
                        tags = [_terms(g) for g in item["genres"]]
                        genre_scores[i] = sum(bool(wanted & tag) for wanted in desired for tag in tags)
                    for p in np.argsort(-genre_scores)[: self.content_candidate_count]:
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
                tags = [_terms(g) for g in self.items[p]["genres"]]
                content[i] = sum(bool(wanted & tag) for wanted in desired for tag in tags)

        options = self.manifest["hybrid"]
        content_norm = _normalize(content, content > 0)
        pop_norm = _normalize(self.popularity[candidate_positions], np.ones(len(candidates), bool))
        if has_als:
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

        if not hard_langs and self.has_language_metadata:
            if history_lang_dist:
                for i, p in enumerate(candidate_positions):
                    langs = self.item_languages[int(p)]
                    match = max((history_lang_dist.get(l, 0.0) for l in langs), default=0.0)
                    scores[i] += self.history_boost * match
            elif effective_browser_langs:
                browser_set = set(effective_browser_langs)
                for i, p in enumerate(candidate_positions):
                    if self.item_languages[int(p)] & browser_set:
                        scores[i] += self.browser_boost

        ranked = sorted(range(len(candidates)), key=lambda i: (-scores[i], candidates[i][0]))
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
            _, chosen_lang = self._select_edition(pos, display_langs)
            entry = {
                "id": candidates[i][0],
                "score": float(scores[i]),
                "reason": reason,
                "work_id": self.items[pos]["work_id"],
            }
            if chosen_lang:
                entry["language"] = chosen_lang
            books.append(entry)
        return {
            "books": books,
            "run_id": self.manifest["run_id"],
            "mapped_candidates": mapped_candidates,
            "id_namespace": id_namespace,
            "mode": "rerank" if requested else "retrieve",
            "language_filter": hard_langs,
        }
