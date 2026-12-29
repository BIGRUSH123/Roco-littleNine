"""backend/ai/heuristic/agent_v2.py — 基于社区 PVP 攻略经验重写的规则 AI（6v6），支持队伍策略配置。

经验来源（洛克王国世界社区攻略，2026-09 检索）：
1. 速度为王：先手权决定攻防次序（"优先堆速度，抢到先手可优先控场/爆发"）。
2. 斩杀优先：本回合能击杀对手时立即出手（快攻体系"一两个回合结束战斗"）。
3. 能量管理："初期避免直接使用高耗能大招"，低耗试探；能量不足最强攻击时先聚能。
4. 换宠时机：首发控场 → 次发爆发 → 尾发续航；只在 被杀威胁/对位无效 时轮换，
   杜绝无谓换人（换人有 tempo 成本）。
5. 强化推队：T0 思路——工具人/核心拿强化后"一招一个"；无斩杀窗口且能量富余
   时用强化技能堆增益。
6. 首发对位：伤害期望 + 速度 + 生存综合评分。
"""
from __future__ import annotations

import dataclasses
import random
from dataclasses import dataclass, field

from backend.ai.heuristic import belief, ev, plan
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
from backend.sim.sprite import Sprite

_WEAK_ATTACK_RATIO = 0.12
_PLAN_MAX_CANDIDATES = 7
_TRADE_MARGIN = 0.15
_PRESERVE_HOLD_RATIO = 0.35
_ANTI_SWITCH_LOOP = True
_DEFEND_THRESHOLD = 0.0
_SHIELD_READ_THRESHOLD = 0.30


def _leader_form_action(battle, team: str, sprite: Sprite, opp) -> Action:
    """进化之力：在多首领形态家族里挑对当前对手属性最优的形态。"""
    try:
        candidates = battle.item_variants(team)
    except AttributeError:
        return _ITEM_ACTION
    if len(candidates) <= 1:
        return _ITEM_ACTION
    opp_elements = tuple(getattr(opp.species, 'elements', ()) or ())
    if not opp_elements:
        return _ITEM_ACTION

    from backend.sim.resolver import _TYPE_CHART

    best_idx, best_score = 0, float('-inf')
    for idx, species in enumerate(candidates):
        score = 0.0
        for my_elem in (species.elements or ()):
            chart = _TYPE_CHART.get(my_elem, {})
            score += sum(chart.get(opp_elem, 1.0) for opp_elem in opp_elements)
        if score > best_score:
            best_idx, best_score = idx, score
    return _ITEM_ACTION if best_idx == 0 else Action(kind='item', variant=best_idx)


@dataclass(frozen=True)
class SpriteStrategy:
    """单只精灵的策略角色配置（role 仅作标签，行为由下列字段驱动）。"""

    role: str = "attack"
    lead: bool = False
    preserve: bool = False
    energy_hold: int = 0
    max_consecutive_switches: int = 5
    setup_min_gain: float = 6.0
    setup_safe_ratio: float = 0.65
    clock_weight: float = 0.0
    threat_switch_hp: float = 0.9
    switch_hp: float = 0.35
    ev_decide: bool = False
    risk_lambda: float = 0.0
    mix_temperature: float = 0.0
    trade_margin: float = field(default_factory=lambda: _TRADE_MARGIN)
    anti_switch_loop: bool = field(default_factory=lambda: _ANTI_SWITCH_LOOP)
    defend_threshold: float = field(default_factory=lambda: _DEFEND_THRESHOLD)
    shield_read_threshold: float = field(default_factory=lambda: _SHIELD_READ_THRESHOLD)
    status_counter: bool = True
    plan_depth: int = 1
    plan_responses: int = 3


@dataclass
class TeamStrategy:
    """整队策略：按精灵名（species name）查找配置，未命中用 default。"""

    name: str = ""
    sprites: dict[str, SpriteStrategy] = field(default_factory=dict)
    default: SpriteStrategy = field(default_factory=SpriteStrategy)

    def for_species(self, name: str) -> SpriteStrategy:
        return self.sprites.get(name, self.default)


class RuleAgentV2:
    """基于社区 PVP 攻略经验的规则 AI（可挂 TeamStrategy）。"""

    def __init__(self, team: str, player, strategy: TeamStrategy | None = None,
                 ev_params: ev.EVParams | None = None,
                 belief_params: belief.BeliefParams | None = None):
        self.team = team
        self.player = player
        self.strategy = strategy or TeamStrategy()
        self.ev_params = ev_params
        self.belief_params = belief_params
        self.last_ev: dict | None = None
        self.last_plan: dict | None = None
        self.last_setup: dict | None = None
        self.belief_provider = None
        self._switches = SwitchStreak()

    def _st(self, sprite: Sprite) -> SpriteStrategy:
        return self.strategy.for_species(sprite.name)

    def _safe_bench(self, battle, player) -> list[int]:
        """可安全上场的替补索引：跳过换上场就会被印记进场伤害打死的。"""
        out = []
        for idx in player.alive_sprites:
            if idx == player.active_index:
                continue
            target = player.team[idx]
            if switch_in_damage(battle, self.team, target) < target.current_hp:
                out.append(idx)
        return out

    def _ev_candidates(self, battle, s, opp, table, st: SpriteStrategy) -> list:
        out: list[ev.Candidate] = []
        may_switch = not self._switches.blocked(st.max_consecutive_switches)
        attack_idx = {i for i, _dmg, _cost in table}
        for i, dmg, cost in table:
            if dmg >= opp.current_hp * _WEAK_ATTACK_RATIO or (
                    cost <= s.energy - 4 and s.energy >= st.energy_hold):
                out.append(ev.Candidate('skill', i, s.skills[i].name))
        for i, skill in enumerate(s.skills):
            if i in attack_idx or skill.cooldown > 0 or skill.sealed:
                continue
            if skill.energy_cost > s.energy:
                continue
            out.append(ev.Candidate('skill', i, skill.name))
        if may_switch:
            for idx in self._safe_bench(battle, self.player):
                out.append(ev.Candidate('switch', idx, f"→{self.player.team[idx].name}"))
        if not gather_is_noop(s):
            out.append(ev.Candidate('gather', 0, "聚能"))
        return out

    def _candidate_action(self, cand: ev.Candidate) -> Action:
        if cand.kind == 'skill':
            return _skill_action(cand.index)
        if cand.kind == 'switch':
            return _switch_action(cand.index)
        return _GATHER_ACTION

    def _plan_candidates(self, battle, s, opp, table, st: SpriteStrategy) -> list:
        attack_dmg = {i: dmg for i, dmg, _cost in table}
        may_switch = not self._switches.blocked(st.max_consecutive_switches)
        scored: list[tuple[float, Action]] = []
        for i, skill in enumerate(s.skills):
            if skill.cooldown > 0 or skill.sealed or skill.energy_cost > s.energy:
                continue
            score = float(attack_dmg.get(i, 0))
            scored.append((score, _skill_action(i)))
        if may_switch:
            for idx in self._safe_bench(battle, self.player):
                scored.append((0.0, _switch_action(idx)))
        scored.sort(key=lambda x: -x[0])
        out = [act for _score, act in scored[:_PLAN_MAX_CANDIDATES]]
        if not gather_is_noop(s):
            out.append(_GATHER_ACTION)
        return out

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

    def _best_matchup(self, battle, bench_indices, defender: Sprite):
        best_idx, best_dmg = -1, -1.0
        p = self.player
        for idx in bench_indices:
            sprite = p.team[idx]
            dmg, _, _ = self._best_hit(battle, sprite, defender)
            score = dmg + sprite.current_hp * 0.08
            if score > best_dmg:
                best_dmg = score
                best_idx = idx
        return best_idx, best_dmg

    def choose_lead(self, battle) -> int:
        p = self.player
        opp_lead = battle.get_opponent(self.team).active
        alive = [i for i, s in enumerate(p.team) if not s.is_fainted]
        leads = [i for i in alive if self._st(p.team[i]).lead]
        candidates = leads if leads else alive
        best_idx, best_score = candidates[0] if candidates else 0, -1e9
        for i in candidates:
            s = p.team[i]
            dmg, _, _ = self._best_hit(battle, s, opp_lead)
            dmg_ratio = dmg / max(1, opp_lead.current_hp)
            speed_win = 1 if s.effective_stat('speed') >= opp_lead.effective_stat('speed') else 0
            bulk = s.current_hp + s.effective_stat('def') + s.effective_stat('sp_def')
            score = dmg_ratio * 2.0 + speed_win * 0.2 + bulk / 1500.0
            if score > best_score:
                best_score = score
                best_idx = i
        return best_idx

    def choose_action(self, battle):
        active = self.player.active
        forced = bool(getattr(active, "is_fainted", False))
        action = self._decide(battle)
        self._switches.note(battle, action, forced=forced)
        return action

    def _decide(self, battle):
        p = self.player
        s = p.active
        opp_player = battle.get_opponent(self.team)
        opp = opp_player.active
        opp_team = opponent_team(self.team)
        st = self._st(s)
        may_switch = not self._switches.blocked(st.max_consecutive_switches)

        if s.is_fainted:
            replacement = p.find_replacement()
            if replacement is not None:
                return _switch_action(replacement)
            return _GATHER_ACTION

        item = p.item
        if (item and item.can_use(battle.turn) and item.name == '进化之力'
                and should_evolve(battle, self.team, s)):
            return _leader_form_action(battle, self.team, s, opp)

        has_charging = getattr(s, '_charging', False)
        if has_charging:
            from backend.sim.traits import get_trait
            h = get_trait(s)
            free_charge = h and h.name in ('游弋', '嫉妒')
            charged_idx, charged_skill = battle._charged_skill(s)
            if charged_skill is not None:
                return _skill_action(charged_idx)
            if not free_charge:
                replacement = p.find_replacement()
                if replacement is not None:
                    return _switch_action(replacement)
                return _GATHER_ACTION

        table = [(i, dmg, cost) for (i, dmg, cost) in self._attack_table(battle, s, opp)
                 if cost <= s.energy]
        opp_best, _, _ = self._best_hit(battle, opp, s)
        my_speed_first = moves_first(battle, s, self.team, opp, opp_team)
        hp_ratio = s.current_hp / max(1, s.max_hp)
        best_dmg = max((dmg for _i, dmg, _c in table), default=0)
        my_tick_death = 0 < s.current_hp <= predict_turn_end_damage(battle, s, self.team)
        opp_reacting = opponent_likely_switch(battle, self.team, opp_player, best_dmg)

        dies_before_acting = opp_best >= s.current_hp > 0 and not my_speed_first
        kills = []
        for i, dmg, cost in table:
            total = dmg + starfall_bonus(battle, s, opp, s.skills[i], opp_team)
            if total >= opp.current_hp > 0:
                kills.append((i, total, cost))
        if kills and not dies_before_acting:
            kills.sort(key=lambda x: (x[2], -x[1]))
            return _skill_action(kills[0][0])
        if kills and dies_before_acting:
            their_ratio = opp.current_hp / max(1, opp.max_hp)
            trade_ok = (their_ratio - hp_ratio) >= st.trade_margin
            if trade_ok and not (st.preserve and hp_ratio > _PRESERVE_HOLD_RATIO):
                kills.sort(key=lambda x: (x[2], -x[1]))
                return _skill_action(kills[0][0])

        if item and item.can_use(battle.turn) and should_use_photosynthesis(battle, self.team, s):
            return _ITEM_ACTION

        wish = (wish_decision(battle, self.team, s, opp, best_dmg)
                if item and item.can_use(battle.turn) and item.name == '愿力'
                and not opp_reacting else '')
        if wish == 'kill' and not dies_before_acting:
            return _ITEM_ACTION

        if st.defend_threshold > 0 and not kills:
            if opp_best >= s.current_hp * st.defend_threshold:
                defs = [sk for sk in s.skills
                        if sk.is_defense and sk.cooldown <= 0 and not sk.sealed
                        and sk.energy_cost <= s.energy]
                if defs:
                    from backend.ai.heuristic.ev import defense_reduction as _dr

                    best = max(defs, key=lambda sk: (_dr(sk), -sk.energy_cost))
                    return _skill_action(s.skills.index(best))

        speed_ok = (not my_speed_first) or st.preserve
        direct_threat = (opp_best >= s.current_hp > 0 and hp_ratio < st.threat_switch_hp
                         and speed_ok)
        if direct_threat or my_tick_death:
            bench = self._safe_bench(battle, p)
            if bench:
                idx, _ = self._best_matchup(battle, bench, opp)
                if idx >= 0:
                    return _switch_action(idx)

        if wish == 'better':
            return _ITEM_ACTION

        if st.ev_decide:
            candidates = self._ev_candidates(battle, s, opp, table, st)
            if candidates:
                params = (self.ev_params if self.ev_params is not None
                          else ev.EVParams(risk_lambda=st.risk_lambda))
                picked, evs, dist = ev.choose(
                    battle, s, p, opp_player, candidates, self.team,
                    params=params,
                    belief_params=self.belief_params,
                    temperature=st.mix_temperature, my_best_dmg=best_dmg,
                    rng=random,
                    belief_override=(self.belief_provider(battle)
                                     if self.belief_provider is not None else None),
                )
                self.last_ev = {"picked": str(picked), "evs": {str(k): v for k, v in evs.items()},
                                "belief": dist}
                return self._candidate_action(picked)

        if st.status_counter and not kills and table:
            threatened = best_dmg >= max(1, opp.current_hp) * st.shield_read_threshold
            their_shield = [sk for sk in opp.skills
                            if sk.is_defense and sk.cooldown <= 0 and not sk.sealed
                            and sk.energy_cost <= opp.energy]
            if threatened and their_shield:
                cands = [sk for sk in s.skills
                         if sk.counter == '防御' and sk.cooldown <= 0 and not sk.sealed
                         and sk.energy_cost <= s.energy]
                if cands:
                    best = max(cands, key=lambda sk: -sk.energy_cost)
                    return _skill_action(s.skills.index(best))

        if st.setup_min_gain > 0 and table:
            if best_dmg < opp.current_hp * _WEAK_ATTACK_RATIO:
                opp_best, _, _ = self._best_hit(battle, opp, s)
                if opp_best < s.current_hp * st.setup_safe_ratio:
                    buff_i = best_self_buff_skill_index(
                        battle, s, min_gain=st.setup_min_gain,
                        usable=lambda i, _sk: battle.action_legality(
                            self.team, Action(kind='skill', skill_index=i)).ok)
                    if buff_i >= 0:
                        self.last_setup = {"skill": s.skills[buff_i].name,
                                           "best_dmg": best_dmg,
                                           "opp_hp": opp.current_hp}
                        return _skill_action(buff_i)

        if st.plan_depth > 0:
            cands = self._plan_candidates(battle, s, opp, table, st)
            if st.clock_weight:
                from backend.ai.heuristic.value import DEFAULT_PARAMS as _VALUE_PARAMS
                plan_params = dataclasses.replace(_VALUE_PARAMS,
                                                  clock_hp_weight=st.clock_weight)
            else:
                plan_params = None
            picked, info = plan.choose(battle, self.team, cands, plies=st.plan_depth,
                                       k_responses=st.plan_responses, rng=random,
                                       params=plan_params)
            self.last_plan = info
            if picked is not None:
                return picked

        if table:
            table.sort(key=lambda x: (-x[1], x[2]))
            i, dmg, cost = table[0]
            if dmg >= opp.current_hp * _WEAK_ATTACK_RATIO or (
                cost <= s.energy - 4 and s.energy >= st.energy_hold
            ):
                return _skill_action(i)

        just_entered = battle.turn - getattr(s, 'entry_turn', 0) <= 1
        if may_switch and hp_ratio < st.switch_hp and not (just_entered and st.anti_switch_loop):
            bench = self._safe_bench(battle, p)
            if bench:
                idx, bench_dmg = self._best_matchup(battle, bench, opp)
                my_dmg = table[0][1] if table else 0
                if idx >= 0 and bench_dmg > my_dmg * 1.3:
                    return _switch_action(idx)

        if gather_is_noop(s):
            idx = first_usable_skill_index(battle, self.team, s)
            if idx >= 0:
                return _skill_action(idx)
        return _GATHER_ACTION

    def choose_replacement(self, battle) -> int:
        p = self.player
        opponent = battle.get_opponent(self.team).active
        alive = self._safe_bench(battle, p) or [
            i for i in p.alive_sprites if i != p.active_index]
        best_idx, best_score = -1, -1.0
        for idx in alive:
            sprite = p.team[idx]
            dmg, _, _ = self._best_hit(battle, sprite, opponent)
            score = dmg + sprite.current_hp * 0.1
            if self._st(sprite).preserve and dmg < opponent.current_hp:
                score *= 0.5
            if score > best_score:
                best_score = score
                best_idx = idx
        return best_idx if best_idx >= 0 else (alive[0] if alive else -1)

    def on_game_end(self, winner: str) -> None:
        pass
