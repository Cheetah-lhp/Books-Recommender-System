"""SASRec / SASRec+F / BERT4Rec modules, copied from notebook 02 so checkpoints load strictly.

Do not rename attributes or reorder layers: they are the ``state_dict`` keys.
"""

from __future__ import annotations

import math

import torch
import torch.nn as nn


class PointWiseFFN(nn.Module):
    def __init__(self, d, dropout):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(d, d), nn.Dropout(dropout), nn.ReLU(), nn.Linear(d, d), nn.Dropout(dropout)
        )

    def forward(self, x):
        return x + self.net(x)


class SASRec(nn.Module):
    kind = "sasrec"

    def __init__(self, n_items, maxlen, d, n_layers, n_heads, dropout, side_tables=None, **_):
        super().__init__()
        self.n_items, self.maxlen, self.d, self.n_heads = n_items, maxlen, d, n_heads
        self.item_emb = nn.Embedding(n_items + 1, d, padding_idx=0)
        self.pos_emb = nn.Embedding(maxlen + 1, d, padding_idx=0)
        self.side_names = []
        for name, table in (side_tables or {}).items():
            self.register_buffer(f"tbl_{name}", table)
            if table.is_floating_point() and table.dim() == 2:
                # Multi-label weighted distribution: FloatTensor (n_items+1, n_classes), row 0 = zeros
                setattr(self, f"emb_{name}", nn.Linear(table.size(1), d, bias=False))
            else:
                # Discrete ID lookup: LongTensor (n_items+1,), values 0..card
                setattr(self, f"emb_{name}", nn.Embedding(int(table.max()) + 1, d, padding_idx=0))
            self.side_names.append(name)
        self.drop = nn.Dropout(dropout)
        self.attn_ln = nn.ModuleList([nn.LayerNorm(d, eps=1e-8) for _ in range(n_layers)])
        self.attn = nn.ModuleList(
            [
                nn.MultiheadAttention(d, n_heads, dropout=dropout, batch_first=True)
                for _ in range(n_layers)
            ]
        )
        self.ffn_ln = nn.ModuleList([nn.LayerNorm(d, eps=1e-8) for _ in range(n_layers)])
        self.ffn = nn.ModuleList([PointWiseFFN(d, dropout) for _ in range(n_layers)])
        self.last_ln = nn.LayerNorm(d, eps=1e-8)
        self.register_buffer(
            "causal",
            torch.triu(torch.ones(maxlen, maxlen, dtype=torch.bool), 1),
            persistent=False,
        )

    def item_repr(self, idx):
        e = self.item_emb(idx)
        for name in self.side_names:
            e = e + getattr(self, f"emb_{name}")(getattr(self, f"tbl_{name}")[idx])
        return e

    def item_vectors(self, idx):
        return self.item_repr(idx)

    def item_matrix(self):
        return self.item_repr(torch.arange(self.n_items + 1, device=self.item_emb.weight.device))

    def item_bias(self):
        return None

    def forward(self, seq):
        length = seq.size(1)
        mask = (seq > 0).unsqueeze(-1)
        x = self.item_repr(seq) * math.sqrt(self.d)
        pos = torch.arange(1, length + 1, device=seq.device).unsqueeze(0) * (seq > 0)
        x = self.drop(x + self.pos_emb(pos)) * mask
        # hide future and padding positions; keep the diagonal to avoid NaN
        blocked = (self.causal[:length, :length].unsqueeze(0) | (seq == 0).unsqueeze(1)) & ~(
            torch.eye(length, dtype=torch.bool, device=seq.device)
        )
        blocked = blocked.repeat_interleave(self.n_heads, 0)
        for ln1, attn, ln2, ffn in zip(
            self.attn_ln, self.attn, self.ffn_ln, self.ffn, strict=True
        ):
            q = ln1(x)
            a, _ = attn(q, x, x, attn_mask=blocked, need_weights=False)
            x = ffn(ln2(q + a)) * mask
        return self.last_ln(x)

    def user_vectors(self, hist):  # hist: (B, maxlen), right aligned
        return self.forward(hist)[:, -1]


class BERT4Rec(nn.Module):
    kind = "bert4rec"

    def __init__(self, n_items, maxlen, d, n_layers, n_heads, dropout, **_):
        super().__init__()
        self.n_items, self.maxlen, self.d = n_items, maxlen, d
        self.mask_token = n_items + 1
        self.item_emb = nn.Embedding(n_items + 2, d, padding_idx=0)
        self.pos_emb = nn.Embedding(maxlen, d)
        self.emb_ln = nn.LayerNorm(d, eps=1e-12)
        self.drop = nn.Dropout(dropout)
        layer = nn.TransformerEncoderLayer(
            d,
            n_heads,
            dim_feedforward=4 * d,
            dropout=dropout,
            activation="gelu",
            batch_first=True,
            norm_first=False,
            layer_norm_eps=1e-12,
        )
        self.encoder = nn.TransformerEncoder(layer, n_layers, enable_nested_tensor=False)
        self.head = nn.Sequential(nn.Linear(d, d), nn.GELU(), nn.LayerNorm(d, eps=1e-12))
        self.out_bias = nn.Parameter(torch.zeros(n_items + 1))

    def item_vectors(self, idx):
        return self.item_emb(idx)

    def item_matrix(self):
        return self.item_emb.weight[: self.n_items + 1]

    def item_bias(self):
        return self.out_bias

    def forward(self, seq):
        pos = ((seq > 0).cumsum(1) - 1).clamp_min(0)  # position 0 = first item of the sequence
        x = self.item_emb(seq) + self.pos_emb(pos)
        x = self.drop(self.emb_ln(x))
        h = self.encoder(x, src_key_padding_mask=(seq == 0))
        return self.head(h)

    def user_vectors(self, hist):  # hist: (B, maxlen-1), right aligned; [MASK] is appended
        seq = torch.cat([hist, torch.full_like(hist[:, :1], self.mask_token)], 1)
        return self.forward(seq)[:, -1]
