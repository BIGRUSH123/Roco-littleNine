"""skill_rotate opcode — 跨精灵技能轮转（过山车）。

过山车「使己方队伍中的所有精灵携带的技能跨精灵向下移动1个位置」：本 op 只是把
「轮转哪一队、转几位」交给数据，落地由可复用 pass
`backend/sim/battle_mechanics.py:BattleMechanicsMixin.rotate_team_skills()` 完成
（口径见 data/IR_GUIDE.md §3C `skill_rotate`）。
"""

from ..ctx import Ctx
from ..journal import Mutation, SkillRotate


def op_skill_rotate(ctx: Ctx, effect) -> list[Mutation]:
    """轮转 target 队伍携带的技能。"""
    try:
        offset = int(effect.offset)
    except (TypeError, ValueError):
        offset = 1
    return [SkillRotate(target=effect.target, offset=offset)]
