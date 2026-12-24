"""黑影平衡毒专用专家 —— "惩罚对面对位轮转"。"""
from __future__ import annotations

from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action

from .poison import POISON, abnormal_stacks

VENOM_SKILL = "毒液渗透"
FINISHER = "感染病"
POISON_SKILLS = ("毒孢子", "疫病吐息", "毒囊")
TAUNT = "嘲弄"
PUNISH_MIN_POISON = 2
SPREAD_BELOW = 3
HOLD_ENGINE_BELOW = 6


class ShadowPoisonExpert(RuleAgentV2):
    """黑影平衡毒：惩罚对手轮转 + 把毒层换成伤害。"""

    RULES = ("spread_poison", "punish_rotation")
    OPTIONAL_RULES = ("no_idle_rotate", "infect_finisher")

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

    def _poison(self, sprite) -> int:
        return abnormal_stacks(sprite, POISON)

    def _just_entered(self, battle, sprite) -> bool:
        return battle.turn - getattr(sprite, "entry_turn", -99) <= 1

    def _decide(self, battle):
        s = self.player.active
        opp = battle.get_opponent(self.team).active
        if s is None or opp is None or s.is_fainted:
            return super()._decide(battle)

        poison = self._poison(opp)

        if "punish_rotation" in self.rules and self._just_entered(battle, opp) \
                and poison >= PUNISH_MIN_POISON:
            i = self._find(s, VENOM_SKILL, FINISHER)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "punish_rotation"
                return _skill_action(i)

        if "infect_finisher" in self.rules:
            i = self._find(s, FINISHER)
            if i >= 0 and self._legal(battle, i):
                table = {idx: dmg for idx, dmg, _c in self._attack_table(battle, s, opp)}
                if table.get(i, 0) >= opp.current_hp > 0:
                    self.last_rule = "infect_finisher"
                    return _skill_action(i)

        if "spread_poison" in self.rules and poison < SPREAD_BELOW:
            i = self._find(s, *POISON_SKILLS)
            if i >= 0 and self._legal(battle, i):
                self.last_rule = "spread_poison"
                return _skill_action(i)

        return super()._decide(battle)

    def _plan_candidates(self, battle, s, opp, table, st):
        cands = super()._plan_candidates(battle, s, opp, table, st)
        return self._no_idle_rotate(battle, s, cands)

    def _ev_candidates(self, battle, s, opp, table, st):
        cands = super()._ev_candidates(battle, s, opp, table, st)
        return self._no_idle_rotate(battle, s, cands)

    def _no_idle_rotate(self, battle, s, cands):
        if "no_idle_rotate" not in self.rules:
            return cands
        opp = battle.get_opponent(self.team).active
        if opp is None or self._poison(opp) >= HOLD_ENGINE_BELOW:
            return cands
        if self._find(s, *POISON_SKILLS, VENOM_SKILL) < 0:
            return cands
        return [c for c in cands if getattr(c, "kind", "") != "switch"]
