"""backend/ai/models/spire/spire_model.py — SpireNet 风格 Entity Transformer + Pointer Head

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
  4. 51 桶 HL-Gauss 分布式价值头 + symlog 回报/数值缩放（适配 GAE + PBRS，
     消除极端回报梯度拉偏，并保留 `value_bins=1` 向后兼容旧版标量检查点）+ 辅助胜率头 P(Win)。
"""

from __future__ import annotations

import copy
import math
from pathlib import Path

import torch
import torch.nn as nn
import torch.nn.functional as fn

from backend.ai.models.az.model import Log1pNorm
from backend.ai.models.spire.spire_catalog import (
    SKILL_CATALOG_DIM,
    SPECIES_CATALOG_DIM,
    TRAIT_CATALOG_DIM,
    build_static_catalog_tables,
)
from backend.ai.models.spire.spire_encoder import (
    BENCH_CONSEQ_DIM,
    GLOBAL_FEAT_DIM,
    NUM_TURNS_LEFT_BUCKETS,
    OPP_SKILL_FEAT_DIM,
    OWN_SKILL_FEAT_DIM,
    SHORT_HORIZON_DIM,
    SPIRE_OBS_KEYS,
    SPRITE_BASE_STATES_DIM,
    SPRITE_STATS_DIM,
    get_entity_vocab_sizes,
)
from backend.ai.search.mcts import NUM_ACTIONS as MCTS_NUM_ACTIONS

DEFAULT_VALUE_BINS = 51
# symlog 支撑 [-1.5, +1.5] 对应原始回报 [-3.48, +3.48]，51 桶宽 0.0588（与 SpireNet 宽 3.0 / 51 桶一致）；
# 正常 PBRS 回报 [-1.6, +1.6]（symlog [-0.96, +0.96]）距边界 >9σ，零截断偏置且覆盖极端离群值。
DEFAULT_VALUE_V_MIN = -1.5
DEFAULT_VALUE_V_MAX = 1.5
DEFAULT_VALUE_SIGMA_RATIO = 0.75
NUM_OPP_ACTIONS = 16  # 对手技能 0..9 + 对手换宠 10..14 + 对手聚能 15
DEFAULT_SECOND_PASS_LAYERS = 1

POLICY_HEAD_LEGACY = "legacy"
POLICY_HEAD_UNIFIED = "unified_pointer"
SUPPORTED_POLICY_HEADS = (POLICY_HEAD_LEGACY, POLICY_HEAD_UNIFIED)

# SpireNet 风格统一候选动作类型枚举（0 = PAD，兼容变长/固定上限 Padding 候选表）
CAND_TYPE_PAD = 0
CAND_TYPE_SKILL = 1
CAND_TYPE_VOLUNTARY_SWITCH = 2
CAND_TYPE_REPLACEMENT_SWITCH = 3
CAND_TYPE_GATHER = 4
CAND_TYPE_WISH = 5
CAND_TYPE_LEADER_FORM = 6
CAND_TYPE_LEAD_SELECT = 7
CAND_TYPE_SKILL_BRANCH1 = 8
CAND_TYPE_GATHER_BRANCH1 = 9
NUM_CAND_TYPES = 10
CAND_FEAT_DIM = 6


def symlog(x: torch.Tensor) -> torch.Tensor:
    """对称对数缩放：sign(x) * ln(1 + |x|)。"""
    return torch.sign(x) * torch.log1p(x.abs())


def symexp(z: torch.Tensor) -> torch.Tensor:
    """对称指数反变换：sign(z) * (exp(|z|) - 1)，限幅防溢出。"""
    return torch.sign(z) * torch.expm1(z.abs().clamp(max=20.0))


def hl_gauss_target_probs(
    targets: torch.Tensor,
    edges: torch.Tensor,
    sigma: float,
    *,
    apply_symlog: bool = True,
) -> torch.Tensor:
    """将连续标量回报映射为 HL-Gauss（高斯核截断直方图）软概率目标 (B, K)。

    严格在 fp32 下计算；目标先套 symlog 并裁剪到 [v_min, v_max]，
    保证截断归一化因子 Z >= 0.5，永不出现 NaN / Inf。
    """
    t = targets.float().reshape(-1)
    if apply_symlog:
        t = symlog(t)
    edges_f = edges.to(device=t.device, dtype=torch.float32)
    t = t.clamp(edges_f[0], edges_f[-1]).unsqueeze(-1)  # (B, 1)
    denom = math.sqrt(2.0) * max(float(sigma), 1e-6)
    cdf_evals = torch.special.erf((edges_f.unsqueeze(0) - t) / denom)  # (B, K + 1)
    z = (cdf_evals[:, -1:] - cdf_evals[:, :1]).clamp_min(1e-6)
    bin_probs = (cdf_evals[:, 1:] - cdf_evals[:, :-1]).clamp_min(0.0)
    return bin_probs / z


def hl_gauss_loss(
    value_logits: torch.Tensor,
    targets: torch.Tensor,
    edges: torch.Tensor,
    sigma: float,
    *,
    apply_symlog: bool = True,
) -> torch.Tensor:
    """HL-Gauss 分布式价值交叉熵损失（在 fp32 下计算）。"""
    with torch.no_grad():
        target_probs = hl_gauss_target_probs(
            targets, edges, sigma, apply_symlog=apply_symlog
        )
    log_probs = fn.log_softmax(value_logits.float(), dim=-1)
    return -(target_probs * log_probs).sum(dim=-1).mean()


def _init_linear(layer: nn.Linear, gain: float = math.sqrt(2.0)) -> None:
    nn.init.orthogonal_(layer.weight, gain=gain)
    if layer.bias is not None:
        nn.init.zeros_(layer.bias)


class ZeroInitCatalogMLP(nn.Module):
    """零初始化静态图鉴 / IR 机制编码器：末层权重与偏置恒零初始化，以残差注入实体 token。"""

    def __init__(self, in_dim: int, hidden_dim: int, out_dim: int):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(in_dim, hidden_dim),
            nn.LayerNorm(hidden_dim),
            nn.GELU(),
            nn.Linear(hidden_dim, out_dim),
        )
        self.reset_zero_output()

    def reset_zero_output(self) -> None:
        nn.init.zeros_(self.net[-1].weight)
        nn.init.zeros_(self.net[-1].bias)

    def forward(self, catalog_feats: torch.Tensor, valid_mask: torch.Tensor) -> torch.Tensor:
        out = self.net(catalog_feats)
        return out * valid_mask.unsqueeze(-1).to(out.dtype)


def _prob_to_2d(probs: torch.Tensor) -> torch.Tensor:
    """将单槽概率 p ∈ [0,1] 映射为 [p, log(1+10p)/log(11)]，避免低维 LayerNorm 擦除概率幅值。"""
    p = probs.float().clamp(0.0, 1.0).unsqueeze(-1)
    log_p = torch.log1p(10.0 * p) / math.log(11.0)
    return torch.cat([p, log_p], dim=-1)


class ZeroInitActionFeedback(nn.Module):
    """零初始化动作概率回注投影（无 LayerNorm 以保留概率幅值，末层恒零初始化）。"""

    def __init__(self, in_dim: int, hidden_dim: int, out_dim: int):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(in_dim, hidden_dim),
            nn.GELU(),
            nn.Linear(hidden_dim, out_dim),
        )
        self.reset_zero_output()

    def reset_zero_output(self) -> None:
        nn.init.zeros_(self.net[-1].weight)
        nn.init.zeros_(self.net[-1].bias)

    def forward(
        self, feat: torch.Tensor, valid_mask: torch.Tensor | None = None
    ) -> torch.Tensor:
        out = self.net(feat)
        if valid_mask is not None:
            out = out * valid_mask.unsqueeze(-1).to(out.dtype)
        return out


class ZeroInitRefinementLayer(nn.Module):
    """轻量二次前向精炼层：ReZero 门控 (alpha_attn, alpha_ffn) 初始恒为 0，保证热启动第一步严格恒等。"""

    def __init__(
        self,
        d_model: int,
        nhead: int,
        dim_feedforward: int,
        dropout: float = 0.0,
    ):
        super().__init__()
        self.norm1 = nn.LayerNorm(d_model)
        self.attn = nn.MultiheadAttention(
            d_model, nhead, dropout=dropout, batch_first=True
        )
        self.norm2 = nn.LayerNorm(d_model)
        self.ffn = nn.Sequential(
            nn.Linear(d_model, dim_feedforward),
            nn.GELU(),
            nn.Linear(dim_feedforward, d_model),
        )
        self.alpha_attn = nn.Parameter(torch.zeros(1))
        self.alpha_ffn = nn.Parameter(torch.zeros(1))

    def reset_zero_gates(self) -> None:
        with torch.no_grad():
            self.alpha_attn.zero_()
            self.alpha_ffn.zero_()

    def forward(self, x: torch.Tensor, pad_mask: torch.Tensor) -> torch.Tensor:
        q = self.norm1(x)
        attn_out, _ = self.attn(
            q, q, q, key_padding_mask=pad_mask, need_weights=False
        )
        x = x + self.alpha_attn.to(attn_out.dtype) * attn_out
        ffn_out = self.ffn(self.norm2(x))
        x = x + self.alpha_ffn.to(ffn_out.dtype) * ffn_out
        return x


class UnifiedPointerHead(nn.Module):
    """SpireNet 风格统一候选动作指针打分头：按 (type, src, tgt, src⊙tgt, ctx, feat) 统一打分。"""

    def __init__(
        self,
        d_model: int,
        *,
        num_types: int = NUM_CAND_TYPES,
        cand_feat_dim: int = CAND_FEAT_DIM,
    ):
        super().__init__()
        d_type = max(16, d_model // 4)
        self.type_emb = nn.Embedding(num_types, d_type, padding_idx=0)
        self.feat_proj = nn.Linear(cand_feat_dim, d_type)
        in_dim = d_model * 4 + d_type * 2
        mid_dim = max(32, d_model // 2)
        self.net = nn.Sequential(
            nn.Linear(in_dim, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Linear(d_model, mid_dim),
            nn.LayerNorm(mid_dim),
            nn.GELU(),
            nn.Linear(mid_dim, 1),
        )

    def forward(
        self,
        h: torch.Tensor,
        ctx: torch.Tensor,
        cand_type: torch.Tensor,
        cand_src: torch.Tensor,
        cand_tgt: torch.Tensor,
        cand_feat: torch.Tensor,
    ) -> torch.Tensor:
        """对 (B, M) 候选动作表输出标量打分 (B, M)。"""
        d_model = h.shape[-1]
        num_cands = cand_type.shape[1]
        max_tok = h.shape[1] - 1
        src_idx = cand_src.long().clamp(0, max_tok).unsqueeze(-1).expand(-1, -1, d_model)
        tgt_idx = cand_tgt.long().clamp(0, max_tok).unsqueeze(-1).expand(-1, -1, d_model)
        h_src = h.gather(1, src_idx)
        h_tgt = h.gather(1, tgt_idx)
        h_inter = h_src * h_tgt
        ctx_exp = ctx.unsqueeze(1).expand(-1, num_cands, -1)
        t_emb = self.type_emb(cand_type.long().clamp(0, self.type_emb.num_embeddings - 1)).to(h.dtype)
        f_emb = self.feat_proj(cand_feat.to(h.dtype))
        x = torch.cat([h_src, h_tgt, h_inter, ctx_exp, t_emb, f_emb], dim=-1)
        return self.net(x).squeeze(-1)


class SpireBattleNet(nn.Module):
    """Entity Transformer + Pointer Action Head + Value/WinProb + 同步回合对手预测二次前向 + 稠密短视距辅助头。"""

    NUM_ACTIONS = MCTS_NUM_ACTIONS
    NUM_OPP_ACTIONS = NUM_OPP_ACTIONS
    SHORT_HORIZON_DIM = SHORT_HORIZON_DIM
    NUM_TURNS_LEFT_BUCKETS = NUM_TURNS_LEFT_BUCKETS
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
        value_bins: int = DEFAULT_VALUE_BINS,
        value_v_min: float = DEFAULT_VALUE_V_MIN,
        value_v_max: float = DEFAULT_VALUE_V_MAX,
        value_sigma_ratio: float = DEFAULT_VALUE_SIGMA_RATIO,
        use_symlog_inputs: bool = True,
        use_ir_catalog: bool = True,
        second_pass_layers: int = DEFAULT_SECOND_PASS_LAYERS,
        use_dense_aux: bool = False,
        dense_aux_from_h1: bool = True,
        policy_head: str = POLICY_HEAD_LEGACY,
    ):
        super().__init__()
        if species_vocab_size is None or skill_vocab_size is None or trait_vocab_size is None:
            sp_v, sk_v, tr_v = get_entity_vocab_sizes()
            species_vocab_size = species_vocab_size or sp_v
            skill_vocab_size = skill_vocab_size or sk_v
            trait_vocab_size = trait_vocab_size or tr_v

        value_bins = int(value_bins)
        if value_bins < 1:
            raise ValueError(f"value_bins must be >= 1, got {value_bins}")
        if value_bins > 1:
            if float(value_v_max) <= float(value_v_min):
                raise ValueError(
                    f"value_v_max ({value_v_max}) must be > value_v_min ({value_v_min})"
                )
            if float(value_sigma_ratio) <= 0.0:
                raise ValueError(
                    f"value_sigma_ratio must be > 0, got {value_sigma_ratio}"
                )

        if policy_head not in SUPPORTED_POLICY_HEADS:
            raise ValueError(
                f"policy_head must be one of {SUPPORTED_POLICY_HEADS}, got {policy_head!r}"
            )

        self.d_model = int(d_model)
        self.num_layers = int(num_layers)
        self.nhead = int(nhead)
        self.dropout_val = float(dropout)
        self.species_vocab_size = int(species_vocab_size)
        self.skill_vocab_size = int(skill_vocab_size)
        self.trait_vocab_size = int(trait_vocab_size)
        self.value_bins = value_bins
        self.value_v_min = float(value_v_min)
        self.value_v_max = float(value_v_max)
        self.value_sigma_ratio = float(value_sigma_ratio)
        self.value_sigma = (
            self.value_sigma_ratio * ((self.value_v_max - self.value_v_min) / self.value_bins)
            if self.value_bins > 1
            else 0.0
        )
        self.use_symlog_inputs = bool(use_symlog_inputs)
        self.use_ir_catalog = bool(use_ir_catalog)
        self.second_pass_layers = max(0, int(second_pass_layers))
        self.use_dense_aux = bool(use_dense_aux)
        self.dense_aux_from_h1 = bool(dense_aux_from_h1)
        self.policy_head = str(policy_head)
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

        # ── 零初始化静态图鉴 / JSON IR 机制残差编码器（支持冷门技能与扰动配招零样本迁移）──
        if self.use_ir_catalog:
            tables = build_static_catalog_tables(
                species_vocab_size=self.species_vocab_size,
                skill_vocab_size=self.skill_vocab_size,
                trait_vocab_size=self.trait_vocab_size,
            )
            self.register_buffer("_skill_catalog", torch.from_numpy(tables["skill"]), persistent=True)
            self.register_buffer("_trait_catalog", torch.from_numpy(tables["trait"]), persistent=True)
            self.register_buffer("_species_catalog", torch.from_numpy(tables["species"]), persistent=True)
            cat_hidden = max(32, self.d_model // 2)
            self.skill_catalog_mlp: ZeroInitCatalogMLP | None = ZeroInitCatalogMLP(
                SKILL_CATALOG_DIM, cat_hidden, self.d_model
            )
            self.trait_catalog_mlp: ZeroInitCatalogMLP | None = ZeroInitCatalogMLP(
                TRAIT_CATALOG_DIM, cat_hidden, self.d_model
            )
            self.species_catalog_mlp: ZeroInitCatalogMLP | None = ZeroInitCatalogMLP(
                SPECIES_CATALOG_DIM, cat_hidden, self.d_model
            )
        else:
            self.skill_catalog_mlp = None
            self.trait_catalog_mlp = None
            self.species_catalog_mlp = None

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

        # ── 策略头：legacy（5 组分离头）或 unified_pointer（SpireNet 风格统一候选指针头）──
        if self.policy_head == POLICY_HEAD_UNIFIED:
            self.unified_pointer: UnifiedPointerHead | None = UnifiedPointerHead(
                self.d_model, num_types=NUM_CAND_TYPES, cand_feat_dim=CAND_FEAT_DIM
            )
            self.skill_pointer: nn.Sequential | None = None
            self.skill_branch1_pointer: nn.Sequential | None = None
            self.switch_pointer: nn.Sequential | None = None
            self.form_pointer: nn.Sequential | None = None
            self.gather_head: nn.Sequential | None = None
            self.gather_branch1_head: nn.Sequential | None = None
            self.wish_head: nn.Sequential | None = None
            # 标准 33 动作到 38 实体 token 的静态路由表（CUDA Graph 捕获友好）
            # 0-9: 技能分支0 | 10-14: 换宠 | 15: 聚能分支0 | 16: 愿力 | 17-21: 首领形态 | 22-31: 技能分支1 | 32: 聚能分支1
            self.register_buffer(
                "_cand_src_33",
                torch.tensor(
                    list(range(13, 23)) + list(range(2, 7)) + [1, 1] + list(range(33, 38)) + list(range(13, 23)) + [1],
                    dtype=torch.long,
                ).unsqueeze(0),
                persistent=False,
            )
            self.register_buffer(
                "_cand_tgt_33",
                torch.tensor(
                    [7] * 10 + [7] * 5 + [0, 13] + [1] * 5 + [7] * 10 + [0],
                    dtype=torch.long,
                ).unsqueeze(0),
                persistent=False,
            )
            self.register_buffer(
                "_cand_type_normal_33",
                torch.tensor(
                    [CAND_TYPE_SKILL] * 10
                    + [CAND_TYPE_VOLUNTARY_SWITCH] * 5
                    + [CAND_TYPE_GATHER, CAND_TYPE_WISH]
                    + [CAND_TYPE_LEADER_FORM] * 5
                    + [CAND_TYPE_SKILL_BRANCH1] * 10
                    + [CAND_TYPE_GATHER_BRANCH1],
                    dtype=torch.long,
                ).unsqueeze(0),
                persistent=False,
            )
            self.register_buffer(
                "_cand_type_repl_33",
                torch.tensor(
                    [CAND_TYPE_SKILL] * 10
                    + [CAND_TYPE_REPLACEMENT_SWITCH] * 5
                    + [CAND_TYPE_GATHER, CAND_TYPE_WISH]
                    + [CAND_TYPE_LEADER_FORM] * 5
                    + [CAND_TYPE_SKILL_BRANCH1] * 10
                    + [CAND_TYPE_GATHER_BRANCH1],
                    dtype=torch.long,
                ).unsqueeze(0),
                persistent=False,
            )
            self.register_buffer(
                "_cand_is_free_33",
                torch.tensor([0.0] * 16 + [1.0] * 6 + [0.0] * 11, dtype=torch.float32).unsqueeze(0),
                persistent=False,
            )
        else:
            self.unified_pointer = None
            # 每个候选实体 token 与全局上下文拼接，经共享打分器输出标量 logit
            self.skill_pointer = nn.Sequential(
                nn.Linear(self.d_model * 2, self.d_model),
                nn.LayerNorm(self.d_model),
                nn.GELU(),
                nn.Linear(self.d_model, 1),
            )
            self.skill_branch1_pointer = nn.Sequential(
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
            self.gather_branch1_head = nn.Sequential(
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

        # ── 同步回合：对手动作预测辅助头（16 维）+ 零初始化二次前向精炼模块 ──
        if self.second_pass_layers > 0:
            self.opp_skill_pointer: nn.Sequential | None = nn.Sequential(
                nn.Linear(self.d_model * 2, self.d_model),
                nn.LayerNorm(self.d_model),
                nn.GELU(),
                nn.Linear(self.d_model, 1),
            )
            self.opp_switch_pointer: nn.Sequential | None = nn.Sequential(
                nn.Linear(self.d_model * 2, self.d_model),
                nn.LayerNorm(self.d_model),
                nn.GELU(),
                nn.Linear(self.d_model, 1),
            )
            self.opp_gather_head: nn.Sequential | None = nn.Sequential(
                nn.Linear(self.d_model, self.d_model // 2),
                nn.LayerNorm(self.d_model // 2),
                nn.GELU(),
                nn.Linear(self.d_model // 2, 1),
            )
            fb_hidden = max(32, self.d_model // 2)
            # unified_pointer 通过 scatter_add 回注 6 维 [turn_src(2), free_src(2), free_tgt(2)]；
            # legacy 保持 2 维逐槽回注与旧检查点逐位兼容。
            own_fb_in = 6 if self.policy_head == POLICY_HEAD_UNIFIED else 2
            self.own_act_feedback: ZeroInitActionFeedback | None = ZeroInitActionFeedback(
                own_fb_in, fb_hidden, self.d_model
            )
            self.opp_act_feedback: ZeroInitActionFeedback | None = ZeroInitActionFeedback(
                2, fb_hidden, self.d_model
            )
            # 全局汇总 8 维：[own_gather, own_free_item, own_sw_sum, opp_atk, opp_def, opp_sta, opp_sw, opp_gather]
            self.global_act_feedback: ZeroInitActionFeedback | None = ZeroInitActionFeedback(
                8, fb_hidden, self.d_model
            )
            self.refine_layers: nn.ModuleList | None = nn.ModuleList(
                [
                    ZeroInitRefinementLayer(
                        self.d_model,
                        self.nhead,
                        dim_feedforward=self.d_model * 2,
                        dropout=self.dropout_val,
                    )
                    for _ in range(self.second_pass_layers)
                ]
            )
        else:
            self.opp_skill_pointer = None
            self.opp_switch_pointer = None
            self.opp_gather_head = None
            self.own_act_feedback = None
            self.opp_act_feedback = None
            self.global_act_feedback = None
            self.refine_layers = None

        # ── 价值头（默认 51 桶 HL-Gauss 分布式；value_bins=1 兼容旧版标量）+ 辅助胜率头 P(Win) ──
        self.value_head = nn.Sequential(
            nn.Linear(self.d_model, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Linear(self.d_model, self.value_bins),
        )
        if self.value_bins > 1:
            edges = torch.linspace(
                self.value_v_min, self.value_v_max, self.value_bins + 1, dtype=torch.float32
            )
            centers = 0.5 * (edges[:-1] + edges[1:])
            bin_values = symexp(centers).unsqueeze(0)  # (1, K) 原始回报空间桶期望值
        else:
            edges = torch.zeros(2, dtype=torch.float32)
            centers = torch.zeros(1, dtype=torch.float32)
            bin_values = torch.zeros((1, 1), dtype=torch.float32)
        self.register_buffer("_value_bin_edges", edges, persistent=False)
        self.register_buffer("_value_bin_centers", centers, persistent=False)
        self.register_buffer("_value_bin_values", bin_values, persistent=False)

        self.win_prob_head = nn.Sequential(
            nn.Linear(self.d_model, self.d_model // 2),
            nn.LayerNorm(self.d_model // 2),
            nn.GELU(),
            nn.Linear(self.d_model // 2, 1),
        )

        # ── 稠密短视距辅助头（仅训练期前向，推理零开销）：1–2 回合血量/存活变化 + 剩余回合桶 ──
        # 默认直接挂接在第一遍共享主干 h1 的 [global, own_active, opp_active] (3*d_model) 上，
        # 既让实体 Transformer 充分吸收中盘血量交换与残局步数梯度，又避免干扰 ctx_proj（gather/value）与二次前向精炼层。
        if self.use_dense_aux:
            dense_in = (self.d_model * 3) if self.dense_aux_from_h1 else self.d_model
            self.short_horizon_head: nn.Sequential | None = nn.Sequential(
                nn.Linear(dense_in, self.d_model // 2),
                nn.LayerNorm(self.d_model // 2),
                nn.GELU(),
                nn.Linear(self.d_model // 2, SHORT_HORIZON_DIM),
            )
            self.turns_left_head: nn.Sequential | None = nn.Sequential(
                nn.Linear(dense_in, self.d_model // 2),
                nn.LayerNorm(self.d_model // 2),
                nn.GELU(),
                nn.Linear(self.d_model // 2, NUM_TURNS_LEFT_BUCKETS),
            )
        else:
            self.short_horizon_head = None
            self.turns_left_head = None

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
        # PPO 最佳实践：策略输出层小初始化（初始近均匀），价值头 gain=1.0（保证 51 桶首步即具备全幅梯度流，
        # 且 51 桶对称支撑下初始期望值仍自然落在 0 附近）。
        if self.unified_pointer is not None:
            _init_linear(self.unified_pointer.net[-1], gain=0.01)
        for head in (
            self.skill_pointer,
            self.skill_branch1_pointer,
            self.switch_pointer,
            self.form_pointer,
            self.gather_head,
            self.gather_branch1_head,
            self.wish_head,
        ):
            if head is not None:
                _init_linear(head[-1], gain=0.01)
        for opp_head in (self.opp_skill_pointer, self.opp_switch_pointer, self.opp_gather_head):
            if opp_head is not None:
                _init_linear(opp_head[-1], gain=0.01)
        _init_linear(self.value_head[-1], gain=1.0)
        _init_linear(self.win_prob_head[-1], gain=0.1)
        if self.short_horizon_head is not None:
            _init_linear(self.short_horizon_head[-1], gain=0.1)
        if self.turns_left_head is not None:
            _init_linear(self.turns_left_head[-1], gain=0.1)
        # 必须在全局线性初始化之后重新归零全部残差末层与精炼门控，确保热启动第一步输出严格不变
        for cat_mlp in (self.skill_catalog_mlp, self.trait_catalog_mlp, self.species_catalog_mlp):
            if cat_mlp is not None:
                cat_mlp.reset_zero_output()
        for fb_mlp in (self.own_act_feedback, self.opp_act_feedback, self.global_act_feedback):
            if fb_mlp is not None:
                fb_mlp.reset_zero_output()
        if self.refine_layers is not None:
            for layer in self.refine_layers:
                layer.reset_zero_gates()

    @property
    def has_second_pass(self) -> bool:
        return self.second_pass_layers > 0

    @property
    def has_dense_aux(self) -> bool:
        return self.use_dense_aux

    @property
    def is_distributional_value(self) -> bool:
        return self.value_bins > 1

    def value_from_logits(self, value_logits: torch.Tensor) -> torch.Tensor:
        """从价值头输出还原标量期望值 (B, 1)（采用 E[symexp(Z)]，双峰胜负分布无偏）。"""
        if self.value_bins <= 1:
            return value_logits
        probs = fn.softmax(value_logits.float(), dim=-1)
        return (probs * self._value_bin_values).sum(dim=-1, keepdim=True)

    def compute_value_loss(
        self, value_logits: torch.Tensor, returns: torch.Tensor
    ) -> torch.Tensor:
        """计算价值损失：分布式模式走 symlog+HL-Gauss 交叉熵，标量模式回落 SmoothL1。"""
        if self.value_bins <= 1:
            return fn.smooth_l1_loss(value_logits.float().reshape(-1), returns.float(), beta=0.5)
        return hl_gauss_loss(
            value_logits,
            returns,
            self._value_bin_edges,
            self.value_sigma,
            apply_symlog=True,
        )

    @property
    def is_unified_pointer(self) -> bool:
        return self.policy_head == POLICY_HEAD_UNIFIED

    def _compute_ctx(self, h: torch.Tensor) -> torch.Tensor:
        return self.ctx_proj(torch.cat([h[:, 0, :], h[:, 1, :], h[:, 7, :]], dim=-1))

    def _build_combat_candidates(
        self,
        g_feats_raw: torch.Tensor,
        sk_feats_raw: torch.Tensor,
        bench_c_raw: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """构造标准 33 动作的统一候选表 (cand_type, cand_src, cand_tgt, cand_feat)，纯张量零同步。"""
        B = g_feats_raw.shape[0]
        device = g_feats_raw.device
        is_repl = g_feats_raw[:, 25:26] > 0.5  # (B, 1) active 力竭 → 阵亡补位阶段
        cand_type = torch.where(
            is_repl,
            self._cand_type_repl_33.expand(B, -1),
            self._cand_type_normal_33.expand(B, -1),
        )
        cand_src = self._cand_src_33.expand(B, -1)
        cand_tgt = self._cand_tgt_33.expand(B, -1)

        # cand_feat (B, 33, 6):
        #   0: is_free_action (愿力/首领形态不消耗回合)
        #   1: is_same_turn_followup (本回合已用过道具后的第 2 步真正出招)
        #   2: is_replacement_phase (阵亡免费补位标志，仅置位于换宠槽)
        #   3: is_ping_pong_target (仅主动换宠槽，阵亡补位恒为 0)
        #   4: is_streak_risk (连续主动换宠 >= 2 风险，仅主动换宠槽)
        #   5: is_noop_or_hazard (满能聚能空过 / 技能将蓄力 / 换宠进场致死)
        is_free = self._cand_is_free_33.expand(B, -1)
        same_turn_item = (
            (g_feats_raw[:, 33:34] > 0.5).float()
            if g_feats_raw.shape[1] > 33
            else torch.zeros((B, 1), dtype=torch.float32, device=device)
        )
        not_repl_f = (~is_repl).float()
        f_followup = same_turn_item * (1.0 - is_free) * not_repl_f

        f_repl = torch.zeros((B, 33), dtype=torch.float32, device=device)
        f_repl[:, 10:15] = is_repl.float()

        f_pp = torch.zeros((B, 33), dtype=torch.float32, device=device)
        f_pp[:, 10:15] = bench_c_raw[:, :, 10].float() * not_repl_f

        streak_flag = (g_feats_raw[:, 31:32] >= 0.49).float() * not_repl_f
        f_streak = torch.zeros((B, 33), dtype=torch.float32, device=device)
        f_streak[:, 10:15] = streak_flag

        f_warn = torch.zeros((B, 33), dtype=torch.float32, device=device)
        f_warn[:, :10] = sk_feats_raw[:, :, 24].float()
        f_warn[:, 10:15] = bench_c_raw[:, :, 2].float()
        f_warn[:, 15] = g_feats_raw[:, 24].float()
        f_warn[:, 22:32] = sk_feats_raw[:, :, 24].float()
        f_warn[:, 32] = g_feats_raw[:, 24].float()

        cand_feat = torch.stack([is_free, f_followup, f_repl, f_pp, f_streak, f_warn], dim=-1)
        return cand_type, cand_src, cand_tgt, cand_feat

    def _score_own_policy_unified(
        self,
        h: torch.Tensor,
        cand_type: torch.Tensor,
        cand_src: torch.Tensor,
        cand_tgt: torch.Tensor,
        cand_feat: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        assert self.unified_pointer is not None
        ctx = self._compute_ctx(h)
        logits = self.unified_pointer(h, ctx, cand_type, cand_src, cand_tgt, cand_feat)
        return ctx, logits

    def _score_own_policy(
        self, h: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """由 38 个上下文 token 计算 (ctx (B,D), own_policy_logits (B,33))。"""
        assert (
            self.skill_pointer is not None
            and self.skill_branch1_pointer is not None
            and self.switch_pointer is not None
            and self.form_pointer is not None
            and self.gather_head is not None
            and self.gather_branch1_head is not None
            and self.wish_head is not None
        )
        h_own_bench = h[:, 2:7, :]      # (B, 5, D)
        h_own_skills = h[:, 13:23, :]   # (B, 10, D)
        h_forms = h[:, 33:38, :]        # (B, 5, D)

        ctx = self._compute_ctx(h)      # (B, D)
        ctx_sk = ctx.unsqueeze(1).expand(-1, 10, -1)
        ctx_5 = ctx.unsqueeze(1).expand(-1, 5, -1)

        sk_ctx = torch.cat([h_own_skills, ctx_sk], dim=-1)
        skill_logits = self.skill_pointer(sk_ctx).squeeze(-1)                                       # (B, 10)
        skill_b1_logits = self.skill_branch1_pointer(sk_ctx).squeeze(-1)                            # (B, 10)
        switch_logits = self.switch_pointer(torch.cat([h_own_bench, ctx_5], dim=-1)).squeeze(-1)    # (B, 5)
        gather_logit = self.gather_head(ctx)                                                        # (B, 1)
        gather_b1_logit = self.gather_branch1_head(ctx)                                             # (B, 1)
        wish_logit = self.wish_head(ctx)                                                            # (B, 1)
        form_logits = self.form_pointer(torch.cat([h_forms, ctx_5], dim=-1)).squeeze(-1)            # (B, 5)

        logits = torch.cat(
            [skill_logits, switch_logits, gather_logit, wish_logit, form_logits, skill_b1_logits, gather_b1_logit],
            dim=-1,
        )
        return ctx, logits

    def _score_opp_policy(
        self, h: torch.Tensor, ctx: torch.Tensor
    ) -> torch.Tensor:
        """由对手技能(10) + 对手板凳(5) + 全局上下文预测对手动作 logits (B, 16)。"""
        assert (
            self.opp_skill_pointer is not None
            and self.opp_switch_pointer is not None
            and self.opp_gather_head is not None
        )
        h_opp_bench = h[:, 8:13, :]     # (B, 5, D)
        h_opp_skills = h[:, 23:33, :]   # (B, 10, D)
        ctx_10 = ctx.unsqueeze(1).expand(-1, 10, -1)
        ctx_5 = ctx.unsqueeze(1).expand(-1, 5, -1)

        opp_sk_logits = self.opp_skill_pointer(torch.cat([h_opp_skills, ctx_10], dim=-1)).squeeze(-1)
        opp_sw_logits = self.opp_switch_pointer(torch.cat([h_opp_bench, ctx_5], dim=-1)).squeeze(-1)
        opp_ga_logit = self.opp_gather_head(ctx)
        return torch.cat([opp_sk_logits, opp_sw_logits, opp_ga_logit], dim=-1)

    def _encode_trunk(
        self,
        state: dict[str, torch.Tensor],
        *,
        need_h1_summary: bool = False,
        candidates: tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor] | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor | None, torch.Tensor | None]:
        """共享主干前向：返回 (ctx (B,D), policy_logits (B,M), opp_logits (B,16)|None, h1_summary (B,3D)|None)。"""
        sp_ids = state["sprite_ids"].long().clamp(0, self.species_vocab_size - 1)       # (B, 12)
        tr_ids = state["trait_ids"].long().clamp(0, self.trait_vocab_size - 1)          # (B, 12)
        sp_elems = state["sprite_elements"].long().clamp(0, 18)                         # (B, 12, 2)
        sp_stats = self.log1p_stats(state["sprite_stats"].float())                      # (B, 12, 7)
        sp_states_raw = state["sprite_states"].float()                                  # (B, 12, 25)
        bench_c_raw = state["bench_conseq"].float()                                     # (B, 5, 10)

        sk_ids = state["skill_ids"].long().clamp(0, self.skill_vocab_size - 1)          # (B, 10)
        sk_elems = state["skill_elements"].long().clamp(0, 18)                          # (B, 10, 2)
        sk_feats_raw = state["skill_features"].float()                                  # (B, 10, 25)

        osk_ids = state["opp_skill_ids"].long().clamp(0, self.skill_vocab_size - 1)     # (B, 10)
        osk_elems = state["opp_skill_elements"].long().clamp(0, 18)                     # (B, 10, 2)
        osk_feats_raw = state["opp_skill_features"].float()                             # (B, 10, 14)

        f_elems = state["form_elements"].long().clamp(0, 18)                            # (B, 5, 2)
        f_avail = state["form_avail"].float()                                           # (B, 5)

        g_feats_raw = state["global_features"].float()                                  # (B, 31)
        g_elems = state["global_elements"].long().clamp(0, 5).squeeze(-1)               # (B,)

        if self.use_symlog_inputs:
            sp_states = symlog(sp_states_raw)
            bench_c = symlog(bench_c_raw)
            sk_feats = symlog(sk_feats_raw)
            osk_feats = symlog(osk_feats_raw)
            g_feats = symlog(g_feats_raw)
        else:
            sp_states = sp_states_raw
            bench_c = bench_c_raw
            sk_feats = sk_feats_raw
            osk_feats = osk_feats_raw
            g_feats = g_feats_raw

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
        if self.use_ir_catalog and self.trait_catalog_mlp is not None and self.species_catalog_mlp is not None:
            tr_cat = fn.embedding(tr_ids, self._trait_catalog)
            sp_cat_static = fn.embedding(sp_ids, self._species_catalog)
            tok_sprites = (
                tok_sprites
                + self.trait_catalog_mlp(tr_cat, tr_ids != 0)
                + self.species_catalog_mlp(sp_cat_static, sp_ids != 0)
            )

        # ── 2. 己方技能 10 个 token ──
        sk_el_sum = self.element_emb(sk_elems).sum(dim=2)
        tok_own_sk = self.own_skill_proj(
            torch.cat([self.skill_emb(sk_ids), sk_el_sum, sk_feats], dim=-1)
        )                                                                               # (B, 10, D)
        if self.use_ir_catalog and self.skill_catalog_mlp is not None:
            sk_cat = fn.embedding(sk_ids, self._skill_catalog)
            tok_own_sk = tok_own_sk + self.skill_catalog_mlp(sk_cat, sk_ids != 0)

        # ── 3. 对方技能 10 个 token ──
        osk_el_sum = self.element_emb(osk_elems).sum(dim=2)
        tok_opp_sk = self.opp_skill_proj(
            torch.cat([self.skill_emb(osk_ids), osk_el_sum, osk_feats], dim=-1)
        )                                                                               # (B, 10, D)
        if self.use_ir_catalog and self.skill_catalog_mlp is not None:
            osk_cat = fn.embedding(osk_ids, self._skill_catalog)
            tok_opp_sk = tok_opp_sk + self.skill_catalog_mlp(osk_cat, osk_ids != 0)

        # ── 4. 首领形态 5 个 token ──
        f_el_flat = self.element_emb(f_elems).reshape(B, 5, -1)
        tok_forms = self.form_proj(torch.cat([f_el_flat, f_avail.unsqueeze(-1)], dim=-1))  # (B, 5, D)

        # ── 5. 全局 CLS token ──
        tok_global = self.global_proj(
            torch.cat([g_feats, self.weather_emb(g_elems)], dim=-1)
        ).unsqueeze(1)                                                                  # (B, 1, D)

        # ── 6. 第一遍 Pre-LN Entity Transformer（序列总长 38）──
        seq = torch.cat([tok_global, tok_sprites, tok_own_sk, tok_opp_sk, tok_forms], dim=1)  # (B, 38, D)
        seq = seq + self.role_emb(self._role_ids)

        pad_global = torch.zeros(B, 1, dtype=torch.bool, device=device)
        pad_sprites = (sp_ids == 0) & (state["sprite_stats"][:, :, 1] <= 0)
        pad_own_sk = (sk_ids == 0) & (sk_feats_raw.abs().sum(dim=-1) <= 1e-8)
        pad_opp_sk = (osk_ids == 0) & (osk_feats_raw.abs().sum(dim=-1) <= 1e-8)
        pad_forms = f_avail <= 0.5
        pad_mask = torch.cat([pad_global, pad_sprites, pad_own_sk, pad_opp_sk, pad_forms], dim=1)

        h = self.out_norm(self.transformer(seq, src_key_padding_mask=pad_mask))         # (B, 38, D)
        h1_summary = (
            torch.cat([h[:, 0, :], h[:, 1, :], h[:, 7, :]], dim=-1)
            if need_h1_summary
            else None
        )
        use_unified = self.policy_head == POLICY_HEAD_UNIFIED
        cand_tuple: tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor] | None = None
        ext_cand_mask: torch.Tensor | None = None
        if use_unified:
            if candidates is not None:
                c_type, c_src, c_tgt, c_feat, c_mask = candidates
                cand_tuple = (c_type, c_src, c_tgt, c_feat)
                ext_cand_mask = c_mask
            else:
                cand_tuple = self._build_combat_candidates(g_feats_raw, sk_feats_raw, bench_c_raw)
            ctx, logits = self._score_own_policy_unified(h, *cand_tuple)
        else:
            if candidates is not None:
                raise ValueError("Custom candidates require policy_head='unified_pointer'")
            ctx, logits = self._score_own_policy(h)
        opp_logits: torch.Tensor | None = None

        # ── 7. 同步回合二次前向：显式预测对手动作 + 零初始化回注 + 轻量注意力精炼 ──
        if (
            self.second_pass_layers > 0
            and self.refine_layers is not None
            and self.own_act_feedback is not None
            and self.opp_act_feedback is not None
            and self.global_act_feedback is not None
        ):
            raw_opp_logits = self._score_opp_policy(h, ctx)                             # (B, 16)
            opp_sk_valid = ~pad_opp_sk                                                  # (B, 10)
            opp_bn_valid = (~pad_sprites[:, 7:12]) & (sp_states_raw[:, 7:12, 1] < 0.5)  # (B, 5)
            opp_ga_valid = torch.ones((B, 1), dtype=torch.bool, device=device)          # (B, 1) 聚能恒有效防 NaN
            opp_valid_mask = torch.cat([opp_sk_valid, opp_bn_valid, opp_ga_valid], dim=-1)
            opp_logits = raw_opp_logits.float().masked_fill(~opp_valid_mask, -1e9)
            opp_probs = fn.softmax(opp_logits, dim=-1).detach()                         # (B, 16)

            opp_is_atk = osk_feats_raw[:, :, 4:7].sum(dim=-1).clamp(0.0, 1.0)           # (B, 10)
            opp_is_def = osk_feats_raw[:, :, 7].clamp(0.0, 1.0)                         # (B, 10)
            opp_is_sta = osk_feats_raw[:, :, 8].clamp(0.0, 1.0)                         # (B, 10)
            opp_sk_p = opp_probs[:, :10]

            if use_unified and cand_tuple is not None:
                c_type, c_src, c_tgt, c_feat = cand_tuple
                if ext_cand_mask is not None:
                    own_valid_mask = ext_cand_mask > 0.5
                    any_ok = own_valid_mask.any(dim=-1, keepdim=True)
                    fallback = torch.zeros_like(own_valid_mask)
                    fallback[:, 0] = True
                    own_valid_mask = torch.where(any_ok, own_valid_mask, fallback)
                else:
                    is_repl = g_feats_raw[:, 25:26] > 0.5
                    same_turn_item = (
                        (g_feats_raw[:, 33:34] > 0.5)
                        if g_feats_raw.shape[1] > 33
                        else torch.zeros_like(is_repl)
                    )
                    own_sk_valid = (~pad_own_sk) & (sk_feats_raw[:, :, 11] > 0.5) & (~is_repl)
                    own_bn_valid = (
                        (~pad_sprites[:, 1:6])
                        & (sp_states_raw[:, 1:6, 1] < 0.5)
                        & (bench_c_raw[:, :, 0] > 0.5)
                    )
                    own_ga_valid = ~is_repl
                    has_form_avail = f_avail.sum(dim=-1, keepdim=True) > 0.5
                    own_wish_valid = (
                        (g_feats_raw[:, 8:9] > 0.5)
                        & (g_feats_raw[:, 10:11] < 0.5)
                        & (~has_form_avail)
                        & (~is_repl)
                        & (~same_turn_item)
                    )
                    own_form_valid = (f_avail > 0.5) & (~is_repl)
                    own_sk_b1_valid = own_sk_valid
                    own_ga_b1_valid = own_ga_valid
                    own_valid_mask = torch.cat(
                        [
                            own_sk_valid,
                            own_bn_valid,
                            own_ga_valid,
                            own_wish_valid,
                            own_form_valid,
                            own_sk_b1_valid,
                            own_ga_b1_valid,
                        ],
                        dim=-1,
                    )
                    any_ok = own_valid_mask.any(dim=-1, keepdim=True)
                    fallback = torch.zeros_like(own_valid_mask)
                    fallback[:, 15] = True
                    own_valid_mask = torch.where(any_ok, own_valid_mask, fallback)

                own_probs = fn.softmax(
                    logits.float().masked_fill(~own_valid_mask, -1e9), dim=-1
                ).detach()

                # 统一候选表按 src / tgt 聚合回注至 38 实体 token（区分回合终结动作 vs 免费子步）
                is_free = c_feat[:, :, 0].float().clamp(0.0, 1.0)
                p_free = own_probs * is_free
                p_turn = own_probs * (1.0 - is_free)
                src_idx = c_src.long().clamp(0, 37)
                tgt_idx = c_tgt.long().clamp(0, 37)
                tok_p_turn = torch.zeros((B, 38), dtype=torch.float32, device=device).scatter_add_(
                    1, src_idx, p_turn
                )
                tok_p_free = torch.zeros((B, 38), dtype=torch.float32, device=device).scatter_add_(
                    1, src_idx, p_free
                )
                tok_p_free_tgt = torch.zeros((B, 38), dtype=torch.float32, device=device).scatter_add_(
                    1, tgt_idx, p_free
                )
                own_tok_feat = torch.cat(
                    [
                        _prob_to_2d(tok_p_turn),
                        _prob_to_2d(tok_p_free),
                        _prob_to_2d(tok_p_free_tgt),
                    ],
                    dim=-1,
                )                                                                       # (B, 38, 6)
                fb_own_all = self.own_act_feedback(own_tok_feat, ~pad_mask)             # (B, 38, D)

                p_gather = (
                    own_probs * ((c_type == CAND_TYPE_GATHER) | (c_type == CAND_TYPE_GATHER_BRANCH1)).float()
                ).sum(dim=-1)
                p_free_sum = p_free.sum(dim=-1)
                p_sw_sum = (
                    own_probs
                    * (
                        (c_type == CAND_TYPE_VOLUNTARY_SWITCH)
                        | (c_type == CAND_TYPE_REPLACEMENT_SWITCH)
                    ).float()
                ).sum(dim=-1)
                global_prob_summary = torch.stack(
                    [
                        p_gather,
                        p_free_sum,
                        p_sw_sum,
                        (opp_sk_p * opp_is_atk).sum(dim=-1),
                        (opp_sk_p * opp_is_def).sum(dim=-1),
                        (opp_sk_p * opp_is_sta).sum(dim=-1),
                        opp_probs[:, 10:15].sum(dim=-1),
                        opp_probs[:, 15],
                    ],
                    dim=-1,
                )                                                                       # (B, 8)
                fb_global = self.global_act_feedback(global_prob_summary).unsqueeze(1)  # (B, 1, D)
                fb_opp_bn = self.opp_act_feedback(_prob_to_2d(opp_probs[:, 10:15]), opp_bn_valid)
                fb_opp_sk = self.opp_act_feedback(_prob_to_2d(opp_probs[:, :10]), opp_sk_valid)
                fb_z7 = torch.zeros((B, 7, self.d_model), device=device, dtype=fb_global.dtype)
                fb_z10 = torch.zeros((B, 10, self.d_model), device=device, dtype=fb_global.dtype)
                fb_z5 = torch.zeros((B, 5, self.d_model), device=device, dtype=fb_global.dtype)
                fb_opp_all = torch.cat(
                    [fb_global, fb_z7, fb_opp_bn, fb_z10, fb_opp_sk, fb_z5], dim=1
                )
                h2 = h + (fb_own_all + fb_opp_all).to(h.dtype)
                for refine_layer in self.refine_layers:
                    h2 = refine_layer(h2, pad_mask)
                ctx, logits = self._score_own_policy_unified(h2, *cand_tuple)
            else:
                own_sk_valid = (~pad_own_sk) & (sk_feats_raw[:, :, 11] > 0.5)               # (B, 10)
                own_bn_valid = (
                    (~pad_sprites[:, 1:6])
                    & (sp_states_raw[:, 1:6, 1] < 0.5)
                    & (bench_c_raw[:, :, 0] > 0.5)
                )                                                                           # (B, 5)
                own_ga_valid = torch.ones((B, 1), dtype=torch.bool, device=device)          # (B, 1)
                has_form_avail = f_avail.sum(dim=-1, keepdim=True) > 0.5
                own_wish_valid = (
                    (g_feats_raw[:, 8:9] > 0.5)
                    & (g_feats_raw[:, 10:11] < 0.5)
                    & (~has_form_avail)
                )                                                                           # (B, 1)
                own_form_valid = f_avail > 0.5                                              # (B, 5)
                own_valid_mask = torch.cat(
                    [
                        own_sk_valid,
                        own_bn_valid,
                        own_ga_valid,
                        own_wish_valid,
                        own_form_valid,
                        own_sk_valid,
                        own_ga_valid,
                    ],
                    dim=-1,
                )                                                                           # (B, 33)
                own_probs = fn.softmax(
                    logits.float().masked_fill(~own_valid_mask, -1e9), dim=-1
                ).detach()                                                                  # (B, 33)

                # 全局应对三角汇总（攻 / 防 / 态 / 换 / 聚）
                global_prob_summary = torch.stack(
                    [
                        own_probs[:, 15] + own_probs[:, 32],
                        own_probs[:, 16],
                        own_probs[:, 10:15].sum(dim=-1),
                        (opp_sk_p * opp_is_atk).sum(dim=-1),
                        (opp_sk_p * opp_is_def).sum(dim=-1),
                        (opp_sk_p * opp_is_sta).sum(dim=-1),
                        opp_probs[:, 10:15].sum(dim=-1),
                        opp_probs[:, 15],
                    ],
                    dim=-1,
                )                                                                           # (B, 8)

                fb_global = self.global_act_feedback(global_prob_summary).unsqueeze(1)      # (B, 1, D)
                fb_zero_1 = torch.zeros((B, 1, self.d_model), device=device, dtype=fb_global.dtype)
                fb_own_bn = self.own_act_feedback(_prob_to_2d(own_probs[:, 10:15]), own_bn_valid)
                fb_opp_bn = self.opp_act_feedback(_prob_to_2d(opp_probs[:, 10:15]), opp_bn_valid)
                fb_own_sk = self.own_act_feedback(
                    _prob_to_2d(own_probs[:, :10] + own_probs[:, 22:32]), own_sk_valid
                )
                fb_opp_sk = self.opp_act_feedback(_prob_to_2d(opp_probs[:, :10]), opp_sk_valid)
                fb_forms = self.own_act_feedback(_prob_to_2d(own_probs[:, 17:22]), own_form_valid)

                fb_all = torch.cat(
                    [fb_global, fb_zero_1, fb_own_bn, fb_zero_1, fb_opp_bn, fb_own_sk, fb_opp_sk, fb_forms],
                    dim=1,
                ).to(h.dtype)
                h2 = h + fb_all
                for refine_layer in self.refine_layers:
                    h2 = refine_layer(h2, pad_mask)
                ctx, logits = self._score_own_policy(h2)

        return ctx, logits, opp_logits, h1_summary

    def forward_train_aux(
        self, state: dict[str, torch.Tensor]
    ) -> dict[str, torch.Tensor | None]:
        """训练全输出字典：含主策略/分布式价值/胜率/对手动作及稠密短视距辅助头。"""
        want_h1 = self.use_dense_aux and self.dense_aux_from_h1
        ctx, logits, opp_logits, h1_summary = self._encode_trunk(
            state, need_h1_summary=want_h1
        )
        value_logits = self.value_head(ctx)
        value = self.value_from_logits(value_logits)
        win_logit = self.win_prob_head(ctx)
        dense_feat = h1_summary if (want_h1 and h1_summary is not None) else ctx
        short_horizon = (
            self.short_horizon_head(dense_feat)
            if self.use_dense_aux and self.short_horizon_head is not None
            else None
        )
        turns_left_logits = (
            self.turns_left_head(dense_feat)
            if self.use_dense_aux and self.turns_left_head is not None
            else None
        )
        return {
            "value": value,
            "value_logits": value_logits,
            "policy_logits": logits,
            "win_logit": win_logit,
            "opp_logits": opp_logits,
            "short_horizon": short_horizon,
            "turns_left_logits": turns_left_logits,
        }

    def forward_train_with_aux(
        self, state: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor | None]:
        """返回 (value (B,1), value_logits (B,K), policy_logits (B,22), win_logit (B,1), opp_logits (B,16)|None)。"""
        ctx, logits, opp_logits, _ = self._encode_trunk(state)
        value_logits = self.value_head(ctx)
        value = self.value_from_logits(value_logits)
        win_logit = self.win_prob_head(ctx)
        return value, value_logits, logits, win_logit, opp_logits

    def forward_train(
        self, state: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """返回 (value (B,1), value_logits (B,K), policy_logits (B,22), win_logit (B,1))。"""
        value, value_logits, logits, win_logit, _ = self.forward_train_with_aux(state)
        return value, value_logits, logits, win_logit

    def forward_full(
        self, state: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """返回 (value (B,1), policy_logits (B,22), win_logit (B,1))。"""
        value, _, logits, win_logit = self.forward_train(state)
        return value, logits, win_logit

    def forward(self, state: dict[str, torch.Tensor]) -> tuple[torch.Tensor, torch.Tensor]:
        """推理前向：仅运行主干 + 策略/价值头，跳过全部仅训练期辅助头（零推理开销）。"""
        ctx, logits, _, _ = self._encode_trunk(state)
        value_logits = self.value_head(ctx)
        value = self.value_from_logits(value_logits)
        return value, logits

    def forward_with_mask(
        self, state: dict[str, torch.Tensor], mask: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        value, logits = self.forward(state)
        masked_logits = logits.float().masked_fill(mask < 0.5, -1e9)
        probs = fn.softmax(masked_logits, dim=-1)
        probs = probs * mask
        return value.float(), probs

    def forward_candidates(
        self,
        state: dict[str, torch.Tensor],
        cand_type: torch.Tensor,
        cand_src: torch.Tensor,
        cand_tgt: torch.Tensor,
        cand_feat: torch.Tensor,
        cand_mask: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """SpireNet 风格任意候选表前向（支持选首发、多变体道具及任意固定上限 Padding 候选表）。

        返回 (value (B,1), cand_logits (B,M), cand_probs (B,M))，完整经过二次前向精炼。
        """
        ctx, logits, _, _ = self._encode_trunk(
            state,
            candidates=(cand_type, cand_src, cand_tgt, cand_feat, cand_mask),
        )
        value_logits = self.value_head(ctx)
        value = self.value_from_logits(value_logits)
        masked_logits = logits.float().masked_fill(cand_mask < 0.5, -1e9)
        probs = fn.softmax(masked_logits, dim=-1) * cand_mask
        return value.float(), logits.float(), probs

    @property
    def num_params(self) -> int:
        return sum(p.numel() for p in self.parameters() if p.requires_grad)

    def migrate_value_head_to_hl_gauss(
        self,
        *,
        value_bins: int = DEFAULT_VALUE_BINS,
        value_v_min: float = DEFAULT_VALUE_V_MIN,
        value_v_max: float = DEFAULT_VALUE_V_MAX,
        value_sigma_ratio: float = DEFAULT_VALUE_SIGMA_RATIO,
    ) -> SpireBattleNet:
        """参照 SpireNet hlgauss_migration：保留主干与策略头，将旧标量价值头迁移为多桶 HL-Gauss。"""
        if value_bins <= 1:
            raise ValueError(f"migrate_value_head_to_hl_gauss requires value_bins > 1, got {value_bins}")
        device = next(self.parameters()).device
        migrated = SpireBattleNet(
            d_model=self.d_model,
            num_layers=self.num_layers,
            nhead=self.nhead,
            dropout=self.dropout_val,
            species_vocab_size=self.species_vocab_size,
            skill_vocab_size=self.skill_vocab_size,
            trait_vocab_size=self.trait_vocab_size,
            value_bins=value_bins,
            value_v_min=value_v_min,
            value_v_max=value_v_max,
            value_sigma_ratio=value_sigma_ratio,
            use_symlog_inputs=self.use_symlog_inputs,
            use_ir_catalog=self.use_ir_catalog,
            second_pass_layers=self.second_pass_layers,
            use_dense_aux=self.use_dense_aux,
            dense_aux_from_h1=self.dense_aux_from_h1,
            policy_head=self.policy_head,
        ).to(device)
        src_sd = copy.deepcopy(self.state_dict())
        dst_sd = migrated.state_dict()
        for k, v in src_sd.items():
            if k in dst_sd and dst_sd[k].shape == v.shape:
                dst_sd[k] = v
        migrated.load_state_dict(dst_sd)
        return migrated

    def attach_ir_catalog(self) -> SpireBattleNet:
        """为已有检查点无损挂载零初始化静态图鉴 / IR 残差编码器（热启动第一步输出严格不变）。"""
        if self.use_ir_catalog:
            return self
        device = next(self.parameters()).device
        upgraded = SpireBattleNet(
            d_model=self.d_model,
            num_layers=self.num_layers,
            nhead=self.nhead,
            dropout=self.dropout_val,
            species_vocab_size=self.species_vocab_size,
            skill_vocab_size=self.skill_vocab_size,
            trait_vocab_size=self.trait_vocab_size,
            value_bins=self.value_bins,
            value_v_min=self.value_v_min,
            value_v_max=self.value_v_max,
            value_sigma_ratio=self.value_sigma_ratio,
            use_symlog_inputs=self.use_symlog_inputs,
            use_ir_catalog=True,
            second_pass_layers=self.second_pass_layers,
            use_dense_aux=self.use_dense_aux,
            dense_aux_from_h1=self.dense_aux_from_h1,
            policy_head=self.policy_head,
        ).to(device)
        src_sd = copy.deepcopy(self.state_dict())
        dst_sd = upgraded.state_dict()
        for k, v in src_sd.items():
            if k in dst_sd and dst_sd[k].shape == v.shape:
                dst_sd[k] = v
        upgraded.load_state_dict(dst_sd)
        return upgraded

    def attach_second_pass(
        self, second_pass_layers: int = DEFAULT_SECOND_PASS_LAYERS
    ) -> SpireBattleNet:
        """为已有检查点无损挂载对手预测辅助头与零初始化二次前向模块（第一步输出严格不变）。"""
        n_layers = max(1, int(second_pass_layers))
        if self.second_pass_layers > 0:
            return self
        device = next(self.parameters()).device
        upgraded = SpireBattleNet(
            d_model=self.d_model,
            num_layers=self.num_layers,
            nhead=self.nhead,
            dropout=self.dropout_val,
            species_vocab_size=self.species_vocab_size,
            skill_vocab_size=self.skill_vocab_size,
            trait_vocab_size=self.trait_vocab_size,
            value_bins=self.value_bins,
            value_v_min=self.value_v_min,
            value_v_max=self.value_v_max,
            value_sigma_ratio=self.value_sigma_ratio,
            use_symlog_inputs=self.use_symlog_inputs,
            use_ir_catalog=self.use_ir_catalog,
            second_pass_layers=n_layers,
            use_dense_aux=self.use_dense_aux,
            dense_aux_from_h1=self.dense_aux_from_h1,
            policy_head=self.policy_head,
        ).to(device)
        src_sd = copy.deepcopy(self.state_dict())
        dst_sd = upgraded.state_dict()
        for k, v in src_sd.items():
            if k in dst_sd and dst_sd[k].shape == v.shape:
                dst_sd[k] = v
        upgraded.load_state_dict(dst_sd)
        return upgraded

    def attach_dense_aux(self) -> SpireBattleNet:
        """为已有检查点无损挂载稠密短视距辅助头（仅辅助分支，第一步策略/价值输出严格不变）。"""
        if self.use_dense_aux:
            return self
        device = next(self.parameters()).device
        upgraded = SpireBattleNet(
            d_model=self.d_model,
            num_layers=self.num_layers,
            nhead=self.nhead,
            dropout=self.dropout_val,
            species_vocab_size=self.species_vocab_size,
            skill_vocab_size=self.skill_vocab_size,
            trait_vocab_size=self.trait_vocab_size,
            value_bins=self.value_bins,
            value_v_min=self.value_v_min,
            value_v_max=self.value_v_max,
            value_sigma_ratio=self.value_sigma_ratio,
            use_symlog_inputs=self.use_symlog_inputs,
            use_ir_catalog=self.use_ir_catalog,
            second_pass_layers=self.second_pass_layers,
            use_dense_aux=True,
            dense_aux_from_h1=True,
            policy_head=self.policy_head,
        ).to(device)
        src_sd = copy.deepcopy(self.state_dict())
        dst_sd = upgraded.state_dict()
        for k, v in src_sd.items():
            if k in dst_sd and dst_sd[k].shape == v.shape:
                dst_sd[k] = v
        upgraded.load_state_dict(dst_sd)
        return upgraded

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
                "value_bins": self.value_bins,
                "value_v_min": self.value_v_min,
                "value_v_max": self.value_v_max,
                "value_sigma_ratio": self.value_sigma_ratio,
                "use_symlog_inputs": self.use_symlog_inputs,
                "use_ir_catalog": self.use_ir_catalog,
                "second_pass_layers": self.second_pass_layers,
                "use_dense_aux": self.use_dense_aux,
                "dense_aux_from_h1": self.dense_aux_from_h1,
                "policy_head": self.policy_head,
            },
            path,
        )

    @classmethod
    def load(cls, path: str, device: str = "cpu") -> SpireBattleNet:
        data = torch.load(path, map_location=device, weights_only=False)
        if not isinstance(data, dict) or data.get("type") != "SpireBattleNet":
            raise ValueError(f"Expected SpireBattleNet checkpoint, got type={data.get('type') if isinstance(data, dict) else type(data)}")
        state_dict = data["state_dict"]
        d_model = int(data.get("d_model", 128))
        if "value_bins" in data:
            value_bins = int(data["value_bins"])
        else:
            vh_w = state_dict.get("value_head.3.weight")
            value_bins = int(vh_w.shape[0]) if vh_w is not None else 1
        use_ir_catalog = bool(
            data.get("use_ir_catalog", "_skill_catalog" in state_dict)
        )
        if "second_pass_layers" in data:
            second_pass_layers = int(data["second_pass_layers"])
        else:
            refine_indices = {
                int(k.split(".")[1])
                for k in state_dict
                if k.startswith("refine_layers.") and k.split(".")[1].isdigit()
            }
            second_pass_layers = (max(refine_indices) + 1) if refine_indices else 0
        use_dense_aux = bool(
            data.get("use_dense_aux", "short_horizon_head.0.weight" in state_dict)
        )
        if "dense_aux_from_h1" in data:
            dense_aux_from_h1 = bool(data["dense_aux_from_h1"])
        elif "short_horizon_head.0.weight" in state_dict:
            dense_aux_from_h1 = int(state_dict["short_horizon_head.0.weight"].shape[1]) == d_model * 3
        else:
            dense_aux_from_h1 = True
        policy_head = str(
            data.get(
                "policy_head",
                POLICY_HEAD_UNIFIED
                if "unified_pointer.net.0.weight" in state_dict
                else POLICY_HEAD_LEGACY,
            )
        )
        model = cls(
            d_model=d_model,
            num_layers=int(data.get("num_layers", 3)),
            nhead=int(data.get("nhead", 4)),
            dropout=float(data.get("dropout", 0.0)),
            species_vocab_size=int(data["species_vocab_size"]),
            skill_vocab_size=int(data["skill_vocab_size"]),
            trait_vocab_size=int(data["trait_vocab_size"]),
            value_bins=value_bins,
            value_v_min=float(data.get("value_v_min", DEFAULT_VALUE_V_MIN)),
            value_v_max=float(data.get("value_v_max", DEFAULT_VALUE_V_MAX)),
            value_sigma_ratio=float(data.get("value_sigma_ratio", DEFAULT_VALUE_SIGMA_RATIO)),
            use_symlog_inputs=bool(data.get("use_symlog_inputs", False)),
            use_ir_catalog=use_ir_catalog,
            second_pass_layers=second_pass_layers,
            use_dense_aux=use_dense_aux,
            dense_aux_from_h1=dense_aux_from_h1,
            policy_head=policy_head,
        )
        state_dict = cls._expand_legacy_input_proj(state_dict, model)
        model.load_state_dict(state_dict)
        model.to(device)
        model.eval()
        return model

    @staticmethod
    def _expand_legacy_input_proj(
        state_dict: dict[str, torch.Tensor],
        model: SpireBattleNet,
    ) -> dict[str, torch.Tensor]:
        """将旧版特征/动作维度的权重无缝扩维到当前尺寸，保证旧检查点直接可载入。

        - `sprite_proj.0.weight`: `bench_pad` 拼接在最末尾，直接右侧零列补齐。
        - `global_proj.0.weight`: 输入顺序为 `[g_feats, weather_emb(emb_wt)]`，
          新增的 `global_features` 零列插在 `g_feats` 与 `weather_emb` 之间。
        - `unified_pointer.type_emb.weight`: 旧版 8 类候选扩到 10 类（分支 1 复用对应技能/聚能嵌入）。
        - `skill_branch1_pointer.*` / `gather_branch1_head.*`: 旧版 legacy 22 动作检查点缺失时，
          直接克隆 `skill_pointer.*` / `gather_head.*` 初始化。
        """
        sp_key = "sprite_proj.0.weight"
        gl_key = "global_proj.0.weight"
        up_type_key = "unified_pointer.type_emb.weight"
        need_sp = (
            sp_key in state_dict
            and state_dict[sp_key].shape[0] == model.sprite_proj[0].weight.shape[0]
            and state_dict[sp_key].shape[1] < model.sprite_proj[0].weight.shape[1]
        )
        need_gl = (
            gl_key in state_dict
            and state_dict[gl_key].shape[0] == model.global_proj[0].weight.shape[0]
            and state_dict[gl_key].shape[1] < model.global_proj[0].weight.shape[1]
        )
        need_up_type = (
            model.unified_pointer is not None
            and up_type_key in state_dict
            and state_dict[up_type_key].shape[0] < model.unified_pointer.type_emb.weight.shape[0]
            and state_dict[up_type_key].shape[1] == model.unified_pointer.type_emb.weight.shape[1]
        )
        need_legacy_b1 = (
            model.skill_branch1_pointer is not None
            and "skill_pointer.0.weight" in state_dict
            and "skill_branch1_pointer.0.weight" not in state_dict
        )
        need_legacy_ga1 = (
            model.gather_branch1_head is not None
            and "gather_head.0.weight" in state_dict
            and "gather_branch1_head.0.weight" not in state_dict
        )
        if not (need_sp or need_gl or need_up_type or need_legacy_b1 or need_legacy_ga1):
            return state_dict

        out = dict(state_dict)
        if need_sp:
            old_w = out[sp_key]
            target_in = int(model.sprite_proj[0].weight.shape[1])
            new_w = torch.zeros(
                (old_w.shape[0], target_in), dtype=old_w.dtype, device=old_w.device
            )
            new_w[:, : old_w.shape[1]] = old_w
            out[sp_key] = new_w

        if need_gl:
            old_w = out[gl_key]
            target_in = int(model.global_proj[0].weight.shape[1])
            emb_wt = int(model.weather_emb.embedding_dim)
            old_g_dim = int(old_w.shape[1]) - emb_wt
            delta_g = target_in - int(old_w.shape[1])
            if old_g_dim < 0:
                raise ValueError(
                    f"Unexpected legacy global_proj.0.weight width {old_w.shape[1]} < emb_wt {emb_wt}"
                )
            new_w = torch.zeros(
                (old_w.shape[0], target_in), dtype=old_w.dtype, device=old_w.device
            )
            new_w[:, :old_g_dim] = old_w[:, :old_g_dim]
            new_w[:, old_g_dim + delta_g :] = old_w[:, old_g_dim:]
            out[gl_key] = new_w

        if need_up_type and model.unified_pointer is not None:
            old_w = out[up_type_key]
            target_rows = int(model.unified_pointer.type_emb.weight.shape[0])
            new_w = torch.zeros(
                (target_rows, old_w.shape[1]), dtype=old_w.dtype, device=old_w.device
            )
            new_w[: old_w.shape[0]] = old_w
            if old_w.shape[0] <= CAND_TYPE_SKILL_BRANCH1 < target_rows:
                new_w[CAND_TYPE_SKILL_BRANCH1] = old_w[CAND_TYPE_SKILL]
            if old_w.shape[0] <= CAND_TYPE_GATHER_BRANCH1 < target_rows:
                new_w[CAND_TYPE_GATHER_BRANCH1] = old_w[CAND_TYPE_GATHER]
            out[up_type_key] = new_w

        if need_legacy_b1:
            for k, v in list(out.items()):
                if k.startswith("skill_pointer."):
                    out[k.replace("skill_pointer.", "skill_branch1_pointer.", 1)] = v.clone()

        if need_legacy_ga1:
            for k, v in list(out.items()):
                if k.startswith("gather_head."):
                    out[k.replace("gather_head.", "gather_branch1_head.", 1)] = v.clone()

        return out
