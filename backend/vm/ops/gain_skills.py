"""gain_skills opcode — grant temporary skills to a sprite from a skill pool."""

from ..ctx import Ctx
from ..journal import GainSkillsMutation, Mutation


def op_gain_skills(ctx: Ctx, effect) -> list[Mutation]:
    """Grant temporary skills from learnset or global pool.

    Fields:
        count: int (default 1) — number of skills to grant
        exclude_carried: bool (default true) — skip already-equipped skills
        source: "learnset" | "global" (default "learnset")
        target: str (default "sprite_self")
    """
    return [GainSkillsMutation(
        count=effect.count,
        exclude_carried=effect.exclude_carried,
        source=effect.source,
        target=effect.target,
        energy_delta=getattr(effect, "energy_delta", 0),
    )]
