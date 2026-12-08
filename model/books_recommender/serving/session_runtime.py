"""Session hybrid serving: Co-visitation + SASRec fused with RRF (book_id_csv namespace)."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import numpy as np

from books_recommender.models.co_visitation import CoVisitation
from books_recommender.session.hybrid import rrf_fuse

logger = logging.getLogger(__name__)

ETYPE_CODES = {"weak": 1, "strong": 2}
REQUIRED_FILES = (
    "manifest.json",
    "covis_neighbors.parquet",
    "vocab_items.parquet",
    "vocab_aliases.parquet",
)


class SessionBundleError(RuntimeError):
    """The session bundle is missing or unusable (service should answer 503)."""


def bundle_ready(bundle: Path) -> bool:
    return all((bundle / name).exists() for name in REQUIRED_FILES)


class SessionHybridRecommender:
    def __init__(self, bundle: Path, load_sasrec: bool = True):
        bundle = Path(bundle)
        missing = [name for name in REQUIRED_FILES if not (bundle / name).exists()]
        if missing:
            raise SessionBundleError(f"Session bundle {bundle} is missing: {', '.join(missing)}")
        import pyarrow.parquet as pq

        self.manifest: dict[str, Any] = json.loads(
            (bundle / "manifest.json").read_text(encoding="utf-8")
        )
        self.num_items = int(self.manifest["num_items"])
        self.max_len = int(self.manifest.get("max_len", 30))
        self.gap_hours = float(self.manifest.get("session_gap_hours", 168))
        rrf = self.manifest.get("rrf", {})
        self.rrf_k = float(rrf.get("k", 10))
        self.rrf_w = float(rrf.get("w_sas", 0.6))
        self.candidates = int(self.manifest.get("candidates", 50))
        self.covis_last_n = int(self.manifest.get("covis_last_n", 15))

        aliases = pq.read_table(bundle / "vocab_aliases.parquet").to_pandas()
        self._alias = np.zeros(int(aliases["book_id"].max()) + 1, dtype=np.int32)
        self._alias[aliases["book_id"].to_numpy(np.int64)] = aliases["item_idx"].to_numpy(np.int32)
        items = pq.read_table(bundle / "vocab_items.parquet").to_pandas().sort_values("item_idx")
        self._canonical = np.zeros(self.num_items + 1, dtype=np.int64)
        self._canonical[items["item_idx"].to_numpy(np.int64)] = items["canonical_book_id"].to_numpy(
            np.int64
        )

        self.covis = CoVisitation.load(bundle / "covis_neighbors.parquet", self.num_items)
        self.sasrec = None
        self.sasrec_error: str | None = None
        self._lock = threading.Lock()
        if load_sasrec and (bundle / "sasrec.pt").exists():
            self._load_sasrec(bundle / "sasrec.pt")
        elif load_sasrec:
            self.sasrec_error = "sasrec.pt not present in bundle"

    def _load_sasrec(self, path: Path) -> None:
        try:
            import torch

            from books_recommender.models.sasrec import SASRec, SASRecConfig

            torch.set_num_threads(max(1, int(self.manifest.get("torch_threads", 2))))
            payload = torch.load(path, map_location="cpu")
            model = SASRec(SASRecConfig(**payload["config"]))
            model.load_state_dict(payload["state_dict"])
            model.eval()
            self.sasrec = model
        except Exception as error:  # torch missing/corrupt weights: degrade to Co-visitation only
            self.sasrec_error = f"{type(error).__name__}: {error}"
            logger.warning("SASRec unavailable, serving Co-visitation only: %s", self.sasrec_error)

    @property
    def run_id(self) -> str:
        return str(self.manifest.get("run_id", "session"))

    def health(self) -> dict[str, Any]:
        return {
            "session_ready": True,
            "session_run_id": self.run_id,
            "session_gap_hours": self.gap_hours,
            "session_sasrec": self.sasrec is not None,
            "session_degraded": self.sasrec is None,
        }

    def to_item(self, book_id: Any) -> int:
        try:
            value = int(str(book_id))
        except (TypeError, ValueError):
            return 0
        if 0 <= value < len(self._alias):
            return int(self._alias[value])
        return 0

    def _sequence(self, events: Iterable[dict[str, Any]]) -> tuple[list[int], list[int]]:
        """Training-consistent sequence: one event per item (first position, strongest type)."""
        order: list[int] = []
        strongest: dict[int, int] = {}
        for event in events:
            item = self.to_item(event.get("book_id"))
            if item <= 0:
                continue
            code = ETYPE_CODES.get(str(event.get("event_type", "weak")), 1)
            if item not in strongest:
                order.append(item)
                strongest[item] = code
            else:
                strongest[item] = max(strongest[item], code)
        order = order[-self.max_len :]
        return order, [strongest[i] for i in order]

    def _sasrec_ranked(self, items: list[int], types: list[int], exclude: set[int]) -> list[int]:
        if self.sasrec is None or not items:
            return []
        import torch

        window = np.zeros((1, self.max_len), dtype=np.int64)
        kinds = np.zeros((1, self.max_len), dtype=np.int64)
        window[0, self.max_len - len(items) :] = items
        kinds[0, self.max_len - len(items) :] = types
        blocked = [i for i in {*items, *exclude} if 0 < i <= self.num_items]
        with self._lock, torch.inference_mode():
            logits = self.sasrec.scores(torch.from_numpy(window), torch.from_numpy(kinds)).float()[
                0
            ]
            if blocked:
                logits[torch.tensor(blocked)] = float("-inf")
            logits[0] = float("-inf")
            values, ids = torch.topk(logits, k=min(self.candidates, len(logits) - 1))
        return [
            int(i)
            for i, v in zip(ids.tolist(), values.tolist(), strict=True)
            if np.isfinite(v)
        ]

    def recommend(
        self,
        events: list[dict[str, Any]],
        limit: int = 20,
        exclude_book_ids: Iterable[Any] = (),
    ) -> dict[str, Any]:
        items, types = self._sequence(events)
        exclude = {self.to_item(b) for b in exclude_book_ids}
        exclude.discard(0)
        base = {
            "run_id": self.run_id,
            "id_namespace": "book_id_csv",
            "session_gap_hours": self.gap_hours,
            "sequence_length": len(items),
        }
        if not items:
            return {**base, "books": [], "degraded": self.sasrec is None, "mode": "empty"}

        cov = [
            i
            for i, _ in self.covis.recommend(
                items, last_n=self.covis_last_n, exclude=exclude, top_n=self.candidates
            )
        ]
        sas = self._sasrec_ranked(items, types, exclude)
        fused = rrf_fuse(
            cov, sas, k=self.rrf_k, w_sas=self.rrf_w, limit=limit, exclude=exclude | set(items)
        )
        reasons = {
            "both": "Co-viewed in similar sessions and predicted as your next read.",
            "covisitation": "Readers often pick this together with what you just viewed.",
            "sasrec": "Predicted as the next book in your reading session.",
        }
        books = [
            {
                "id": str(int(self._canonical[f.item])),
                "item_idx": int(f.item),
                "score": float(f.score),
                "rank_cov": f.rank_cov,
                "rank_sas": f.rank_sas,
                "source": f.source,
                "reason": reasons[f.source],
            }
            for f in fused
            if self._canonical[f.item] > 0
        ]
        mode = "hybrid" if self.sasrec is not None else "covisitation_only"
        return {**base, "books": books, "degraded": self.sasrec is None, "mode": mode}
