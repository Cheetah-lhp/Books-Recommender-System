"""Offline evaluation: Popular vs Co-visitation vs SASRec vs RRF hybrid.

All models are compared on the SAME val/test samples through their Top-N candidate lists
(N = ``hybrid.candidates``), which is exact for HR/NDCG/MRR@K with K <= N. SASRec itself ranks
the full item vocabulary before truncation (no sampled metrics).
"""

from __future__ import annotations

import argparse
import itertools
import json
from pathlib import Path
from typing import Any

import numpy as np

from books_recommender.models.co_visitation import CoVisitation
from books_recommender.session.config import load_session_config
from books_recommender.session.data import SessionData
from books_recommender.session.hybrid import rrf_fuse

KS = (10, 20)


def ranks_in_lists(lists: np.ndarray, targets: np.ndarray) -> np.ndarray:
    """1-based rank of each target in its candidate row; 0 when absent."""
    hit = lists == targets[:, None]
    found = hit.any(axis=1)
    return np.where(found, hit.argmax(axis=1) + 1, 0)


def metrics_from_ranks(ranks: np.ndarray, ks: tuple[int, ...] = KS) -> dict[str, float]:
    result: dict[str, float] = {"n": int(len(ranks))}
    if len(ranks) == 0:
        return result
    for k in ks:
        in_k = (ranks > 0) & (ranks <= k)
        result[f"HR@{k}"] = float(in_k.mean())
        result[f"NDCG@{k}"] = float(np.where(in_k, 1.0 / np.log2(np.maximum(ranks, 1) + 1.0), 0.0).mean())
    k_max = max(ks)
    in_k = (ranks > 0) & (ranks <= k_max)
    result[f"MRR@{k_max}"] = float(np.where(in_k, 1.0 / np.maximum(ranks, 1), 0.0).mean())
    return result


def pad_lists(lists: list[list[int]], width: int) -> np.ndarray:
    out = np.zeros((len(lists), width), dtype=np.int64)
    for row, values in enumerate(lists):
        values = values[:width]
        out[row, : len(values)] = values
    return out


def popular_lists(popularity: np.ndarray, windows: np.ndarray, width: int) -> np.ndarray:
    order = np.argsort(-popularity)
    order = order[order > 0][: width + windows.shape[1] + 5]
    out = np.zeros((len(windows), width), dtype=np.int64)
    for row, window in enumerate(windows):
        blocked = set(window.tolist())
        picked = [int(i) for i in order if int(i) not in blocked][:width]
        out[row, : len(picked)] = picked
    return out


def covis_lists(covis: CoVisitation, windows: np.ndarray, last_n: int, width: int) -> np.ndarray:
    lists = [[i for i, _ in covis.recommend(row[row > 0], last_n=last_n, top_n=width)] for row in windows]
    return pad_lists(lists, width)


def fuse_lists(cov: np.ndarray, sas: np.ndarray, k: float, w: float, limit: int) -> np.ndarray:
    out = np.zeros((len(cov), limit), dtype=np.int64)
    for row in range(len(cov)):
        fused = rrf_fuse(cov[row].tolist(), sas[row].tolist(), k=k, w_sas=w, limit=limit)
        out[row, : len(fused)] = [f.item for f in fused]
    return out


def tune_rrf(
    cov: np.ndarray, sas: np.ndarray, targets: np.ndarray, grid_k: list[float], grid_w: list[float], limit: int
) -> dict[str, Any]:
    """Grid search on VALIDATION samples only (select by NDCG@20)."""
    best: dict[str, Any] = {"NDCG@20": -1.0}
    trials = []
    for k, w in itertools.product(grid_k, grid_w):
        fused = fuse_lists(cov, sas, k, w, limit)
        m = metrics_from_ranks(ranks_in_lists(fused, targets))
        trials.append({"k": k, "w_sas": w, **{key: m[key] for key in ("HR@20", "NDCG@20")}})
        if m["NDCG@20"] > best["NDCG@20"]:
            best = {"k": k, "w_sas": w, "NDCG@20": m["NDCG@20"], "HR@20": m["HR@20"]}
    best["trials"] = trials
    return best


def prefix_buckets(data: SessionData, idx: np.ndarray) -> dict[str, np.ndarray]:
    length = np.minimum(idx - data.sess_start[idx], data.max_len)
    return {"len=1": length == 1, "len=2-5": (length >= 2) & (length <= 5), "len>=6": length >= 6}


def evaluate_split(
    data: SessionData,
    split: str,
    covis: CoVisitation | None,
    sas_model: Any | None,
    cfg: dict[str, Any],
    n_samples: int | None = None,
    rrf_params: dict[str, float] | None = None,
    device: str = "cpu",
    seed: int = 0,
    shuffle_targets: bool = False,
) -> dict[str, Any]:
    from books_recommender.models.sasrec import topk_items

    hcfg = cfg["hybrid"]
    width = int(hcfg["candidates"])
    idx = data.targets[split]
    if n_samples and len(idx) > n_samples:
        idx = np.sort(np.random.default_rng(seed).choice(idx, size=n_samples, replace=False))
    windows, types = data.windows(idx)
    targets = data.target_items(idx)
    if shuffle_targets:
        targets = np.random.default_rng(seed + 1).permutation(targets)

    lists: dict[str, np.ndarray] = {"popular": popular_lists(data.popularity(), windows, width)}
    if covis is not None:
        lists["covisitation"] = covis_lists(covis, windows, int(cfg["covis"]["inference_last_n"]), width)
    if sas_model is not None:
        ids, _ = topk_items(sas_model, windows, types, k=width, device=device)
        lists["sasrec"] = ids
    params = rrf_params or {"k": float(hcfg["k"]), "w_sas": float(hcfg["w_sas"])}
    if "covisitation" in lists and "sasrec" in lists:
        lists["hybrid_rrf"] = fuse_lists(
            lists["covisitation"], lists["sasrec"], params["k"], params["w_sas"], int(hcfg["limit"])
        )

    report: dict[str, Any] = {"split": split, "samples": int(len(idx)), "rrf": params, "models": {}}
    buckets = prefix_buckets(data, idx)
    for name, rec in lists.items():
        ranks = ranks_in_lists(rec, targets)
        entry = metrics_from_ranks(ranks)
        used = rec[rec > 0]
        entry["coverage@20"] = float(len(np.unique(rec[:, :20][rec[:, :20] > 0])) / max(data.num_items, 1))
        entry["avg_list_len"] = float((rec > 0).sum(axis=1).mean()) if len(rec) else 0.0
        entry["by_prefix"] = {
            label: metrics_from_ranks(ranks[mask])
            for label, mask in buckets.items()
            if mask.any()
        }
        report["models"][name] = entry
        del used
    return report


def evaluate_all(
    data: SessionData,
    covis: CoVisitation | None,
    sas_model: Any | None,
    cfg: dict[str, Any],
    n_samples: int | None = None,
    device: str = "cpu",
) -> dict[str, Any]:
    """Tune RRF on val only, then report val + test with the chosen parameters."""
    from books_recommender.models.sasrec import topk_items

    hcfg = cfg["hybrid"]
    width = int(hcfg["candidates"])
    result: dict[str, Any] = {"vocab_stats": _stats(data.root)}
    params = {"k": float(hcfg["k"]), "w_sas": float(hcfg["w_sas"])}
    if covis is not None and sas_model is not None:
        idx = data.targets["val"]
        if n_samples and len(idx) > n_samples:
            idx = np.sort(np.random.default_rng(0).choice(idx, size=n_samples, replace=False))
        windows, types = data.windows(idx)
        targets = data.target_items(idx)
        cov = covis_lists(covis, windows, int(cfg["covis"]["inference_last_n"]), width)
        sas, _ = topk_items(sas_model, windows, types, k=width, device=device)
        tuned = tune_rrf(cov, sas, targets, list(hcfg["tune_k"]), list(hcfg["tune_w"]), int(hcfg["limit"]))
        result["rrf_tuning_on_val"] = {k: v for k, v in tuned.items() if k != "trials"}
        result["rrf_tuning_trials"] = tuned["trials"]
        params = {"k": float(tuned["k"]), "w_sas": float(tuned["w_sas"])}
        slide_default = {"k": float(hcfg["k"]), "w_sas": float(hcfg["w_sas"])}
        result["rrf_slide_defaults"] = slide_default
    for split in ("val", "test"):
        result[split] = evaluate_split(data, split, covis, sas_model, cfg, n_samples, params, device)
    return result


def _stats(root: Path) -> dict[str, Any]:
    path = Path(root) / "stats.json"
    return json.loads(path.read_text(encoding="utf-8")).get("pass2b", {}) if path.exists() else {}


def check_release_gate(report: dict[str, Any]) -> dict[str, Any]:
    """Pass criterion: hybrid NDCG@20 >= best single model on val AND test and > Popular."""
    out: dict[str, Any] = {}
    for split in ("val", "test"):
        models = report[split]["models"]
        if "hybrid_rrf" not in models:
            out[split] = {"passed": False, "reason": "hybrid missing"}
            continue
        singles = [models[m]["NDCG@20"] for m in ("covisitation", "sasrec") if m in models]
        hybrid = models["hybrid_rrf"]["NDCG@20"]
        out[split] = {
            "hybrid": hybrid,
            "best_single": max(singles) if singles else None,
            "popular": models["popular"]["NDCG@20"],
            "passed": bool(singles and hybrid >= max(singles) and hybrid > models["popular"]["NDCG@20"]),
        }
    out["passed"] = all(v.get("passed") for v in out.values() if isinstance(v, dict))
    return out


def main() -> None:
    import torch

    from books_recommender.models.sasrec import SASRec, SASRecConfig

    parser = argparse.ArgumentParser(description="Evaluate session models on val/test.")
    parser.add_argument("--config", default="model/configs/session.yaml")
    parser.add_argument("--data", default=None)
    parser.add_argument("--artifacts", default=None)
    parser.add_argument("--samples", type=int, default=None)
    args = parser.parse_args()
    cfg = load_session_config(args.config)
    data = SessionData(args.data or cfg["paths"]["output"])
    art = Path(args.artifacts or cfg["paths"]["artifacts"])
    covis = None
    if (art / "covis_neighbors.parquet").exists():
        covis = CoVisitation.load(art / "covis_neighbors.parquet", data.num_items)
    sas = None
    device = "cuda" if torch.cuda.is_available() else "cpu"
    if (art / "sasrec.pt").exists():
        payload = torch.load(art / "sasrec.pt", map_location=device)
        sas = SASRec(SASRecConfig(**payload["config"])).to(device)
        sas.load_state_dict(payload["state_dict"])
    report = evaluate_all(data, covis, sas, cfg, args.samples or cfg["sasrec"]["eval_max_samples"], device)
    report["release_gate"] = check_release_gate(report)
    out = art / "metrics.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "rrf_tuning_trials"}, indent=2))


if __name__ == "__main__":
    main()
