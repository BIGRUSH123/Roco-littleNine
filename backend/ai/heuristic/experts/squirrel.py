"""电羊松鼠平衡队专用专家 —— 围绕"蓄力减费 / 火系灼烧 / 连击堆叠"。"""
from __future__ import annotations

from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action

DRAGON = "龙鱼"
CHARGE_SKILL = "升龙咆哮"
FOX = "尖嘴狐仙"
BURN_SHIELD = "火焰护盾"
BURN_MARK = "焚烧烙印"
SQUIRREL = "蹦床松鼠"
WARMUP = "热身运动"
THREAT_RATIO = 0.25
MARK_BURN_MIN = 3


class SquirrelExpert(RuleAgentV2):
    """电羊松鼠：把"蓄力/灼烧/连击"当资源滚起来。"""

    RULES = ("charge_ramp",)
    OPTIONAL_RULES = ("burn_shield", "burn_marks", "combo_warmup")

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

    def _opp_marks(self, battle) -> int:
        total = 0
        try:
            for mark in battle.globals.mark_effects.get(self._opp_team, []) or []:
                total += int(getattr(mark, "stacks", 0) or 0)
        except AttributeError:
            pass
        return total

    def _threatened(self, battle, s, opp) -> bool:
        dmg, _c, _i = self._best_hit(battle, opp, s)
        return dmg >= max(1, s.current_hp) * THREAT_RATIO

    def _combo_bonus(self, s) -> float:
        try:
            return float(getattr(s, "_modifiers", {}).get("combo", 0) or 0)
        except Exception:  # noqa: BLE001
            return 0.0

    def _decide(self, battle):
        p = self.player
        s = p.active
        opp = battle.get_opponent(self.team).active
        if s is None or opp is None or s.is_fainted:
            return super()._decide(battle)

        if "charge_ramp" in self.rules and s.name.startswith(DRAGON):
            i = self._find(s, CHARGE_SKILL)
            if i >= 0 and self._legal(battle, i):
                cost = battle.skill_energy_cost(self.team, s, s.skills[i], i)
                if cost >= 1:
                    self.last_rule = "charge_ramp"
                    return _skill_action(i)

        if "burn_shield" in self.rules and s.name.startswith(FOX) \
                and self._threatened(battle, s, opp):
            i = self._find(s, BURN_SHIELD)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "burn_shield"
                return _skill_action(i)

        if "burn_marks" in self.rules and self._opp_marks(battle) >= MARK_BURN_MIN:
            i = self._find(s, BURN_MARK)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "burn_marks"
                return _skill_action(i)

        if "combo_warmup" in self.rules and s.name.startswith(SQUIRREL) \
                and self._combo_bonus(s) < 3:
            i = self._find(s, WARMUP)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "combo_warmup"
                return _skill_action(i)

        return super()._decide(battle)
