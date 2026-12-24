"""新地武专用专家 —— "防御 → 应对成功 → 永久滚雪球"。"""
from __future__ import annotations

import dataclasses

from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action

COUNTER_PAYOFF = ("能量守恒", "听桥", "有效预防", "硬化")
INVEST_SKILLS = ("轴承支撑", "能量守恒")
THREAT_RATIO = 0.25
INVEST_TURNS = 4


class GroundWuExpert(RuleAgentV2):
    """新地武：把防御技当铺垫用，滚"应对成功"的永久收益。"""

    RULES = ("off_status_counter",)
    OPTIONAL_RULES = ("counter_setup", "invest_cost", "off_trade")

    def __init__(self, *a, rules=None, **kw):
        super().__init__(*a, **kw)
        self.rules = set(self.RULES if rules is None else rules)
        self.last_rule = ""
        self._apply_team_overrides()

    def _apply_team_overrides(self) -> None:
        st = getattr(self, "strategy", None)
        if st is None:
            return
        overrides: dict[str, object] = {}
        if "off_status_counter" in self.rules:
            overrides["status_counter"] = False
        if "off_trade" in self.rules:
            overrides["trade_margin"] = 1e9
        if not overrides:
            return
        try:
            st.sprites = {k: dataclasses.replace(v, **overrides)
                          for k, v in (st.sprites or {}).items()}
            st.default = dataclasses.replace(st.default, **overrides)
        except Exception:  # noqa: BLE001
            pass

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

    def _decide(self, battle):
        s = self.player.active
        opp = battle.get_opponent(self.team).active
        if s is None or opp is None or s.is_fainted:
            return super()._decide(battle)

        if "invest_cost" in self.rules and battle.turn <= INVEST_TURNS:
            i = self._find(s, *INVEST_SKILLS)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "invest_cost"
                return _skill_action(i)

        if "counter_setup" in self.rules and self._threatened(battle, s, opp):
            i = self._find(s, *COUNTER_PAYOFF)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "counter_setup"
                return _skill_action(i)

        return super()._decide(battle)
