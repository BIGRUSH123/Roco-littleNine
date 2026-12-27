"""level_change opcode — modify sprite dynamic battle level."""

from ..ctx import Ctx
from ..journal import LevelChange, Mutation
from ..resolve import resolve


def op_level_change(ctx: Ctx, effect) -> list[Mutation]:
    delta = int(round(resolve(ctx, effect.delta))) if effect.delta is not None else 0
    if delta == 0:
        return []
    return [LevelChange(target=effect.target, delta=delta, source=effect.source)]
