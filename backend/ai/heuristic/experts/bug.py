"""虫队专用专家 —— 围绕"奉献（devotion）"资源。

逐条量测：构造时传 `rules=` 只开子集；`rules=[]` = 完全等同通用专家（对照组）。
"""
from __future__ import annotations

from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action

FARMER = ("花衣蝶", "铠甲虫")
FARM_SKILLS = ("飞断", "假寐", "虫群过境", "虫结阵")
CHEAP_FARM_COST = 2
FARM_WINDOW_TURNS = 8


class BugExpert(RuleAgentV2):
    """虫队：把"奉献"当资源铺满再用虫群收。"""

    RULES = ()

    def __init__(self, *a, rules=None, **kw):
        super().__init__(*a, **kw)
        self.rules = set(self.RULES if rules is None else rules)
        self.last_rule = ""

    def _pool(self, battle) -> int:
        try:
            dev = getattr(self.player, "devotion", None) or {}
            return sum(int(v) for v in dev.values()) if isinstance(dev, dict) else len(dev)
        except Exception:  # noqa: BLE001
            return 0

    def _best_damage(self, battle, s, opp) -> int:
        return max((d for _i, d, _c in self._attack_table(battle, s, opp)), default=0)

    def _legal(self, battle, i: int) -> bool:
        return battle.action_legality(self.team, Action(kind='skill', skill_index=i)).ok

    def _find(self, s, *names) -> int:
        for i, sk in enumerate(s.skills):
            if sk.name in names:
                return i
        return -1

    def _decide(self, battle):
        s = self.player.active
        opp = battle.get_opponent(self.team).active
        if s is None or opp is None or s.is_fainted:
            return super()._decide(battle)
        base = super()._decide(battle)

        if "farm_over_gather" in self.rules and getattr(base, "kind", "") == "gather":
            for name in FARM_SKILLS:
                i = self._find(s, name)
                if i < 0 or not self._legal(battle, i):
                    continue
                cost = battle.skill_energy_cost(self.team, s, s.skills[i], i)
                if cost <= CHEAP_FARM_COST:
                    self.last_rule = "farm_over_gather"
                    return _skill_action(i)
        return base
