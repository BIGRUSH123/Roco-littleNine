"""backend/ai/service/spire_advisor.py — 面向真实 PVP 的 SpireBattleNet 雾战副驾驶与影子对局同步层。

设计目标：
  1. 原生对接 `SpireBattleNet` + `encode_spire_state(..., fog_of_war=True)`，毫秒级输出 Top-K 推荐动作与胜率估计；
  2. 提供 `LiveShadowBattle` 影子对局容器，支持从真实游戏 HUD / 战报直接覆盖双方 HP / HP% / 能量 / 天气 / 异常状态，
     并增量维护对方已亮精灵（`seen_opp_sprites`）与已亮技能（`seen_opp_skills`），无需猜测未出场后排；
  3. 顶层零 torch 导入，保持与 `backend/ai/service` 懒加载契约及 Windows spawn 兼容。
"""

from __future__ import annotations

import threading
from copy import copy, deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from backend.ai.models.spire.spire_encoder import encode_spire_state
from backend.ai.search.mcts_actions import (
    ITEM_ACTION_IDX,
    NUM_ACTIONS,
    action_index_to_action,
    get_valid_actions,
)
from backend.ai.service.action_labels import _skill_branch_name, describe_action
from backend.common.constants import (
    DEFAULT_LIVES,
    GATHER_BRANCH1_ACTION_IDX,
    ITEM_VARIANT_ACTION_BASE,
    ITEM_VARIANT_SLOTS,
    SKILL_BRANCH1_ACTION_BASE,
    SKILL_BRANCH1_SLOTS,
    normalize_weather,
)
from backend.sim.action import Action
from backend.sim.agent import RuleAgent
from backend.sim.battleskill import BattleSkill
from backend.sim.globals import WEATHER_DURATION
from backend.sim.player import Item, PlayStyle

if TYPE_CHECKING:
    from backend.sim.battle import Battle
    from backend.sim.factory import SimFactory
    from backend.sim.player import Player
    from backend.sim.sprite import Sprite

DEFAULT_SPIRE_FOG_CHECKPOINT = "checkpoints/spire_ppo_phase3_6m_fog/model_best.pt"
_FALLBACK_FOG_CHECKPOINTS: tuple[str, ...] = (
    "checkpoints/spire_ppo_phase3_6m_fog/model_best.pt",
    "checkpoints/spire_ppo_phase3_6m_fog/model_ema.pt",
    "checkpoints/spire_ppo_phase3_6m_fog/model_latest.pt",
)

_BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
_EVALUATOR_CACHE: dict[tuple[str, str], Any] = {}
_CACHE_LOCK = threading.Lock()


# ═══════════════════════════════════════════════════════════════════
# 推荐结果数据结构
# ═══════════════════════════════════════════════════════════════════

@dataclass
class ActionRecommendation:
    """结构化单条推荐动作，便于前端/悬浮窗直接高亮对应快捷键或目标宠。"""

    action_index: int
    kind: str  # "skill" | "switch" | "gather" | "item" | "item_variant" | "unknown"
    label: str
    prob: float
    skill_slot: int | None = None    # 0-based（对应游戏内 1-4 号键）
    skill_name: str | None = None
    branch: int | None = None        # 技能/聚能「二选一」分支索引（0 或 1）
    branch_name: str | None = None   # 分支显示名（如「明」「暗」「连击+1」「威力+20」）
    switch_index: int | None = None  # player.team 中的真实索引
    switch_name: str | None = None
    variant: int | None = None       # 进化之力首领形态槽位

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_index": self.action_index,
            "kind": self.kind,
            "label": self.label,
            "prob": round(float(self.prob), 4),
            "skill_slot": self.skill_slot,
            "skill_name": self.skill_name,
            "branch": self.branch,
            "branch_name": self.branch_name,
            "switch_index": self.switch_index,
            "switch_name": self.switch_name,
            "variant": self.variant,
        }


@dataclass
class SpireAdvice:
    """SpireBattleNet 雾战单回合建议结果。"""

    win_prob: float
    value: float
    top_actions: list[ActionRecommendation]
    probs: np.ndarray
    fog_of_war: bool = True
    model_path: str = ""
    notes: list[str] = field(default_factory=list)
    post_item: dict[str, Any] | None = None

    @property
    def best_action(self) -> ActionRecommendation | None:
        return self.top_actions[0] if self.top_actions else None

    def summary(self, top_k: int = 3) -> str:
        lines = [f"估计胜率: {self.win_prob:.1%}  (fog_of_war={self.fog_of_war})"]
        for rank, rec in enumerate(self.top_actions[:top_k], 1):
            lines.append(f"  {rank}. {rec.label}  ({rec.prob:.1%})")
        for note in self.notes:
            lines.append(f"  · {note}")
        return "\n".join(lines)

    def to_dict(self, top_k: int = 3) -> dict[str, Any]:
        out: dict[str, Any] = {
            "win_prob": round(float(self.win_prob), 4),
            "value": round(float(self.value), 4),
            "fog_of_war": self.fog_of_war,
            "model_path": self.model_path,
            "top_actions": [r.to_dict() for r in self.top_actions[:top_k]],
            "notes": list(self.notes),
        }
        if self.post_item is not None:
            out["post_item"] = self.post_item
        return out


def _resolve_bench_target(player: Player, bench_slot: int) -> tuple[int, Sprite] | None:
    """将动作空间中的板凳槽位（0..4）还原为 player.team 中的真实索引和精灵。"""
    count = 0
    for i, sp in enumerate(player.team):
        if i == player.active_index:
            continue
        if count == bench_slot:
            return None if sp.is_fainted else (i, sp)
        count += 1
    return None


def _build_action_recommendation(player: Player, idx: int, prob: float) -> ActionRecommendation:
    label = describe_action(player, idx)
    active = player.active if 0 <= player.active_index < len(player.team) else None

    if idx < 10:
        skills = (active.skills if active is not None else None) or []
        sk = skills[idx] if idx < len(skills) else None
        bname = _skill_branch_name(sk, 0) if sk is not None else None
        return ActionRecommendation(
            action_index=idx,
            kind="skill",
            label=label,
            prob=prob,
            skill_slot=idx,
            skill_name=sk.name if sk is not None else None,
            branch=0 if bname is not None else None,
            branch_name=bname,
        )
    if idx < 15:
        bench_slot = idx - 10
        resolved = _resolve_bench_target(player, bench_slot)
        return ActionRecommendation(
            action_index=idx,
            kind="switch",
            label=label,
            prob=prob,
            switch_index=resolved[0] if resolved is not None else None,
            switch_name=resolved[1].name if resolved is not None else None,
        )
    if idx == 15:
        return ActionRecommendation(
            action_index=idx,
            kind="gather",
            label=label,
            prob=prob,
            branch=0,
        )
    if idx == ITEM_ACTION_IDX:
        return ActionRecommendation(
            action_index=idx,
            kind="item",
            label=label,
            prob=prob,
        )
    if ITEM_VARIANT_ACTION_BASE <= idx < ITEM_VARIANT_ACTION_BASE + ITEM_VARIANT_SLOTS:
        return ActionRecommendation(
            action_index=idx,
            kind="item_variant",
            label=label,
            prob=prob,
            variant=idx - ITEM_VARIANT_ACTION_BASE,
        )
    if SKILL_BRANCH1_ACTION_BASE <= idx < SKILL_BRANCH1_ACTION_BASE + SKILL_BRANCH1_SLOTS:
        slot = idx - SKILL_BRANCH1_ACTION_BASE
        skills = (active.skills if active is not None else None) or []
        sk = skills[slot] if slot < len(skills) else None
        bname = _skill_branch_name(sk, 1) if sk is not None else "分支2"
        return ActionRecommendation(
            action_index=idx,
            kind="skill",
            label=label,
            prob=prob,
            skill_slot=slot,
            skill_name=sk.name if sk is not None else None,
            branch=1,
            branch_name=bname,
        )
    if idx == GATHER_BRANCH1_ACTION_IDX:
        return ActionRecommendation(
            action_index=idx,
            kind="gather",
            label=label,
            prob=prob,
            branch=1,
            branch_name="分支2",
        )
    return ActionRecommendation(
        action_index=idx,
        kind="unknown",
        label=label,
        prob=prob,
    )


# ═══════════════════════════════════════════════════════════════════
# SpireBattleNet 模型解析与推理封装
# ═══════════════════════════════════════════════════════════════════

def resolve_spire_checkpoint(checkpoint: str | Path | None = None) -> Path:
    """解析 SpireBattleNet 检查点路径（支持相对项目根目录与默认雾战回退）。"""
    if checkpoint:
        p = Path(checkpoint)
        if p.exists():
            return p.resolve()
        alt = _BASE_DIR / checkpoint
        if alt.exists():
            return alt.resolve()
        raise FileNotFoundError(f"SpireBattleNet 检查点未找到: {checkpoint}")

    for candidate in _FALLBACK_FOG_CHECKPOINTS:
        p = _BASE_DIR / candidate
        if p.exists():
            return p.resolve()
    raise FileNotFoundError(
        f"未找到默认雾战检查点（已尝试: {', '.join(_FALLBACK_FOG_CHECKPOINTS)}），"
        "请显式传入 model_path。"
    )


_ORT_DTYPE_MAP: dict[str, Any] = {
    "tensor(float)": np.float32,
    "tensor(double)": np.float64,
    "tensor(int64)": np.int64,
    "tensor(int32)": np.int32,
    "tensor(bool)": np.bool_,
}


class OnnxSpireEvaluator:
    """基于 onnxruntime 的零 PyTorch 推理器（彻底规避 CUDA 版 torch 的 1~2 GB 内存占用）。"""

    def __init__(self, onnx_path: str | Path, *, intra_threads: int = 2) -> None:
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(intra_threads))
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._session = ort.InferenceSession(
            str(onnx_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self._input_dtypes: dict[str, Any] = {
            inp.name: _ORT_DTYPE_MAP.get(inp.type, np.float32)
            for inp in self._session.get_inputs()
        }
        self._state_keys: tuple[str, ...] = tuple(
            k for k in self._input_dtypes if k != "action_mask"
        )

    def evaluate(self, state: dict[str, np.ndarray], mask: np.ndarray) -> tuple[float, np.ndarray]:
        feed: dict[str, np.ndarray] = {
            k: np.expand_dims(np.asarray(state[k], dtype=self._input_dtypes[k]), axis=0)
            for k in self._state_keys
        }
        feed["action_mask"] = np.expand_dims(np.asarray(mask, dtype=np.float32), axis=0)
        val, probs = self._session.run(["value", "probs"], feed)
        return float(np.asarray(val, dtype=np.float32).reshape(-1)[0]), np.asarray(probs[0], dtype=np.float32)

    def evaluate_batch(
        self,
        states: list[dict[str, np.ndarray]],
        masks: list[np.ndarray] | np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        feed: dict[str, np.ndarray] = {
            k: np.stack([np.asarray(s[k], dtype=self._input_dtypes[k]) for s in states], axis=0)
            for k in self._state_keys
        }
        m_np = (
            np.stack(masks, axis=0).astype(np.float32, copy=False)
            if isinstance(masks, list)
            else np.asarray(masks, dtype=np.float32)
        )
        feed["action_mask"] = m_np
        vals, probs = self._session.run(["value", "probs"], feed)
        return np.asarray(vals, dtype=np.float32).reshape(-1), np.asarray(probs, dtype=np.float32)


def _get_cached_spire_evaluator(checkpoint: str | Path, device: str = "cpu"):
    resolved = resolve_spire_checkpoint(checkpoint)
    # CPU 推理默认优先复用同名 .onnx（且不早于 .pt），全程零 import torch
    onnx_candidate: Path | None = None
    if resolved.suffix.lower() == ".onnx":
        onnx_candidate = resolved
    elif str(device or "cpu").lower() == "cpu":
        sibling = resolved.with_suffix(".onnx")
        if sibling.exists() and sibling.stat().st_mtime >= resolved.stat().st_mtime:
            onnx_candidate = sibling

    cache_path = str(onnx_candidate or resolved)
    key = (cache_path, "onnx" if onnx_candidate is not None else device)
    with _CACHE_LOCK:
        cached = _EVALUATOR_CACHE.get(key)
        if cached is not None:
            return cached, cache_path

    if onnx_candidate is not None:
        try:
            evaluator: Any = OnnxSpireEvaluator(onnx_candidate)
            with _CACHE_LOCK:
                _EVALUATOR_CACHE[key] = evaluator
            return evaluator, cache_path
        except Exception:
            if resolved.suffix.lower() == ".onnx":
                raise

    from backend.ai.models.spire.spire_model import SpireBattleNet
    from backend.ai.search.evaluator import TorchEvaluator

    model = SpireBattleNet.load(str(resolved), device=device)
    model.eval()
    evaluator = TorchEvaluator(model, device=device)

    with _CACHE_LOCK:
        _EVALUATOR_CACHE[(str(resolved), device)] = evaluator
    return evaluator, str(resolved)


class SpireAdvisor:
    """面向真实 PVP（`fog_of_war=True`）的 SpireBattleNet 在线单回合建议器。"""

    def __init__(
        self,
        checkpoint: str | Path | None = None,
        *,
        model: Any | None = None,
        device: str = "cpu",
        fog_of_war: bool = True,
    ) -> None:
        self.device = device
        self.fog_of_war = fog_of_war
        if model is not None:
            from backend.ai.search.evaluator import TorchEvaluator

            model.eval()
            self._evaluator = TorchEvaluator(model, device=device)
            self.model_path = str(checkpoint or "<in-memory SpireBattleNet>")
        else:
            evaluator, resolved_str = _get_cached_spire_evaluator(
                checkpoint or DEFAULT_SPIRE_FOG_CHECKPOINT,
                device=device,
            )
            self._evaluator = evaluator
            self.model_path = resolved_str

    def advise(
        self,
        battle: Battle,
        *,
        perspective: str = "A",
        fog_of_war: bool | None = None,
        seen_opp_sprites: set[int] | None = None,
        seen_opp_skills: dict[int, set[str]] | None = None,
        top_k: int = 3,
    ) -> SpireAdvice:
        """对当前（影子）对局做一次 SpireBattleNet 雾战推理，返回 Top-K 动作与胜率。"""
        use_fog = self.fog_of_war if fog_of_war is None else fog_of_war
        own = battle.player_a if perspective == "A" else battle.player_b
        valid, mask = get_valid_actions(own, battle)

        state = encode_spire_state(
            battle,
            perspective=perspective,
            fog_of_war=use_fog,
            seen_opp_sprites=seen_opp_sprites,
            seen_opp_skills=seen_opp_skills,
        )
        value, probs = self._evaluator.evaluate(state, mask)
        probs_arr = np.asarray(probs, dtype=np.float32)
        if probs_arr.shape[0] != NUM_ACTIONS:
            raise RuntimeError(
                f"SpireBattleNet 输出动作维度异常: 期望 {NUM_ACTIONS}，实际 {probs_arr.shape}"
            )
        win_prob = float(np.clip((float(value) + 1.0) / 2.0, 0.0, 1.0))

        ranked: list[ActionRecommendation] = []
        valid_set = set(valid)
        for idx in range(NUM_ACTIONS):
            if idx not in valid_set:
                continue
            p = float(probs_arr[idx])
            if p > 0.0:
                ranked.append(_build_action_recommendation(own, idx, p))
        ranked.sort(key=lambda r: r.prob, reverse=True)

        notes: list[str] = []
        if not valid:
            notes.append("当前无合法动作（可能己方在场精灵已阵亡，需先同步换宠后的场上精灵）")

        return SpireAdvice(
            win_prob=win_prob,
            value=float(value),
            top_actions=ranked[: max(1, top_k)] if top_k > 0 else ranked,
            probs=probs_arr,
            fog_of_war=use_fog,
            model_path=self.model_path,
            notes=notes,
        )


# ═══════════════════════════════════════════════════════════════════
# 实时影子对局（Shadow Battle）同步器
# ═══════════════════════════════════════════════════════════════════

def _apply_hp_override(
    sprite: Sprite,
    *,
    hp: int | None = None,
    max_hp: int | None = None,
    hp_pct: float | None = None,
) -> None:
    """按真实最大血量 + 精确 HP 或 0..100 百分比直接覆写精灵血量。"""
    if max_hp is not None and int(max_hp) > 0:
        new_max = int(max_hp)
        if new_max != int(sprite.max_hp):
            if hp is None and hp_pct is None and int(sprite.max_hp) > 0:
                ratio = sprite.current_hp / float(sprite.max_hp)
                sprite.current_hp = max(0, min(new_max, int(round(new_max * ratio))))
            sprite.max_hp = new_max
            if isinstance(sprite.initial_stats, dict):
                sprite.initial_stats["hp"] = new_max
    if hp is not None:
        sprite.current_hp = max(0, min(int(hp), int(sprite.max_hp)))
        return
    if hp_pct is not None:
        pct = max(0.0, min(100.0, float(hp_pct)))
        if pct <= 0.0:
            sprite.current_hp = 0
        else:
            est = int(round(sprite.max_hp * pct / 100.0))
            sprite.current_hp = max(1, min(est, int(sprite.max_hp)))


def _apply_energy_override(sprite: Sprite, energy: int | None) -> None:
    if energy is None:
        return
    sprite.energy = max(0, min(10, int(energy)))


_ABNORMAL_ALIASES: dict[str, str] = {
    "剧毒": "中毒",
    "晕眩": "眩晕",
}


def _apply_abnormals_override(
    sprite: Sprite,
    abnormals: dict[str, int] | None,
    *,
    replace: bool = False,
) -> list[str]:
    """按 {异常名: 层数} 覆写精灵异常状态（层数 <= 0 表示清除；replace=True 时清除未在观测中的旧异常）。"""
    if abnormals is None:
        return []
    from backend.engine.abnormal_config import ABNORMAL_TEMPLATES

    warnings: list[str] = []
    keep_names: set[str] = set()
    for raw_name, raw_stacks in abnormals.items():
        raw_clean = str(raw_name).strip()
        name = _ABNORMAL_ALIASES.get(raw_clean, raw_clean)
        stacks = int(raw_stacks)
        if stacks <= 0:
            sprite.remove_effect(name, category="abnormal")
            continue
        template = ABNORMAL_TEMPLATES.get(name)
        if template is None:
            warnings.append(f"未知异常状态: {raw_clean!r}（已忽略）")
            continue
        keep_names.add(name)
        existing = sprite._find_abnormal(name)
        if existing is not None:
            sprite.update_stacks(name, stacks)
        else:
            ae = copy(template)
            ae.stacks = stacks
            ae.source = "live_sync"
            sprite.add_effect(ae)
    if replace:
        for e in list(sprite.get_effects("abnormal")):
            if e.name not in keep_names:
                sprite.remove_effect(e.name, category="abnormal")
    return warnings


def _apply_marks_override(
    battle_globals: Any,
    team: str,
    marks: dict[str, int] | None,
    *,
    replace: bool = False,
) -> list[str]:
    """按 {印记名: 层数} 覆写队伍印记（层数 <= 0 表示清除；replace=True 时清除未在观测中的旧印记）。"""
    if marks is None:
        return []
    from dataclasses import replace as _dc_replace

    from backend.engine.mark_config import canonical_mark_name, mark_template

    battle_globals.mark_effects.setdefault(team, [])
    me_list = battle_globals.mark_effects[team]
    warnings: list[str] = []
    keep_names: set[str] = set()
    for raw_name, raw_stacks in marks.items():
        raw_clean = str(raw_name).strip()
        name = canonical_mark_name(raw_clean)
        stacks = int(raw_stacks)
        if stacks <= 0:
            me_list[:] = [e for e in me_list if e.name != name]
            continue
        template = mark_template(name)
        if template is None:
            warnings.append(f"未知印记: {raw_clean!r}（已忽略）")
            continue
        keep_names.add(template.name)
        existing = next((e for e in me_list if e.name == template.name), None)
        if existing is not None:
            existing.stacks = stacks
        else:
            me_list.append(_dc_replace(template, stacks=stacks, source="live_sync"))
    if replace:
        me_list[:] = [e for e in me_list if e.name in keep_names]
    return warnings


def _apply_statuses_override(
    sprite: Sprite,
    statuses: dict[str, int] | None,
    *,
    replace: bool = False,
) -> None:
    """按 {特殊词条名: 层数} 覆写精灵特殊状态（目前将「禁足」同步到 sprite.locked_turns）。"""
    if statuses is None:
        return
    if "禁足" in statuses:
        stacks = int(statuses["禁足"])
        sprite.locked_turns = max(1, stacks) if stacks > 0 else 0
    elif replace:
        sprite.locked_turns = 0


def _apply_traits_override(
    store: dict[int, dict[str, int]],
    slot_idx: int,
    traits: dict[str, int] | None,
    *,
    replace: bool = False,
) -> None:
    """按 {特性名: 层数} 同步脚下状态栏观测到的当前在场特性状态（<=0 视为清除）。"""
    if traits is None:
        return
    cur = {} if replace else dict(store.get(slot_idx, {}))
    for name, raw_val in traits.items():
        clean = str(name).strip()
        if not clean:
            continue
        val = int(raw_val)
        if val <= 0:
            cur.pop(clean, None)
        else:
            cur[clean] = val
    store[slot_idx] = cur


def _pick_placeholder_species_name(factory: SimFactory) -> str:
    """挑选一个合法物种名构建未出场敌方占位精灵（fog_of_war=True 下会被编码器完全隐藏）。"""
    names = sorted(factory.sprite_db._by_name.keys())
    if not names:
        raise RuntimeError("SpriteDB 为空，无法构建影子对局占位精灵")
    return names[0]


class LiveShadowBattle:
    """面向真实游戏 PVP 的影子对局状态管理器。

    - `player_a`：玩家真实 6 宠队伍；
    - `player_b`：敌方影子队伍（未出场槽位保持占位且不在 `seen_opp_sprites` 中，
      在 `fog_of_war=True` 编码下零泄露）；
    - 每回合可直接覆盖 HUD 读到的双方 HP / HP% / 能量、敌方新亮精灵与技能、天气和异常状态。
    """

    def __init__(
        self,
        factory: SimFactory,
        own_team_specs: list[dict[str, Any]],
        *,
        lead_index: int = 0,
        own_item: str | None = None,
        opp_team_size: int = 6,
        opp_lead: str | None = None,
        opp_lead_form: str = "",
        opp_lead_bloodline: str | None = None,
        opp_lead_skills: list[str] | None = None,
        night: bool = False,
    ) -> None:
        if not own_team_specs:
            raise ValueError("own_team_specs 不能为空")

        self.factory = factory
        item_obj = None
        if own_item == "愿力":
            item_obj = Item.wish()
        elif own_item == "进化之力":
            item_obj = Item.leader()
        elif own_item == "光合治愈":
            item_obj = Item.photosynthesis()

        player_a = factory.build_player("我方", own_team_specs, item=item_obj)
        if 0 <= lead_index < len(player_a.team):
            player_a.active_index = lead_index

        opp_count = max(1, min(6, int(opp_team_size)))
        placeholder_name = _pick_placeholder_species_name(factory)
        self._placeholder_name: str = placeholder_name
        placeholder_specs = [{"name": placeholder_name, "skills": []} for _ in range(opp_count)]
        player_b = factory.build_player("敌方", placeholder_specs, style=PlayStyle())

        self.battle: Battle = factory.build_battle(player_a, player_b, night=night)
        self.battle.turn = 1
        if 0 <= player_a.active_index < len(player_a.team):
            player_a.active.entry_turn = 1

        self._confirmed_own_skill_slots: dict[int, set[int]] = {
            i: (set(range(len(player_a.team[i].skills))) if spec.get("skills_confirmed", True) else set())
            for i, spec in enumerate(own_team_specs)
            if i < len(player_a.team)
        }
        self.seen_opp_sprites: set[int] = set()
        self.seen_opp_skills: dict[int, set[str]] = {}
        self.opp_slot_by_name: dict[str, int] = {}
        self._opp_unseen_slots: list[int] = list(range(opp_count))
        self._own_hud_traits: dict[int, dict[str, int]] = {}
        self._opp_hud_traits: dict[int, dict[str, int]] = {}
        self.turn_history: list[dict[str, Any]] = []
        self._undo_stack: list[dict[str, Any]] = []
        self._last_step_diff: dict[str, Any] | None = None

        if opp_lead:
            self.reveal_opp_sprite(
                opp_lead,
                form=opp_lead_form,
                bloodline=opp_lead_bloodline,
                skills=opp_lead_skills,
                set_active=True,
            )

    def reveal_opp_sprite(
        self,
        name: str,
        *,
        form: str = "",
        bloodline: str | None = None,
        skills: list[str] | None = None,
        set_active: bool = True,
    ) -> tuple[int, list[str]]:
        """登记或切换到一只已出场的敌方真实精灵。"""
        warnings: list[str] = []
        clean_name = name.strip()
        if clean_name in self.opp_slot_by_name:
            slot = self.opp_slot_by_name[clean_name]
        else:
            sprite = self.factory.build_sprite(
                name=clean_name,
                skills=[],
                form=form,
                bloodline=bloodline,
            )
            if self._opp_unseen_slots:
                slot = self._opp_unseen_slots.pop(0)
                self.battle.player_b.team[slot] = sprite
            else:
                slot = len(self.battle.player_b.team)
                self.battle.player_b.team.append(sprite)
            self.opp_slot_by_name[clean_name] = slot
            self.seen_opp_sprites.add(slot)
            self.seen_opp_skills.setdefault(slot, set())

        if set_active:
            if self.battle.player_b.active_index != slot or self.battle.player_b.team[slot].entry_turn <= 0:
                self.battle.player_b.team[slot].entry_turn = self.battle.turn
            self.battle.player_b.active_index = slot
        if skills:
            warnings.extend(self.add_opp_skills(slot, skills))
        return slot, warnings

    def add_opp_skills(self, sprite_slot: int, skill_names: list[str]) -> list[str]:
        """为指定敌方槽位追加已亮技能（同时写入 `seen_opp_skills` 和 `sprite.skills`）。"""
        warnings: list[str] = []
        if not (0 <= sprite_slot < len(self.battle.player_b.team)):
            return [f"敌方精灵槽位越界: {sprite_slot}"]

        sp = self.battle.player_b.team[sprite_slot]
        seen = self.seen_opp_skills.setdefault(sprite_slot, set())
        existing_names = {bs.name for bs in sp.skills}

        for raw in skill_names:
            sk_name = str(raw).strip()
            if not sk_name or sk_name == "聚能":
                continue
            skill_obj = self.factory.get_skill_by_name(sk_name)
            if skill_obj is None:
                warnings.append(f"未知技能: {sk_name!r}（已忽略）")
                continue
            seen.add(sk_name)
            if sk_name not in existing_names:
                sp.skills.append(BattleSkill(base=skill_obj))
                existing_names.add(sk_name)
        return warnings

    def set_own_skills(self, sprite_index: int, skill_names: list[str | None]) -> list[str]:
        """动态覆写我方指定精灵的技能列表（支持按 0-3 槽位稀疏补全，漏识槽位保留原技能不前移）。"""
        warnings: list[str] = []
        team = self.battle.player_a.team
        if not (0 <= sprite_index < len(team)):
            return [f"我方精灵槽位越界: {sprite_index}"]

        sp = team[sprite_index]
        confirmed = self._confirmed_own_skill_slots.setdefault(sprite_index, set())
        has_sparse_gap = any(raw is None or not str(raw).strip() for raw in skill_names)
        if has_sparse_gap:
            slots: list[BattleSkill | None] = list(sp.skills[:4])
            while len(slots) < min(4, len(skill_names)):
                slots.append(None)
            updated_any = False
            for idx, raw in enumerate(skill_names[:4]):
                sk_name = str(raw).strip() if raw is not None else ""
                if not sk_name:
                    continue
                skill_obj = self.factory.get_skill_by_name(sk_name)
                if skill_obj is None:
                    warnings.append(f"未知我方技能: {sk_name!r}（已忽略）")
                    continue
                bs = BattleSkill(base=skill_obj)
                bs.load_permanent_mods(sp._modifiers)
                bs.sealed = False
                # 若其他未确认占位槽位已存在同名技能，先清空避免出现“同名(sealed)+同名”重复
                for j, other in enumerate(slots):
                    if j != idx and j not in confirmed and other is not None and other.name == bs.name:
                        slots[j] = None
                slots[idx] = bs
                confirmed.add(idx)
                updated_any = True
            if updated_any:
                # 尽量填满被保留为 None 的空位（若原技能列表更短，防止出现 None 元素）
                # 未经 OCR/预设确认的默认配招占位槽位标为 sealed=True，避免槽位前移同时绝不推荐不存在的技能
                existing_names = {s.name for s in slots if s is not None}
                if any(s is None for s in slots):
                    for fallback_bs in sp.skills:
                        if fallback_bs.name in existing_names:
                            continue
                        for j in range(len(slots)):
                            if slots[j] is None:
                                slots[j] = fallback_bs
                                existing_names.add(fallback_bs.name)
                                break
                for j, sk_item in enumerate(slots):
                    if sk_item is not None and j not in confirmed:
                        sk_item.sealed = True
                sp.skills = [s for s in slots if s is not None]
            else:
                warnings.append("own.skills 中未匹配到任何有效技能，保留原技能列表")
            return warnings

        built: list[BattleSkill] = []
        for raw in skill_names:
            sk_name = str(raw).strip() if raw is not None else ""
            if not sk_name:
                continue
            skill_obj = self.factory.get_skill_by_name(sk_name)
            if skill_obj is None:
                warnings.append(f"未知我方技能: {sk_name!r}（已忽略）")
                continue
            bs = BattleSkill(base=skill_obj)
            bs.load_permanent_mods(sp._modifiers)
            bs.sealed = False
            built.append(bs)

        if built:
            sp.skills = built
            self._confirmed_own_skill_slots[sprite_index] = set(range(len(built)))
        else:
            warnings.append("own.skills 中未匹配到任何有效技能，保留原技能列表")
        return warnings

    @staticmethod
    def _strip_leader_tag(name: str) -> str:
        t = name.strip()
        for suf in ("（首领形态）", "(首领形态)", "（首领）", "(首领)"):
            if t.endswith(suf):
                return t[: -len(suf)].strip()
        return t

    def _find_leader_species_for(self, sprite: Sprite, target_name: str):
        """检查 target_name 是否对应 sprite 的某个首领形态，命中则返回目标 SpeciesData。"""
        target_base = self._strip_leader_tag(target_name)
        db = self.factory.sprite_db
        candidates = list(db.leader_form_candidates(sprite.species.number, sprite.species.appearance))
        if not candidates:
            entries = [s for s in (db._read_one(p) for p in db._by_number.get(sprite.species.number, [])) if s]
            candidates = [s for s in entries if s.is_leader_stage()]
        for cand in candidates:
            if cand.name == target_base or cand.name == target_name.strip():
                return cand
        return None

    def evolve_own_sprite_to_leader(
        self,
        target_name: str,
        *,
        sprite_index: int | None = None,
    ) -> list[str]:
        """将我方对应精灵同步为指定首领形态（优先走引擎进化之力，必要时直接形态变换）。"""
        warnings: list[str] = []
        player_a = self.battle.player_a
        target_base = self._strip_leader_tag(target_name)

        # 若队伍中已有该首领形态则直接跳过，同时确保进化之力已标为耗尽（全场限 1 次）
        for sp in player_a.team:
            if sp.species.name == target_base and sp.species.is_leader_stage():
                if player_a.item is not None and player_a.item.name == "进化之力" and not player_a.item.is_exhausted:
                    player_a.item.use(self.battle.turn)
                return warnings

        search_order: list[int] = []
        if sprite_index is not None and 0 <= int(sprite_index) < len(player_a.team):
            search_order.append(int(sprite_index))
        if player_a.active_index not in search_order:
            search_order.append(player_a.active_index)
        for i in range(len(player_a.team)):
            if i not in search_order:
                search_order.append(i)

        matched_idx: int | None = None
        boss_species = None
        for idx in search_order:
            sp = player_a.team[idx]
            cand = self._find_leader_species_for(sp, target_name)
            if cand is not None:
                matched_idx = idx
                boss_species = cand
                break

        if matched_idx is None or boss_species is None:
            warnings.append(f"无法将我方精灵首领化为 {target_name!r}：未在队伍中找到对应基础形态")
            return warnings

        sp = player_a.team[matched_idx]
        # 若正好是当前在场宠且引擎允许正常使用进化之力，优先走原生 _resolve_item
        if (
            matched_idx == player_a.active_index
            and player_a.item is not None
            and player_a.item.name == "进化之力"
            and player_a.item.can_use(self.battle.turn)
            and self.battle.item_usable("A")
        ):
            variants = self.battle.item_variants("A")
            v_idx = next((i for i, c in enumerate(variants) if c.name == boss_species.name), 0)
            used = self.battle._resolve_item("A", variant=v_idx)
            if used:
                return warnings

        # 否则直接应用与引擎一致的首领形态数值/特性变换（兼容未显式配置首领血脉的队伍 JSON）
        from backend.common.formulas import StatsCalc

        calc = StatsCalc()
        result = calc.compute(boss_species, nature=sp.nature, iv=sp.iv)
        hp_ratio = sp.current_hp / max(1, sp.max_hp)
        sp.species = boss_species
        self.battle._invalidate_ctx_team_cache()
        sp.initial_stats = dict(result.final_stats)
        sp._invalidate_stat_cache()
        sp.max_hp = result.final_stats["hp"]
        sp.current_hp = max(1, round(result.final_stats["hp"] * hp_ratio))
        sp.bloodline_skills = dict(boss_species.bloodline_skills)
        sp.first_action = True
        sp._reset_moe_state()
        sp.remove_effect("萌化", "abnormal")
        self.battle._vm_engine.trait_loader.load_for_sprite(sp)
        if player_a.item is not None and player_a.item.name == "进化之力" and not player_a.item.is_exhausted:
            player_a.item.use(self.battle.turn)
        return warnings

    def set_own_bloodline(
        self,
        sprite_index: int | None = None,
        *,
        bloodline: str | None = None,
        allow_leader: bool | None = None,
    ) -> list[str]:
        """局内即时覆写我方指定精灵（默认当前在场宠）的血脉 / 首领进化资格。"""
        from backend.ai.service.user_team_store import NON_LEADER_MARKER, normalize_bloodline_name

        warnings: list[str] = []
        team = self.battle.player_a.team
        idx = self.battle.player_a.active_index if sprite_index is None else int(sprite_index)
        if not (0 <= idx < len(team)):
            warnings.append(f"我方精灵索引越界: {idx}")
            return warnings

        sp = team[idx]
        if sp.species.is_leader_stage():
            warnings.append(f"{sp.name} 已处于首领形态，无法再修改首领血脉资格")
            return warnings

        native_bl = sp.species.elements[0] if getattr(sp.species, "elements", None) else ""

        if allow_leader is False:
            if sp.bloodline == "首领":
                sp.bloodline = native_bl
        elif allow_leader is True:
            cands = list(self.factory.sprite_db.leader_form_candidates(sp.species.number, sp.species.appearance))
            if not cands:
                warnings.append(f"{sp.name} 没有对应的首领形态，无法启用首领血脉")
                return warnings
            sp.bloodline = "首领"
        elif bloodline is not None:
            nb = normalize_bloodline_name(bloodline)
            if nb == NON_LEADER_MARKER:
                if sp.bloodline == "首领":
                    sp.bloodline = native_bl
            elif nb:
                sp.bloodline = nb
            else:
                warnings.append(f"无法识别的血脉值: {bloodline!r}")
                return warnings

        self.battle._invalidate_ctx_team_cache()
        return warnings

    def _resolve_own_index(self, *, index: int | None = None, name: str | None = None) -> int | None:
        team = self.battle.player_a.team
        if index is not None and 0 <= int(index) < len(team):
            return int(index)
        if name:
            target = name.strip()
            target_base = self._strip_leader_tag(target)
            for i, sp in enumerate(team):
                if sp.name == target or sp.species.name == target_base:
                    return i
            # 若传入的是尚未变身的首领形态名（如 恶魔狼王（首领形态）），按同编号首领候选反查基础形态
            for i, sp in enumerate(team):
                if self._find_leader_species_for(sp, target) is not None:
                    return i
            # 局内退化/变形（如 化蝶34 -> 爬爬33 / 毛毛32）：按同图鉴编号或同特性+相邻进化链编号映射回对应槽位
            cand_sp = self.factory.sprite_db.get(target_base)
            if cand_sp is not None and getattr(cand_sp, "number", None):
                cand_num = str(cand_sp.number).strip()
                cand_aid = getattr(cand_sp, "ability_id", 0) or 0
                for i, sp in enumerate(team):
                    sp_num = str(getattr(sp.species, "number", "") or "").strip()
                    if sp_num and sp_num == cand_num:
                        return i
                    if (
                        cand_aid
                        and cand_aid == (getattr(sp.species, "ability_id", 0) or 0)
                        and cand_num.isdigit()
                        and sp_num.isdigit()
                        and abs(int(cand_num) - int(sp_num)) <= 2
                    ):
                        return i
        return None

    def mark_opp_item_used(self, item_name: str) -> None:
        """记录敌方道具消耗（进化之力全场 1 次；愿力全场 2 次且间隔 >=4 回合，自动防重计）。"""
        pb = self.battle.player_b
        if item_name == "进化之力":
            if pb.item is None or pb.item.name != "进化之力":
                pb.item = Item.leader()
            if not pb.item.is_exhausted:
                pb.item.use(self.battle.turn)
        elif item_name == "愿力":
            if pb.item is None:
                pb.item = Item.wish()
            if pb.item.name == "愿力" and pb.item.can_use(self.battle.turn):
                pb.item.use(self.battle.turn)
        elif item_name == "光合治愈":
            if pb.item is None or pb.item.name != "光合治愈":
                pb.item = Item.photosynthesis()
            if not pb.item.is_exhausted:
                pb.item.use(self.battle.turn)

    def sync(
        self,
        *,
        turn: int | None = None,
        advance_turn: bool = False,
        # 我方覆写
        own_active_index: int | None = None,
        own_active_name: str | None = None,
        own_evolved_to: str | None = None,
        own_leader_evolved: bool = False,
        own_hp: int | None = None,
        own_max_hp: int | None = None,
        own_hp_pct: float | None = None,
        own_energy: int | None = None,
        own_lives: int | None = None,
        own_skills: list[str] | None = None,
        own_item_used: str | None = None,
        own_abnormals: dict[str, int] | None = None,
        own_marks: dict[str, int] | None = None,
        own_statuses: dict[str, int] | None = None,
        own_traits: dict[str, int] | None = None,
        own_bench_updates: list[dict[str, Any]] | None = None,
        # 敌方覆写
        opp_active_name: str | None = None,
        opp_active_form: str = "",
        opp_active_bloodline: str | None = None,
        opp_leader_evolved: bool = False,
        opp_item_used: str | None = None,
        opp_hp: int | None = None,
        opp_hp_pct: float | None = None,
        opp_energy: int | None = None,
        opp_lives: int | None = None,
        opp_revealed_skills: list[str] | None = None,
        opp_revealed_skills_by_sprite: dict[str, list[str]] | None = None,
        opp_fainted_names: list[str] | None = None,
        opp_alive_count: int | None = None,
        opp_abnormals: dict[str, int] | None = None,
        opp_marks: dict[str, int] | None = None,
        opp_statuses: dict[str, int] | None = None,
        opp_traits: dict[str, int] | None = None,
        replace_abnormals: bool = False,
        # 战场全局覆写
        weather: str | None = None,
        weather_turns: int | None = None,
    ) -> list[str]:
        """将真实游戏画面/战报观测直接覆写到影子对局，返回非致命告警列表。"""
        warnings: list[str] = []

        if turn is not None:
            self.battle.turn = max(1, int(turn))
        elif advance_turn:
            self.battle.turn += 1

        # ── 1. 我方状态覆写 ──
        prev_own_idx = self.battle.player_a.active_index
        own_switched = False
        if own_active_index is not None or own_active_name is not None:
            resolved = self._resolve_own_index(index=own_active_index, name=own_active_name)
            if resolved is not None:
                if resolved != prev_own_idx:
                    prev_sp = (
                        self.battle.player_a.team[prev_own_idx]
                        if 0 <= prev_own_idx < len(self.battle.player_a.team)
                        else None
                    )
                    self.battle.player_a.active_index = resolved
                    own_switched = True
                    self.battle.player_a.active.entry_turn = self.battle.turn
                    if prev_sp is not None and not prev_sp.is_fainted:
                        self.battle.player_a.last_switched_out_index = prev_own_idx
                        self.battle.player_a.consec_voluntary_switches += 1
                    else:
                        self.battle.player_a.last_switched_out_index = -1
                        self.battle.player_a.consec_voluntary_switches = 0
            else:
                warnings.append(
                    f"未找到我方精灵: index={own_active_index!r}, name={own_active_name!r}"
                )
        if advance_turn and not own_switched:
            self.battle.player_a.last_switched_out_index = -1
            self.battle.player_a.consec_voluntary_switches = 0

        # 首领化同步（显式 own_evolved_to、在场名已变为首领形态、或状态机确认已首领化时自动触发）
        leader_target = own_evolved_to
        if not leader_target and own_active_name:
            cur_sp = self.battle.player_a.active
            if (
                not cur_sp.species.is_leader_stage()
                and self._find_leader_species_for(cur_sp, own_active_name) is not None
            ):
                leader_target = own_active_name
        if not leader_target and own_leader_evolved and not any(
            sp.species.is_leader_stage() for sp in self.battle.player_a.team
        ):
            cur_sp = self.battle.player_a.active
            cands = list(self.factory.sprite_db.leader_form_candidates(cur_sp.species.number, cur_sp.species.appearance))
            if cands:
                leader_target = cands[0].name
        if leader_target:
            warnings.extend(
                self.evolve_own_sprite_to_leader(
                    leader_target,
                    sprite_index=self.battle.player_a.active_index,
                )
            )
        # 兜底不变量：只要我方队伍中已有任意首领形态或已确认首领化，进化之力全场 1 次必已消耗
        if (
            self.battle.player_a.item is not None
            and self.battle.player_a.item.name == "进化之力"
            and not self.battle.player_a.item.is_exhausted
            and (own_leader_evolved or any(sp.species.is_leader_stage() for sp in self.battle.player_a.team))
        ):
            self.battle.player_a.item.use(self.battle.turn)
        if (
            own_item_used == "愿力"
            and self.battle.player_a.item is not None
            and self.battle.player_a.item.name == "愿力"
            and self.battle.player_a.item.can_use(self.battle.turn)
        ):
            self.battle.player_a.item.use(self.battle.turn)

        own_active = self.battle.player_a.active
        if own_skills is not None:
            warnings.extend(self.set_own_skills(self.battle.player_a.active_index, own_skills))
        _apply_hp_override(own_active, hp=own_hp, max_hp=own_max_hp, hp_pct=own_hp_pct)
        _apply_energy_override(own_active, own_energy)
        warnings.extend(_apply_abnormals_override(own_active, own_abnormals, replace=replace_abnormals))
        warnings.extend(_apply_marks_override(self.battle.globals, "A", own_marks, replace=replace_abnormals))
        _apply_statuses_override(own_active, own_statuses, replace=replace_abnormals)
        _apply_traits_override(self._own_hud_traits, self.battle.player_a.active_index, own_traits, replace=replace_abnormals)

        if own_bench_updates:
            for upd in own_bench_updates:
                idx = self._resolve_own_index(
                    index=upd.get("index"),
                    name=upd.get("name"),
                )
                if idx is None:
                    warnings.append(f"未找到我方板凳精灵更新目标: {upd}")
                    continue
                sp = self.battle.player_a.team[idx]
                if upd.get("is_fainted") is True:
                    # 保护：若该精灵正处于在场且主 HUD 实测血量 > 0，绝不误标阵亡
                    if idx == self.battle.player_a.active_index and own_hp is not None and own_hp > 0:
                        continue
                    if upd.get("max_hp") is not None:
                        _apply_hp_override(sp, max_hp=upd.get("max_hp"))
                    sp.current_hp = 0
                else:
                    _apply_hp_override(
                        sp,
                        hp=upd.get("hp"),
                        max_hp=upd.get("max_hp"),
                        hp_pct=upd.get("hp_pct"),
                    )
                _apply_energy_override(sp, upd.get("energy"))

        # ── 2. 敌方状态覆写 ──
        if opp_active_name:
            _, w = self.reveal_opp_sprite(
                opp_active_name,
                form=opp_active_form,
                bloodline=opp_active_bloodline,
                skills=opp_revealed_skills,
                set_active=True,
            )
            warnings.extend(w)
        elif opp_revealed_skills:
            if self.battle.player_b.active_index in self.seen_opp_sprites:
                warnings.extend(
                    self.add_opp_skills(self.battle.player_b.active_index, opp_revealed_skills)
                )
            else:
                warnings.append("尚未指定敌方场上精灵，无法绑定 opp_revealed_skills")

        if opp_revealed_skills_by_sprite:
            for sp_name, sk_list in opp_revealed_skills_by_sprite.items():
                slot, w = self.reveal_opp_sprite(sp_name, skills=sk_list, set_active=False)
                warnings.extend(w)
                _ = slot

        if self.battle.player_b.active_index in self.seen_opp_sprites:
            opp_active = self.battle.player_b.active
            _apply_hp_override(opp_active, hp=opp_hp, hp_pct=opp_hp_pct)
            _apply_energy_override(opp_active, opp_energy)
            warnings.extend(_apply_abnormals_override(opp_active, opp_abnormals, replace=replace_abnormals))
            _apply_statuses_override(opp_active, opp_statuses, replace=replace_abnormals)
            _apply_traits_override(self._opp_hud_traits, self.battle.player_b.active_index, opp_traits, replace=replace_abnormals)
        elif any(v is not None for v in (opp_hp, opp_hp_pct, opp_energy, opp_abnormals, opp_statuses, opp_traits)):
            warnings.append("敌方首发精灵尚未登记（opp.active_name），已暂缓覆写敌方血量/能量")
        warnings.extend(_apply_marks_override(self.battle.globals, "B", opp_marks, replace=replace_abnormals))

        # 敌方道具消耗同步（首领形态自动锁定进化之力已耗尽；愿力走冷却与次数上限防重计）
        opp_has_leader = opp_leader_evolved or any(
            self.battle.player_b.team[slot].species.is_leader_stage()
            for slot in self.seen_opp_sprites
            if 0 <= slot < len(self.battle.player_b.team)
        )
        if opp_has_leader:
            self.mark_opp_item_used("进化之力")
        if opp_item_used:
            self.mark_opp_item_used(opp_item_used)

        if opp_fainted_names:
            for sp_name in opp_fainted_names:
                slot, w = self.reveal_opp_sprite(sp_name, set_active=False)
                warnings.extend(w)
                self.battle.player_b.team[slot].current_hp = 0

        if opp_alive_count is not None:
            target_alive = max(0, min(len(self.battle.player_b.team), int(opp_alive_count)))
            alive_indices = [
                i for i, sp in enumerate(self.battle.player_b.team) if not sp.is_fainted
            ]
            if len(alive_indices) > target_alive:
                # 优先将未出场占位槽位标为阵亡，绝不误杀当前在场精灵
                excess = len(alive_indices) - target_alive
                for i in reversed(self._opp_unseen_slots):
                    if excess <= 0:
                        break
                    if i != self.battle.player_b.active_index and not self.battle.player_b.team[i].is_fainted:
                        self.battle.player_b.team[i].current_hp = 0
                        excess -= 1
            elif len(alive_indices) < target_alive:
                # 允许撤销对未出场占位槽位的误标阵亡（绝不复活已见且阵亡的敌方真实精灵）
                deficit = target_alive - len(alive_indices)
                for i in self._opp_unseen_slots:
                    if deficit <= 0:
                        break
                    sp = self.battle.player_b.team[i]
                    if sp.is_fainted:
                        sp.current_hp = int(sp.max_hp)
                        deficit -= 1

        # ── 2.5 同步双方魔力值（lives） ──
        if own_lives is not None:
            self.battle.player_a.lives = max(0, min(DEFAULT_LIVES, int(own_lives)))
        else:
            own_fainted = sum(1 for sp in self.battle.player_a.team if sp.is_fainted)
            self.battle.player_a.lives = max(0, DEFAULT_LIVES - own_fainted)

        if opp_lives is not None:
            self.battle.player_b.lives = max(0, min(DEFAULT_LIVES, int(opp_lives)))
        else:
            opp_fainted = sum(1 for sp in self.battle.player_b.team if sp.is_fainted)
            self.battle.player_b.lives = max(0, DEFAULT_LIVES - opp_fainted)

        # ── 3. 战场全局天气覆写 ──
        if weather is not None:
            norm_w = normalize_weather(weather)
            self.battle.globals.weather = norm_w
            if not norm_w:
                self.battle.globals.weather_turns = 0
            elif weather_turns is not None:
                self.battle.globals.weather_turns = max(0, int(weather_turns))
            elif self.battle.globals.weather_turns <= 0:
                self.battle.globals.weather_turns = WEATHER_DURATION
        elif weather_turns is not None:
            self.battle.globals.weather_turns = max(0, int(weather_turns))

        return warnings

    def simulate_turn(
        self,
        *,
        own_action_index: int | None = None,
        own_kind: str | None = None,
        own_skill_name: str | None = None,
        own_switch_index: int | None = None,
        own_replacement_index: int | None = None,
        own_branch: int | None = None,
        own_variant: int | None = None,
        opp_active_name: str | None = None,
        opp_kind: str = "gather",
        opp_skill_name: str | None = None,
        opp_switch_name: str | None = None,
        opp_branch: int | None = None,
    ) -> tuple[list[str], list[str]]:
        """使用真实对战引擎推演上一回合行动，直接同步到当前回合初始状态（含撤销快照）。"""
        self._undo_stack.append({
            "battle": deepcopy(self.battle),
            "seen_opp_sprites": set(self.seen_opp_sprites),
            "seen_opp_skills": {k: set(v) for k, v in self.seen_opp_skills.items()},
            "opp_slot_by_name": dict(self.opp_slot_by_name),
            "_opp_unseen_slots": list(self._opp_unseen_slots),
            "turn_history": deepcopy(self.turn_history),
            "_last_step_diff": deepcopy(self._last_step_diff),
        })
        if len(self._undo_stack) > 3:
            self._undo_stack.pop(0)

        warnings: list[str] = []
        player_a = self.battle.player_a
        player_b = self.battle.player_b

        # 记录推演前的双方在场状态，用于生成清晰的“上一回合 → 当前回合”变化摘要
        pre_own = player_a.active
        pre_own_hp = int(pre_own.current_hp)
        pre_own_max_hp = max(1, int(pre_own.max_hp))
        pre_own_energy = int(pre_own.energy)
        pre_own_name = pre_own.name
        pre_opp_seen = player_b.active_index in self.seen_opp_sprites
        pre_opp = player_b.active
        pre_opp_name = pre_opp.name if pre_opp_seen else None
        pre_opp_hp_pct = round(100.0 * pre_opp.current_hp / max(1, pre_opp.max_hp), 1) if pre_opp_seen else None
        pre_opp_energy = int(pre_opp.energy) if pre_opp_seen else None
        pre_weather = self.battle.globals.weather or ""

        # 若 HUD 已选敌方精灵但尚未提前按 F5 同步，先登记到当前槽位
        if opp_active_name:
            clean_opp = opp_active_name.strip()
            cur_revealed = (
                player_b.active.name
                if player_b.active_index in self.seen_opp_sprites
                else None
            )
            if clean_opp and clean_opp != cur_revealed:
                _, w = self.reveal_opp_sprite(clean_opp, set_active=True)
                warnings.extend(w)

        # ── 1. 解析我方动作 ──
        action_a: Action | None = None
        if own_action_index is not None:
            action_a = action_index_to_action(player_a, int(own_action_index))
            if action_a is None:
                warnings.append(f"我方动作索引 {own_action_index} 无法解析，已回退为聚能")
        elif own_kind == "skill" and own_skill_name:
            target = own_skill_name.strip()
            for idx, bs in enumerate(player_a.active.skills):
                if bs.name == target:
                    action_a = Action(kind="skill", skill_index=idx, branch=own_branch)
                    break
            if action_a is None:
                warnings.append(f"我方当前在场精灵未找到技能 {target!r}，已回退为聚能")
        elif own_kind == "switch" and own_switch_index is not None:
            idx = int(own_switch_index)
            if 0 <= idx < len(player_a.team) and idx != player_a.active_index and not player_a.team[idx].is_fainted:
                action_a = Action(kind="switch", switch_index=idx)
            else:
                warnings.append(f"我方换宠目标槽位 {idx} 不可用，已回退为聚能")
        elif own_kind == "item":
            action_a = Action(kind="item", variant=own_variant)
        elif own_kind == "gather":
            action_a = Action(kind="gather", branch=own_branch)

        if action_a is None:
            action_a = Action(kind="gather")

        # ── 2. 解析敌方动作 ──
        action_b: Action | None = None
        opp_mode = (opp_kind or "gather").strip().lower()
        if opp_mode == "skill" and opp_skill_name:
            if player_b.active_index in self.seen_opp_sprites:
                sk_name = opp_skill_name.strip()
                warnings.extend(self.add_opp_skills(player_b.active_index, [sk_name]))
                for idx, bs in enumerate(player_b.active.skills):
                    if bs.name == sk_name:
                        action_b = Action(kind="skill", skill_index=idx, branch=opp_branch)
                        break
                if action_b is None:
                    warnings.append(f"敌方技能 {sk_name!r} 未匹配，已回退为聚能")
            else:
                warnings.append("敌方场上精灵尚未登记，敌方动作已回退为聚能")
        elif opp_mode == "switch" and opp_switch_name:
            slot, w = self.reveal_opp_sprite(opp_switch_name.strip(), set_active=False)
            warnings.extend(w)
            if slot != player_b.active_index and not player_b.team[slot].is_fainted:
                action_b = Action(kind="switch", switch_index=slot)
            else:
                warnings.append(f"敌方换宠目标 {opp_switch_name!r} 不可切换，已回退为聚能")
        elif opp_mode == "auto":
            if player_b.active_index in self.seen_opp_sprites and player_b.active.skills:
                cand_b = RuleAgent("B", player_b).choose_action(self.battle)
                # 严禁 RuleAgent 切换到未出场占位精灵（否则会把占位物种如“一窝蜂”换上场）
                if cand_b.kind == "switch" and cand_b.switch_index not in self.seen_opp_sprites:
                    fallback_idx = next(
                        (
                            i
                            for i, bs in enumerate(player_b.active.skills)
                            if getattr(bs, "energy_cost", 0) <= player_b.active.energy
                        ),
                        None,
                    )
                    action_b = (
                        Action(kind="skill", skill_index=fallback_idx)
                        if fallback_idx is not None
                        else Action(kind="gather")
                    )
                else:
                    action_b = cand_b
            else:
                action_b = Action(kind="gather")

        if action_b is None:
            action_b = Action(kind="gather")

        # ── 3. 构造影子替换代理并执行一回合真实引擎结算 ──
        shadow_self = self

        class _ShadowStepAgent:
            def __init__(self, team: str) -> None:
                self.team = team

            def choose_lead(self, battle: Battle) -> int:
                return 0

            def choose_action(self, battle: Battle) -> Action:
                return Action(kind="gather")

            def choose_replacement(self, battle: Battle) -> int:
                player = battle.player_a if self.team == "A" else battle.player_b
                if self.team == "A":
                    if (
                        own_replacement_index is not None
                        and 0 <= own_replacement_index < len(player.team)
                        and own_replacement_index != player.active_index
                        and not player.team[own_replacement_index].is_fainted
                    ):
                        return own_replacement_index
                    for i, sp in enumerate(player.team):
                        if i != player.active_index and not sp.is_fainted:
                            warnings.append(
                                f"模拟中我方在场精灵阵亡，已暂切至 {sp.name}（若实机换了其他宠请点击对应槽位校正）"
                            )
                            return i
                    return player.active_index
                # 敌方阵亡：优先选已见且存活的后排；否则保留占位并提醒用户同步敌方新上场精灵
                for slot in sorted(shadow_self.seen_opp_sprites):
                    if slot != player.active_index and not player.team[slot].is_fainted:
                        warnings.append(
                            f"模拟中敌方在场精灵阵亡，已暂切至已见精灵 {player.team[slot].name}（实机若换新宠请按 F8 或手选校正）"
                        )
                        return slot
                for i, sp in enumerate(player.team):
                    if i != player.active_index and not sp.is_fainted:
                        warnings.append("模拟中敌方在场精灵阵亡，请在实机换宠后按 F8 或手动选择敌方新上场精灵")
                        return i
                return player.active_index

            def on_game_end(self, winner: str) -> None:
                return None

        # execute_turn 内部会先自增 self.battle.turn：先减 1 让本回合以 prev_turn 结算，
        # 结算结束后再推进至 prev_turn + 1（下一回合初态），保证首回合与入场回合判定准确。
        prev_turn = max(1, int(self.battle.turn))
        self.battle.turn = prev_turn - 1
        self.battle.winner = None
        record = self.battle.execute_turn(
            _ShadowStepAgent("A"),
            _ShadowStepAgent("B"),
            fixed_action_a=action_a,
            fixed_action_b=action_b,
        )
        self.battle.turn = prev_turn + 1
        if self.battle.winner is not None:
            warnings.append(f"引擎推演判定胜负已分（winner={self.battle.winner}），如实机仍在进行请手动校正血量/存活数")
            self.battle.winner = None

        raw_events = record.to_frontend_events() if hasattr(record, "to_frontend_events") else []
        # 若占位物种从未真实出场，清洗推演日志里的占位物种名，避免“一窝蜂”幽灵文本泄露
        if self._placeholder_name and self._placeholder_name not in self.opp_slot_by_name:
            events = [str(ev).replace(self._placeholder_name, "未知后排精灵") for ev in raw_events]
        else:
            events = [str(ev) for ev in raw_events]

        post_own = self.battle.player_a.active
        post_own_eff = post_own.get_effects_snapshot()
        post_opp_seen = self.battle.player_b.active_index in self.seen_opp_sprites
        post_opp = self.battle.player_b.active
        post_opp_eff = post_opp.get_effects_snapshot() if post_opp_seen else {}
        self._last_step_diff = {
            "turn": self.battle.turn,
            "own": {
                "name": post_own.name,
                "prev_name": pre_own_name,
                "hp_before": pre_own_hp,
                "hp_after": int(post_own.current_hp),
                "max_hp": max(1, int(post_own.max_hp)),
                "energy_before": pre_own_energy,
                "energy_after": int(post_own.energy),
                "stages": {k: int(v) for k, v in (post_own_eff.get("stages") or {}).items() if int(v) != 0},
                "abnormals": dict(post_own_eff.get("abnormals") or {}),
            },
            "opp": {
                "name": post_opp.name if post_opp_seen else None,
                "prev_name": pre_opp_name,
                "hp_pct_before": pre_opp_hp_pct,
                "hp_pct_after": (
                    round(100.0 * post_opp.current_hp / max(1, post_opp.max_hp), 1)
                    if post_opp_seen
                    else None
                ),
                "energy_before": pre_opp_energy,
                "energy_after": int(post_opp.energy) if post_opp_seen else None,
                "stages": {k: int(v) for k, v in (post_opp_eff.get("stages") or {}).items() if int(v) != 0},
                "abnormals": dict(post_opp_eff.get("abnormals") or {}),
            },
            "weather_before": pre_weather,
            "weather_after": self.battle.globals.weather or "",
            "weather_turns": int(self.battle.globals.weather_turns),
        }
        _ = pre_own_max_hp
        return events, warnings

    def undo_last_step(self) -> bool:
        """回退最近一次引擎推演，恢复到推演前的完整影子对局状态。"""
        if not self._undo_stack:
            return False
        snap = self._undo_stack.pop()
        self.battle = snap["battle"]
        self.seen_opp_sprites = snap["seen_opp_sprites"]
        self.seen_opp_skills = snap["seen_opp_skills"]
        self.opp_slot_by_name = snap["opp_slot_by_name"]
        self._opp_unseen_slots = snap["_opp_unseen_slots"]
        self.turn_history = snap["turn_history"]
        self._last_step_diff = snap.get("_last_step_diff")
        return True

    def _encoder_seen_mappings(self) -> tuple[set[int], dict[int, set[str]]]:
        """将内部槽位索引映射转换为 encode_spire_state 所需的 id(sprite) 键集合。"""
        opp_team = self.battle.player_b.team
        seen_sprite_ids: set[int] = set()
        for slot in self.seen_opp_sprites:
            if 0 <= slot < len(opp_team):
                seen_sprite_ids.add(id(opp_team[slot]))
        seen_skill_by_id: dict[int, set[str]] = {}
        for slot, sks in self.seen_opp_skills.items():
            if 0 <= slot < len(opp_team) and sks:
                seen_skill_by_id[id(opp_team[slot])] = set(sks)
        return seen_sprite_ids, seen_skill_by_id

    def advise(
        self,
        advisor: SpireAdvisor,
        *,
        top_k: int = 3,
        record_history: bool = True,
    ) -> SpireAdvice:
        """基于当前影子对局执行 SpireBattleNet 雾战推理。"""
        seen_sprite_ids, seen_skill_by_id = self._encoder_seen_mappings()
        advice = advisor.advise(
            self.battle,
            perspective="A",
            fog_of_war=True,
            seen_opp_sprites=seen_sprite_ids,
            seen_opp_skills=seen_skill_by_id,
            top_k=top_k,
        )
        if not self.seen_opp_sprites:
            advice.notes.append("对方场上精灵尚未登记，建议传入 opp.active_name 以获得准确建议")

        # 预演“点完道具后的同回合下一步动作”：实机中进化之力/愿力需先选道具再选技能/换宠/聚能才播放动画
        best_item = next(
            (a for a in advice.top_actions if a.kind in ("item", "item_variant")),
            None,
        )
        if best_item is not None and advice.top_actions and advice.top_actions[0] is best_item:
            try:
                sim_battle = deepcopy(self.battle)
                pre_skills = deepcopy(sim_battle.player_a.active.skills)
                variant = (
                    best_item.action_index - ITEM_VARIANT_ACTION_BASE
                    if best_item.kind == "item_variant"
                    else None
                )
                used_name = sim_battle._resolve_item("A", variant=variant)
                if used_name:
                    # 实机中进化之力在选完本回合技能后才播放进化动画，
                    # 入场特性（如夺目 gain_skills）新增的临时技能本回合技能栏上还不存在
                    if used_name == "进化之力":
                        sim_battle.player_a.active.skills = pre_skills
                    sim_opp_team = sim_battle.player_b.team
                    sim_seen_ids = {
                        id(sim_opp_team[slot])
                        for slot in self.seen_opp_sprites
                        if 0 <= slot < len(sim_opp_team)
                    }
                    sim_seen_skills = {
                        id(sim_opp_team[slot]): set(sks)
                        for slot, sks in self.seen_opp_skills.items()
                        if 0 <= slot < len(sim_opp_team) and sks
                    }
                    follow = advisor.advise(
                        sim_battle,
                        perspective="A",
                        fog_of_war=True,
                        seen_opp_sprites=sim_seen_ids,
                        seen_opp_skills=sim_seen_skills,
                        top_k=top_k,
                    )
                    advice.post_item = {
                        "trigger_label": best_item.label,
                        "trigger_action_index": best_item.action_index,
                        "win_prob": round(float(follow.win_prob), 4),
                        "top_actions": [r.to_dict() for r in follow.top_actions[:top_k]],
                    }
            except Exception:
                pass

        if record_history:
            self.turn_history.append({
                "turn": self.battle.turn,
                "own_active": self.battle.player_a.active.name,
                "own_hp": self.battle.player_a.active.current_hp,
                "own_max_hp": self.battle.player_a.active.max_hp,
                "own_energy": self.battle.player_a.active.energy,
                "opp_active": (
                    self.battle.player_b.active.name
                    if self.battle.player_b.active_index in self.seen_opp_sprites
                    else None
                ),
                "opp_hp_pct": (
                    round(
                        100.0
                        * self.battle.player_b.active.current_hp
                        / max(1, self.battle.player_b.active.max_hp),
                        1,
                    )
                    if self.battle.player_b.active_index in self.seen_opp_sprites
                    else None
                ),
                "opp_energy": (
                    self.battle.player_b.active.energy
                    if self.battle.player_b.active_index in self.seen_opp_sprites
                    else None
                ),
                "advice": advice.to_dict(top_k=top_k),
            })
            if len(self.turn_history) > 40:
                del self.turn_history[:-40]
        return advice

    def snapshot(self) -> dict[str, Any]:
        """返回面向前端/悬浮窗的精简影子对局快照（仅暴露对方已见信息）。"""
        own_team = []
        for i, sp in enumerate(self.battle.player_a.team):
            eff = sp.get_effects_snapshot()
            has_leader_form = bool(
                self.factory.sprite_db.leader_form_candidates(sp.species.number, sp.species.appearance)
            )
            can_leader_evolve = bool(
                has_leader_form
                and sp.bloodline == "首领"
                and not sp.species.is_leader_stage()
            )
            own_team.append({
                "index": i,
                "name": sp.name,
                "current_hp": sp.current_hp,
                "max_hp": sp.max_hp,
                "hp_pct": round(100.0 * sp.current_hp / max(1, sp.max_hp), 1),
                "energy": sp.energy,
                "bloodline": sp.bloodline,
                "has_leader_form": has_leader_form,
                "can_leader_evolve": can_leader_evolve,
                "is_fainted": sp.is_fainted,
                "is_active": i == self.battle.player_a.active_index,
                "skills": [bs.name for bs in sp.skills],
                "abnormals": dict(eff.get("abnormals", {})),
                "hud_traits": dict(self._own_hud_traits.get(i, {})),
                "stages": {k: int(v) for k, v in (eff.get("stages") or {}).items() if int(v) != 0},
                "positive": int(eff.get("positive", 0) or 0),
                "negative": int(eff.get("negative", 0) or 0),
            })

        seen_opp_team = []
        for slot in sorted(self.seen_opp_sprites):
            sp = self.battle.player_b.team[slot]
            eff = sp.get_effects_snapshot()
            seen_opp_team.append({
                "slot": slot,
                "name": sp.name,
                "current_hp": sp.current_hp,
                "max_hp": sp.max_hp,
                "hp_pct": round(100.0 * sp.current_hp / max(1, sp.max_hp), 1),
                "energy": sp.energy,
                "is_fainted": sp.is_fainted,
                "is_active": slot == self.battle.player_b.active_index,
                "revealed_skills": sorted(self.seen_opp_skills.get(slot, set())),
                "abnormals": dict(eff.get("abnormals", {})),
                "hud_traits": dict(self._opp_hud_traits.get(slot, {})),
                "stages": {k: int(v) for k, v in (eff.get("stages") or {}).items() if int(v) != 0},
                "positive": int(eff.get("positive", 0) or 0),
                "negative": int(eff.get("negative", 0) or 0),
            })

        opp_alive_total = sum(1 for sp in self.battle.player_b.team if not sp.is_fainted)
        own_item_obj = self.battle.player_a.item
        opp_active_slot = (
            self.battle.player_b.active_index
            if self.battle.player_b.active_index in self.seen_opp_sprites
            else None
        )
        return {
            "turn": self.battle.turn,
            "weather": self.battle.globals.weather,
            "weather_turns": self.battle.globals.weather_turns,
            "own_lives": self.battle.player_a.lives,
            "opp_lives": self.battle.player_b.lives,
            "own_item": own_item_obj.name if own_item_obj is not None else None,
            "own_item_exhausted": bool(own_item_obj.is_exhausted) if own_item_obj is not None else True,
            "own_active_index": self.battle.player_a.active_index,
            "own_traits": dict(self._own_hud_traits.get(self.battle.player_a.active_index, {})),
            "own_team": own_team,
            "opp_active_slot": opp_active_slot,
            "opp_traits": dict(self._opp_hud_traits.get(opp_active_slot, {})) if opp_active_slot is not None else {},
            "opp_seen_team": seen_opp_team,
            "opp_unseen_count": len(self._opp_unseen_slots),
            "opp_alive_count": opp_alive_total,
            "history_count": len(self.turn_history),
            "can_undo": bool(self._undo_stack),
            "last_step_diff": self._last_step_diff,
        }


def recommend_lead(
    factory: SimFactory,
    advisor: SpireAdvisor,
    own_team_specs: list[dict[str, Any]],
    *,
    opp_preview_names: list[str] | None = None,
    own_item: str | None = None,
    night: bool = False,
) -> dict[str, Any]:
    """战前首发推荐：使用 SpireBattleNet 价值头对己方 6 宠逐一评估首发胜率。

    - 盲选模式（opp_preview_names 为空）：雾战视角下对每个己方候选首发各评估 1 次；
    - 明牌模式（高段位可见对面阵容）：登记敌方已亮阵容后，对所有敌方可能首发求平均胜率。
    """
    if not own_team_specs:
        return {"mode": "blind", "opp_preview": [], "candidates": []}

    shadow = LiveShadowBattle(
        factory,
        own_team_specs,
        lead_index=0,
        own_item=own_item,
        opp_team_size=6,
        night=night,
    )

    opp_slots: list[int] = []
    clean_opp_names: list[str] = []
    for raw_nm in opp_preview_names or []:
        nm = str(raw_nm).strip()
        if not nm or nm in clean_opp_names:
            continue
        try:
            slot, _ = shadow.reveal_opp_sprite(nm, set_active=False)
            opp_slots.append(slot)
            clean_opp_names.append(nm)
        except Exception:
            continue

    seen_sprite_ids, seen_skill_by_id = shadow._encoder_seen_mappings()
    eval_states: list[dict[str, np.ndarray]] = []
    eval_masks: list[np.ndarray] = []
    eval_owner: list[int] = []

    for i, sp in enumerate(shadow.battle.player_a.team):
        shadow.battle.player_a.active_index = i
        sp.entry_turn = 1
        if opp_slots:
            for opp_slot in opp_slots:
                shadow.battle.player_b.active_index = opp_slot
                shadow.battle.player_b.team[opp_slot].entry_turn = 1
                _, mask = get_valid_actions(shadow.battle.player_a, shadow.battle)
                st = encode_spire_state(
                    shadow.battle,
                    perspective="A",
                    fog_of_war=True,
                    seen_opp_sprites=seen_sprite_ids,
                    seen_opp_skills=seen_skill_by_id,
                )
                eval_states.append(st)
                eval_masks.append(mask)
                eval_owner.append(i)
        else:
            _, mask = get_valid_actions(shadow.battle.player_a, shadow.battle)
            st = encode_spire_state(
                shadow.battle,
                perspective="A",
                fog_of_war=True,
                seen_opp_sprites=set(),
                seen_opp_skills={},
            )
            eval_states.append(st)
            eval_masks.append(mask)
            eval_owner.append(i)

    evaluator = getattr(advisor, "_evaluator", None)
    if evaluator is not None and hasattr(evaluator, "evaluate_batch") and eval_states:
        values, _ = evaluator.evaluate_batch(eval_states, eval_masks)
        win_probs = [float(np.clip((float(v) + 1.0) / 2.0, 0.0, 1.0)) for v in values]
    else:
        win_probs = []
        for st, mask in zip(eval_states, eval_masks):
            v, _ = evaluator.evaluate(st, mask)
            win_probs.append(float(np.clip((float(v) + 1.0) / 2.0, 0.0, 1.0)))

    buckets: dict[int, list[float]] = {i: [] for i in range(len(shadow.battle.player_a.team))}
    for owner_idx, wp in zip(eval_owner, win_probs):
        buckets[owner_idx].append(wp)

    candidates: list[dict[str, Any]] = []
    for i, sp in enumerate(shadow.battle.player_a.team):
        wps = buckets.get(i) or [0.5]
        win_prob = sum(wps) / float(len(wps))
        candidates.append({
            "index": i,
            "name": sp.name,
            "max_hp": int(sp.max_hp),
            "win_prob": round(win_prob, 4),
        })

    candidates.sort(key=lambda c: c["win_prob"], reverse=True)
    return {
        "mode": "open_preview" if opp_slots else "blind",
        "opp_preview": clean_opp_names,
        "candidates": candidates,
    }


__all__ = [
    "ActionRecommendation",
    "DEFAULT_SPIRE_FOG_CHECKPOINT",
    "LiveShadowBattle",
    "SpireAdvice",
    "SpireAdvisor",
    "recommend_lead",
    "resolve_spire_checkpoint",
]
