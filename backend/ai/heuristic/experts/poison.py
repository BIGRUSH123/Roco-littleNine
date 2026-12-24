"""首领毒专用专家 —— 围绕"中毒层数"这条换算链。"""
from __future__ import annotations

from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action

POISON = "中毒"
POISON_MARK = "中毒印记"
SPREADERS = ("琉璃水母",)
VENOM_SKILL = "毒液渗透"
FREE_WATER = "甩水"
POISON_SKILLS = ("毒孢子", "疫病吐息", "毒囊")
CONVERTER = "裘卡"
SPREAD_MIN_MARKS = 1
SPREAD_MIN_POISON = 3
HOLD_POISON = 4


def mark_stacks(battle, team: str, name: str) -> int:
    try:
        for mark in battle.globals.mark_effects.get(team, []) or []:
            if getattr(mark, "name", "") == name:
                return int(getattr(mark, "stacks", 0) or 0)
    except AttributeError:
        pass
    return 0


def abnormal_stacks(sprite, name: str) -> int:
    try:
        return int(sprite.get_stacks(name))
    except Exception:  # noqa: BLE001
        return 0


class PoisonExpert(RuleAgentV2):
    """首领毒：铺中毒 → 白嫖毒液渗透；用扩散侵蚀把印记变成中毒层。"""

    RULES = ("venom_cheap", "water_spreads", "spread_poison", "hold_converter")

    def __init__(self, *a, rules=None, **kw):
        super().__init__(*a, **kw)
        self.rules = set(self.RULES if rules is None else rules)
        self.last_rule = ""

    @property
    def _opp_team(self) -> str:
        return "B" if self.team == "A" else "A"

    def _opp_poison(self, battle) -> int:
        return abnormal_stacks(battle.get_opponent(self.team).active, POISON)

    def _opp_marks(self, battle) -> int:
        return mark_stacks(battle, self._opp_team, POISON_MARK)

    def _legal(self, battle, i: int) -> bool:
        return battle.action_legality(self.team, Action(kind='skill', skill_index=i)).ok

    def _find(self, s, *names) -> int:
        for i, sk in enumerate(s.skills):
            if sk.name in names:
                return i
        return -1

    def _decide(self, battle):
        p = self.player
        s = p.active
        opp = battle.get_opponent(self.team).active
        if s is None or opp is None or s.is_fainted:
            return super()._decide(battle)

        poison = self._opp_poison(battle)
        marks = self._opp_marks(battle)

        if "venom_cheap" in self.rules and poison >= 3:
            i = self._find(s, VENOM_SKILL)
            if i >= 0 and self._legal(battle, i) \
                    and battle.skill_energy_cost(self.team, s, s.skills[i], i) <= 2:
                self.last_rule = "venom_cheap"
                return _skill_action(i)

        if "water_spreads" in self.rules and s.name.startswith(SPREADERS) \
                and marks >= SPREAD_MIN_MARKS:
            i = self._find(s, FREE_WATER)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "water_spreads"
                return _skill_action(i)

        if "spread_poison" in self.rules and poison < SPREAD_MIN_POISON:
            i = self._find(s, *POISON_SKILLS)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "spread_poison"
                return _skill_action(i)

        return super()._decide(battle)

    def _plan_candidates(self, battle, s, opp, table, st):
        cands = super()._plan_candidates(battle, s, opp, table, st)
        return self._hold_converter(battle, s, cands, attr="skill_index")

    def _ev_candidates(self, battle, s, opp, table, st):
        cands = super()._ev_candidates(battle, s, opp, table, st)
        return self._hold_converter(battle, s, cands, attr="index")

    def _hold_converter(self, battle, s, cands, *, attr: str):
        if "hold_converter" not in self.rules:
            return cands
        if not s.name.startswith(CONVERTER) or self._opp_poison(battle) < HOLD_POISON:
            return cands
        return [c for c in cands if getattr(c, "kind", "") != "switch"]
