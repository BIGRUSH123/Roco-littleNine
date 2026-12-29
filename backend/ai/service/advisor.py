"""backend/ai/service/advisor.py — 实战 PVP 单回合建议（部署侧，PIMC）。"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np
import torch

from backend.ai.models.az.encoder import encode_battle_state
from backend.ai.search.mcts import (
    ITEM_ACTION_IDX,
    NUM_ACTIONS,
    NetworkPolicyAgent,
    get_valid_actions,
    mcts_search,
)
from backend.common.constants import (
    GATHER_BRANCH1_ACTION_IDX,
    ITEM_VARIANT_ACTION_BASE,
    ITEM_VARIANT_SLOTS,
    SKILL_BRANCH1_ACTION_BASE,
    SKILL_BRANCH1_SLOTS,
)
from backend.engine.serializer import battle_from_dict, battle_to_dict

if TYPE_CHECKING:
    from backend.ai.models.az.model import ModularBattleNet
    from backend.sim.battle import Battle
    from backend.sim.factory import SimFactory
    from backend.sim.player import Player


@dataclass
class Advice:
    """单回合建议结果。"""

    probs: np.ndarray
    ranked: list[tuple[int, str, float]]
    win_prob: float
    num_determinizations: int = 1
    notes: list[str] = field(default_factory=list)

    @property
    def best_action(self) -> int | None:
        return self.ranked[0][0] if self.ranked else None

    def summary(self, top_k: int = 3) -> str:
        lines = [f"估计胜率: {self.win_prob:.1%}  (决定化×{self.num_determinizations})"]
        for rank, (_idx, label, prob) in enumerate(self.ranked[:top_k], 1):
            lines.append(f"  {rank}. {label}  ({prob:.0%})")
        for note in self.notes:
            lines.append(f"  · {note}")
        return "\n".join(lines)


from functools import lru_cache
import json
from pathlib import Path

_SKILLS_DATA_DIR = Path(__file__).resolve().parents[3] / "data" / "skills"


@lru_cache(maxsize=512)
def _load_skill_choice_names(skill_name: str) -> tuple[str, ...]:
    """从技能 JSON 读取 choices 分支名称元组（带缓存）。"""
    if not skill_name:
        return ()
    p = _SKILLS_DATA_DIR / f"{skill_name}.json"
    if not p.exists():
        return ()
    try:
        with p.open(encoding="utf-8") as f:
            raw = json.load(f)
        choices = raw.get("choices") or ()
        return tuple(
            (c.get("name") or f"分支{i + 1}") if isinstance(c, dict) else f"分支{i + 1}"
            for i, c in enumerate(choices)
        )
    except Exception:
        return ()


def _skill_branch_name(sk, branch: int) -> str | None:
    """读取技能对应分支的显示名（无 choices 时返回 None）。"""
    base = getattr(sk, "replaced_by", None) or getattr(sk, "base", None)
    choices = getattr(base, "choices", None) or ()
    if 0 <= branch < len(choices):
        entry = choices[branch]
        if isinstance(entry, dict):
            return entry.get("name") or f"分支{branch + 1}"
        return getattr(entry, "name", None) or f"分支{branch + 1}"
    name = getattr(base, "name", None) or getattr(sk, "name", "")
    names = _load_skill_choice_names(name)
    if 0 <= branch < len(names):
        return names[branch]
    if branch > 0:
        return f"分支{branch + 1}"
    return None


def describe_action(player: Player, idx: int) -> str:
    """把动作索引转成人类可读描述（己方视角，33 动作空间）。"""
    active = player.active if player.active_index < len(player.team) else None
    if idx < 10:
        skills = (active.skills if active else None) or []
        if idx < len(skills):
            sk = skills[idx]
            bname = _skill_branch_name(sk, 0)
            tag = f"·{bname}" if bname else ""
            return f"技能: {sk.name}{tag}（耗能{sk.energy_cost}/威力{sk.power}）"
        return f"技能槽{idx}（空）"
    if idx < 15:
        bench_slot = idx - 10
        target = _bench_target(player, bench_slot)
        if target is not None:
            return f"换宠 → {target.name}（HP {target.current_hp}/{target.max_hp}）"
        return f"换宠槽{bench_slot}（空）"
    if idx == 15:
        return "聚能"
    if idx == ITEM_ACTION_IDX:
        item = getattr(player, "item", None)
        return f"使用道具: {item.name}" if item is not None else "使用道具（无）"
    if ITEM_VARIANT_ACTION_BASE <= idx < ITEM_VARIANT_ACTION_BASE + ITEM_VARIANT_SLOTS:
        item = getattr(player, "item", None)
        name = getattr(item, "name", "") if item is not None else ""
        slot = idx - ITEM_VARIANT_ACTION_BASE
        return (f"使用道具: {name}（首领形态槽{slot}）" if name
                else f"使用道具（首领形态槽{slot}）")
    if SKILL_BRANCH1_ACTION_BASE <= idx < SKILL_BRANCH1_ACTION_BASE + SKILL_BRANCH1_SLOTS:
        slot = idx - SKILL_BRANCH1_ACTION_BASE
        skills = (active.skills if active else None) or []
        if slot < len(skills):
            sk = skills[slot]
            bname = _skill_branch_name(sk, 1) or "分支2"
            return f"技能: {sk.name}·{bname}（耗能{sk.energy_cost}/威力{sk.power}）"
        return f"技能槽{slot}·分支2（空）"
    if idx == GATHER_BRANCH1_ACTION_IDX:
        return "聚能·分支2"
    return f"动作{idx}"


def _bench_target(player: Player, bench_slot: int):
    count = 0
    for i, s in enumerate(player.team):
        if i == player.active_index:
            continue
        if count == bench_slot:
            return None if s.is_fainted else s
        count += 1
    return None


def advise_single(
    battle: Battle,
    model: ModularBattleNet,
    factory: SimFactory,
    opponent_agent=None,
    num_simulations: int = 400,
    device: str = "cpu",
) -> Advice:
    """对一个完全信息局面跑一次 MCTS，返回建议（己方 = player_a）。"""
    if opponent_agent is None:
        opponent_agent = NetworkPolicyAgent(model, device=device, greedy=True)

    probs = mcts_search(
        battle, model, factory, opponent_agent,
        num_simulations=num_simulations, device=device,
        root_noise=0.0,
    )
    win_prob = _estimate_win_prob(battle, model, device)
    return _build_advice(battle.player_a, probs, win_prob, num_determinizations=1)


def advise(
    determinizations: list[Battle],
    model: ModularBattleNet,
    factory: SimFactory,
    opponent_agent=None,
    num_simulations: int = 200,
    device: str = "cpu",
    weights: list[float] | None = None,
) -> Advice:
    """对多套决定化局面分别跑 MCTS，加权平均访问分布。"""
    if not determinizations:
        raise ValueError("determinizations 不能为空")

    if weights is None:
        weights = [1.0] * len(determinizations)
    if len(weights) != len(determinizations):
        raise ValueError("weights 长度需与 determinizations 一致")

    acc = np.zeros(NUM_ACTIONS, dtype=np.float64)
    win_acc = 0.0
    w_sum = 0.0
    default_opponent = opponent_agent or NetworkPolicyAgent(model, device=device, greedy=True)
    for bt, w in zip(determinizations, weights, strict=False):
        if w <= 0:
            continue
        probs = mcts_search(
            bt, model, factory, default_opponent,
            num_simulations=num_simulations, device=device, root_noise=0.0,
        )
        acc += w * probs.astype(np.float64)
        win_acc += w * _estimate_win_prob(bt, model, device)
        w_sum += w

    if w_sum <= 0:
        raise ValueError("所有决定化权重为 0")

    avg_probs = (acc / w_sum).astype(np.float32)
    win_prob = win_acc / w_sum
    return _build_advice(
        determinizations[0].player_a, avg_probs, win_prob,
        num_determinizations=len([w for w in weights if w > 0]),
    )


def make_determinizations(
    battle: Battle,
    factory: SimFactory,
    bench_pool: list[dict] | None = None,
    k: int = 20,
    rng: np.random.Generator | None = None,
) -> list[Battle]:
    """从当前局面生成 K 套决定化副本（重采样对手未知板凳）。"""
    if rng is None:
        rng = np.random.default_rng()

    snapshot = battle_to_dict(battle)
    out: list[Battle] = []
    for _ in range(max(1, k)):
        clone = battle_from_dict(snapshot, factory.sprite_db, factory._build_skill_list)
        if bench_pool:
            with suppress(Exception):
                _resample_opponent_bench(clone, factory, bench_pool, rng)
        out.append(clone)
    return out


def _resample_opponent_bench(
    battle: Battle,
    factory: SimFactory,
    bench_pool: list[dict],
    rng: np.random.Generator,
) -> None:
    """把对手(player_b)的板凳替换为从 bench_pool 随机采样的精灵。"""
    opp = battle.player_b
    active = opp.active if opp.active_index < len(opp.team) else None
    n_bench = max(0, len(opp.team) - 1)
    if n_bench == 0 or not bench_pool:
        return

    picks = rng.choice(len(bench_pool), size=min(n_bench, len(bench_pool)), replace=False)
    new_bench = []
    for j in picks:
        spec = bench_pool[int(j)]
        sprite = factory.build_sprite(
            name=spec["name"],
            skills=spec.get("skills", []),
            nature=spec.get("nature"),
            iv=spec.get("iv"),
            form=spec.get("form", ""),
            bloodline=spec.get("bloodline"),
        )
        new_bench.append(sprite)

    new_team = ([active] if active is not None else []) + new_bench
    opp.team = new_team
    if active is not None:
        opp.active_index = 0
    else:
        opp.active_index = 0
        for i, s in enumerate(new_team):
            if not s.is_fainted:
                opp.active_index = i
                break


def _estimate_win_prob(battle: Battle, model: ModularBattleNet, device: str) -> float:
    from backend.ai.search.evaluator import _state_dict_to_tensors
    state_dict = encode_battle_state(battle)
    tensors = _state_dict_to_tensors(state_dict, device)
    with torch.no_grad():
        value, _ = model(tensors)
    v = float(value.item())
    return (v + 1.0) / 2.0


def _build_advice(
    player: Player,
    probs: np.ndarray,
    win_prob: float,
    num_determinizations: int,
) -> Advice:
    valid, _ = get_valid_actions(player)
    ranked: list[tuple[int, str, float]] = []
    for idx in range(NUM_ACTIONS):
        p = float(probs[idx])
        if p <= 0:
            continue
        ranked.append((idx, describe_action(player, idx), p))
    ranked.sort(key=lambda t: t[2], reverse=True)

    notes: list[str] = []
    if not valid:
        notes.append("当前无合法动作（可能需强制换宠/聚能）")
    return Advice(
        probs=probs,
        ranked=ranked,
        win_prob=win_prob,
        num_determinizations=num_determinizations,
        notes=notes,
    )
