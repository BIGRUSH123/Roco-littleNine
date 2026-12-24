"""effect_delta opcode — add delta to all matching effects on a target."""

from ..ctx import Ctx
from ..journal import EffectDelta, Mutation


def op_effect_delta(ctx: Ctx, effect) -> list[Mutation]:
    return [EffectDelta(target=effect.target, what=effect.what, delta=effect.delta)]
