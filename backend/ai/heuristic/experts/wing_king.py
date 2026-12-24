"""羽刃翼王铁头队专用专家 —— 与"铁头海豹平衡队"共用 5 只精灵，处方也共用一条 + 迅捷羽刃。"""
from __future__ import annotations

from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, _skill_action

from .common import heal_bot_guard

HEAL_BOT = "圣剑-X"
WING_KING = "圣羽翼王"
WING_EDGE = "羽刃"
HEAL_BOT_SAFE_HP = 0.45


class WingKingExpert(RuleAgentV2):
    """羽刃翼王铁头队：别浪费回合在治疗机器人上 + 用迅捷羽刃压节奏。"""

    RULES = ()

    def __init__(self, *a, rules=None, **kw):
        super().__init__(*a, **kw)
        self.rules = set(self.RULES if rules is None else rules)
        self.last_rule = ""

    def _legal(self, battle, i: int) -> bool:
        return battle.action_legality(self.team, Action(kind='skill', skill_index=i)).ok

    def _decide(self, battle):
        s = self.player.active
        opp = battle.get_opponent(self.team).active
        if s is None or opp is None or s.is_fainted:
            return super()._decide(battle)

        if "wing_edge" in self.rules and s.name.startswith(WING_KING):
            for i, sk in enumerate(s.skills):
                if sk.name == WING_EDGE and self._legal(battle, i):
                    self.last_rule = "wing_edge"
                    return _skill_action(i)

        return super()._decide(battle)

    def _plan_candidates(self, battle, s, opp, table, st):
        cands = super()._plan_candidates(battle, s, opp, table, st)
        if "heal_bot_guard" not in self.rules:
            return cands
        return heal_bot_guard(self.player, s, cands,
                              bot_prefix=HEAL_BOT, hp_threshold=HEAL_BOT_SAFE_HP)

    def _ev_candidates(self, battle, s, opp, table, st):
        cands = super()._ev_candidates(battle, s, opp, table, st)
        if "heal_bot_guard" not in self.rules:
            return cands
        return heal_bot_guard(self.player, s, cands,
                              bot_prefix=HEAL_BOT, hp_threshold=HEAL_BOT_SAFE_HP)
