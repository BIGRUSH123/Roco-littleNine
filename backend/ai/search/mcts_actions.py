"""backend/ai/search/mcts_actions.py — 动作空间定义、合法性掩码与采样辅助。"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from backend.common.constants import (
    GATHER_BRANCH1_ACTION_IDX,
    ITEM_VARIANT_ACTION_BASE,
    ITEM_VARIANT_SLOTS,
    SKILL_BRANCH1_ACTION_BASE,
    SKILL_BRANCH1_SLOTS,
)
from backend.sim.action import Action

if TYPE_CHECKING:
    from backend.sim.player import Player

# 0-9 技能(分支0) + 10-14 换宠 + 15 聚能(分支0) + 16 愿力 + 17-21 首领形态
# + 22-31 技能(分支1) + 32 聚能(分支1)
NUM_ACTIONS = 33
ITEM_ACTION_IDX = 16
_EMPTY_PRIOR = np.zeros(NUM_ACTIONS, dtype=np.float32)
_EMPTY_PRIOR.setflags(write=False)
_SKILL_ACTIONS = tuple(Action(kind="skill", skill_index=i) for i in range(10))
_SKILL_BRANCH1_ACTIONS = tuple(Action(kind="skill", skill_index=i, branch=1) for i in range(SKILL_BRANCH1_SLOTS))
_SWITCH_ACTIONS = tuple(Action(kind="switch", switch_index=i) for i in range(6))
_GATHER_ACTION = Action(kind="gather")
_GATHER_BRANCH1_ACTION = Action(kind="gather", branch=1)
_ITEM_ACTION = Action(kind="item")
_ITEM_VARIANT_ACTIONS = tuple(
    Action(kind="item", variant=i) for i in range(ITEM_VARIANT_SLOTS)
)


def _valid_from_mask(mask: np.ndarray) -> list[int]:
    return np.flatnonzero(mask > 0).tolist()


def _effective_skill_cost(sk, energy_cost_mod: float, energy_cost_mult: float, mark_energy_mod: int) -> int:
    cost = sk.energy_cost
    if energy_cost_mod:
        cost += round(energy_cost_mod)
    if energy_cost_mult:
        cost = round(cost * (1.0 + energy_cost_mult))
    if mark_energy_mod:
        cost -= mark_energy_mod
    return max(0, cost)


def _can_pay_skill_cost(
    player: Player,
    active,
    sk,
    skill_index: int,
    battle,
    energy_cost_mod: float,
    energy_cost_mult: float,
    mark_energy_mod: int,
) -> bool:
    if battle is not None and hasattr(battle, "can_pay_skill_energy_cost"):
        team = "A" if battle.player_a is player else "B"
        can_pay, _, _ = battle.can_pay_skill_energy_cost(team, active, sk, skill_index)
        return can_pay

    cost = _effective_skill_cost(sk, energy_cost_mod, energy_cost_mult, mark_energy_mod)
    if active.energy >= cost:
        return True

    from backend.sim.battle import sprite_hp_energy_price
    blood_price = sprite_hp_energy_price(active)
    if blood_price <= 0:
        return False
    deficit = cost - active.energy
    hp_cost = round(active.max_hp * blood_price * deficit)
    return active.current_hp > hp_cost


def get_valid_actions(player: Player, battle=None) -> tuple[list[int], np.ndarray]:
    """返回 (有效动作索引列表, 33维 float32 mask)。"""
    mask = np.zeros(NUM_ACTIONS, dtype=np.float32)

    active = player.active if player.active_index < len(player.team) else None
    if active is None:
        return [], mask

    if active.is_fainted:
        bench_slot = 0
        for i, s in enumerate(player.team):
            if i == player.active_index:
                continue
            if bench_slot < 5:
                mask[10 + bench_slot] = 1.0 if not s.is_fainted else 0.0
                bench_slot += 1
        return _valid_from_mask(mask), mask

    active_mods = active._modifiers
    energy_cost_mod = active_mods.get("energy_cost", 0)
    energy_cost_mult = active_mods.get("energy_cost_mult", 0)
    mark_energy_mod = 0
    if battle is not None:
        team = "A" if battle.player_a is player else "B"
        mark_energy_mod = getattr(battle.globals, "mark_energy_mod", lambda t: 0)(team)

    use_engine = battle is not None and hasattr(battle, "action_legality")
    team = "A" if (battle is not None and battle.player_a is player) else "B"

    def _legal(action) -> bool:
        if use_engine:
            return bool(battle.action_legality(team, action).ok)
        if action.kind == "skill":
            sk = active.skills[action.skill_index] if action.skill_index < len(active.skills) else None
            if sk is None or sk.sealed or sk.cooldown > 0:
                return False
            if action.branch is not None and action.branch > 0:
                base_choices = getattr(getattr(sk, "base", None), "choices", None) or ()
                if action.branch >= len(base_choices):
                    return False
            return bool(_can_pay_skill_cost(player, active, sk, action.skill_index, battle,
                                            energy_cost_mod, energy_cost_mult, mark_energy_mod))
        if action.kind == "switch":
            idx = action.switch_index
            return bool(idx is not None and idx != player.active_index
                        and idx < len(player.team) and not player.team[idx].is_fainted
                        and active.locked_turns <= 0)
        if action.kind == "gather":
            if getattr(active, "_charging", False):
                return False
            if action.branch is not None and action.branch > 0:
                return False
            return True
        return True

    def _mark_skill_slot(i: int) -> None:
        if _legal(_SKILL_ACTIONS[i]):
            mask[i] = 1.0
        if _legal(_SKILL_BRANCH1_ACTIONS[i]):
            mask[SKILL_BRANCH1_ACTION_BASE + i] = 1.0

    charging = getattr(active, "_charging", False)
    if charging:
        for i in range(min(10, len(active.skills))):
            _mark_skill_slot(i)
        bench_slot = 0
        for i in range(len(player.team)):
            if i == player.active_index:
                continue
            if bench_slot < 5:
                mask[10 + bench_slot] = 1.0 if _legal(_SWITCH_ACTIONS[i]) else 0.0
                bench_slot += 1
        return _valid_from_mask(mask), mask

    for i in range(min(10, len(active.skills))):
        _mark_skill_slot(i)

    bench_slot = 0
    for i in range(len(player.team)):
        if i == player.active_index:
            continue
        if bench_slot < 5:
            mask[10 + bench_slot] = 1.0 if _legal(_SWITCH_ACTIONS[i]) else 0.0
            bench_slot += 1

    mask[15] = 1.0 if _legal(_GATHER_ACTION) else 0.0
    if _legal(_GATHER_BRANCH1_ACTION):
        mask[GATHER_BRANCH1_ACTION_IDX] = 1.0

    item = player.item
    if item is not None and not item.is_exhausted:
        team_label = "A" if battle.player_a is player else "B"
        if item.name == "进化之力" and battle is not None and hasattr(battle, "item_variants"):
            already_evolved = any(sp.species.is_leader_stage() for sp in player.team)
            if not already_evolved and item.can_use(battle.turn):
                for k in range(min(len(battle.item_variants(team_label)), ITEM_VARIANT_SLOTS)):
                    mask[ITEM_VARIANT_ACTION_BASE + k] = 1.0
        elif battle is None or not hasattr(battle, "item_usable") or battle.item_usable(team_label):
            mask[ITEM_ACTION_IDX] = 1.0

    return _valid_from_mask(mask), mask


def action_index_to_action(player: Player, action_idx: int) -> Action | None:
    """将 0-32 动作索引转为 Action 对象。"""
    if action_idx < 10:
        return _SKILL_ACTIONS[action_idx]
    if action_idx < 15:
        bench_idx = action_idx - 10
        switch_idx = _bench_to_team_index(player, bench_idx)
        if switch_idx is not None:
            return _SWITCH_ACTIONS[switch_idx]
        return None
    if action_idx == 15:
        return _GATHER_ACTION
    if action_idx == ITEM_ACTION_IDX:
        return _ITEM_ACTION
    if action_idx < ITEM_VARIANT_ACTION_BASE + ITEM_VARIANT_SLOTS:
        return _ITEM_VARIANT_ACTIONS[action_idx - ITEM_VARIANT_ACTION_BASE]
    if SKILL_BRANCH1_ACTION_BASE <= action_idx < SKILL_BRANCH1_ACTION_BASE + SKILL_BRANCH1_SLOTS:
        return _SKILL_BRANCH1_ACTIONS[action_idx - SKILL_BRANCH1_ACTION_BASE]
    if action_idx == GATHER_BRANCH1_ACTION_IDX:
        return _GATHER_BRANCH1_ACTION
    return None


def _bench_to_team_index(player: Player, bench_slot: int) -> int | None:
    """板凳槽位 → team 中的实际索引（固定槽位，不跳过力竭）。"""
    active_idx = player.active_index
    team_idx = bench_slot if bench_slot < active_idx else bench_slot + 1
    return team_idx if 0 <= team_idx < len(player.team) else None


def policy_select_idx(probs: np.ndarray, temperature: float, greedy: bool = False) -> int:
    """按温度从概率分布采样动作索引。probs 全零时返回 -1。"""
    if greedy or temperature <= 1e-8:
        best = int(np.argmax(probs))
        if probs[best] <= 0:
            return -1
        return best
    if temperature == 1.0:
        s = float(probs.sum())
        if s <= 0:
            return -1
        return _sample_weighted_idx(probs, s)
    p = probs.astype(np.float64, copy=False)
    if temperature != 1.0:
        p = np.power(p, 1.0 / temperature)
    s = float(p.sum())
    if s <= 0:
        return -1
    return _sample_weighted_idx(p, s)


def _sample_weighted_idx(weights: np.ndarray, total: float) -> int:
    cutoff = float(np.random.random()) * total
    cumulative = 0.0
    last_valid = -1
    for idx, weight in enumerate(weights):
        w = float(weight)
        if w <= 0:
            continue
        last_valid = idx
        cumulative += w
        if cutoff < cumulative:
            return idx
    return last_valid


def _replacement_mask(player) -> tuple[list[int], np.ndarray]:
    alive: list[int] = []
    mask = np.zeros(NUM_ACTIONS, dtype=np.float32)
    bench_slot = 0
    for i, s in enumerate(player.team):
        if i == player.active_index:
            continue
        if bench_slot < 5:
            if not s.is_fainted:
                alive.append(i)
                mask[10 + bench_slot] = 1.0
            bench_slot += 1
    return alive, mask
