"""backend/ai/teambuilder/surrogate.py — 对称双塔交叉注意力胜率代理模型 V(TeamA, TeamB)。

核心归纳偏置：
  1. **槽位排列不变性（Permutation Invariance）**：队伍内 6 只精灵经无位置编码 Set Transformer 编码，
     打乱任意一队内 6 只精灵的顺序，预测胜率严格不变。
  2. **严格反对称性（Exact Antisymmetry）**：通过共享权重的双向 Cross-Attention 交互后，
     输出 `logit = head(h_A, h_B) - head(h_B, h_A)`，结构上保证 `V(A, B) + V(B, A) == 1.0`，
     天然消除先后手/主客场幻觉，且等价获得 2 倍数据对称性。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from backend.ai.teambuilder.encoding import (
    SKILL_CONT_DIM,
    SPRITE_CONT_DIM,
    TeamBuildVocab,
)


@dataclass
class SurrogateConfig:
    num_species: int
    num_skills: int
    num_bloodlines: int
    d_model: int = 128
    n_heads: int = 4
    intra_layers: int = 2
    cross_layers: int = 2
    dropout: float = 0.1
    id_dropout: float = 0.0


class _CrossAttentionBlock(nn.Module):
    """共享权重的跨队交叉注意力层（Q 来自己方 6 宠，K/V 来自对方 6 宠）。"""

    def __init__(self, d_model: int, n_heads: int, dropout: float = 0.1):
        super().__init__()
        self.norm_q = nn.LayerNorm(d_model)
        self.norm_kv = nn.LayerNorm(d_model)
        self.attn = nn.MultiheadAttention(
            d_model, n_heads, dropout=dropout, batch_first=True
        )
        self.norm_ff = nn.LayerNorm(d_model)
        self.ff = nn.Sequential(
            nn.Linear(d_model, d_model * 2),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model * 2, d_model),
            nn.Dropout(dropout),
        )

    def forward(self, q: torch.Tensor, kv: torch.Tensor) -> torch.Tensor:
        qn = self.norm_q(q)
        kvn = self.norm_kv(kv)
        attn_out, _ = self.attn(qn, kvn, kvn, need_weights=False)
        x = q + attn_out
        x = x + self.ff(self.norm_ff(x))
        return x


class _SpriteAndTeamEncoder(nn.Module):
    """单队编码器：4 技能注意力池化 → 单宠 Token → 队内 Set Transformer。"""

    def __init__(self, cfg: SurrogateConfig):
        super().__init__()
        d = cfg.d_model
        self.id_dropout = float(cfg.id_dropout)
        self.species_emb = nn.Embedding(cfg.num_species, d // 2, padding_idx=0)
        self.bloodline_emb = nn.Embedding(cfg.num_bloodlines, d // 4, padding_idx=0)
        self.skill_emb = nn.Embedding(cfg.num_skills, d // 2, padding_idx=0)
        self.item_emb = nn.Embedding(2, d)

        self.skill_proj = nn.Sequential(
            nn.Linear(d // 2 + SKILL_CONT_DIM, d),
            nn.LayerNorm(d),
            nn.GELU(),
        )
        self.skill_attn_score = nn.Linear(d, 1)

        self.sprite_proj = nn.Sequential(
            nn.Linear(d // 2 + d // 4 + SPRITE_CONT_DIM + d, d),
            nn.LayerNorm(d),
            nn.GELU(),
            nn.Dropout(cfg.dropout),
            nn.Linear(d, d),
            nn.LayerNorm(d),
        )

        enc_layer = nn.TransformerEncoderLayer(
            d_model=d,
            nhead=cfg.n_heads,
            dim_feedforward=d * 2,
            dropout=cfg.dropout,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.intra_transformer = nn.TransformerEncoder(
            enc_layer, num_layers=cfg.intra_layers, enable_nested_tensor=False
        )

    def forward(self, team: dict[str, torch.Tensor]) -> torch.Tensor:
        # team shapes: species_ids (B, 6), skill_ids (B, 6, 4), bloodline_ids (B, 6),
        # item_id (B,), sprite_cont (B, 6, 39), skill_cont (B, 6, 4, 28)
        raw_sk_ids = team["skill_ids"]
        raw_sp_ids = team["species_ids"]
        # 先记录真实有效技能位，防止 ID Dropout 把有效技能连续特征也掩蔽掉
        sk_valid = (raw_sk_ids > 0).unsqueeze(-1)  # (B, 6, 4, 1)

        if self.training and self.id_dropout > 0.0:
            sk_drop = torch.rand_like(raw_sk_ids, dtype=torch.float32) < self.id_dropout
            sp_drop = torch.rand_like(raw_sp_ids, dtype=torch.float32) < self.id_dropout
            sk_ids = raw_sk_ids.masked_fill(sk_drop, 0)
            sp_ids = raw_sp_ids.masked_fill(sp_drop, 0)
        else:
            sk_ids = raw_sk_ids
            sp_ids = raw_sp_ids

        sk_e = self.skill_emb(sk_ids)  # (B, 6, 4, d/2)
        sk_in = torch.cat([sk_e, team["skill_cont"]], dim=-1)
        sk_h = self.skill_proj(sk_in)  # (B, 6, 4, d)

        # 对有效技能做注意力池化（pad 位置 mask 为 -1e9）
        sk_logits = self.skill_attn_score(sk_h).masked_fill(~sk_valid, -1e9)
        sk_weights = torch.softmax(sk_logits, dim=2)
        sk_pooled = (sk_h * sk_weights).sum(dim=2)  # (B, 6, d)

        sp_e = self.species_emb(sp_ids)
        bl_e = self.bloodline_emb(team["bloodline_ids"])
        sp_in = torch.cat([sp_e, bl_e, team["sprite_cont"], sk_pooled], dim=-1)
        tokens = self.sprite_proj(sp_in)  # (B, 6, d)

        # 将队级魔法广播注入每个精灵 token（保持 6 宠排列不变性）
        item_e = self.item_emb(team["item_id"]).unsqueeze(1)  # (B, 1, d)
        tokens = tokens + item_e
        return self.intra_transformer(tokens)  # (B, 6, d)


class TeamMatchupSurrogate(nn.Module):
    """局外对战胜率代理模型 V(TeamA, TeamB) ∈ (0, 1)。"""

    def __init__(self, cfg: SurrogateConfig):
        super().__init__()
        self.cfg = cfg
        d = cfg.d_model
        self.team_encoder = _SpriteAndTeamEncoder(cfg)
        self.cross_layers = nn.ModuleList(
            [_CrossAttentionBlock(d, cfg.n_heads, cfg.dropout) for _ in range(cfg.cross_layers)]
        )
        # 排列不变的池化（mean + max）→ 反对称打分头
        self.score_head = nn.Sequential(
            nn.Linear(d * 4, d * 2),
            nn.LayerNorm(d * 2),
            nn.GELU(),
            nn.Dropout(cfg.dropout),
            nn.Linear(d * 2, d),
            nn.GELU(),
            nn.Linear(d, 1),
        )

    def _pool_team(self, h: torch.Tensor) -> torch.Tensor:
        return torch.cat([h.mean(dim=1), h.amax(dim=1)], dim=-1)  # (B, 2d)

    def forward_logits(
        self,
        team_a: dict[str, torch.Tensor],
        team_b: dict[str, torch.Tensor],
    ) -> torch.Tensor:
        ha = self.team_encoder(team_a)  # (B, 6, d)
        hb = self.team_encoder(team_b)  # (B, 6, d)
        for layer in self.cross_layers:
            ha_next = layer(ha, hb)
            hb_next = layer(hb, ha)
            ha, hb = ha_next, hb_next
        pa = self._pool_team(ha)
        pb = self._pool_team(hb)
        s_ab = self.score_head(torch.cat([pa, pb], dim=-1)).squeeze(-1)
        s_ba = self.score_head(torch.cat([pb, pa], dim=-1)).squeeze(-1)
        return s_ab - s_ba  # 严格反对称: logit(A, B) == -logit(B, A)

    def forward(
        self,
        team_a: dict[str, torch.Tensor],
        team_b: dict[str, torch.Tensor],
    ) -> torch.Tensor:
        return torch.sigmoid(self.forward_logits(team_a, team_b))

    def save(self, path: str | Path, vocab: TeamBuildVocab, extra: dict[str, Any] | None = None) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "config": asdict(self.cfg),
            "vocab": vocab.to_dict(),
            "state_dict": self.state_dict(),
            "extra": extra or {},
        }
        torch.save(payload, p)

    @classmethod
    def load(
        cls,
        path: str | Path,
        device: str | torch.device = "cpu",
    ) -> tuple[TeamMatchupSurrogate, TeamBuildVocab, dict[str, Any]]:
        ckpt = torch.load(Path(path), map_location=device, weights_only=False)
        cfg = SurrogateConfig(**ckpt["config"])
        vocab = TeamBuildVocab.from_dict(ckpt["vocab"])
        model = cls(cfg).to(device)
        model.load_state_dict(ckpt["state_dict"])
        model.eval()
        return model, vocab, ckpt.get("extra", {})


def collate_encoded_teams(items: list[dict[str, np.ndarray]], device: str | torch.device) -> dict[str, torch.Tensor]:
    """将编码后的 numpy 队伍列表拼成 PyTorch batch。"""
    keys = ("species_ids", "skill_ids", "bloodline_ids", "item_id", "sprite_cont", "skill_cont")
    out: dict[str, torch.Tensor] = {}
    for k in keys:
        arr = np.stack([it[k] for it in items], axis=0)
        out[k] = torch.from_numpy(arr).to(device)
    return out


def compute_surrogate_metrics(preds: np.ndarray, targets: np.ndarray) -> dict[str, float]:
    """计算代理模型评估指标：MAE、RMSE、Brier、Pearson r、Spearman ρ 与方向准确率。"""
    preds = np.asarray(preds, dtype=np.float64)
    targets = np.asarray(targets, dtype=np.float64)
    diff = preds - targets
    mae = float(np.mean(np.abs(diff)))
    rmse = float(np.sqrt(np.mean(diff ** 2)))
    brier = float(np.mean(diff ** 2))

    # Pearson r
    if np.std(preds) > 1e-9 and np.std(targets) > 1e-9:
        pearson = float(np.corrcoef(preds, targets)[0, 1])
    else:
        pearson = 0.0

    # Spearman rho (rank correlation without scipy dependency)
    def _rankdata(x: np.ndarray) -> np.ndarray:
        order = np.argsort(x, kind="mergesort")
        ranks = np.empty_like(order, dtype=np.float64)
        ranks[order] = np.arange(len(x), dtype=np.float64)
        return ranks

    rp, rt = _rankdata(preds), _rankdata(targets)
    if np.std(rp) > 1e-9 and np.std(rt) > 1e-9:
        spearman = float(np.corrcoef(rp, rt)[0, 1])
    else:
        spearman = 0.0

    # 非平局方向准确率（|target - 0.5| >= 0.05）
    decisive = np.abs(targets - 0.5) >= 0.05
    if np.any(decisive):
        dir_acc = float(np.mean((preds[decisive] >= 0.5) == (targets[decisive] >= 0.5)))
    else:
        dir_acc = 0.0

    return {
        "mae": round(mae, 4),
        "rmse": round(rmse, 4),
        "brier": round(brier, 4),
        "pearson": round(pearson, 4),
        "spearman": round(spearman, 4),
        "dir_acc": round(dir_acc, 4),
        "n": int(len(targets)),
    }


def compute_cultivation_pair_metrics(
    pred_deltas: np.ndarray,
    true_deltas: np.ndarray,
    *,
    min_abs_delta: float = 0.05,
) -> dict[str, float]:
    """评估代理模型对「同 6 宠单点培养改动（技能/血脉/性格/个体）」的成对分辨能力。"""
    pd = np.asarray(pred_deltas, dtype=np.float64)
    td = np.asarray(true_deltas, dtype=np.float64)
    if len(td) == 0:
        return {"pair_dir_acc": 0.0, "delta_mae": 0.0, "delta_spearman": 0.0, "n_decisive": 0, "n": 0}

    delta_mae = float(np.mean(np.abs(pd - td)))
    decisive = np.abs(td) >= float(min_abs_delta)
    if np.any(decisive):
        pair_dir_acc = float(np.mean((pd[decisive] >= 0.0) == (td[decisive] >= 0.0)))
    else:
        pair_dir_acc = 0.0

    def _rankdata(x: np.ndarray) -> np.ndarray:
        order = np.argsort(x, kind="mergesort")
        ranks = np.empty_like(order, dtype=np.float64)
        ranks[order] = np.arange(len(x), dtype=np.float64)
        return ranks

    rp, rt = _rankdata(pd), _rankdata(td)
    if np.std(rp) > 1e-9 and np.std(rt) > 1e-9:
        delta_spearman = float(np.corrcoef(rp, rt)[0, 1])
    else:
        delta_spearman = 0.0

    return {
        "pair_dir_acc": round(pair_dir_acc, 4),
        "delta_mae": round(delta_mae, 4),
        "delta_spearman": round(delta_spearman, 4),
        "n_decisive": int(np.sum(decisive)),
        "n": int(len(td)),
    }
