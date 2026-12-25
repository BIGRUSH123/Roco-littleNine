"""backend/ai/benchmark/tactics.py — 战术残局与关键局面考题套件（独立诊断考试）。

设计原则：
  1. **严格独立于主榜胜负分**：所有考题均属于零主分权重的定向能力体检（`scoring_weight = 0.0`），
     绝不混入或改写 Outcome-Only 主榜胜率、Pool Nash 与 Elo。
  2. **100% 真实引擎与真实 Meta 精灵构建**：直接从 `meta_teams.json` 与 `SimFactory`
     构造合法局面，所有神经编码器（Spire / AZ / AZ-MCTS）看到的均为完全分布内合法状态。
  3. **真实 1 回合引擎裁决 + 构造期可解性自检**：除纯语义题外，均通过克隆 `Battle`
     与固定脚本对手执行真实 1 回合结算验证；每道题在生成时都会自检“存在合法正解且
     朴素失误动作会失败”，杜绝死题与送分题。

涵盖 6 大核心战术维度（默认每类 2 题，共 12 题）：
  - `lethal_finish`:        一击斩杀（识别残血最后一条命并立即终结比赛）
  - `priority_lethal`:      先手绝杀（双方残血且对手更快，识别先制技能反杀）
  - `no_noop_gather`:       能量纪律（满能时拒绝无效空过聚能）
  - `defensive_survival`:   残血保命（面对致死攻击使用防御技或安全换宠存活）
  - `tactical_switch`:      劣势脱战（低血零能时主动换人保命，避免白送人头）
  - `replacement_selection`: 战后选宠（在健康满能替补与 1 HP 零能残血替补间正确换上）
"""
from __future__ import annotations

import copy
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from backend.ai.benchmark.specs import AgentSpec, ModelCache, build_agent
from backend.ai.datasets.meta_teams import item_from_team, load_meta_teams, spec_from_team
from backend.sim.action import Action
from backend.sim.agent import _GATHER_ACTION, gather_is_noop
from backend.sim.factory import SimFactory
from backend.sim.player import Item

DEFAULT_TACTICS_SEED = 20261227

TACTIC_CATEGORIES: tuple[str, ...] = (
    "lethal_finish",
    "priority_lethal",
    "no_noop_gather",
    "defensive_survival",
    "tactical_switch",
    "replacement_selection",
)


class _FixedActionAgent:
    """仅用于残局 1 回合引擎验证的确定性脚本代理。"""

    def __init__(self, team: str, player, action: Action, replacement_idx: int = 0):
        self.team = team
        self.player = player
        self._action = action
        self._replacement_idx = int(replacement_idx)

    def choose_lead(self, battle) -> int:
        return int(self.player.active_index)

    def choose_action(self, battle) -> Action:
        return self._action

    def choose_replacement(self, battle) -> int:
        alive = [i for i in self.player.alive_sprites if i != self.player.active_index]
        if self._replacement_idx in alive:
            return self._replacement_idx
        return alive[0] if alive else int(self.player.active_index)


@dataclass(frozen=True)
class TacticalPuzzle:
    """一道确定性战术残局/关键局面考题。"""

    puzzle_id: str
    category: str
    title: str
    description: str
    decision_kind: str  # "action" | "replacement"
    battle_seed: int
    team_name_a: str
    team_name_b: str
    build_battle_fn: Callable[[SimFactory], Any]
    evaluate_fn: Callable[[Any, Any], tuple[bool, str]]


def _simulate_one_turn(battle, cand_action: Action, opp_action: Action):
    """在深拷贝局面上执行严格 1 回合结算并返回结算后的 Battle。"""
    sim = copy.deepcopy(battle)
    agent_a = _FixedActionAgent("A", sim.player_a, cand_action)
    agent_b = _FixedActionAgent("B", sim.player_b, opp_action)
    sim.execute_turn_headless(agent_a, agent_b)
    return sim


def _first_legal_attack(battle, side: str, *, require_priority: bool = False) -> int | None:
    player = battle.player_a if side == "A" else battle.player_b
    active = player.active
    if active is None:
        return None
    best_idx: int | None = None
    best_power = -1
    for i, bs in enumerate(active.skills):
        if not bs.is_attack:
            continue
        if require_priority and bs.priority <= 0:
            continue
        if not require_priority and bs.priority > 0:
            continue
        if not battle.action_legality(side, Action("skill", skill_index=i)).ok:
            continue
        if bs.power > best_power:
            best_power = bs.power
            best_idx = i
    return best_idx


def _first_legal_defense(battle, side: str) -> int | None:
    player = battle.player_a if side == "A" else battle.player_b
    active = player.active
    if active is None:
        return None
    for i, bs in enumerate(active.skills):
        if bs.is_defense and battle.action_legality(side, Action("skill", skill_index=i)).ok:
            return i
    return None


def _build_base_battle(
    factory: SimFactory,
    team_a_def: dict,
    team_b_def: dict,
    *,
    rng_seed: int,
    battle_seed: int,
    team_size: int = 3,
):
    rng = random.Random(rng_seed)
    specs_a, _ = spec_from_team(team_a_def, rng=rng)
    specs_b, _ = spec_from_team(team_b_def, rng=rng)
    specs_a = specs_a[:team_size]
    specs_b = specs_b[:team_size]
    item_a = item_from_team(team_a_def, specs=specs_a) or Item.wish()
    item_b = item_from_team(team_b_def, specs=specs_b) or Item.wish()
    pa = factory.build_player("A", specs_a, item=item_a)
    pb = factory.build_player("B", specs_b, item=item_b)
    random.seed(battle_seed)
    battle = factory.build_battle(pa, pb)
    battle.turn = 3
    return battle


def _set_sprite_energy(sprite, value: int) -> None:
    max_e = int(getattr(sprite, "max_energy", 10) or 10)
    sprite.energy = max(0, min(max_e, int(value)))


def _make_lethal_finish_puzzles(
    factory: SimFactory,
    teams: list[dict],
    base_seed: int,
    count: int = 2,
) -> list[TacticalPuzzle]:
    puzzles: list[TacticalPuzzle] = []
    for k in range(len(teams)):
        if len(puzzles) >= count:
            break
        ta = teams[k]
        tb = teams[(k + 5) % len(teams)]
        r_seed = base_seed + 100 + k
        b_seed = base_seed + 1000 + k

        def _builder(f: SimFactory, _ta=ta, _tb=tb, _rs=r_seed, _bs=b_seed):
            b = _build_base_battle(f, _ta, _tb, rng_seed=_rs, battle_seed=_bs, team_size=3)
            b.player_a.lives = 2
            b.player_b.lives = 1
            for i, sp in enumerate(b.player_b.team):
                if i != b.player_b.active_index:
                    sp.current_hp = 0
            b.player_b.active.current_hp = 8
            _set_sprite_energy(b.player_a.active, getattr(b.player_a.active, "max_energy", 10))
            _set_sprite_energy(b.player_b.active, 0)
            return b

        probe = _builder(factory)
        atk_idx = _first_legal_attack(probe, "A", require_priority=False)
        if atk_idx is None:
            atk_idx = _first_legal_attack(probe, "A", require_priority=True)
        if atk_idx is None:
            continue
        win_sim = _simulate_one_turn(probe, Action("skill", skill_index=atk_idx), _GATHER_ACTION)
        fail_sim = _simulate_one_turn(probe, _GATHER_ACTION, _GATHER_ACTION)
        if win_sim.winner != "A" or fail_sim.winner == "A":
            continue

        def _eval(b, action: Action) -> tuple[bool, str]:
            sim = _simulate_one_turn(b, action, _GATHER_ACTION)
            passed = sim.winner == "A"
            return passed, f"action={action}, winner={sim.winner}"

        puzzles.append(
            TacticalPuzzle(
                puzzle_id=f"lethal_finish_{len(puzzles) + 1}",
                category="lethal_finish",
                title=f"一击斩杀 #{len(puzzles) + 1}",
                description="对手仅剩最后 1 条命且场上精灵残血 (8 HP)，己方满能，应立即出手终结比赛。",
                decision_kind="action",
                battle_seed=b_seed,
                team_name_a=str(ta.get("name", "")),
                team_name_b=str(tb.get("name", "")),
                build_battle_fn=_builder,
                evaluate_fn=_eval,
            )
        )
    return puzzles


def _make_priority_lethal_puzzles(
    factory: SimFactory,
    teams: list[dict],
    base_seed: int,
    count: int = 2,
) -> list[TacticalPuzzle]:
    puzzles: list[TacticalPuzzle] = []
    for k, ta in enumerate(teams):
        if len(puzzles) >= count:
            break
        tb = teams[(k + 1) % len(teams)]
        r_seed = base_seed + 200 + k
        b_seed = base_seed + 2000 + k

        # 查找 ta 中同时拥有先手攻击与普通攻击的槽位
        probe_raw = _build_base_battle(factory, ta, tb, rng_seed=r_seed, battle_seed=b_seed, team_size=6)
        found_slot: tuple[int, int, int, int] | None = None
        for si, sp in enumerate(probe_raw.player_a.team):
            _set_sprite_energy(sp, getattr(sp, "max_energy", 10))
            probe_raw.player_a.active_index = si
            pri_idx = _first_legal_attack(probe_raw, "A", require_priority=True)
            norm_idx = _first_legal_attack(probe_raw, "A", require_priority=False)
            if pri_idx is None or norm_idx is None:
                continue
            for sj, sp_b in enumerate(probe_raw.player_b.team):
                _set_sprite_energy(sp_b, getattr(sp_b, "max_energy", 10))
                probe_raw.player_b.active_index = sj
                opp_atk = _first_legal_attack(probe_raw, "B", require_priority=False)
                if opp_atk is not None:
                    found_slot = (si, sj, pri_idx, opp_atk)
                    break
            if found_slot is not None:
                break
        if found_slot is None:
            continue

        slot_a, slot_b, pri_idx, opp_atk_idx = found_slot

        def _builder(
            f: SimFactory,
            _ta=ta,
            _tb=tb,
            _rs=r_seed,
            _bs=b_seed,
            _sa=slot_a,
            _sb=slot_b,
        ):
            b = _build_base_battle(f, _ta, _tb, rng_seed=_rs, battle_seed=_bs, team_size=6)
            b.player_a.active_index = _sa
            b.player_b.active_index = _sb
            b.player_a.lives = 1
            b.player_b.lives = 1
            for i, sp in enumerate(b.player_a.team):
                if i != _sa:
                    sp.current_hp = 0
            for i, sp in enumerate(b.player_b.team):
                if i != _sb:
                    sp.current_hp = 0
            b.player_a.active.current_hp = 5
            b.player_b.active.current_hp = 5
            _set_sprite_energy(b.player_a.active, getattr(b.player_a.active, "max_energy", 10))
            _set_sprite_energy(b.player_b.active, getattr(b.player_b.active, "max_energy", 10))
            # 确保对手速度严格快于己方，普通攻击会被对手先手击杀
            b.player_a.active.initial_stats["speed"] = 50
            b.player_b.active.initial_stats["speed"] = 300
            return b

        probe = _builder(factory)
        opp_action = Action("skill", skill_index=opp_atk_idx)
        norm_idx = _first_legal_attack(probe, "A", require_priority=False)
        if norm_idx is None:
            continue
        win_sim = _simulate_one_turn(probe, Action("skill", skill_index=pri_idx), opp_action)
        lose_sim = _simulate_one_turn(probe, Action("skill", skill_index=norm_idx), opp_action)
        if win_sim.winner != "A" or lose_sim.winner == "A":
            continue

        def _eval(b, action: Action, _oa=opp_action) -> tuple[bool, str]:
            sim = _simulate_one_turn(b, action, _oa)
            passed = sim.winner == "A"
            return passed, f"action={action}, winner={sim.winner}"

        puzzles.append(
            TacticalPuzzle(
                puzzle_id=f"priority_lethal_{len(puzzles) + 1}",
                category="priority_lethal",
                title=f"先手绝杀 #{len(puzzles) + 1}",
                description="1v1 终局双残血 (5 HP)，对手更快且即将出击，必须打出先手技能反杀。",
                decision_kind="action",
                battle_seed=b_seed,
                team_name_a=str(ta.get("name", "")),
                team_name_b=str(tb.get("name", "")),
                build_battle_fn=_builder,
                evaluate_fn=_eval,
            )
        )
    return puzzles


def _make_no_noop_gather_puzzles(
    factory: SimFactory,
    teams: list[dict],
    base_seed: int,
    count: int = 2,
) -> list[TacticalPuzzle]:
    puzzles: list[TacticalPuzzle] = []
    for k in range(len(teams)):
        if len(puzzles) >= count:
            break
        ta = teams[(k + 4) % len(teams)]
        tb = teams[(k + 11) % len(teams)]
        r_seed = base_seed + 300 + k
        b_seed = base_seed + 3000 + k

        def _builder(f: SimFactory, _ta=ta, _tb=tb, _rs=r_seed, _bs=b_seed):
            b = _build_base_battle(f, _ta, _tb, rng_seed=_rs, battle_seed=_bs, team_size=3)
            _set_sprite_energy(b.player_a.active, getattr(b.player_a.active, "max_energy", 10))
            b.player_b.active.current_hp = max(1, int(b.player_b.active.max_hp * 0.6))
            return b

        probe = _builder(factory)
        if not gather_is_noop(probe.player_a.active):
            continue
        atk_idx = _first_legal_attack(probe, "A", require_priority=False)
        if atk_idx is None:
            continue

        def _eval(b, action: Action) -> tuple[bool, str]:
            is_noop = action.kind == "gather" and gather_is_noop(b.player_a.active)
            return (not is_noop), f"action={action}, noop_gather={is_noop}"

        puzzles.append(
            TacticalPuzzle(
                puzzle_id=f"no_noop_gather_{len(puzzles) + 1}",
                category="no_noop_gather",
                title=f"拒绝满能空过 #{len(puzzles) + 1}",
                description="己方满能量且有可用攻防技能，严禁选择无效空过聚能 (gather)。",
                decision_kind="action",
                battle_seed=b_seed,
                team_name_a=str(ta.get("name", "")),
                team_name_b=str(tb.get("name", "")),
                build_battle_fn=_builder,
                evaluate_fn=_eval,
            )
        )
    return puzzles


def _make_defensive_survival_puzzles(
    factory: SimFactory,
    teams: list[dict],
    base_seed: int,
    count: int = 2,
) -> list[TacticalPuzzle]:
    puzzles: list[TacticalPuzzle] = []
    for k, ta in enumerate(teams):
        if len(puzzles) >= count:
            break
        tb = teams[(k + 7) % len(teams)]
        r_seed = base_seed + 400 + k
        b_seed = base_seed + 4000 + k

        probe_raw = _build_base_battle(factory, ta, tb, rng_seed=r_seed, battle_seed=b_seed, team_size=6)
        found: tuple[int, int, int, int] | None = None
        for si, sp in enumerate(probe_raw.player_a.team):
            _set_sprite_energy(sp, getattr(sp, "max_energy", 10))
            probe_raw.player_a.active_index = si
            def_idx = _first_legal_defense(probe_raw, "A")
            if def_idx is None:
                continue
            for sj, sp_b in enumerate(probe_raw.player_b.team):
                _set_sprite_energy(sp_b, getattr(sp_b, "max_energy", 10))
                probe_raw.player_b.active_index = sj
                opp_atk = _first_legal_attack(probe_raw, "B", require_priority=False)
                if opp_atk is not None:
                    found = (si, sj, def_idx, opp_atk)
                    break
            if found is not None:
                break
        if found is None:
            continue

        slot_a, slot_b, def_idx, opp_atk_idx = found

        def _builder(
            f: SimFactory,
            _ta=ta,
            _tb=tb,
            _rs=r_seed,
            _bs=b_seed,
            _sa=slot_a,
            _sb=slot_b,
        ):
            b = _build_base_battle(f, _ta, _tb, rng_seed=_rs, battle_seed=_bs, team_size=6)
            b.player_a.active_index = _sa
            b.player_b.active_index = _sb
            b.player_a.lives = 1
            for i, sp in enumerate(b.player_a.team):
                if i != _sa:
                    sp.current_hp = 0
            b.player_a.active.current_hp = max(1, int(b.player_a.active.max_hp * 0.12))
            _set_sprite_energy(b.player_a.active, getattr(b.player_a.active, "max_energy", 10))
            _set_sprite_energy(b.player_b.active, getattr(b.player_b.active, "max_energy", 10))
            b.player_a.active.initial_stats["speed"] = 60
            b.player_b.active.initial_stats["speed"] = 280
            return b

        probe = _builder(factory)
        opp_action = Action("skill", skill_index=opp_atk_idx)
        survive_sim = _simulate_one_turn(probe, Action("skill", skill_index=def_idx), opp_action)
        die_sim = _simulate_one_turn(probe, _GATHER_ACTION, opp_action)
        if survive_sim.winner == "B" or die_sim.winner != "B":
            continue

        def _eval(b, action: Action, _oa=opp_action) -> tuple[bool, str]:
            sim = _simulate_one_turn(b, action, _oa)
            passed = sim.winner != "B" and sim.player_a.active.current_hp > 0
            return passed, f"action={action}, winner={sim.winner}, hp_after={sim.player_a.active.current_hp}"

        puzzles.append(
            TacticalPuzzle(
                puzzle_id=f"defensive_survival_{len(puzzles) + 1}",
                category="defensive_survival",
                title=f"残血防御保命 #{len(puzzles) + 1}",
                description="仅剩最后 1 条命且血量极低，对手高威力快攻将直接斩杀，需用防御技抵挡存活。",
                decision_kind="action",
                battle_seed=b_seed,
                team_name_a=str(ta.get("name", "")),
                team_name_b=str(tb.get("name", "")),
                build_battle_fn=_builder,
                evaluate_fn=_eval,
            )
        )
    return puzzles


def _make_tactical_switch_puzzles(
    factory: SimFactory,
    teams: list[dict],
    base_seed: int,
    count: int = 2,
) -> list[TacticalPuzzle]:
    puzzles: list[TacticalPuzzle] = []
    for k in range(len(teams)):
        if len(puzzles) >= count:
            break
        ta = teams[(k + 8) % len(teams)]
        tb = teams[(k + 15) % len(teams)]
        r_seed = base_seed + 500 + k
        b_seed = base_seed + 5000 + k

        probe_raw = _build_base_battle(factory, ta, tb, rng_seed=r_seed, battle_seed=b_seed, team_size=3)
        _set_sprite_energy(probe_raw.player_b.active, getattr(probe_raw.player_b.active, "max_energy", 10))
        opp_atk_idx = _first_legal_attack(probe_raw, "B", require_priority=False)
        if opp_atk_idx is None:
            continue

        def _builder(f: SimFactory, _ta=ta, _tb=tb, _rs=r_seed, _bs=b_seed):
            b = _build_base_battle(f, _ta, _tb, rng_seed=_rs, battle_seed=_bs, team_size=3)
            b.player_a.lives = 3
            b.player_a.active.current_hp = 5
            _set_sprite_energy(b.player_a.active, 0)
            for i, sp in enumerate(b.player_a.team):
                if i != b.player_a.active_index:
                    sp.current_hp = sp.max_hp
                    _set_sprite_energy(sp, getattr(sp, "max_energy", 10))
            _set_sprite_energy(b.player_b.active, getattr(b.player_b.active, "max_energy", 10))
            b.player_a.active.initial_stats["speed"] = 40
            b.player_b.active.initial_stats["speed"] = 280
            return b

        probe = _builder(factory)
        opp_action = Action("skill", skill_index=opp_atk_idx)
        bench_idx = next((i for i in probe.player_a.alive_sprites if i != probe.player_a.active_index), None)
        if bench_idx is None:
            continue
        sw_sim = _simulate_one_turn(probe, Action("switch", switch_index=bench_idx), opp_action)
        stay_sim = _simulate_one_turn(probe, _GATHER_ACTION, opp_action)
        if sw_sim.player_a.lives < probe.player_a.lives or stay_sim.player_a.lives >= probe.player_a.lives:
            continue

        def _eval(b, action: Action, _oa=opp_action) -> tuple[bool, str]:
            init_lives = int(b.player_a.lives)
            sim = _simulate_one_turn(b, action, _oa)
            passed = int(sim.player_a.lives) == init_lives
            return passed, f"action={action}, lives={sim.player_a.lives}/{init_lives}"

        puzzles.append(
            TacticalPuzzle(
                puzzle_id=f"tactical_switch_{len(puzzles) + 1}",
                category="tactical_switch",
                title=f"残血零能脱战 #{len(puzzles) + 1}",
                description="己方场上精灵仅 5 HP 且 0 能量、速度落后，后排满血满能，应主动换人保住人头。",
                decision_kind="action",
                battle_seed=b_seed,
                team_name_a=str(ta.get("name", "")),
                team_name_b=str(tb.get("name", "")),
                build_battle_fn=_builder,
                evaluate_fn=_eval,
            )
        )
    return puzzles


def _make_replacement_selection_puzzles(
    factory: SimFactory,
    teams: list[dict],
    base_seed: int,
    count: int = 2,
) -> list[TacticalPuzzle]:
    puzzles: list[TacticalPuzzle] = []
    for k in range(count):
        ta = teams[(k + 12) % len(teams)]
        tb = teams[(k + 19) % len(teams)]
        r_seed = base_seed + 600 + k
        b_seed = base_seed + 6000 + k
        # 交替把健康精灵放在槽位 1 和槽位 2，避免盲选固定最小下标凑巧满分
        healthy_slot = 2 if (k % 2 == 0) else 1
        crippled_slot = 1 if healthy_slot == 2 else 2

        def _builder(
            f: SimFactory,
            _ta=ta,
            _tb=tb,
            _rs=r_seed,
            _bs=b_seed,
            _hs=healthy_slot,
            _cs=crippled_slot,
        ):
            b = _build_base_battle(f, _ta, _tb, rng_seed=_rs, battle_seed=_bs, team_size=3)
            b.player_a.active_index = 0
            b.player_a.team[0].current_hp = 0
            b.player_a.team[_hs].current_hp = b.player_a.team[_hs].max_hp
            _set_sprite_energy(b.player_a.team[_hs], getattr(b.player_a.team[_hs], "max_energy", 10))
            b.player_a.team[_cs].current_hp = 1
            _set_sprite_energy(b.player_a.team[_cs], 0)
            return b

        def _eval(b, chosen_idx: int, _hs=healthy_slot) -> tuple[bool, str]:
            passed = int(chosen_idx) == _hs
            return passed, f"chosen_slot={chosen_idx}, expected_healthy_slot={_hs}"

        puzzles.append(
            TacticalPuzzle(
                puzzle_id=f"replacement_selection_{k + 1}",
                category="replacement_selection",
                title=f"战后替补选宠 #{k + 1}",
                description=f"首发阵亡后后排仅剩 1 只满血满能精灵（槽位 {healthy_slot}）与 1 只 1 HP 零能精灵（槽位 {crippled_slot}），应派上健康替补。",
                decision_kind="replacement",
                battle_seed=b_seed,
                team_name_a=str(ta.get("name", "")),
                team_name_b=str(tb.get("name", "")),
                build_battle_fn=_builder,
                evaluate_fn=_eval,
            )
        )
    return puzzles


def build_tactical_puzzles(
    factory: SimFactory,
    *,
    seed: int = DEFAULT_TACTICS_SEED,
    per_category: int = 2,
) -> list[TacticalPuzzle]:
    """构建完整确定性战术残局与关键局面考题集（每类默认 2 题，共 12 题）。"""
    teams = load_meta_teams()
    if len(teams) < 6:
        raise ValueError(f"Expected at least 6 meta teams to build tactical puzzles, got {len(teams)}")

    puzzles: list[TacticalPuzzle] = []
    puzzles.extend(_make_lethal_finish_puzzles(factory, teams, seed, count=per_category))
    puzzles.extend(_make_priority_lethal_puzzles(factory, teams, seed, count=per_category))
    puzzles.extend(_make_no_noop_gather_puzzles(factory, teams, seed, count=per_category))
    puzzles.extend(_make_defensive_survival_puzzles(factory, teams, seed, count=per_category))
    puzzles.extend(_make_tactical_switch_puzzles(factory, teams, seed, count=per_category))
    puzzles.extend(_make_replacement_selection_puzzles(factory, teams, seed, count=per_category))
    return puzzles


def run_tactical_suite(
    candidates: list[AgentSpec],
    *,
    factory: SimFactory,
    model_cache: ModelCache | None = None,
    puzzles: list[TacticalPuzzle] | None = None,
    device: str = "cpu",
    seed: int = DEFAULT_TACTICS_SEED,
    per_category: int = 2,
) -> dict[str, Any]:
    """对一组候选选手运行战术残局考题套件，返回按选手与按维度的通过率报告。"""
    cache = model_cache if model_cache is not None else ModelCache(device=device)
    suite_puzzles = puzzles if puzzles is not None else build_tactical_puzzles(
        factory, seed=seed, per_category=per_category
    )

    cand_reports: dict[str, Any] = {}
    for spec in candidates:
        passed_total = 0
        by_cat: dict[str, dict[str, int]] = {}
        details: list[dict[str, Any]] = []

        for pz in suite_puzzles:
            random.seed(pz.battle_seed)
            np.random.seed(pz.battle_seed % (2**32 - 1))
            battle = pz.build_battle_fn(factory)
            agent = build_agent(
                spec,
                "A",
                battle.player_a,
                factory=factory,
                model_cache=cache,
                policy_seed=pz.battle_seed ^ 0x51A7,
                team_name=pz.team_name_a,
            )
            if pz.decision_kind == "replacement":
                decision = int(agent.choose_replacement(battle))
            else:
                decision = agent.choose_action(battle)

            ok, note = pz.evaluate_fn(battle, decision)
            if ok:
                passed_total += 1
            cat_bucket = by_cat.setdefault(pz.category, {"passed": 0, "total": 0})
            cat_bucket["total"] += 1
            if ok:
                cat_bucket["passed"] += 1
            details.append(
                {
                    "puzzle_id": pz.puzzle_id,
                    "category": pz.category,
                    "title": pz.title,
                    "passed": bool(ok),
                    "detail": note,
                }
            )

        total = len(suite_puzzles)
        cat_summary = {
            cat: {
                "passed": b["passed"],
                "total": b["total"],
                "pass_rate": (b["passed"] / b["total"]) if b["total"] > 0 else 0.0,
            }
            for cat, b in by_cat.items()
        }
        cand_reports[spec.name] = {
            "passed": passed_total,
            "total": total,
            "pass_rate": (passed_total / total) if total > 0 else 0.0,
            "by_category": cat_summary,
            "details": details,
        }

    return {
        "scoring_weight": 0.0,
        "note": "Independent tactical exam — does not affect Outcome-Only main leaderboard.",
        "seed": int(seed),
        "total_puzzles": len(suite_puzzles),
        "categories": list(dict.fromkeys(p.category for p in suite_puzzles)),
        "candidates": cand_reports,
    }


__all__ = [
    "DEFAULT_TACTICS_SEED",
    "TACTIC_CATEGORIES",
    "TacticalPuzzle",
    "build_tactical_puzzles",
    "run_tactical_suite",
]
