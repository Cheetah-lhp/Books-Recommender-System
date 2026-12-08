"""SASRec: causal self-attention over an in-session event sequence (PyTorch).

Inputs are LEFT-padded ``[B, L]`` item ids (0 = padding) and event types (0 pad, 1 weak,
2 strong). The hidden state of the last position scores every item through the (tied) item
embedding table.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F


@dataclass
class SASRecConfig:
    num_items: int
    max_len: int = 30
    d_model: int = 128
    n_heads: int = 4
    n_layers: int = 2
    dropout: float = 0.2
    use_type_embedding: bool = True

    def to_dict(self) -> dict:
        return asdict(self)


class SASRec(nn.Module):
    def __init__(self, cfg: SASRecConfig):
        super().__init__()
        self.cfg = cfg
        d = cfg.d_model
        self.item_emb = nn.Embedding(cfg.num_items + 1, d, padding_idx=0)
        self.pos_emb = nn.Embedding(cfg.max_len, d)
        self.type_emb = nn.Embedding(3, d, padding_idx=0) if cfg.use_type_embedding else None
        layer = nn.TransformerEncoderLayer(
            d_model=d,
            nhead=cfg.n_heads,
            dim_feedforward=d * 4,
            dropout=cfg.dropout,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.encoder = nn.TransformerEncoder(layer, cfg.n_layers, enable_nested_tensor=False)
        self.norm = nn.LayerNorm(d)
        self.drop = nn.Dropout(cfg.dropout)
        nn.init.normal_(self.item_emb.weight, std=d**-0.5)
        with torch.no_grad():
            self.item_emb.weight[0].zero_()

    def _attn_mask(self, items: torch.Tensor) -> torch.Tensor:
        batch, length = items.shape
        causal = torch.triu(torch.ones(length, length, dtype=torch.bool, device=items.device), 1)
        pad_key = (items == 0)[:, None, :]
        mask = causal[None, :, :] | pad_key
        eye = torch.eye(length, dtype=torch.bool, device=items.device)[None]
        mask = mask & ~eye  # every query may attend to itself: no all-masked rows (no NaN)
        return mask.repeat_interleave(self.cfg.n_heads, dim=0)

    def hidden(self, items: torch.Tensor, types: torch.Tensor | None = None) -> torch.Tensor:
        """Hidden states ``[B, L, d]``."""
        length = items.shape[1]
        positions = torch.arange(length, device=items.device)[None, :]
        x = self.item_emb(items) * (self.cfg.d_model**0.5) + self.pos_emb(positions)
        if self.type_emb is not None and types is not None:
            x = x + self.type_emb(types)
        x = self.drop(x) * (items != 0).unsqueeze(-1)
        x = self.encoder(x, mask=self._attn_mask(items))
        return self.norm(x)

    def last_state(self, items: torch.Tensor, types: torch.Tensor | None = None) -> torch.Tensor:
        return self.hidden(items, types)[:, -1, :]

    def scores(self, items: torch.Tensor, types: torch.Tensor | None = None) -> torch.Tensor:
        """Logits over all items ``[B, V+1]`` (index 0 = padding is masked)."""
        logits = self.last_state(items, types) @ self.item_emb.weight.T
        logits[:, 0] = float("-inf")
        return logits

    def sampled_softmax_loss(
        self,
        items: torch.Tensor,
        types: torch.Tensor,
        targets: torch.Tensor,
        neg_ids: torch.Tensor,
        neg_logq: torch.Tensor,
        pos_logq: torch.Tensor,
    ) -> torch.Tensor:
        """All-positions next-item loss with shared sampled negatives and logQ correction.

        ``targets`` are the shifted inputs: ``targets[:, t]`` is the event after ``items[:, t]``.
        """
        h = self.hidden(items, types)  # [B, L, d]
        valid = (items != 0) & (targets != 0)
        if not valid.any():
            return h.sum() * 0.0
        h_valid = h[valid]  # [N, d]
        pos = targets[valid]  # [N]
        pos_vec = self.item_emb(pos)
        pos_logit = (h_valid * pos_vec).sum(-1, keepdim=True) - pos_logq[pos].unsqueeze(-1)
        neg_vec = self.item_emb(neg_ids)  # [K, d]
        neg_logit = h_valid @ neg_vec.T - neg_logq.unsqueeze(0)
        accidental = pos.unsqueeze(-1) == neg_ids.unsqueeze(0)
        neg_logit = neg_logit.masked_fill(accidental, float("-inf"))
        logits = torch.cat([pos_logit, neg_logit], dim=1).float()
        return F.cross_entropy(
            logits, torch.zeros(len(pos), dtype=torch.long, device=logits.device)
        )


def negative_sampler(popularity: np.ndarray, power: float = 0.75) -> tuple[np.ndarray, np.ndarray]:
    """Sampling probabilities over items 1..V (index 0 gets zero) and their log-probabilities."""
    weights = np.asarray(popularity, dtype=np.float64).copy()
    weights[0] = 0.0
    weights = np.power(weights + 1.0, power)
    weights[0] = 0.0
    probs = weights / weights.sum()
    logq = np.log(np.maximum(probs, 1e-12))
    return probs, logq


@torch.no_grad()
def topk_items(
    model: SASRec,
    items: np.ndarray,
    types: np.ndarray,
    k: int = 50,
    batch_size: int = 256,  # 256 x |V| fp32 logits ~ 100 MB at |V|=100k (1024 needed ~400 MB)
    device: str | torch.device = "cpu",
) -> tuple[np.ndarray, np.ndarray]:
    """Top-``k`` item ids per row (in-session items excluded) and their logits."""
    model.eval()
    out_ids, out_scores = [], []
    for start in range(0, len(items), batch_size):
        it = torch.from_numpy(items[start : start + batch_size].astype(np.int64)).to(device)
        ty = torch.from_numpy(types[start : start + batch_size].astype(np.int64)).to(device)
        logits = model.scores(it, ty).float()
        logits.scatter_(1, it, float("-inf"))  # exclude items already in the session
        logits[:, 0] = float("-inf")
        values, ids = torch.topk(logits, k=min(k, logits.shape[1] - 1), dim=1)
        out_ids.append(ids.cpu().numpy())
        out_scores.append(values.cpu().numpy())
    return np.concatenate(out_ids), np.concatenate(out_scores)
