"""backend/ai/heuristic/agent_v3.py — RuleAgentV3：把社区 PVP 攻略的战术层落成规则流水线。"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from backend.ai.heuristic import plan
from backend.ai.heuristic.item_policy import should_evolve, should_use_photosynthesis, wish_decision
from backend.ai.heuristic.tactics import (
    moves_first,
    opponent_likely_switch,
    opponent_team,
    predict_turn_end_damage,
    starfall_bonus,
    switch_in_damage,
)
from backend.sim.action import Action
from backend.sim.agent import (
    _GATHER_ACTION,
    _ITEM_ACTION,
    SwitchStreak,
    _skill_action,
    _switch_action,
    best_self_buff_skill_index,
    first_usable_skill_index,
    gather_is_noop,
)
from backend.sim.battleskill import SkillUse
from backend.sim.skill_ir import SkillProfile, skill_profile, total_buff_steps
from backend.sim.sprite import Sprite

_WEAK_ATTACK_RATIO = 0.12
_PLAN_MAX_CANDIDATES = 7
_TRADE_MARGIN = 0.15
_PRESERVE_HOLD_RATIO = 0.35


@dataclass
class V3Params:
    """V3 新增规则的阈值（集中可调；None/0 = 关闭该规则）。"""

    defend_lethal_ratio: float = 0.0
    rotate_weak_ratio: float = 0.18
    rotate_gain: float = 1.35
    rotate_safe_ratio: float = 0.55
    rotate_cooldown_turns: int = 1
    dispel_buff_threshold: float = 8.0
    pressure_energy_high: int = 6
    utility_max_damage_ratio: float = 0.35
    setup_safe_ratio: float = 0.65
    max_consecutive_switches: int = 5
    setup_min_gain: float = 6.0
    closer_hold_alive: int = 3
    read_window: int = 3
    read_burst_ratio: float = 0.35
    read_control_count: int = 2
    interrupt_on_charge: bool = True


@dataclass
class _OpponentModel:
    """读牌：只统计公开可观测的对手行为，不做隐藏信息推断。"""

    turns: int = 0
    switches: int = 0
    defenses: int = 0
    statuses: int = 0
    max_hit_ratio: float = 0.0

    def mode(self, window: int, burst_ratio: float, control_count: int) -> str:
        if self.turns < window:
            return "unknown"
        if self.max_hit_ratio >= burst_ratio:
            return "burst"
        if (self.defenses + self.statuses) >= control_count:
            return "stall"
        if self.switches >= 2:
            return "control"
        return "unknown"


class RuleAgentV3:
    """社区 PVP 攻略规则层（6v6）。"""

    def __init__(self, team: str, player, strategy: Any | None = None,
                 params: V3Params | None = None):
        self.team = team
        self.player = player
        self.strategy = strategy
        self.params = params or V3Params()
        self.opp_model = _OpponentModel()
        self.last_rule: str = ""
        self._switches = SwitchStreak()
        self.last_read: str = "unknown"
        self._last_seen_turn: int = -1
        self._last_hp: int = 0
        self._last_active: str = ""

    def _st(self, sprite: Sprite):
        if self.strategy is None:
            return None
        fn = getattr(self.strategy, "for_species", None)
        return fn(sprite.name) if callable(fn) else None

    def _role(self, sprite: Sprite) -> str:
        st = self._st(sprite)
        return str(getattr(st, "role", "attack") or "attack") if st is not None else "attack"

    def _flag(self, sprite: Sprite, name: str, default):
        st = self._st(sprite)
        return getattr(st, name, default) if st is not None else default

    def is_closer(self, sprite: Sprite) -> bool:
        return self._role(sprite) == "closer"

    def _attack_table(self, battle, attacker: Sprite, defender: Sprite):
        table = []
        for i, skill in enumerate(attacker.skills):
            if not skill.is_attack:
                continue
            if not battle.action_legality(self.team, Action(kind='skill', skill_index=i)).ok:
                continue
            dmg, _ = battle._resolver.calc_damage(
                attacker, defender, SkillUse(battle_skill=skill, skill_index=i),
                battle.globals, attacker_team=self.team,
            )
            table.append((i, dmg, skill.energy_cost))
        return table

    def _best_hit(self, battle, attacker: Sprite, defender: Sprite):
        table = self._attack_table(battle, attacker, defender)
        if not table:
            return 0, 0, -1
        i, dmg, cost = max(table, key=lambda x: (x[1], -x[2]))
        return dmg, cost, i

    def _safe_bench(self, battle, player) -> list[int]:
        out = []
        for idx in player.alive_sprites:
            if idx == player.active_index:
                continue
            target = player.team[idx]
            if switch_in_damage(battle, self.team, target) < target.current_hp:
                out.append(idx)
        return out

    def _usable(self, sprite: Sprite, idx: int):
        skill = sprite.skills[idx]
        if skill.cooldown > 0 or skill.sealed:
            return None
        if skill.energy_cost > sprite.energy:
            return None
        return skill

    def _skill_type(self, battle, name: str) -> str:
        getter = getattr(battle, "_get_skill_record", None)
        if getter is not None and name:
            try:
                return getter(name).skill_type or ""
            except (KeyError, FileNotFoundError, ValueError, AttributeError, TypeError):
                pass
        for player in (battle.player_a, battle.player_b):
            for sprite in player.team:
                for skill in sprite.skills or ():
                    if skill.name == name:
                        return skill.skill_type
        return ""

    def _observe(self, battle) -> None:
        turn = getattr(battle, "turn", 0)
        if turn == self._last_seen_turn:
            return
        self._last_seen_turn = turn

        entries = getattr(battle, "log", None) or []
        if entries:
            rec = entries[-1]
            their = getattr(rec, "action_b" if self.team == "A" else "action_a", None)
            if their is not None:
                self.opp_model.turns += 1
                kind = getattr(their, "kind", "")
                if kind == "switch":
                    self.opp_model.switches += 1
                elif kind == "skill":
                    stype = self._skill_type(battle, getattr(their, "skill_name", ""))
                    if stype == "防御":
                        self.opp_model.defenses += 1
                    elif stype == "状态":
                        self.opp_model.statuses += 1

        me = self.player.active
        if me is not None:
            if me.name == self._last_active and self._last_hp > me.current_hp:
                taken = self._last_hp - me.current_hp
                if me.max_hp > 0:
                    self.opp_model.max_hit_ratio = max(
                        self.opp_model.max_hit_ratio, taken / me.max_hp)
            self._last_active = me.name
            self._last_hp = me.current_hp

    def choose_lead(self, battle) -> int:
        p = self.player
        opp_lead = battle.get_opponent(self.team).active
        alive = [i for i, s in enumerate(p.team) if not s.is_fainted]
        leads = [i for i in alive if self._flag(p.team[i], "lead", False)]
        candidates = leads or [i for i in alive if not self.is_closer(p.team[i])] or alive
        best_idx, best_score = (candidates[0] if candidates else 0), -1e9
        for i in candidates:
            s = p.team[i]
            dmg, _, _ = self._best_hit(battle, s, opp_lead)
            dmg_ratio = dmg / max(1, opp_lead.current_hp)
            speed_win = 1 if s.effective_stat("speed") >= opp_lead.effective_stat("speed") else 0
            bulk = s.current_hp + s.effective_stat("def") + s.effective_stat("sp_def")
            score = dmg_ratio * 2.0 + speed_win * 0.2 + bulk / 1500.0
            if score > best_score:
                best_score, best_idx = score, i
        return best_idx

    def choose_action(self, battle):
        active = self.player.active
        forced = bool(getattr(active, "is_fainted", False))
        action = self._decide(battle)
        self._switches.note(battle, action, forced=forced)
        return action

    def _decide(self, battle):
        self._observe(battle)
        p = self.player
        s = p.active
        opp_player = battle.get_opponent(self.team)
        opp = opp_player.active
        opp_team = opponent_team(self.team)
        pr = self.params

        if s is None:
            return _GATHER_ACTION

        if s.is_fainted:
            idx = self._pick_replacement(battle, opp)
            self.last_rule = "faint_switch"
            return _switch_action(idx) if idx >= 0 else _GATHER_ACTION

        item = p.item
        if (item and item.can_use(battle.turn) and item.name == "进化之力"
                and should_evolve(battle, self.team, s)):
            return self._leader_form_action(battle, s, opp)

        if getattr(s, "_charging", False):
            charged_idx, charged_skill = battle._charged_skill(s)
            if charged_skill is not None:
                self.last_rule = "release_charge"
                return _skill_action(charged_idx)
            rep = self._pick_replacement(battle, opp)
            self.last_rule = "charge_switch"
            return _switch_action(rep) if rep >= 0 else _GATHER_ACTION

        table = [(i, dmg, cost) for (i, dmg, cost) in self._attack_table(battle, s, opp)
                 if cost <= s.energy]
        opp_best, _, _ = self._best_hit(battle, opp, s)
        my_speed_first = moves_first(battle, s, self.team, opp, opp_team)
        hp_ratio = s.current_hp / max(1, s.max_hp)
        best_dmg = max((dmg for _i, dmg, _c in table), default=0)
        my_tick_death = 0 < s.current_hp <= predict_turn_end_damage(battle, s, self.team)
        opp_reacting = opponent_likely_switch(battle, self.team, opp_player, best_dmg)
        mode = self.opp_model.mode(pr.read_window, pr.read_burst_ratio, pr.read_control_count)
        self.last_read = mode
        may_switch = not self._switches.blocked(pr.max_consecutive_switches)

        def emit(rule: str, action: Action) -> Action:
            self.last_rule = rule
            return action

        dies_before_acting = opp_best >= s.current_hp > 0 and not my_speed_first
        kills = []
        for i, dmg, cost in table:
            total = dmg + starfall_bonus(battle, s, opp, s.skills[i], opp_team)
            if total >= opp.current_hp > 0:
                kills.append((i, total, cost))
        if kills and not dies_before_acting:
            kills.sort(key=lambda x: (x[2], -x[1]))
            return emit("kill", _skill_action(kills[0][0]))
        if kills and dies_before_acting:
            their_ratio = opp.current_hp / max(1, opp.max_hp)
            if (their_ratio - hp_ratio) >= _TRADE_MARGIN and not (
                    self._flag(s, "preserve", False) and hp_ratio > _PRESERVE_HOLD_RATIO):
                kills.sort(key=lambda x: (x[2], -x[1]))
                return emit("trade_kill", _skill_action(kills[0][0]))

        if (pr.defend_lethal_ratio > 0 and mode in ("burst", "control") and not kills
                and opp_best >= s.current_hp * pr.defend_lethal_ratio):
            defs = [i for i in range(len(s.skills))
                    if (sk := self._usable(s, i)) is not None and sk.is_defense]
            if defs:
                return emit("defend_read", _skill_action(defs[0]))

        if not kills and table:
            threatened = best_dmg >= max(1, opp.current_hp) * 0.30
            their_shield = [sk for sk in opp.skills
                            if sk.is_defense and sk.cooldown <= 0 and not sk.sealed
                            and sk.energy_cost <= opp.energy]
            if threatened and their_shield:
                cands = [(i, skill_profile(battle, s.skills[i]))
                         for i in range(len(s.skills))
                         if (sk := self._usable(s, i)) is not None and sk.counter == "防御"]
                cands = [(i, prof) for i, prof in cands
                         if prof.self_buff_on_counter > 0 or prof.abnorms or prof.opp_debuff_value > 0]
                if cands:
                    i, _prof = max(cands, key=lambda x: (
                        x[1].self_buff_on_counter + x[1].opp_debuff_value
                        + sum(v for _n, v in x[1].abnorms), -s.skills[x[0]].energy_cost))
                    return emit("counter_shield", _skill_action(i))

        if pr.interrupt_on_charge and getattr(opp, "_charging", False):
            for i in range(len(s.skills)):
                sk = self._usable(s, i)
                if sk is None:
                    continue
                prof = skill_profile(battle, sk)
                if prof.interrupts or prof.locks:
                    return emit("interrupt", _skill_action(i))

        speed_ok = (not my_speed_first) or self._flag(s, "preserve", False)
        direct_threat = (opp_best >= s.current_hp > 0
                         and hp_ratio < self._flag(s, "threat_switch_hp", 0.9) and speed_ok)
        if direct_threat or my_tick_death:
            idx = self._pick_replacement(battle, opp)
            if idx >= 0:
                return emit("retreat", _switch_action(idx))

        if item and item.can_use(battle.turn) and should_use_photosynthesis(battle, self.team, s):
            return emit("photosynthesis", _ITEM_ACTION)

        wish = (wish_decision(battle, self.team, s, opp, best_dmg)
                if item and item.can_use(battle.turn) and item.name == "愿力"
                and not opp_reacting else "")
        if wish == "kill" and not dies_before_acting:
            return emit("wish_kill", _ITEM_ACTION)
        if wish == "better":
            return emit("wish_better", _ITEM_ACTION)

        plan_depth = int(self._flag(s, "plan_depth", 1) or 0)
        if plan_depth > 0:
            cands = self._plan_candidates(battle, s, table, opp)
            picked, _info = plan.choose(
                battle, self.team, cands, plies=plan_depth,
                k_responses=int(self._flag(s, "plan_responses", 3) or 3), rng=random)
            if picked is not None:
                self.last_rule = "plan"
                return picked

        if table:
            table.sort(key=lambda x: (-x[1], x[2]))
            i, dmg, cost = table[0]
            hold = int(self._flag(s, "energy_hold", 0) or 0)
            if dmg >= opp.current_hp * _WEAK_ATTACK_RATIO or (
                    cost <= s.energy - 4 and s.energy >= hold):
                return emit("attack", _skill_action(i))

        setup = self._try_setup(battle, s, opp, opp_best, mode)
        if setup is not None:
            return emit("setup", _skill_action(setup))

        rotate = (self._try_rotate(battle, s, opp, opp_player, best_dmg, hp_ratio)
                  if may_switch else None)
        if rotate is not None:
            return emit("rotate", _switch_action(rotate))

        if gather_is_noop(s):
            idx = first_usable_skill_index(battle, self.team, s)
            if idx >= 0:
                return emit("attack", _skill_action(idx))

        return emit("gather", _GATHER_ACTION)

    def _leader_form_action(self, battle, sprite: Sprite, opp) -> Action:
        try:
            candidates = battle.item_variants(self.team)
        except AttributeError:
            return _ITEM_ACTION
        if len(candidates) <= 1:
            return _ITEM_ACTION
        opp_elements = tuple(getattr(opp.species, "elements", ()) or ())
        if not opp_elements:
            return _ITEM_ACTION
        from backend.sim.resolver import _TYPE_CHART

        best_idx, best_score = 0, float("-inf")
        for idx, species in enumerate(candidates):
            score = 0.0
            for my_elem in (species.elements or ()):
                chart = _TYPE_CHART.get(my_elem, {})
                score += sum(chart.get(opp_elem, 1.0) for opp_elem in opp_elements)
            if score > best_score:
                best_idx, best_score = idx, score
        return _ITEM_ACTION if best_idx == 0 else Action(kind="item", variant=best_idx)

    def _try_rotate(self, battle, s: Sprite, opp, opp_player, best_dmg: int,
                    hp_ratio: float) -> int | None:
        pr = self.params
        _ = opp_player
        if pr.rotate_gain <= 0:
            return None
        if best_dmg >= opp.current_hp * pr.rotate_weak_ratio:
            return None
        if self._flag(s, "preserve", False) and hp_ratio > _PRESERVE_HOLD_RATIO:
            return None
        if 0 < opp.current_hp <= predict_turn_end_damage(battle, opp, opponent_team(self.team)):
            return None
        just_entered = battle.turn - getattr(s, "entry_turn", 0) <= pr.rotate_cooldown_turns
        if just_entered:
            return None
        opp_best, _, _ = self._best_hit(battle, opp, s)
        bench = [i for i in self._safe_bench(battle, self.player)
                 if not self._is_held_closer(battle, self.player.team[i])]
        if not bench:
            return None
        best_idx, best_dmg_bench = -1, -1.0
        for idx in bench:
            cand = self.player.team[idx]
            dmg, _, _ = self._best_hit(battle, cand, opp)
            incoming = opp_best
            if incoming >= cand.current_hp * pr.rotate_safe_ratio:
                continue
            if dmg > best_dmg_bench:
                best_idx, best_dmg_bench = idx, dmg
        if best_idx < 0:
            return None
        if best_dmg_bench >= max(1.0, best_dmg) * pr.rotate_gain:
            return best_idx
        return None

    def _try_setup(self, battle, s: Sprite, opp, opp_best: int, mode: str) -> int | None:
        pr = self.params
        if pr.setup_min_gain <= 0:
            return None
        if mode == "burst":
            return None
        if opp_best >= s.current_hp * pr.setup_safe_ratio:
            return None
        if s.energy < 3:
            return None
        return best_self_buff_skill_index(
            battle, s, min_gain=pr.setup_min_gain,
            usable=lambda i, _sk: self._usable(s, i) is not None) or None

    def _is_held_closer(self, battle, sprite: Sprite) -> bool:
        if not self.is_closer(sprite):
            return False
        opp_alive = len([x for x in battle.get_opponent(self.team).team if not x.is_fainted])
        return opp_alive >= self.params.closer_hold_alive

    def _pick_replacement(self, battle, opp) -> int:
        p = self.player
        bench = self._safe_bench(battle, p) or [i for i in p.alive_sprites
                                               if i != p.active_index]
        if not bench:
            return -1
        best_idx, best_score = -1, -1.0
        for idx in bench:
            cand = p.team[idx]
            dmg, _, _ = self._best_hit(battle, cand, opp)
            score = dmg + cand.current_hp * 0.1
            if self._is_held_closer(battle, cand):
                score *= 0.5
            elif self.is_closer(cand) and dmg >= opp.current_hp > 0:
                score += dmg
            if self._flag(cand, "preserve", False) and dmg < opp.current_hp:
                score *= 0.5
            if score > best_score:
                best_score, best_idx = score, idx
        return best_idx if best_idx >= 0 else bench[0]

    def _utility_score(self, battle, prof: SkillProfile, s: Sprite, opp, mode: str) -> float:
        val = 0.0
        opp_buffs = total_buff_steps(opp)
        if prof.dispels_opp and opp_buffs > 0:
            val += 2.0 + opp_buffs * 0.12
        if prof.opp_debuff_value > 0:
            val += prof.opp_debuff_value * 0.15
        if prof.opp_energy_drain:
            val += prof.opp_energy_drain * (1.5 if opp.energy >= self.params.pressure_energy_high
                                            else 0.4)
        if prof.opp_energy_cost_pressure:
            val += prof.opp_energy_cost_pressure * (1.2 if opp.energy >=
                                                    self.params.pressure_energy_high else 0.3)
        if prof.steals:
            val += 1.5
        if prof.self_buff_value > 0:
            opp_best, _, _ = self._best_hit(battle, opp, s)
            safe = opp_best < s.current_hp * self.params.setup_safe_ratio
            if safe or mode == "stall":
                val += prof.self_buff_value * 0.5
            elif prof.doubles_buffs:
                val += prof.self_buff_value * 0.2
        if prof.heals or prof.life_drain:
            val += 2.0 * (1.0 - s.current_hp / max(1, s.max_hp))
        if prof.interrupts or prof.locks:
            val += 1.0
        return val

    def _plan_candidates(self, battle, s: Sprite, table, opp) -> list:
        attack_dmg = {i: dmg for i, dmg, _cost in table}
        mode = self.last_read
        my_best = max((dmg for _i, dmg, _c in table), default=1)
        attacks: list[tuple[float, object]] = []
        others: list[tuple[float, object]] = []
        for i, skill in enumerate(s.skills):
            if skill.cooldown > 0 or skill.sealed or skill.energy_cost > s.energy:
                continue
            prof = skill_profile(battle, skill)
            utility = self._utility_score(battle, prof, s, opp, mode)
            score = float(attack_dmg.get(i, 0)) + 6.0 * utility
            (attacks if skill.is_attack else others).append((score, _skill_action(i)))
        scored = sorted(attacks, key=lambda x: -x[0]) + sorted(others, key=lambda x: -x[0])
        opp_best, _, _ = self._best_hit(battle, opp, s)
        if not self._switches.blocked(self.params.max_consecutive_switches):
            for idx in self._safe_bench(battle, self.player):
                cand = self.player.team[idx]
                dmg, _, _ = self._best_hit(battle, cand, opp)
                if opp_best >= cand.current_hp * self.params.rotate_safe_ratio:
                    continue
                if self._is_held_closer(battle, cand):
                    continue
                gain = dmg / max(1.0, float(my_best))
                scored.append((min(20.0, 10.0 * gain), _switch_action(idx)))
        cap = max(_PLAN_MAX_CANDIDATES, len(attacks) + 1)
        out = [act for _score, act in scored[:cap]]
        if not gather_is_noop(s):
            out.append(_GATHER_ACTION)
        return out

    def choose_replacement(self, battle) -> int:
        opp = battle.get_opponent(self.team).active
        return self._pick_replacement(battle, opp)

    def on_game_end(self, winner: str) -> None:
        pass
