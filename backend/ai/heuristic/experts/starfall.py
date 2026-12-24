"""星陨队专用专家 —— 以「印记层数 → 引爆伤害」为核心。"""
from __future__ import annotations

from backend.ai.heuristic.tactics import starfall_bonus
from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action

STARFALL = "星陨印记"
GENERATOR = "怖哭菇"
DISPEL_SKILL = "倾泻"
DETONATE_STACKS = 3
PROTECT_STACKS = 3
GENERATOR_HOLD_STACKS = 8


def starfall_stacks(battle, team: str) -> int:
    """该侧队伍头上的星陨印记层数。"""
    try:
        for mark in battle.globals.mark_effects.get(team, []) or []:
            if getattr(mark, "name", "") == STARFALL:
                return int(getattr(mark, "stacks", 0) or 0)
    except AttributeError:
        pass
    return 0


class StarfallExpert(RuleAgentV2):
    """星陨队：叠层 → 引爆；别把层数（自己的投资）白扔。"""

    RULES = ("detonate_lethal", "attack_over_wait", "insight", "protect_dispel",
             "hold_generator")

    def __init__(self, *a, rules=None, **kw):
        super().__init__(*a, **kw)
        self.rules = set(self.RULES if rules is None else rules)
        self.last_rule = ""

    @property
    def _opp_team(self) -> str:
        return "B" if self.team == "A" else "A"

    def _opp_stacks(self, battle) -> int:
        return starfall_stacks(battle, self._opp_team)

    def _legal(self, battle, i: int) -> bool:
        return battle.action_legality(self.team, Action(kind='skill', skill_index=i)).ok

    def _detonate_table(self, battle, s, table, opp):
        rows = []
        for i, dmg, _cost in table:
            skill = s.skills[i]
            add = starfall_bonus(battle, s, opp, skill, self._opp_team)
            if add <= 0 and getattr(skill, "element", "") == "幻":
                continue
            rows.append((i, dmg, add, dmg + add))
        return rows

    def _decide(self, battle):
        p = self.player
        s = p.active
        opp = battle.get_opponent(self.team).active
        if s is None or opp is None or s.is_fainted:
            return super()._decide(battle)

        stacks = self._opp_stacks(battle)
        table = self._attack_table(battle, s, opp)
        det = self._detonate_table(battle, s, table, opp)

        if "detonate_lethal" in self.rules:
            lethal = [row for row in det if row[3] >= opp.current_hp > 0]
            if lethal:
                best = max(lethal, key=lambda r: r[3])
                self.last_rule = "detonate_lethal"
                return _skill_action(best[0])

        if stacks >= DETONATE_STACKS and "attack_over_wait" in self.rules:
            worth = [row for row in det if row[3] >= max(1, opp.current_hp) * 0.12]
            if worth:
                best = max(worth, key=lambda r: r[3])
                self.last_rule = "attack_over_wait"
                return _skill_action(best[0])

        if stacks >= 4 and "insight" in self.rules:
            for i, sk in enumerate(s.skills):
                if sk.name == "心灵洞悉" and self._legal(battle, i):
                    self.last_rule = "insight"
                    return _skill_action(i)

        return super()._decide(battle)

    def _plan_candidates(self, battle, s, opp, table, st):
        cands = super()._plan_candidates(battle, s, opp, table, st)
        return self._filter(battle, s, cands, attr="skill_index")

    def _ev_candidates(self, battle, s, opp, table, st):
        cands = super()._ev_candidates(battle, s, opp, table, st)
        return self._filter(battle, s, cands, attr="index")

    def _filter(self, battle, s, cands, *, attr: str):
        stacks = self._opp_stacks(battle)
        hold = ("hold_generator" in self.rules and stacks < GENERATOR_HOLD_STACKS
                and s.name.startswith(GENERATOR))
        protect = "protect_dispel" in self.rules and stacks >= PROTECT_STACKS
        out = []
        for cand in cands:
            kind = getattr(cand, "kind", "")
            if kind == "switch" and hold:
                continue
            if kind == "skill" and protect:
                idx = getattr(cand, attr, None)
                if isinstance(idx, int) and 0 <= idx < len(s.skills) \
                        and s.skills[idx].name == DISPEL_SKILL:
                    continue
            out.append(cand)
        return out
