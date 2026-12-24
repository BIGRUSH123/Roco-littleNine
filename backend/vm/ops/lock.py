"""lock opcode — prevent target from switching."""

from ..ctx import Ctx
from ..journal import Lock, Mutation


def op_lock(ctx: Ctx, effect) -> list[Mutation]:
    """Lock a sprite from switching/escaping for N turns."""
    return [Lock(target=effect.target, turns=effect.turns)]
