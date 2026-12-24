"""lives_change opcode — modify player lives (魔力)."""

from ..ctx import Ctx
from ..journal import LivesDelta, Mutation


def op_lives_change(ctx: Ctx, effect) -> list[Mutation]:
    return [LivesDelta(target_team=effect.target_team, delta=int(effect.delta))]
