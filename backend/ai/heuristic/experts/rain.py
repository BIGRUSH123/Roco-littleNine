"""魔偶雨天队专用专家 —— 先起雨吃「浸润」，再用魔偶的借用位与喷喷的蓄力联动输出。"""
from __future__ import annotations

from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action
from backend.sim.battleskill import SkillUse

RAIN = "rain"
BORROW_SLOTS = ("借用", "取念")
WATER_SKILLS = ("天洪", "水波术", "水弹枪", "水花四溅")


class RainExpert(RuleAgentV2):
    """魔偶雨天队：起雨 → 吃浸润折扣 → 借用手 + 蓄力联动。"""

    RULES = ()
    OPTIONAL_RULES = ("rain_first", "borrow_slot", "charge_combo", "rain_water")

    def __init__(self, *a, rules=None, **kw):
        super().__init__(*a, **kw)
        self.rules = set(self.RULES if rules is None else rules)
        self.last_rule = ""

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
        if s is None or s.is_fainted:
            return super()._decide(battle)
        opp = battle.get_opponent(self.team).active

        if (getattr(battle.globals, "weather", "") != RAIN
                and battle.turn <= 3 and "rain_first" in self.rules):
            i = self._find(s, "落雨")
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "rain_first"
                return _skill_action(i)

        for i, sk in enumerate(s.skills if "borrow_slot" in self.rules else ()):
            if sk.base.name not in BORROW_SLOTS or sk.replaced_by is None:
                continue
            if not getattr(sk.replaced_by, "is_attack", False):
                continue
            if not self._legal(battle, i):
                continue
            cost = battle.skill_energy_cost(self.team, s, sk, i)
            if cost > 2:
                continue
            dmg, _ = battle._resolver.calc_damage(
                s, opp, SkillUse(battle_skill=sk, skill_index=i), battle.globals,
                attacker_team=self.team)
            if dmg < max(1, opp.current_hp) * 0.12:
                continue
            self.last_rule = "borrow_slot"
            return _skill_action(i)

        if s.name.startswith("爆焰喷喷") and "charge_combo" in self.rules:
            i = self._find(s, "龙吟")
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "charge_combo"
                return _skill_action(i)

        if getattr(battle.globals, "weather", "") == RAIN and "rain_water" in self.rules:
            water = [(i, dmg) for i, dmg, _c in self._attack_table(battle, s, opp)
                     if s.skills[i].name in WATER_SKILLS]
            if water:
                i, dmg = max(water, key=lambda x: x[1])
                best_any = max((d for _i, d, _c in self._attack_table(battle, s, opp)),
                               default=0)
                if (dmg >= max(1, opp.current_hp) * 0.12 and dmg >= best_any
                        and self._legal(battle, i)):
                    self.last_rule = "rain_water"
                    return _skill_action(i)

        return super()._decide(battle)
