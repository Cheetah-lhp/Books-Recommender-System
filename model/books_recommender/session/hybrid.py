"""Reciprocal Rank Fusion of Co-visitation and SASRec candidate lists.

``score = 1 / (k + rank_cov) + w / (k + rank_sas)`` with 1-indexed ranks; an item missing from
one list contributes 0 for that list. Slide defaults: ``k = 10``, ``w = 0.6``.
Example from the slide: rank_cov 4 -> 1/14 = 0.071; rank_sas 1 -> 0.6/11 = 0.055.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class FusedItem:
    item: int
    score: float
    rank_cov: int | None
    rank_sas: int | None

    @property
    def source(self) -> str:
        if self.rank_cov is not None and self.rank_sas is not None:
            return "both"
        return "covisitation" if self.rank_cov is not None else "sasrec"


def rrf_fuse(
    cov_items: Sequence[int],
    sas_items: Sequence[int],
    k: float = 10.0,
    w_sas: float = 0.6,
    limit: int = 20,
    exclude: set[int] | None = None,
) -> list[FusedItem]:
    blocked = exclude or set()
    cov_rank: dict[int, int] = {}
    for item in cov_items:
        if item > 0 and item not in blocked and item not in cov_rank:
            cov_rank[item] = len(cov_rank) + 1
    sas_rank: dict[int, int] = {}
    for item in sas_items:
        if item > 0 and item not in blocked and item not in sas_rank:
            sas_rank[item] = len(sas_rank) + 1
    fused: list[FusedItem] = []
    for item in dict.fromkeys([*cov_rank, *sas_rank]):
        rc, rs = cov_rank.get(item), sas_rank.get(item)
        score = (1.0 / (k + rc) if rc is not None else 0.0) + (
            w_sas / (k + rs) if rs is not None else 0.0
        )
        fused.append(FusedItem(item, score, rc, rs))
    fused.sort(key=lambda f: (-f.score, f.item))
    return fused[:limit]
