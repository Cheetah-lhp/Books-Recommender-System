"""Assemble the serving bundle (``model/session_assets``) from training artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

from books_recommender.session.config import load_session_config


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def export_bundle(
    cfg: dict[str, Any],
    data_dir: str | None = None,
    artifacts_dir: str | None = None,
    out_dir: str = "model/session_assets",
    run_id: str | None = None,
) -> dict[str, Any]:
    data = Path(data_dir or cfg["paths"]["output"])
    art = Path(artifacts_dir or cfg["paths"]["artifacts"])
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    vocab = json.loads((data / "vocab.json").read_text(encoding="utf-8"))

    for name, source in (
        ("vocab_items.parquet", data),
        ("vocab_aliases.parquet", data),
        ("covis_neighbors.parquet", art),
        ("sasrec.pt", art),
    ):
        if (source / name).exists():
            shutil.copy2(source / name, out / name)
        elif name != "sasrec.pt":
            raise FileNotFoundError(f"Missing {source / name}")

    rrf = {"k": float(cfg["hybrid"]["k"]), "w_sas": float(cfg["hybrid"]["w_sas"])}
    summary: dict[str, Any] = {}
    metrics_path = art / "metrics.json"
    if metrics_path.exists():
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        if "rrf_tuning_on_val" in metrics:
            tuned = metrics["rrf_tuning_on_val"]
            rrf = {"k": float(tuned["k"]), "w_sas": float(tuned["w_sas"])}
        summary = {
            "test": {m: v.get("NDCG@20") for m, v in metrics.get("test", {}).get("models", {}).items()},
            "release_gate": metrics.get("release_gate", {}).get("passed"),
        }

    manifest = {
        "format": 1,
        "run_id": run_id or time.strftime("session-%Y%m%d-%H%M%S"),
        "book_id_namespace": "book_id_csv",
        "num_items": int(vocab["num_items"]),
        "max_len": int(vocab["max_len"]),
        "session_gap_hours": float(vocab["session_gap_hours"]),
        "strong_rule": vocab.get("strong_rule"),
        "vocab_hash": vocab.get("vocab_hash"),
        "rrf": rrf,
        "candidates": int(cfg["hybrid"]["candidates"]),
        "covis_last_n": int(cfg["covis"]["inference_last_n"]),
        "has_sasrec": (out / "sasrec.pt").exists(),
        "metrics_ndcg20_test": summary,
        "files": {p.name: _sha256(p) for p in sorted(out.iterdir()) if p.is_file() and p.name != "manifest.json"},
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Export the session serving bundle.")
    parser.add_argument("--config", default="model/configs/session.yaml")
    parser.add_argument("--data", default=None)
    parser.add_argument("--artifacts", default=None)
    parser.add_argument("--out", default="model/session_assets")
    parser.add_argument("--run-id", default=None)
    args = parser.parse_args()
    manifest = export_bundle(load_session_config(args.config), args.data, args.artifacts, args.out, args.run_id)
    print(json.dumps({k: v for k, v in manifest.items() if k != "files"}, indent=2))


if __name__ == "__main__":
    main()
