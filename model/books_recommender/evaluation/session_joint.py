"""Small common-cohort benchmark for the existing RRF and Session bundles.

Uses cached RRF candidates, not the full 206M interaction table. The target is
the RRF user's held-out positive; it is a general recommendation benchmark,
not a chronological next-book benchmark.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from books_recommender.evaluation.session_fusion import (
    evaluate,
    fuse_cohort,
    release_gate,
    tune_on_validation,
)

SOURCES = ("als", "content", "popularity")


def _old_work(item_idx: int) -> str:
    # prepare.py uses the numeric work ID as item_idx. Negative IDs are synthetic
    # fallbacks and cannot be converted without edition_to_work; keep distinct.
    return str(item_idx) if item_idx >= 0 else f"old-negative:{item_idx}"


def load_rrf_cache(cache_dir: Path, params: dict[str, Any], expected_split: str):
    """Read only the small cached cohort, keeping all users in the denominator."""
    import pyarrow.dataset as ds

    spec = json.loads((cache_dir / "spec.json").read_text(encoding="utf-8"))
    if spec.get("split") != expected_split:
        raise ValueError(f"Expected {expected_split} cache: {cache_dir}")
    if not all((cache_dir / name / "_SUCCESS").is_file() for name in ("truth", *SOURCES)):
        raise FileNotFoundError(f"RRF cache is incomplete: {cache_dir}")
    truth_table = ds.dataset(cache_dir / "truth", format="parquet").to_table(
        columns=["user_id", "item_idx"]
    )
    truth: dict[str, str] = {}
    for user_id, item_idx in zip(
        truth_table["user_id"].to_pylist(), truth_table["item_idx"].to_pylist(), strict=True
    ):
        key = str(user_id)
        if key in truth:
            raise ValueError(f"RRF cache contains more than one truth item for user {key}")
        truth[key] = _old_work(int(item_idx))
    if not truth:
        raise ValueError(f"No truth users in {cache_dir}")

    weights = params["weights"]
    constant = int(params["rank_constant"])
    if constant <= 0 or set(weights) != set(SOURCES):
        raise ValueError("Invalid selected RRF parameters")
    scored: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for name in SOURCES:
        table = ds.dataset(cache_dir / name, format="parquet").to_table(
            columns=["user_id", "item_idx", "rank"]
        )
        for user_id, item_idx, rank in zip(
            table["user_id"].to_pylist(),
            table["item_idx"].to_pylist(),
            table["rank"].to_pylist(),
            strict=True,
        ):
            scored[str(user_id)][int(item_idx)] += float(weights[name]) / (constant + int(rank))
    rankings = {
        user: [
            _old_work(item)
            for item in sorted(scored.get(user, {}), key=lambda item: (-scored[user][item], item))[
                :50
            ]
        ]
        for user in truth
    }
    return spec, truth, rankings


def _user_contexts(data, users: set[str]) -> dict[str, dict[str, Any]]:
    """Use the latest TRAIN event; validation/test events never enter a profile."""
    wanted = np.fromiter((int(user) for user in users), dtype=np.int64)
    selected = np.flatnonzero(np.isin(data.user, wanted))
    latest: dict[str, int] = {}
    seen: dict[str, set[int]] = defaultdict(set)
    observed: dict[str, set[int]] = defaultdict(set)
    for index in selected:
        user = str(int(data.user[index]))
        observed[user].add(int(data.item[index]))
        if data.region[index] != 0:
            continue
        latest[user] = int(index)
        seen[user].add(int(data.item[index]))
    result = {}
    for user, last in latest.items():
        start = int(data.sess_start[last])
        indices = np.arange(start, last + 1)
        indices = indices[data.region[indices] == 0][-data.max_len :]
        if len(indices) == 0:
            continue
        result[user] = {
            "items": np.asarray(data.item[indices], dtype=np.int32),
            "types": np.asarray(data.etype[indices], dtype=np.int8),
            "seen": seen[user],
            "observed": observed[user],
        }
    return result


def session_rankings(data_dir: Path, bundle: Path, users: set[str]):
    """Batch SASRec on GPU when available and fuse with Co-visitation."""
    import pyarrow.parquet as pq
    import torch

    from books_recommender.models.co_visitation import CoVisitation
    from books_recommender.models.sasrec import SASRec, SASRecConfig, topk_items
    from books_recommender.session.data import SessionData
    from books_recommender.session.hybrid import rrf_fuse

    data = SessionData(data_dir, mmap=True)
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    if data.meta.get("vocab_hash") != manifest.get("vocab_hash"):
        raise ValueError("Session bundle and compact data have different vocab hashes")
    if manifest.get("book_id_namespace") != "book_id_csv":
        raise ValueError("Session bundle uses a different book ID namespace")
    if not manifest.get("has_sasrec") or not (bundle / "sasrec.pt").is_file():
        raise FileNotFoundError("Full Session bundle with sasrec.pt is required")

    items = pq.read_table(bundle / "vocab_items.parquet", columns=["item_idx", "work_id"])
    work_by_idx = {
        int(index): str(work)
        for index, work in zip(
            items["item_idx"].to_pylist(), items["work_id"].to_pylist(), strict=True
        )
    }
    contexts = _user_contexts(data, users)
    if not contexts:
        return {}, {}, {}, set(), manifest

    covis = CoVisitation.load(bundle / "covis_neighbors.parquet", data.num_items)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    payload = torch.load(bundle / "sasrec.pt", map_location=device, weights_only=False)
    model = SASRec(SASRecConfig(**payload["config"])).to(device)
    model.load_state_dict(payload["state_dict"])
    model.eval()
    ordered_users = sorted(contexts, key=int)
    windows = np.zeros((len(ordered_users), data.max_len), dtype=np.int32)
    types = np.zeros_like(windows, dtype=np.int8)
    for row, user in enumerate(ordered_users):
        items_for_user = contexts[user]["items"]
        types_for_user = contexts[user]["types"]
        windows[row, -len(items_for_user) :] = items_for_user
        types[row, -len(types_for_user) :] = types_for_user
    width = int(manifest.get("candidates", 50))
    sas_ids, _ = topk_items(model, windows, types, k=min(width + data.max_len, 100),
                            batch_size=64, device=device)
    rankings: dict[str, list[str]] = {}
    seen_works: dict[str, list[str]] = {}
    observed_works: dict[str, list[str]] = {}
    for row, user in enumerate(ordered_users):
        context = contexts[user]
        blocked = context["seen"]
        cov = [
            index for index, _ in covis.recommend(
                context["items"], last_n=int(manifest.get("covis_last_n", 15)),
                exclude=blocked, top_n=width
            )
        ]
        sas = [int(index) for index in sas_ids[row] if int(index) not in blocked][:width]
        fused = rrf_fuse(
            cov, sas, k=float(manifest["rrf"]["k"]),
            w_sas=float(manifest["rrf"]["w_sas"]), limit=50, exclude=blocked
        )
        rankings[user] = [
            work_by_idx[item.item] for item in fused if item.item in work_by_idx
        ]
        seen_works[user] = [work_by_idx[index] for index in blocked if index in work_by_idx]
        observed_works[user] = [
            work_by_idx[index] for index in context["observed"] if index in work_by_idx
        ]
    del model
    if device == "cuda":
        torch.cuda.empty_cache()
    return rankings, seen_works, observed_works, set(contexts), manifest


def compare_cached_runs(
    validation_cache: Path,
    test_cache: Path,
    selected_rrf: Path,
    session_data: Path,
    session_bundle: Path,
    *,
    min_test_users: int = 30,
) -> dict[str, Any]:
    """Tune on old RRF validation users, test once on the cached test users."""
    selected = json.loads(selected_rrf.read_text(encoding="utf-8"))
    if selected.get("selected_on") != "validation":
        raise ValueError("RRF weights must have been selected on validation")
    val_spec, val_truth, val_long = load_rrf_cache(
        validation_cache, selected["params"], "validation"
    )
    test_spec, test_truth, test_long = load_rrf_cache(
        test_cache, selected["params"], "test"
    )
    if val_spec["run_id"] != test_spec["run_id"] or selected["run_id"] != val_spec["run_id"]:
        raise ValueError("RRF caches and selected weights belong to different runs")
    if val_spec["prepared_manifest_sha256"] != test_spec["prepared_manifest_sha256"]:
        raise ValueError("RRF validation and test use different prepared data")
    # Per-user holdout intentionally reuses users across validation and test.
    # The positive item, not the user identity, must differ for each user.
    if any(val_truth[user] == test_truth[user] for user in set(val_truth) & set(test_truth)):
        raise ValueError("Validation and test contain the same held-out item for a user")
    prior_report = test_cache / "rrf_fresh_test_report.json"
    baseline_verified = False
    if prior_report.is_file():
        prior = json.loads(prior_report.read_text(encoding="utf-8"))
        expected = float(prior["rrf_hybrid"]["metrics"]["ndcg@10"])
        actual = float(evaluate(test_long, test_truth, k=10)["ndcg@10"])
        if abs(actual - expected) > 1e-6:
            raise ValueError(
                f"Reconstructed RRF differs from saved report: {actual} versus {expected}"
            )
        baseline_verified = True

    all_users = set(val_truth) | set(test_truth)
    session, seen, observed, active, manifest = session_rankings(
        session_data, session_bundle, all_users
    )
    from pyarrow import parquet as pq

    vocab = pq.read_table(
        session_bundle / "vocab_items.parquet", columns=["work_id"]
    )["work_id"].to_pylist()
    available_works = set(map(str, vocab))

    def eligible(truth):
        return {
            user: target for user, target in truth.items()
            if user in active and target not in observed.get(user, ())
        }

    val = eligible(val_truth)
    test = eligible(test_truth)
    if not val or not test:
        raise ValueError("No overlap with non-leaking Session histories; cannot tune/evaluate")
    tuning = tune_on_validation(
        val_long, session, val, seen=seen, weights=(0.25, 0.5, 0.75), k=10
    )
    weight = float(tuning["selected"]["session_weight"])
    fused = fuse_cohort(test_long, session, test, session_weight=weight, seen=seen, k=10)
    incumbent = evaluate(test_long, test, k=10)
    candidate = evaluate(fused, test, k=10)
    gate = release_gate(
        incumbent, candidate, k=10, min_users=min_test_users,
        same_cohort=True, leakage_audit_passed=baseline_verified
    )
    return {
        "benchmark": "old_RRF_heldout_positive_with_train_only_session_context",
        "limitation": "Not a chronological next-book test; old RRF used a random per-user split.",
        "long_term_run_id": val_spec["run_id"],
        "session_run_id": manifest["run_id"],
        "session_vocab_hash": manifest["vocab_hash"],
        "baseline_reconstruction_verified": baseline_verified,
        "validation": {
            "rrf_cache_users": len(val_truth), "eligible_users": len(val),
            "session_target_in_vocab_share": (
                sum(t in available_works for t in val.values()) / len(val)
            ),
            "rrf_only": evaluate(val_long, val, k=10),
            "session_only": evaluate(session, val, k=10),
            "selected": tuning["selected"], "trials": tuning["trials"],
        },
        "test": {
            "rrf_cache_users": len(test_truth), "eligible_users": len(test),
            "session_target_in_vocab_share": (
                sum(t in available_works for t in test.values()) / len(test)
            ),
            "incumbent": incumbent,
            "session_only": evaluate(session, test, k=10),
            "fusion": candidate,
        },
        "selected_session_weight": weight,
        "rank_constant": 60,
        "release_gate": gate,
    }
