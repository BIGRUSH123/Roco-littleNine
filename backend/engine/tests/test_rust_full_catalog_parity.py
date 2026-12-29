"""backend/engine/tests/test_rust_full_catalog_parity.py — 全量 594 技能 + 243 特性 Python-vs-Rust 差分校验。

为 `data/skills/*.json` 中的每一个技能与 `data/traits/*.json` 中的每一个特性构造最小 2v2 双跑对局
（涵盖出招、连用/冷却/蓄力、换宠离场、再入场、受击、异常衰减与回合末结算），逐回合对比
Python 引擎与 Rust `RustBattleEnv` 的状态、掩码、势能与 16 键 Spire 编码。
"""

from __future__ import annotations

import glob
import json
import os
import random
from typing import Any

import numpy as np
import pytest

from backend.ai.models.spire.spire_encoder import encode_spire_state, state_potential
from backend.ai.search.mcts_actions import (
    _bench_to_team_index as bench_to_team_index,
    get_valid_actions,
)
from backend.ai.training.ppo.agents import battle_hp_alive_snapshot
from backend.ai.training.ppo.rust_env import (
    ensure_rust_spire_vocabs,
    is_rust_ppo_available,
)
from backend.ai.training.ppo.rust_selfplay_hook import _build_spec_from_teams
from backend.common.models import SpeciesStats
from backend.sim.agent import Action, Agent
from backend.sim.battle import Battle
from backend.sim.battleskill import BattleSkill
from backend.sim.factory import SimFactory
from backend.sim.player import Item, Player
from backend.sim.sprite import Sprite

pytestmark = pytest.mark.skipif(
    not is_rust_ppo_available(),
    reason="roco_engine with Spire RustBattleEnv is not built/installed",
)

_DATA_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "data"))


def _all_json_names(subdir: str) -> list[str]:
    paths = sorted(glob.glob(os.path.join(_DATA_ROOT, subdir, "*.json")))
    return [
        os.path.splitext(os.path.basename(p))[0]
        for p in paths
        if not os.path.basename(p).startswith("_")
    ]


def _pick_legal(mask: np.ndarray, prefs: list[int]) -> int:
    for idx in prefs:
        if 0 <= idx < len(mask) and mask[idx] > 0:
            return idx
    valid = np.where(mask[:16] > 0)[0]
    return int(valid[0]) if len(valid) > 0 else 15


_RAW_SKILL_CACHE: dict[str, dict[str, Any]] = {}


def _load_raw_skill_json(name: str) -> dict[str, Any]:
    d = _RAW_SKILL_CACHE.get(name)
    if d is None:
        with open(os.path.join(_DATA_ROOT, "skills", f"{name}.json"), encoding="utf-8") as f:
            d = json.load(f)
        _RAW_SKILL_CACHE[name] = d
    return d


def _make_sprite_dict(
    factory: SimFactory,
    *,
    name: str,
    ability: str,
    skill_names: list[str],
    attributes: list[str],
    hp: int = 350,
    atk: int = 120,
    def_: int = 100,
    sp_atk: int = 120,
    sp_def: int = 100,
    speed: int = 110,
) -> tuple[Sprite, dict[str, Any]]:
    attr_str = ",".join(attributes)
    species = SpeciesStats(
        name=name,
        number="999",
        appearance="",
        attributes=attr_str,
        bloodline="",
        ability=ability,
        ability_id=0,
        pre_species="",
        bloodline_skills={},
    )
    stats = {
        "hp": hp,
        "atk": atk,
        "def": def_,
        "sp_atk": sp_atk,
        "sp_def": sp_def,
        "speed": speed,
    }
    bs_list = factory._build_skill_list(skill_names)
    sp = Sprite(
        species=species,
        initial_stats=dict(stats),
        nature="平衡",
        iv={},
        current_hp=hp,
        max_hp=hp,
        energy=10,
        skills=bs_list,
    )
    spec_sp = {
        "name": name,
        "number": "999",
        "form": "",
        "appearance": "",
        "attributes": attr_str,
        "bloodline": "",
        "ability": ability,
        "ability_id": 0,
        "pre_species": "",
        "bloodline_skills": {},
        "initial_stats": dict(stats),
        "nature": "平衡",
        "iv": {},
        "energy": 10,
        "skills": [_load_raw_skill_json(sn) for sn in skill_names],
    }
    return sp, spec_sp


def _compare_turn_state(battle: Battle, env: Any, tag: str) -> list[str]:
    diffs: list[str] = []
    if battle.is_finished != env.is_finished or battle.winner != env.winner:
        diffs.append(
            f"{tag}: finish py=({battle.is_finished},{battle.winner}) rs=({env.is_finished},{env.winner})"
        )
        return diffs

    for side in ("A", "B"):
        _, py_mask = get_valid_actions(battle.get_player(side), battle)
        rs_mask = env.valid_actions_mask(side)
        if not np.array_equal(py_mask, rs_mask):
            diffs.append(
                f"{tag} side={side}: mask py={np.where(py_mask)[0].tolist()} rs={np.where(rs_mask)[0].tolist()}"
            )
            continue

        py_phi = state_potential(battle, perspective=side)
        rs_phi = env.state_potential(side)
        if abs(py_phi - rs_phi) > 1e-4:
            diffs.append(f"{tag} side={side}: phi py={py_phi:.6f} rs={rs_phi:.6f}")

        py_enc = encode_spire_state(battle, perspective=side, mask_opp_bench=False, fog_of_war=False)
        rs_enc = env.encode_spire(side, False, False, None)
        for k in sorted(py_enc.keys()):
            a = np.asarray(py_enc[k])
            b = np.asarray(rs_enc[k])
            if a.shape != b.shape:
                diffs.append(f"{tag} side={side} {k}: shape {a.shape}!={b.shape}")
                break
            if np.issubdtype(a.dtype, np.integer):
                if not np.array_equal(a, b):
                    idx = np.argwhere(a != b)[:3]
                    sample = [(tuple(i.tolist()), int(a[tuple(i)]), int(b[tuple(i)])) for i in idx]
                    diffs.append(f"{tag} side={side} {k}: int {sample}")
                    break
            else:
                mx = float(np.max(np.abs(a.astype(np.float64) - b.astype(np.float64))))
                if mx > 1e-3:
                    idx = np.argwhere(np.abs(a.astype(np.float64) - b.astype(np.float64)) > 1e-3)[:3]
                    sample = [(tuple(i.tolist()), round(float(a[tuple(i)]), 4), round(float(b[tuple(i)]), 4)) for i in idx]
                    diffs.append(f"{tag} side={side} {k}: float max={mx:.4f} {sample}")
                    break
    return diffs


def _run_mini_parity_battle(
    factory: SimFactory,
    *,
    tag: str,
    seed: int,
    team_a_cfg: list[dict[str, Any]],
    team_b_cfg: list[dict[str, Any]],
    plan_a: list[list[int]],
    plan_b: list[list[int]],
) -> list[str]:
    import roco_engine

    sp_a, spec_a = zip(*[_make_sprite_dict(factory, **c) for c in team_a_cfg])
    sp_b, spec_b = zip(*[_make_sprite_dict(factory, **c) for c in team_b_cfg])

    p_a = Player(name="A", team=list(sp_a), lives=2, item=None)
    p_b = Player(name="B", team=list(sp_b), lives=2, item=None)
    random.seed(seed)
    battle = Battle(player_a=p_a, player_b=p_b, initialize_entries=False)
    battle.species_db = factory.sprite_db
    battle.skill_loader = factory._build_skill_list
    battle.list_all_skill_names = factory._list_all_skill_names
    battle.skill_element_map = factory._skill_element_map
    # 挂载完外部资源回调后再触发首发入场（确保 夺目 gain_skills 等特性正常生效）
    from backend.sim.traits import dispatch_entry
    for _tm, _pl in (("A", p_a), ("B", p_b)):
        _sp = _pl.active
        dispatch_entry(_sp, battle, _tm)
        _opp_tm = "B" if _tm == "A" else "A"
        _opp = battle.get_player(_opp_tm).active
        _ctx = battle._make_ctx(_sp, _opp, None, None, battle.globals, team=_tm, turn=battle.turn)
        battle._vm_engine.fire_trigger(
            "post_entry", _ctx, _sp, _opp, battle.globals, team=_tm, battle=battle,
        )

    spec = {
        "seed": seed,
        "weather": "",
        "players": [
            {"name": "A", "lives": 2, "item": None, "sprites": list(spec_a)},
            {"name": "B", "lives": 2, "item": None, "sprites": list(spec_b)},
        ],
    }
    env = roco_engine.RustBattleEnv(json.dumps(spec, ensure_ascii=False), seed)

    chosen: dict[str, int] = {}
    turn_started = {"val": False}
    step_box = {"i": 0}
    all_diffs: list[str] = []

    class ScriptAgent(Agent):
        def __init__(self, side: str, plans: list[list[int]]):
            self.side = side
            self.plans = plans

        def choose_action(self, b: Battle) -> Action:
            if not turn_started["val"]:
                env.begin_turn()
                turn_started["val"] = True
                if step_box["i"] > 0:
                    d = _compare_turn_state(b, env, f"{tag} t={b.turn}")
                    if d:
                        all_diffs.extend(d)
            _, mask = get_valid_actions(b.get_player(self.side), b)
            prefs = self.plans[min(step_box["i"], len(self.plans) - 1)]
            idx = _pick_legal(mask, prefs)
            chosen[self.side] = idx
            if idx < 10:
                return Action(kind="skill", skill_index=idx)
            if idx < 15:
                ti = bench_to_team_index(b.get_player(self.side), idx - 10)
                return Action(kind="switch", switch_index=ti)
            return Action(kind="gather")

        def choose_replacement(self, b: Battle) -> int:
            p = b.get_player(self.side)
            for i, s in enumerate(p.team):
                if i != p.active_index and not s.is_fainted:
                    return i
            return 0

    ag_a, ag_b = ScriptAgent("A", plan_a), ScriptAgent("B", plan_b)
    for s_idx in range(len(plan_a)):
        if battle.is_finished or env.is_finished:
            break
        step_box["i"] = s_idx
        turn_started["val"] = False
        chosen.clear()
        battle.execute_turn_headless(ag_a, ag_b)
        if all_diffs:
            return all_diffs
        env.resolve_turn(chosen["A"], chosen["B"])

    if not all_diffs:
        all_diffs.extend(_compare_turn_state(battle, env, f"{tag} final(t={battle.turn})"))
    return all_diffs


def scan_all_skills_and_traits() -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    ensure_rust_spire_vocabs()
    factory = SimFactory()
    skill_failures: dict[str, list[str]] = {}
    trait_failures: dict[str, list[str]] = {}

    # 1. 全量 594 技能
    for idx, sk_name in enumerate(_all_json_names("skills")):
        team_a = [
            {"name": "测试宠A1", "ability": "", "skill_names": [sk_name, "魔法增效", "防反", "力量增效"], "attributes": ["普通", "火"], "speed": 120},
            {"name": "测试宠A2", "ability": "", "skill_names": ["先发制人", "魔法增效", "防反", "力量增效"], "attributes": ["水", "机械"], "speed": 100},
        ]
        team_b = [
            {"name": "测试宠B1", "ability": "", "skill_names": ["先发制人", "引燃", "防反", "毒孢子"], "attributes": ["草", "毒"], "speed": 110},
            {"name": "测试宠B2", "ability": "", "skill_names": ["先发制人", "魔法增效", "防反", "力量增效"], "attributes": ["电", "幽灵"], "speed": 95},
        ]
        plan_a = [[0, 15], [0, 1, 15], [10, 15], [10, 0, 15]]
        plan_b = [[0, 15], [1, 0, 15], [0, 15], [2, 0, 15]]
        diffs = _run_mini_parity_battle(
            factory,
            tag=f"skill:{sk_name}",
            seed=10000 + idx,
            team_a_cfg=team_a,
            team_b_cfg=team_b,
            plan_a=plan_a,
            plan_b=plan_b,
        )
        if diffs:
            skill_failures[sk_name] = diffs

    # 2. 全量 243 特性
    for idx, tr_name in enumerate(_all_json_names("traits")):
        team_a = [
            {"name": "测试宠A1", "ability": tr_name, "skill_names": ["易燃物质", "音爆", "防反", "力量增效"], "attributes": ["火", "机械"], "speed": 120},
            {"name": "测试宠A2", "ability": "", "skill_names": ["先发制人", "魔法增效", "防反", "力量增效"], "attributes": ["水", "草"], "speed": 100},
        ]
        team_b = [
            {"name": "测试宠B1", "ability": "", "skill_names": ["先发制人", "引燃", "毒孢子", "防反"], "attributes": ["草", "毒"], "speed": 110},
            {"name": "测试宠B2", "ability": "", "skill_names": ["先发制人", "魔法增效", "防反", "力量增效"], "attributes": ["电", "冰"], "speed": 95},
        ]
        plan_a = [[0, 15], [10, 15], [10, 1, 15], [1, 0, 15]]
        plan_b = [[1, 0, 15], [0, 15], [2, 0, 15], [3, 0, 15]]
        diffs = _run_mini_parity_battle(
            factory,
            tag=f"trait:{tr_name}",
            seed=20000 + idx,
            team_a_cfg=team_a,
            team_b_cfg=team_b,
            plan_a=plan_a,
            plan_b=plan_b,
        )
        if diffs:
            trait_failures[tr_name] = diffs

    return skill_failures, trait_failures


def test_full_catalog_skills_and_traits_parity():
    skill_failures, trait_failures = scan_all_skills_and_traits()
    msg_parts = []
    if skill_failures:
        sample = list(skill_failures.items())[:10]
        msg_parts.append(f"Skills mismatched ({len(skill_failures)}): {sample}")
    if trait_failures:
        sample = list(trait_failures.items())[:10]
        msg_parts.append(f"Traits mismatched ({len(trait_failures)}): {sample}")
    assert not msg_parts, "\n".join(msg_parts)
