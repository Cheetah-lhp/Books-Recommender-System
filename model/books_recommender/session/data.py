"""Loader for the compact session dataset written by ``build_dataset``."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from books_recommender.session.split import gather_windows


class SessionData:
    def __init__(self, root: str | Path, mmap: bool = False):
        self.root = Path(root)
        mode = "r" if mmap else None
        events = self.root / "events"
        self.item = np.load(events / "item.npy", mmap_mode=mode)
        self.etype = np.load(events / "etype.npy", mmap_mode=mode)
        self.time = np.load(events / "time.npy", mmap_mode=mode)
        self.sess_start = np.load(events / "sess_start.npy", mmap_mode=mode)
        self.region = np.load(events / "region.npy", mmap_mode=mode)
        self.user = np.load(events / "user.npy", mmap_mode=mode)
        self.targets = {
            name: np.load(self.root / f"targets_{name}.npy") for name in ("train", "val", "test")
        }
        self.meta = json.loads((self.root / "vocab.json").read_text(encoding="utf-8"))
        self.num_items = int(self.meta["num_items"])
        self.max_len = int(self.meta["max_len"])
        support_path = self.root / "item_support.npy"
        self.item_support = (
            np.load(support_path)
            if support_path.exists()
            else np.zeros(self.num_items + 1, np.float32)
        )

    def windows(self, idx: np.ndarray, max_len: int | None = None) -> tuple[np.ndarray, np.ndarray]:
        return gather_windows(self.item, self.etype, self.sess_start, idx, max_len or self.max_len)

    def target_items(self, idx: np.ndarray) -> np.ndarray:
        return np.asarray(self.item[np.asarray(idx)], dtype=np.int64)

    def stream(self) -> dict[str, np.ndarray]:
        return {
            "item": np.asarray(self.item),
            "etype": np.asarray(self.etype),
            "time": np.asarray(self.time),
            "sess_start": np.asarray(self.sess_start),
            "region": np.asarray(self.region),
        }

    def popularity(self) -> np.ndarray:
        """Popularity scores per item idx (from interactions; falls back to train frequency)."""
        if float(self.item_support.sum()) > 0:
            return self.item_support
        counts = np.bincount(
            np.asarray(self.item)[np.asarray(self.region) == 0], minlength=self.num_items + 1
        )
        return counts.astype(np.float32)
