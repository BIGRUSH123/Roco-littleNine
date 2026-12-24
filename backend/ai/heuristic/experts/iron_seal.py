"""铁头海豹平衡队专用专家 —— 围绕"全场连击=2 / 治疗机器人 / 应对喂船长"。"""
from __future__ import annotations

from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action

FILTER = "泥吼牙"
HEAL_BOT = "圣剑-X"
ROUND_FISH = "圆号鱼"
COUNTER_DEFENSE = ("听桥", "有效预防")
THREAT_RATIO = 0.25
HEAL_BOT_SAFE_HP = 0.45


class IronSealExpert(RuleAgentV2):
    """铁头海豹：守住连击放大器、别浪费回合在治疗机器人身上。"""

    RULES = ("heal_bot_guard",)
    OPTIONAL_RULES = ("hold_filter", "cry_loop", "counter_scale")

    def __init__(self, *a, rules=None, **kw):
        super().__init__(*a, **kw)
        self.rules = set(self.RULES if rules is None else rules)
        self.last_rule = ""

    @property
    def _opp_team(self) -> str:
        return "B" if self.team == "A" else "A"

    def _legal(self, battle, i: int) -> bool:
        return battle.action_legality(self.team, Action(kind='skill', skill_index=i)).ok

    def _find(self, s, *names) -> int:
        for i, sk in enumerate(s.skills):
            if sk.name in names:
                return i
        return -1

    def _threatened(self, battle, s, opp) -> bool:
        dmg, _c, _i = self._best_hit(battle, opp, s)
        return dmg >= max(1, s.current_hp) * THREAT_RATIO

    def _enemy_has_cry(self, battle) -> bool:
        try:
            for eff in battle.get_opponent(self.team).active.active_effects:
                if getattr(eff, "name", "") == "聒噪":
                    return True
        except AttributeError:
            pass
        return False

    def _decide(self, battle):
        p = self.player
        s = p.active
        opp = battle.get_opponent(self.team).active
        if s is None or opp is None or s.is_fainted:
            return super()._decide(battle)

        if "counter_scale" in self.rules and self._threatened(battle, s, opp):
            i = self._find(s, *COUNTER_DEFENSE)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "counter_scale"
                return _skill_action(i)

        if "cry_loop" in self.rules and s.name.startswith(ROUND_FISH) \
                and not self._enemy_has_cry(battle):
            for i, sk in enumerate(s.skills):
                if not sk.is_attack and not sk.is_defense and self._legal(battle, i):
                    self.last_rule = "cry_loop"
                    return _skill_action(i)

        return super()._decide(battle)

    def _plan_candidates(self, battle, s, opp, table, st):
        cands = super()._plan_candidates(battle, s, opp, table, st)
        return self._filter(battle, s, cands, attr="skill_index")

    def _ev_candidates(self, battle, s, opp, table, st):
        cands = super()._ev_candidates(battle, s, opp, table, st)
        return self._filter(battle, s, cands, attr="index")

    def _filter(self, battle, s, cands, *, attr: str):
        hold = "hold_filter" in self.rules and s.name.startswith(FILTER)
        guard = "heal_bot_guard" in self.rules
        hp_ok = (s.current_hp / max(1, s.max_hp)) >= HEAL_BOT_SAFE_HP
        out = []
        for cand in cands:
            if getattr(cand, "kind", "") != "switch":
                out.append(cand)
                continue
            idx = getattr(cand, "switch_index", None)
            if idx is None:
                idx = getattr(cand, "index", None)
            name = ""
            try:
                name = self.player.team[idx].name if isinstance(idx, int) else ""
            except (IndexError, TypeError):
                name = ""
            if hold and name:
                continue
            if guard and hp_ok and name.startswith(HEAL_BOT):
                continue
            out.append(cand)
        return out
