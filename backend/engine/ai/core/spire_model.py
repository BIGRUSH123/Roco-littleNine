"""backend/engine/ai/core/spire_model.py — SpireNet 风格 Entity Transformer + Pointer Head

结构要点（对照 SpireNet / AlphaDefect）：
  1. 全部游戏实体统一映射为 38 个 token（1 全局 + 6 己方精灵 + 6 对方精灵
     + 10 己方技能 + 10 对方技能 + 5 首领形态），由 Pre-LN Entity Transformer 交互；
     相对旧版 384 长度 AST 序列，注意力计算量骤降且全局实体互见。
  2. 显式实体 ID Embedding（物种 / 特性 / 技能）+ 引擎预计算后果数值投影。
  3. SpireNet 风格 Pointer 共享打分头：
     - 动作 0..9（技能）由同一套共享打分头对每个技能 token 打分（槽位置换等变）
     - 动作 10..14（换宠）由同一套共享打分头对每个己方板凳 token 打分
     - 动作 17..21（首领形态）由同一套共享打分头对每个形态 token 打分
     彻底消除旧版 flatten + 固定 MLP 分类头的槽位绑定碎片化。
  4. 无界线性价值头（适配 GAE + PBRS，不受 tanh 饱和限制）+ 辅助胜率头 P(Win)。
"""

from __future__ import annotations

import math
from pathlib import Path

import torch
import torch.nn as nn
import torch.nn.functional as fn

from backend.engine.ai.core.mcts import NUM_ACTIONS as MCTS_NUM_ACTIONS
from backend.engine.ai.core.model import Log1pNorm
from backend.engine.ai.core.spire_encoder import (
    BENCH_CONSEQ_DIM,
    GLOBAL_FEAT_DIM,
    OPP_SKILL_FEAT_DIM,
    OWN_SKILL_FEAT_DIM,
    SPIRE_OBS_KEYS,
    SPRITE_BASE_STATES_DIM,
    SPRITE_STATS_DIM,
    get_entity_vocab_sizes,
)


def _init_linear(layer: nn.Linear, gain: float = math.sqrt(2.0)) -> None:
    nn.init.orthogonal_(layer.weight, gain=gain)
    if layer.bias is not None:
        nn.init.zeros_(layer.bias)


class SpireBattleNet(nn.Module):
    """Entity Transformer + Pointer Action Head + Value/WinProb 双头网络。"""

    NUM_ACTIONS = MCTS_NUM_ACTIONS
    STATE_KEYS = SPIRE_OBS_KEYS

    def __init__(
        self,
        d_model: int = 128,
        num_layers: int = 3,
        nhead: int = 4,
        dropout: float = 0.0,
        *,
        species_vocab_size: int | None = None,
        skill_vocab_size: int | None = None,
        trait_vocab_size: int | None = None,
    ):
        super().__init__()
        if species_vocab_size is None or skill_vocab_size is None or trait_vocab_size is None:
            sp_v, sk_v, tr_v = get_entity_vocab_sizes()
            species_vocab_size = species_vocab_size or sp_v
            skill_vocab_size = skill_vocab_size or sk_v
            trait_vocab_size = trait_vocab_size or tr_v

        self.d_model = int(d_model)
        self.num_layers = int(num_layers)
        self.nhead = int(nhead)
        self.dropout_val = float(dropout)
        self.species_vocab_size = int(species_vocab_size)
        self.skill_vocab_size = int(skill_vocab_size)
        self.trait_vocab_size = int(trait_vocab_size)
        # 兼容外部检查点/训练器字段探测
        self.history = 0

        self.log1p_stats = Log1pNorm(max_val=1000.0)

        # ── 显式实体 ID & 类别 Embedding（0 = PAD/UNK）──
        emb_sp = 32
        emb_tr = 24
        emb_sk = 32
        emb_el = 16
        emb_wt = 8

        self.species_emb = nn.Embedding(self.species_vocab_size, emb_sp, padding_idx=0)
        self.trait_emb = nn.Embedding(self.trait_vocab_size, emb_tr, padding_idx=0)
        self.skill_emb = nn.Embedding(self.skill_vocab_size, emb_sk, padding_idx=0)
        self.element_emb = nn.Embedding(19, emb_el, padding_idx=0)
        self.weather_emb = nn.Embedding(6, emb_wt, padding_idx=0)

        # 8 种实体角色嵌入（不按技能/板凳编号区分，保持同组槽位置换等变）
        # 0:global, 1:own_active, 2:own_bench, 3:opp_active, 4:opp_bench,
        # 5:own_skill, 6:opp_skill, 7:form_candidate
        self.role_emb = nn.Embedding(8, self.d_model)

        # ── 各类实体输入投影 → d_model ──
        # 精灵实体：species(32) + trait(24) + elem_sum(16) + stats(7) + states(25) + bench_conseq(10) = 114
        sprite_in = emb_sp + emb_tr + emb_el + SPRITE_STATS_DIM + SPRITE_BASE_STATES_DIM + BENCH_CONSEQ_DIM
        self.sprite_proj = nn.Sequential(
            nn.Linear(sprite_in, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
        )

        # 己方技能实体：skill(32) + elem(16) + skill_features(25) = 73
        own_skill_in = emb_sk + emb_el + OWN_SKILL_FEAT_DIM
        self.own_skill_proj = nn.Sequential(
            nn.Linear(own_skill_in, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
        )

        # 对方技能实体：skill(32) + elem(16) + opp_skill_features(14) = 62
        opp_skill_in = emb_sk + emb_el + OPP_SKILL_FEAT_DIM
        self.opp_skill_proj = nn.Sequential(
            nn.Linear(opp_skill_in, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
        )

        # 首领形态候选实体：双属性(2*16) + avail(1) = 33
        form_in = 2 * emb_el + 1
        self.form_proj = nn.Sequential(
            nn.Linear(form_in, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
        )

        # 全局 CLS token：global_features(31) + weather(8) = 39
        global_in = GLOBAL_FEAT_DIM + emb_wt
        self.global_proj = nn.Sequential(
            nn.Linear(global_in, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
        )

        # ── Pre-LN Entity Transformer（序列总长 38）──
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=self.d_model,
            nhead=self.nhead,
            dim_feedforward=self.d_model * 4,
            dropout=self.dropout_val,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.transformer = nn.TransformerEncoder(
            encoder_layer, num_layers=self.num_layers, enable_nested_tensor=False
        )
        self.out_norm = nn.LayerNorm(self.d_model)

        # ── 全局 + 双方场上上下文融合 ──
        self.ctx_proj = nn.Sequential(
            nn.Linear(self.d_model * 3, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
        )

        # ── SpireNet 风格 Pointer 共享打分头 ──
        # 每个候选实体 token 与全局上下文拼接，经共享打分器输出标量 logit
        self.skill_pointer = nn.Sequential(
            nn.Linear(self.d_model * 2, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, 1),
        )
        self.switch_pointer = nn.Sequential(
            nn.Linear(self.d_model * 2, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, 1),
        )
        self.form_pointer = nn.Sequential(
            nn.Linear(self.d_model * 2, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, 1),
        )
        self.gather_head = nn.Sequential(
            nn.Linear(self.d_model, self.d_model // 2),
            nn.LayerNorm(self.d_model // 2),
            nn.GELU(),
            nn.Linear(self.d_model // 2, 1),
        )
        self.wish_head = nn.Sequential(
            nn.Linear(self.d_model, self.d_model // 2),
            nn.LayerNorm(self.d_model // 2),
            nn.GELU(),
            nn.Linear(self.d_model // 2, 1),
        )

        # ── 价值头（无界线性，适配 GAE/PBRS）+ 辅助胜率头 P(Win) ──
        self.value_head = nn.Sequential(
            nn.Linear(self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, 1),
        )
        self.win_prob_head = nn.Sequential(
            nn.Linear(self.d_model, self.d_model // 2),
            nn.LayerNorm(self.d_model // 2),
            nn.GELU(),
            nn.Linear(self.d_model // 2, 1),
        )

        self.register_buffer(
            "_role_ids",
            torch.tensor(
                [0] + [1] + [2] * 5 + [3] + [4] * 5 + [5] * 10 + [6] * 10 + [7] * 5,
                dtype=torch.long,
            ).unsqueeze(0),
            persistent=False,
        )

        self._init_weights()

    def _init_weights(self) -> None:
        for module in self.modules():
            if isinstance(module, nn.Linear):
                _init_linear(module, gain=math.sqrt(2.0))
            elif isinstance(module, nn.Embedding):
                nn.init.normal_(module.weight, mean=0.0, std=0.05)
                if module.padding_idx is not None:
                    with torch.no_grad():
                        module.weight[module.padding_idx].zero_()
        # PPO 最佳实践：策略输出层小初始化（初始近均匀），价值头 gain=1.0
        for head in (self.skill_pointer, self.switch_pointer, self.form_pointer, self.gather_head, self.wish_head):
            _init_linear(head[-1], gain=0.01)
        _init_linear(self.value_head[-1], gain=1.0)
        _init_linear(self.win_prob_head[-1], gain=0.1)

    def forward_full(
        self, state: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """返回 (value (B,1), policy_logits (B,22), win_logit (B,1))。"""
        sp_ids = state["sprite_ids"].long().clamp(0, self.species_vocab_size - 1)       # (B, 12)
        tr_ids = state["trait_ids"].long().clamp(0, self.trait_vocab_size - 1)          # (B, 12)
        sp_elems = state["sprite_elements"].long().clamp(0, 18)                         # (B, 12, 2)
        sp_stats = self.log1p_stats(state["sprite_stats"].float())                      # (B, 12, 7)
        sp_states = state["sprite_states"].float()                                      # (B, 12, 25)
        bench_c = state["bench_conseq"].float()                                         # (B, 5, 10)

        sk_ids = state["skill_ids"].long().clamp(0, self.skill_vocab_size - 1)          # (B, 10)
        sk_elems = state["skill_elements"].long().clamp(0, 18)                          # (B, 10, 2)
        sk_feats = state["skill_features"].float()                                      # (B, 10, 25)

        osk_ids = state["opp_skill_ids"].long().clamp(0, self.skill_vocab_size - 1)     # (B, 10)
        osk_elems = state["opp_skill_elements"].long().clamp(0, 18)                     # (B, 10, 2)
        osk_feats = state["opp_skill_features"].float()                                 # (B, 10, 14)

        f_elems = state["form_elements"].long().clamp(0, 18)                            # (B, 5, 2)
        f_avail = state["form_avail"].float()                                           # (B, 5)

        g_feats = state["global_features"].float()                                      # (B, 31)
        g_elems = state["global_elements"].long().clamp(0, 5).squeeze(-1)               # (B,)

        B = sp_ids.shape[0]
        device = sp_ids.device

        # ── 1. 精灵 12 个 token ──
        # 己方板凳（索引 1..5）拼 bench_conseq，其余 7 槽补零
        bench_pad = torch.zeros(B, 12, BENCH_CONSEQ_DIM, device=device, dtype=bench_c.dtype)
        bench_pad[:, 1:6, :] = bench_c
        sp_el_sum = self.element_emb(sp_elems).sum(dim=2)                               # (B, 12, 16)
        sp_cat = torch.cat(
            [self.species_emb(sp_ids), self.trait_emb(tr_ids), sp_el_sum, sp_stats, sp_states, bench_pad],
            dim=-1,
        )
        tok_sprites = self.sprite_proj(sp_cat)                                          # (B, 12, D)

        # ── 2. 己方技能 10 个 token ──
        sk_el_sum = self.element_emb(sk_elems).sum(dim=2)
        tok_own_sk = self.own_skill_proj(
            torch.cat([self.skill_emb(sk_ids), sk_el_sum, sk_feats], dim=-1)
        )                                                                               # (B, 10, D)

        # ── 3. 对方技能 10 个 token ──
        osk_el_sum = self.element_emb(osk_elems).sum(dim=2)
        tok_opp_sk = self.opp_skill_proj(
            torch.cat([self.skill_emb(osk_ids), osk_el_sum, osk_feats], dim=-1)
        )                                                                               # (B, 10, D)

        # ── 4. 首领形态 5 个 token ──
        f_el_flat = self.element_emb(f_elems).reshape(B, 5, -1)
        tok_forms = self.form_proj(torch.cat([f_el_flat, f_avail.unsqueeze(-1)], dim=-1))  # (B, 5, D)

        # ── 5. 全局 CLS token ──
        tok_global = self.global_proj(
            torch.cat([g_feats, self.weather_emb(g_elems)], dim=-1)
        ).unsqueeze(1)                                                                  # (B, 1, D)

        # ── 6. 拼装 38 token 序列 + 角色嵌入 + Padding Mask ──
        seq = torch.cat([tok_global, tok_sprites, tok_own_sk, tok_opp_sk, tok_forms], dim=1)  # (B, 38, D)
        seq = seq + self.role_emb(self._role_ids)

        pad_global = torch.zeros(B, 1, dtype=torch.bool, device=device)
        pad_sprites = (sp_ids == 0) & (state["sprite_stats"][:, :, 1] <= 0)
        pad_own_sk = (sk_ids == 0) & (sk_feats.abs().sum(dim=-1) <= 1e-8)
        pad_opp_sk = (osk_ids == 0) & (osk_feats.abs().sum(dim=-1) <= 1e-8)
        pad_forms = f_avail <= 0.5
        pad_mask = torch.cat([pad_global, pad_sprites, pad_own_sk, pad_opp_sk, pad_forms], dim=1)

        h = self.out_norm(self.transformer(seq, src_key_padding_mask=pad_mask))         # (B, 38, D)

        h_global = h[:, 0, :]
        h_own_active = h[:, 1, :]
        h_own_bench = h[:, 2:7, :]      # (B, 5, D)
        h_opp_active = h[:, 7, :]
        h_own_skills = h[:, 13:23, :]   # (B, 10, D)
        h_forms = h[:, 33:38, :]        # (B, 5, D)

        ctx = self.ctx_proj(torch.cat([h_global, h_own_active, h_opp_active], dim=-1))  # (B, D)

        # ── 7. SpireNet Pointer 打分头 ──
        ctx_sk = ctx.unsqueeze(1).expand(-1, 10, -1)
        ctx_5 = ctx.unsqueeze(1).expand(-1, 5, -1)

        skill_logits = self.skill_pointer(torch.cat([h_own_skills, ctx_sk], dim=-1)).squeeze(-1)   # (B, 10)
        switch_logits = self.switch_pointer(torch.cat([h_own_bench, ctx_5], dim=-1)).squeeze(-1)   # (B, 5)
        gather_logit = self.gather_head(ctx)                                                        # (B, 1)
        wish_logit = self.wish_head(ctx)                                                            # (B, 1)
        form_logits = self.form_pointer(torch.cat([h_forms, ctx_5], dim=-1)).squeeze(-1)           # (B, 5)

        logits = torch.cat([skill_logits, switch_logits, gather_logit, wish_logit, form_logits], dim=-1)
        value = self.value_head(ctx)
        win_logit = self.win_prob_head(ctx)
        return value, logits, win_logit

    def forward(self, state: dict[str, torch.Tensor]) -> tuple[torch.Tensor, torch.Tensor]:
        value, logits, _ = self.forward_full(state)
        return value, logits

    def forward_with_mask(
        self, state: dict[str, torch.Tensor], mask: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        value, logits = self.forward(state)
        masked_logits = logits.float().masked_fill(mask < 0.5, -1e9)
        probs = fn.softmax(masked_logits, dim=-1)
        probs = probs * mask
        return value.float(), probs

    @property
    def num_params(self) -> int:
        return sum(p.numel() for p in self.parameters() if p.requires_grad)

    def save(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        torch.save(
            {
                "type": "SpireBattleNet",
                "state_dict": self.state_dict(),
                "d_model": self.d_model,
                "num_layers": self.num_layers,
                "nhead": self.nhead,
                "dropout": self.dropout_val,
                "species_vocab_size": self.species_vocab_size,
                "skill_vocab_size": self.skill_vocab_size,
                "trait_vocab_size": self.trait_vocab_size,
            },
            path,
        )

    @classmethod
    def load(cls, path: str, device: str = "cpu") -> SpireBattleNet:
        data = torch.load(path, map_location=device, weights_only=False)
        if not isinstance(data, dict) or data.get("type") != "SpireBattleNet":
            raise ValueError(f"Expected SpireBattleNet checkpoint, got type={data.get('type') if isinstance(data, dict) else type(data)}")
        model = cls(
            d_model=int(data.get("d_model", 128)),
            num_layers=int(data.get("num_layers", 3)),
            nhead=int(data.get("nhead", 4)),
            dropout=float(data.get("dropout", 0.0)),
            species_vocab_size=int(data["species_vocab_size"]),
            skill_vocab_size=int(data["skill_vocab_size"]),
            trait_vocab_size=int(data["trait_vocab_size"]),
        )
        model.load_state_dict(data["state_dict"])
        model.to(device)
        model.eval()
        return model
