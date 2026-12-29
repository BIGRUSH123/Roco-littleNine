"""backend/ai/service/action_labels.py — 33 动作空间人类可读标签工具（零 PyTorch 依赖）。"""

from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
from typing import TYPE_CHECKING

from backend.ai.search.mcts_actions import ITEM_ACTION_IDX
from backend.common.constants import (
    GATHER_BRANCH1_ACTION_IDX,
    ITEM_VARIANT_ACTION_BASE,
    ITEM_VARIANT_SLOTS,
    SKILL_BRANCH1_ACTION_BASE,
    SKILL_BRANCH1_SLOTS,
)

if TYPE_CHECKING:
    from backend.sim.player import Player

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


def _bench_target(player: Player, bench_slot: int):
    count = 0
    for i, s in enumerate(player.team):
        if i == player.active_index:
            continue
        if count == bench_slot:
            return None if s.is_fainted else s
        count += 1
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
