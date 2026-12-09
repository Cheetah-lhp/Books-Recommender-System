"""Portable two-session Kaggle retraining experiment."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from copy import deepcopy
from pathlib import Path

from books_recommender.artifacts import write_json

TRIALS = {
    "baseline": (64, 20.0, 0.05),
    "als32a1": (32, 1.0, 0.1),
    "als32a5": (32, 5.0, 0.1),
    "als64a1": (64, 1.0, 0.1),
    "als64a5": (64, 5.0, 0.1),
}
SOURCES = ("base_popularity", "base_content", "popularity", "content", "item_item", *TRIALS)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def strong_frame(frame):
    from pyspark.sql import functions as F

    positive = (
        F.coalesce(F.col("is_read"), F.lit(False))
        | F.coalesce(F.col("is_reviewed"), F.lit(False))
        | (F.coalesce(F.col("rating"), F.lit(0)) >= 3)
    )
    return frame.filter(positive).withColumn(
        "strength",
        (
            F.lit(1.0)
            + F.when(F.col("rating") >= 4, 1.0).otherwise(0.0)
            + F.when(F.col("rating") == 5, 1.0).otherwise(0.0)
        ).cast("float"),
    )


def config_for(root, name):
    cfg = deepcopy(read(root / "experiment.json")["config"])
    cfg["paths"]["processed"] = str(
        root / ("base" if name in {"baseline", "base_popularity", "base_content"} else "strong")
    )
    cfg["paths"]["checkpoints"] = "/kaggle/temp/retrain-checkpoints"
    cfg["serving"] = {"enabled": False, "max_items": 1000000}
    if name in TRIALS:
        rank, alpha, reg = TRIALS[name]
        cfg["models"]["als"].update(rank=rank, alpha=alpha, reg_param=reg, tune={"enabled": False})
    return cfg


def checkpoint(root, key, action):
    marker = root / "completed" / (key + ".json")
    if marker.is_file():
        if key in {"base", "strong"}:
            required = [root / key / "manifest.json", root / key / "interactions/_SUCCESS"]
        elif key.startswith("train_"):
            name = key.removeprefix("train_")
            part = (
                "models/als/parameters.json"
                if name in TRIALS
                else "models/content/features/_SUCCESS"
                if name.endswith("content")
                else "models/popularity/global/_SUCCESS"
                if name.endswith("popularity")
                else "models/item_item/neighbors/_SUCCESS"
            )
            required = [root / "runs" / name / part]
        elif key.startswith(("validation_", "test_")):
            split, name = key.split("_", 1)
            required = [root / "candidates" / split / name / "_SUCCESS"]
        else:
            required = []
        missing = [str(p) for p in required if not p.is_file()]
        if missing:
            raise FileNotFoundError(
                f"Checkpoint {key} thiếu artifacts: {missing}. Restore Output đầy đủ."
            )
        print("RESUME:", key, flush=True)
        return
    print("START:", key, flush=True)
    action()
    write_json(marker, {"completed": key})
    print("DONE:", key, flush=True)


def prepare(spark, root, cfg):
    from books_recommender.data.prepare import prepare_dataset

    base = root / "base"
    cfg["paths"]["processed"] = str(base)
    checkpoint(root, "base", lambda: prepare_dataset(spark, cfg))

    def build():
        rows = spark.read.parquet(str(base / "interactions"))
        train = rows.filter("split = 'train'")
        clean = strong_frame(train)
        dest = root / "strong"
        # Holdout truth is frozen before filtering train; keep weak seen items in base.
        clean.unionByName(rows.filter("split != 'train'")).write.mode("overwrite").partitionBy(
            "split"
        ).parquet(str(dest / "interactions"))
        for table in ("books", "edition_to_work"):
            shutil.copytree(base / table, dest / table, dirs_exist_ok=True)
        write_json(dest / "manifest.json", read(base / "manifest.json"))
        write_json(
            root / "data_audit.json",
            {
                "base_train": train.count(),
                "strong_train": clean.count(),
                "truth_unchanged": True,
                "policy": "read/review/rating>=3; strength=1+rating>=4+rating=5",
            },
        )

    checkpoint(root, "strong", build)


def train(spark, root, name):
    from books_recommender.models.als import train_als
    from books_recommender.models.content import train_content
    from books_recommender.models.item_item import train_item_item
    from books_recommender.models.popularity import train_popularity

    cfg = config_for(root, name)
    run = root / "runs" / name
    run.mkdir(parents=True, exist_ok=True)
    trainer = (
        train_als
        if name in TRIALS
        else {
            "popularity": train_popularity,
            "content": train_content,
            "item_item": train_item_item,
            "base_popularity": train_popularity,
            "base_content": train_content,
        }[name]
    )
    checkpoint(root, "train_" + name, lambda: trainer(spark, cfg, run))


def cache(spark, root, split, source):
    from pyspark.sql import functions as F

    from books_recommender.models.als import als_candidates, load_als
    from books_recommender.models.content import content_candidates
    from books_recommender.models.hybrid import exclude_seen_and_rank
    from books_recommender.models.item_item import item_item_candidates
    from books_recommender.models.popularity import popularity_candidates

    spec = read(root / "experiment.json")
    folder = root / "candidates" / split

    def truth_cache():
        truth = spark.read.parquet(str(root / "base/interactions")).filter(F.col("split") == split)
        count = spec["validation_users"] if split == "validation" else spec["test_users"]
        offset = 0 if split == "validation" else spec["test_offset"]
        ordered = (
            truth.select("user_id")
            .distinct()
            .orderBy(F.xxhash64("user_id", F.lit(42)), "user_id")
            .limit(count + offset)
            .cache()
        )
        skipped = ordered.orderBy(F.xxhash64("user_id", F.lit(42)), "user_id").limit(offset)
        users = ordered.join(skipped, "user_id", "left_anti") if offset else ordered
        truth.join(users, "user_id").select(
            "user_id", "item_idx", "rating", "is_read", "is_reviewed"
        ).write.mode("overwrite").parquet(str(folder / "truth"))
        ordered.unpersist()

    checkpoint(root, split + "_truth", truth_cache)

    def retrieve():
        users = spark.read.parquet(str(folder / "truth")).select("user_id").distinct()
        seen = (
            spark.read.parquet(str(root / "base/interactions"))
            .filter("split = 'train'")
            .join(users, "user_id")
            .cache()
        )
        history = (
            spark.read.parquet(str(root / "strong/interactions"))
            .filter("split = 'train'")
            .join(users, "user_id")
            .cache()
        )
        limit = int(spec["candidates"])
        # All weak seen items remain excluded, even though not used to fit strong models.
        max_seen = seen.groupBy("user_id").count().agg(F.max("count")).first()[0] or 0
        request = limit + int(max_seen)
        run = root / "runs" / source
        if source in TRIALS:
            raw = als_candidates(load_als(run), users, request)
        elif source in {"content", "base_content"}:
            raw = content_candidates(
                spark, run, seen if source == "base_content" else history, request, 50
            )
        elif source == "item_item":
            raw = item_item_candidates(spark, run, history, request)
        else:
            raw = popularity_candidates(spark, run, users, request)
        exclude_seen_and_rank(raw, seen, limit).select(
            "user_id", "item_idx", "score", "rank"
        ).write.mode("overwrite").parquet(str(folder / source))
        history.unpersist()
        seen.unpersist()

    checkpoint(root, split + "_" + source, retrieve)


def load_cohort(root, split):
    import pyarrow.dataset as ds

    folder = root / "candidates" / split
    rows = ds.dataset(folder / "truth", format="parquet").to_table().to_pylist()
    truth = {str(r["user_id"]): int(r["item_idx"]) for r in rows}
    if not truth or len(truth) != len(rows):
        raise ValueError("Expected one positive per user")
    rankings = {}
    for source in SOURCES:
        grouped = {}
        # Bounded cache only (default 2,000 users x 1,000 items); never full data.
        table = ds.dataset(folder / source, format="parquet")
        for batch in table.to_batches(columns=["user_id", "item_idx", "score", "rank"]):
            for r in batch.to_pylist():
                grouped.setdefault(str(r["user_id"]), []).append(r)
        rankings[source] = {u: sorted(v, key=lambda r: r["rank"]) for u, v in grouped.items()}
    return rows, truth, rankings


def fused(rankings, weights, limit=20):
    from collections import defaultdict

    scores = defaultdict(lambda: defaultdict(float))
    for name, weight in weights.items():
        for user, rows in rankings[name].items():
            for row in rows:
                scores[user][row["item_idx"]] += weight / (60 + row["rank"])
    return {u: sorted(items, key=lambda i: (-items[i], i))[:limit] for u, items in scores.items()}


def metrics(pred, truth, catalog):
    from books_recommender.evaluation.metrics import ndcg_at_k, recall_at_k, reciprocal_rank

    result = {"users": len(truth)}
    for k in (5, 10, 20):
        for name, fn in (("ndcg", ndcg_at_k), ("recall", recall_at_k), ("mrr", reciprocal_rank)):
            result[f"{name}@{k}"] = sum(
                fn(pred.get(u, []), {i}, k) for u, i in truth.items()
            ) / len(truth)
        result[f"catalog_coverage@{k}"] = (
            len({i for u in truth for i in pred.get(u, [])[:k]}) / catalog
        )
    return result


def variants():
    result = {s: {s: 1.0} for s in SOURCES if not s.startswith("base")}
    for als in tuple(TRIALS)[1:]:
        for a, c, i, p in ((0.5, 0.2, 0.2, 0.1), (0.35, 0.25, 0.25, 0.15), (0.6, 0.1, 0.3, 0.0)):
            result[f"{als}_{a}_{i}"] = {als: a, "content": c, "item_item": i, "popularity": p}
    return result


def old_hybrid(rankings):
    import math
    from collections import defaultdict

    values = defaultdict(lambda: defaultdict(float))
    for source, weight in (("baseline", 0.7), ("base_content", 0.25), ("base_popularity", 0.05)):
        for user, rows in rankings[source].items():
            low = min(r["score"] for r in rows)
            high = max(r["score"] for r in rows)
            for row in rows:
                norm = (row["score"] - low) / (high - low) if high > low else 1.0
                if math.isfinite(norm):
                    values[user][row["item_idx"]] += weight * norm
    return {u: sorted(scores, key=lambda i: (-scores[i], i))[:20] for u, scores in values.items()}


def report(root, split):
    rows, truth, rankings = load_cohort(root, split)
    catalog = read(root / "base/manifest.json")["books"]
    baselines = {
        s: metrics(fused(rankings, {s: 1.0}), truth, catalog)
        for s in ("baseline", "base_popularity", "popularity")
    }
    baselines["old_hybrid"] = metrics(old_hybrid(rankings), truth, catalog)
    diagnostics = {
        s: {
            str(k): sum(
                any(r["item_idx"] == i for r in users.get(u, [])[:k]) for u, i in truth.items()
            )
            / len(truth)
            for k in (100, 300, 500, 1000)
        }
        for s, users in rankings.items()
    }
    choices = (
        variants()
        if split == "validation"
        else {"selected": read(root / "selected.json")["weights"]}
    )
    trials = {
        n: {"weights": w, "metrics": metrics(fused(rankings, w), truth, catalog)}
        for n, w in choices.items()
    }
    result = {
        "split": split,
        "baselines": baselines,
        "candidate_recall": diagnostics,
        "trials": trials,
    }
    result["candidate_union_recall"] = sum(
        any(
            any(r["item_idx"] == i for r in users.get(u, []))
            for source, users in rankings.items()
            if not source.startswith("base")
        )
        for u, i in truth.items()
    ) / len(truth)
    digest = hashlib.sha256((root / "experiment.json").read_bytes()).hexdigest()
    if split == "validation":
        name = max(
            trials,
            key=lambda n: (trials[n]["metrics"]["ndcg@10"], trials[n]["metrics"]["recall@10"], n),
        )
        write_json(
            root / "selected.json",
            {
                "selected_on": "validation",
                "name": name,
                **trials[name],
                "experiment_sha256": digest,
            },
        )
    else:
        selected = read(root / "selected.json")
        if selected["experiment_sha256"] != digest or selected["selected_on"] != "validation":
            raise ValueError("Experiment changed after validation")
        strong_truth = {
            str(r["user_id"]): int(r["item_idx"])
            for r in rows
            if r["is_read"] or r["is_reviewed"] or (r["rating"] or 0) >= 3
        }
        result["strong_target_users"] = len(strong_truth)
        if strong_truth:
            result["strong_target_metrics"] = metrics(
                fused(rankings, selected["weights"]), strong_truth, catalog
            )
        result["release_gate"] = all(
            trials["selected"]["metrics"]["ndcg@10"] > m["ndcg@10"] for m in baselines.values()
        )
        # Paired bootstrap: all methods share each resampled user, including misses.
        import numpy as np

        from books_recommender.evaluation.metrics import ndcg_at_k

        candidate = fused(rankings, selected["weights"])
        baseline = old_hybrid(rankings)
        differences = np.array(
            [
                ndcg_at_k(candidate.get(u, []), {i}, 10) - ndcg_at_k(baseline.get(u, []), {i}, 10)
                for u, i in truth.items()
            ]
        )
        rng = np.random.default_rng(42)
        bootstrap = [float(rng.choice(differences, len(differences)).mean()) for _ in range(2000)]
        result["ndcg10_delta_vs_old_hybrid_ci95"] = np.quantile(bootstrap, [0.025, 0.975]).tolist()
        result["release_gate"] = bool(
            result["release_gate"] and result["ndcg10_delta_vs_old_hybrid_ci95"][0] > 0
        )
    write_json(root / (split + "_report.json"), result)
    print(json.dumps(result, indent=2), flush=True)


def export(spark, root):
    from books_recommender.serving.export import export_serving

    selected = read(root / "selected.json")
    if not read(root / "test_report.json")["release_gate"]:
        write_json(root / "deployment.json", {"enabled": False, "reason": "test gate failed"})
        return
    used = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    features_bytes = sum(
        p.stat().st_size for p in (root / "runs/content/models/content/features").glob("*.parquet")
    )
    if (
        used + features_bytes * 2 > 18 * 2**30
        or shutil.disk_usage(root).free < features_bytes * 2 + 2**30
    ):
        write_json(
            root / "deployment.json",
            {
                "enabled": False,
                "reason": "gate passed but export deferred: insufficient output/disk budget",
                "next": "Export on a larger machine using this same frozen run",
            },
        )
        return
    weights = selected["weights"]
    als = next((n for n in weights if n in TRIALS and n != "baseline"), "als64a5")
    run = root / "runs/content"
    # A small factor model is copied; the large content feature table is reused.
    shutil.copytree(root / "runs" / als / "models/als", run / "models/als", dirs_exist_ok=True)
    write_json(run / "manifest.json", {"run_id": root.name, "status": "exporting"})
    cfg = config_for(root, als)
    dest = export_serving(spark, cfg, run)
    if "item_item" in weights:
        shutil.copytree(
            root / "runs/item_item/models/item_item/neighbors",
            dest / "item_neighbors",
            dirs_exist_ok=True,
        )
    manifest = read(dest / "manifest.json")
    manifest.update(
        run_id=root.name,
        ranking="experiment_rrf",
        experiment_weights=weights,
        rank_constant=60,
        training_policy="strong_1to3",
        serving_limitations="Live users use fold-in, offline uses fitted user factors",
    )
    manifest["als_candidates"] = read(root / "experiment.json")["candidates"]
    manifest["content_candidates"] = manifest["als_candidates"]
    manifest["hybrid"]["popularity_candidates"] = manifest["als_candidates"]
    write_json(dest / "manifest.json", manifest)
    write_json(
        root / "deployment.json",
        {
            "enabled": True,
            "serving": str(dest.relative_to(root)),
            "selected": selected["name"],
            "note": "Full catalog. Check deployment RAM; no offline language boosts.",
        },
    )


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("command", choices=["prepare", "train", "cache", "report", "export"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--name", choices=SOURCES)
    parser.add_argument("--split", choices=["validation", "test"], default="validation")
    args = parser.parse_args()
    root = args.root.resolve()
    if args.command == "report":
        checkpoint(root, "report_" + args.split, lambda: report(root, args.split))
        return
    from books_recommender.spark import create_spark

    cfg = config_for(root, "baseline")
    spark = create_spark(cfg)
    spark.conf.set("spark.sql.parquet.compression.codec", "zstd")
    try:
        if args.command == "prepare":
            prepare(spark, root, cfg)
        elif args.command == "export":
            checkpoint(root, "export", lambda: export(spark, root))
        elif args.command == "train":
            train(spark, root, args.name)
        else:
            if args.split == "test" and not (root / "selected.json").is_file():
                raise ValueError("Freeze validation choice before test")
            cache(spark, root, args.split, args.name)
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
