"""Session hybrid serving: Co-visitation + SASRec, SASRec+F, BERT4Rec stacked with LightGBM.

Degrades in two steps: no ranker (or a missing SASRec/BERT4Rec checkpoint) -> dynamic weighted
Co-visitation + SASRec+F; no torch / no SASRec+F -> Co-visitation only. Ids are book_id_csv.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import scipy.sparse as sp

from books_recommender.session_hybrid import features as F

logger = logging.getLogger(__name__)

REQUIRED_FILES = ("manifest.json", "covis.npz", "items.parquet", "aliases.parquet")

REASONS = {
    "both": "Fits your recent books and often appears alongside them.",
    "covisitation": "Readers often pick this together with your recent books.",
    "sasrec": "Predicted as a likely next read for you.",
}


class SessionBundleError(RuntimeError):
    """The session bundle is missing or unusable (service should answer 503)."""


def bundle_ready(bundle: Path) -> bool:
    return all((Path(bundle) / name).exists() for name in REQUIRED_FILES)


class SessionHybridRecommender:
    def __init__(self, bundle: Path, load_models: bool = True):
        bundle = Path(bundle)
        missing = [name for name in REQUIRED_FILES if not (bundle / name).exists()]
        if missing:
            raise SessionBundleError(f"Session bundle {bundle} is missing: {', '.join(missing)}")
        self.manifest: dict[str, Any] = json.loads(
            (bundle / "manifest.json").read_text(encoding="utf-8")
        )
        self.num_items = int(self.manifest["num_items"])
        self.maxlen = int(self.manifest["maxlen"])
        self.cand_n = int(self.manifest["cand_n"])
        self.gap_hours = float(self.manifest["session_gap_hours"])
        self.last_n = int(self.manifest["covis"]["last_n"])
        self.decay = float(self.manifest["covis"]["decay"])

        aliases = pd.read_parquet(bundle / "aliases.parquet")
        book_ids = aliases["book_id"].to_numpy(np.int64)
        self._alias = np.zeros(int(book_ids.max()) + 1, dtype=np.int32)
        self._alias[book_ids] = aliases["item_idx"].to_numpy(np.int32)

        items = pd.read_parquet(bundle / "items.parquet").sort_values("item_idx")
        if len(items) != self.num_items:
            raise SessionBundleError("items.parquet does not match num_items")

        def column(name: str, pad: float, dtype=np.float32) -> np.ndarray:
            return np.concatenate([[pad], items[name].to_numpy()]).astype(dtype)

        self._canonical = column("canonical_book_id", 0, np.int64)
        self._displayable = column("displayable", False, bool)
        self.item_table = {
            "author_idx": column("author_idx", 0, np.int64),
            "series_idx": column("series_idx", 0, np.int64),
            "genre_idx": column("genre_idx", 0, np.int64),
            "log_train_pop": np.log1p(column("train_pop", 0, np.float64)).astype(np.float32),
            "log_ratings": column("log_ratings", 0),
            "avg_rating": column("avg_rating", np.nan),
            "pub_year": column("pub_year", np.nan),
            "log_pop_interactions": column("log_pop_interactions", 0),
            "n_editions": column("n_editions", 0),
        }
        genre_vec_cols = sorted(
            [c for c in items.columns if c.startswith("genre_w") and c[7:].isdigit()],
            key=lambda c: int(c[7:]),
        )
        if genre_vec_cols:
            raw_mat = items[genre_vec_cols].to_numpy(np.float32)
            norms = np.linalg.norm(raw_mat, axis=1, keepdims=True)
            normed = np.where(norms > 1e-12, raw_mat / np.maximum(norms, 1e-12), 0.0).astype(
                np.float32
            )
            self.item_table["genre_vec"] = np.vstack(
                [np.zeros((1, len(genre_vec_cols)), np.float32), normed]
            )
        self.weights = sp.load_npz(bundle / "covis.npz").tocsr()

        self.models: dict[str, Any] = {}
        self.ranker = None
        self._ranker_feats: list[str] = list(F.FEATS)
        self.errors: dict[str, str] = {}
        self._matrix = None
        self._ranker_lock = threading.Lock()
        if load_models:
            self._load_models(bundle)
            self._load_ranker(bundle / "ranker.txt")

    # ---- loading -----------------------------------------------------------------------------

    def _load_models(self, bundle: Path) -> None:
        for name in F.SEQ_MODELS:
            try:
                import torch

                from books_recommender.session_hybrid.models import BERT4Rec, SASRec

                torch.set_num_threads(max(1, int(os.getenv("SESSION_TORCH_THREADS", "2"))))
                state = torch.load(bundle / f"{name}.pt", map_location="cpu", weights_only=True)
                cfg = dict(self.manifest["models"][name])
                cfg.pop("side", None)
                if name == "bert4rec":
                    model = BERT4Rec(self.num_items, self.maxlen, **cfg)
                else:
                    side = {k[4:]: v for k, v in state.items() if k.startswith("tbl_")}
                    model = SASRec(self.num_items, self.maxlen, side_tables=side, **cfg)
                model.load_state_dict(state)
                model.eval()
                self.models[name] = model
            except Exception as error:  # torch missing / bad weights: degrade
                self.errors[name] = f"{type(error).__name__}: {error}"
                logger.warning("Session model %s unavailable: %s", name, self.errors[name])
        if "sasrec_f" in self.models:
            import torch

            with torch.inference_mode():
                self._matrix = self.models["sasrec_f"].item_matrix().float().clone()

    def _load_ranker(self, path: Path) -> None:
        try:
            import lightgbm as lgb

            ranker = lgb.Booster(model_file=str(path))
            ranker_feats = list(ranker.feature_name())
            if ranker_feats not in (list(F.FEATS), list(F.LEGACY_FEATS)):
                raise ValueError("ranker.txt was trained on a different feature list")
            self._ranker_feats = ranker_feats
            self.ranker = ranker
        except Exception as error:
            self.errors["ranker"] = f"{type(error).__name__}: {error}"
            logger.warning("LightGBM ranker unavailable: %s", self.errors["ranker"])

    # ---- info --------------------------------------------------------------------------------

    @property
    def run_id(self) -> str:
        return str(self.manifest.get("run_id", "session"))

    @property
    def mode(self) -> str:
        if "sasrec_f" not in self.models:
            return "covis_only"
        if self.ranker is None or len(self.models) != len(F.SEQ_MODELS):
            return "weighted"
        return "stacking"

    def health(self) -> dict[str, Any]:
        return {
            "session_ready": True,
            "session_run_id": self.run_id,
            "session_gap_hours": self.gap_hours,
            "session_mode": self.mode,
            "session_degraded": self.mode == "covis_only",
            "session_displayable_items": self.manifest.get("displayable_items"),
        }

    # ---- scoring -----------------------------------------------------------------------------

    def to_item(self, book_id: Any) -> int:
        try:
            value = int(str(book_id))
        except (TypeError, ValueError):
            return 0
        if 0 <= value < len(self._alias):
            return int(self._alias[value])
        return 0

    def _history(self, events: Iterable[dict[str, Any]]) -> tuple[np.ndarray, list]:
        """One entry per work, first occurrence kept, chronological (as in notebook 01)."""
        items: list[int] = []
        times: list[float | None] = []
        seen: set[int] = set()
        for event in events:
            item = self.to_item(event.get("book_id"))
            if item > 0 and item not in seen:
                seen.add(item)
                items.append(item)
                times.append(event.get("ts"))
        return np.asarray(items, np.int64), times

    def _vector(self, name: str, history: np.ndarray):
        import torch

        length = self.maxlen - (1 if name == "bert4rec" else 0)
        recent = history[-length:]
        window = np.zeros((1, length), dtype=np.int64)
        window[0, length - len(recent) :] = recent
        return self.models[name].user_vectors(torch.from_numpy(window))[0].float()

    def _sasrec_f_top(self, vector, history: np.ndarray) -> np.ndarray:
        import torch

        scores = self._matrix @ vector
        scores[0] = -torch.inf
        scores[torch.from_numpy(history)] = -torch.inf
        k = min(self.cand_n, self.num_items - len(history))
        return torch.topk(scores, k).indices.numpy()

    def score_pool(
        self, history: np.ndarray, hist_len: int, last_gap_h: float
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray | None]:
        """Candidates for a history: ``(pool, scores, from_covis, from_seq, feature_matrix)``."""
        covis = F.covis_scores(self.weights, history, self.last_n, self.decay)
        cov_top = F.top_items(covis[0], covis[1], self.cand_n)
        mode = self.mode
        if mode == "covis_only":
            pool = np.sort(cov_top)
            flags = np.ones(len(pool), bool)
            return pool, F.lookup(covis[0], covis[1], pool), flags, ~flags, None

        import torch

        with torch.inference_mode():
            vector = self._vector("sasrec_f", history)
            seq_top = self._sasrec_f_top(vector, history)
            pool = np.unique(np.concatenate([cov_top, seq_top]))
            index = torch.from_numpy(pool)
            seq_scores = {"sasrec_f": (self._matrix[index] * vector).sum(-1).numpy()}
            if mode == "stacking":
                for name in ("sasrec", "bert4rec"):
                    model = self.models[name]
                    score = (model.item_vectors(index) * self._vector(name, history)).sum(-1)
                    if model.item_bias() is not None:
                        score = score + model.item_bias()[index]
                    seq_scores[name] = score.float().numpy()

        matrix = None
        if mode == "stacking":
            matrix = F.feature_matrix(
                pool,
                covis,
                seq_scores,
                history,
                hist_len,
                last_gap_h,
                self.item_table,
                self.last_n,
                decay=self.decay,
                feat_names=self._ranker_feats,
            )
            try:
                with self._ranker_lock:
                    scores = self.ranker.predict(matrix, num_threads=1)
            except Exception:
                logger.exception("LightGBM scoring failed; using the weighted hybrid")
                matrix = None
        if matrix is None:
            weighted = self.manifest["weighted"]
            beta = F.bucket_beta(hist_len, weighted["edges"], weighted["betas"], weighted["beta"])
            scores = F.weighted_scores(
                F.lookup(covis[0], covis[1], pool), seq_scores["sasrec_f"], beta
            )
        return pool, scores, np.isin(pool, cov_top), np.isin(pool, seq_top), matrix

    def recommend(
        self,
        events: list[dict[str, Any]],
        limit: int = 20,
        exclude_book_ids: Iterable[Any] = (),
        hist_total: int | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        history, times = self._history(events)
        mode = self.mode
        base = {
            "run_id": self.run_id,
            "id_namespace": "book_id_csv",
            "session_gap_hours": self.gap_hours,
            "sequence_length": int(len(history)),
        }
        if len(history) == 0:
            return {**base, "books": [], "degraded": mode == "covis_only", "mode": "empty"}

        hist_len = max(int(hist_total or 0), len(history))
        last_gap_h = float("nan")
        if len(times) >= 2 and times[-1] is not None and times[-2] is not None:
            last_gap_h = (times[-1] - times[-2]) / 3600.0

        pool, scores, from_covis, from_seq, matrix = self.score_pool(history, hist_len, last_gap_h)
        if mode == "stacking" and matrix is None:
            mode = "weighted"

        exclude = [self.to_item(b) for b in exclude_book_ids]
        keep = self._displayable[pool] & ~np.isin(pool, exclude)
        books = []
        for i in np.lexsort((pool, -scores)):
            if not keep[i]:
                continue
            item = int(pool[i])
            if from_covis[i] and from_seq[i]:
                source = "both"
            else:
                source = "covisitation" if from_covis[i] else "sasrec"
            books.append(
                {
                    "id": str(int(self._canonical[item])),
                    "item_idx": item,
                    "score": float(scores[i]),
                    "source": source,
                    "reason": REASONS[source],
                }
            )
            if len(books) >= limit:
                break
        logger.info(
            "session mode=%s history=%d books=%d took %.0fms",
            mode,
            len(history),
            len(books),
            (time.perf_counter() - started) * 1000.0,
        )
        return {**base, "books": books, "degraded": mode == "covis_only", "mode": mode}
