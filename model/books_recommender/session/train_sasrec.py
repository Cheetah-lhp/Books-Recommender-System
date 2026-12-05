"""Train SASRec on the session dataset (Kaggle GPU friendly: resume, fp16, time budget)."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch

from books_recommender.models.sasrec import SASRec, SASRecConfig, negative_sampler, topk_items
from books_recommender.session.config import load_session_config
from books_recommender.session.data import SessionData
from books_recommender.session.evaluate import metrics_from_ranks, ranks_in_lists


def _log(message: str) -> None:
    print(f"[sasrec {time.strftime('%H:%M:%S')}] {message}", flush=True)


def build_batch(data: SessionData, idx: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Inputs, event types and SHIFTED targets (``targets[:, t]`` = event after ``items[:, t]``)."""
    items, types = data.windows(idx)
    target = data.target_items(idx)
    shifted = np.concatenate([items[:, 1:], target[:, None].astype(np.int32)], axis=1)
    return items, types, shifted


@torch.no_grad()
def quick_eval(model: SASRec, data: SessionData, split: str, n: int, device: str, seed: int = 0) -> dict[str, float]:
    idx = data.targets[split]
    if len(idx) == 0:
        return {}
    if len(idx) > n:
        idx = np.sort(np.random.default_rng(seed).choice(idx, size=n, replace=False))
    windows, types = data.windows(idx)
    ids, _ = topk_items(model, windows, types, k=50, device=device)
    return metrics_from_ranks(ranks_in_lists(ids, data.target_items(idx)))


def save_export(model: SASRec, out: Path, meta: dict[str, Any]) -> None:
    torch.save({"state_dict": model.state_dict(), "config": model.cfg.to_dict(), "meta": meta}, out / "sasrec.pt")


def train_sasrec(
    cfg: dict[str, Any],
    data_dir: str | None = None,
    out_dir: str | None = None,
    resume: bool = False,
    device: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    scfg = {**cfg["sasrec"], **(overrides or {})}
    seed = int(cfg["seed"])
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    device = device or ("cuda" if torch.cuda.is_available() else "cpu")
    data = SessionData(data_dir or cfg["paths"]["output"])
    out = Path(out_dir or cfg["paths"]["artifacts"])
    out.mkdir(parents=True, exist_ok=True)

    model_cfg = SASRecConfig(
        num_items=data.num_items, max_len=data.max_len, d_model=int(scfg["d_model"]),
        n_heads=int(scfg["n_heads"]), n_layers=int(scfg["n_layers"]), dropout=float(scfg["dropout"]),
        use_type_embedding=bool(scfg["use_type_embedding"]),
    )
    model = SASRec(model_cfg).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=float(scfg["lr"]), weight_decay=float(scfg["weight_decay"]))
    use_amp = bool(scfg["fp16"]) and device.startswith("cuda")
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)

    probs, logq = negative_sampler(data.popularity())
    probs_t = torch.from_numpy(probs).float().to(device)
    logq_t = torch.from_numpy(logq).float().to(device)

    train_idx = data.targets["train"]
    if scfg.get("max_train_samples") and len(train_idx) > int(scfg["max_train_samples"]):
        train_idx = np.sort(rng.choice(train_idx, size=int(scfg["max_train_samples"]), replace=False))
    _log(f"device={device} items={data.num_items:,} train_samples={len(train_idx):,} "
         f"val={len(data.targets['val']):,} test={len(data.targets['test']):,}")

    state = {"epoch": 0, "best": -1.0, "bad_epochs": 0, "history": []}
    ckpt_path, best_path = out / "checkpoint.pt", out / "best.pt"
    if resume and ckpt_path.exists():
        ckpt = torch.load(ckpt_path, map_location=device)
        model.load_state_dict(ckpt["model"])
        optimizer.load_state_dict(ckpt["optimizer"])
        if use_amp and ckpt.get("scaler"):
            scaler.load_state_dict(ckpt["scaler"])
        state = ckpt["state"]
        _log(f"resumed after epoch {state['epoch']} (best NDCG@20={state['best']:.4f})")

    batch_size, negatives = int(scfg["batch_size"]), int(scfg["negatives"])
    budget = scfg.get("time_budget_minutes")
    started = time.time()
    stopped_by_budget = False
    for epoch in range(state["epoch"] + 1, int(scfg["epochs"]) + 1):
        model.train()
        order = rng.permutation(len(train_idx))
        total_loss, steps = 0.0, 0
        for start in range(0, len(order), batch_size):
            batch = train_idx[order[start : start + batch_size]]
            items, types, shifted = build_batch(data, batch)
            it = torch.from_numpy(items.astype(np.int64)).to(device)
            ty = torch.from_numpy(types.astype(np.int64)).to(device)
            tg = torch.from_numpy(shifted.astype(np.int64)).to(device)
            neg = torch.multinomial(probs_t, negatives, replacement=True)
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast(device_type="cuda", dtype=torch.float16, enabled=use_amp):
                loss = model.sampled_softmax_loss(it, ty, tg, neg, logq_t[neg], logq_t)
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            scaler.step(optimizer)
            scaler.update()
            total_loss += float(loss.item())
            steps += 1
            if steps % 200 == 0:
                _log(f"epoch {epoch} step {steps}/{(len(order) + batch_size - 1) // batch_size} "
                     f"loss={total_loss / steps:.4f}")
            if budget and (time.time() - started) / 60.0 > float(budget):
                stopped_by_budget = True
                break
        metrics = quick_eval(model, data, "val", int(scfg["eval_max_samples"]), device)
        score = float(metrics.get("NDCG@20", 0.0))
        state["history"].append({"epoch": epoch, "loss": total_loss / max(steps, 1), **metrics})
        _log(f"epoch {epoch} loss={total_loss / max(steps, 1):.4f} val NDCG@20={score:.4f} "
             f"HR@20={metrics.get('HR@20', 0.0):.4f}")
        if score > state["best"]:
            state["best"], state["bad_epochs"] = score, 0
            torch.save(model.state_dict(), best_path)
        else:
            state["bad_epochs"] += 1
        state["epoch"] = epoch
        torch.save({"model": model.state_dict(), "optimizer": optimizer.state_dict(),
                    "scaler": scaler.state_dict() if use_amp else None, "state": state}, ckpt_path)
        if stopped_by_budget:
            _log("time budget reached: checkpoint saved (use --resume to continue)")
            break
        if state["bad_epochs"] >= int(scfg["patience"]):
            _log("early stopping")
            break

    if best_path.exists():
        model.load_state_dict(torch.load(best_path, map_location=device))
    meta = {"vocab": data.meta, "best_val_ndcg20": state["best"], "epochs_run": state["epoch"],
            "train_samples": int(len(train_idx)), "device": device, "stopped_by_budget": stopped_by_budget}
    save_export(model, out, meta)
    report = {**meta, "history": state["history"],
              "val": quick_eval(model, data, "val", int(scfg["eval_max_samples"]), device),
              "test": quick_eval(model, data, "test", int(scfg["eval_max_samples"]), device)}
    (out / "sasrec_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Train SASRec.")
    parser.add_argument("--config", default="model/configs/session.yaml")
    parser.add_argument("--data", default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--device", default=None)
    parser.add_argument("--epochs", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--max-train-samples", type=int, default=None)
    parser.add_argument("--time-budget-minutes", type=float, default=None)
    parser.add_argument("--no-type-embedding", action="store_true")
    args = parser.parse_args()
    overrides: dict[str, Any] = {}
    if args.epochs:
        overrides["epochs"] = args.epochs
    if args.batch_size:
        overrides["batch_size"] = args.batch_size
    if args.max_train_samples:
        overrides["max_train_samples"] = args.max_train_samples
    if args.time_budget_minutes:
        overrides["time_budget_minutes"] = args.time_budget_minutes
    if args.no_type_embedding:
        overrides["use_type_embedding"] = False
    report = train_sasrec(load_session_config(args.config), args.data, args.out, args.resume, args.device, overrides)
    print(json.dumps({k: v for k, v in report.items() if k != "history"}, indent=2, default=str))


if __name__ == "__main__":
    main()
