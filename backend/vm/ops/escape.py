"""escape opcode — switch out self or force opponent out."""

from ..ctx import Ctx
from ..journal import Escape, Mutation


def op_escape(ctx: Ctx, effect) -> list[Mutation]:
    """Remove a sprite from the field (voluntary or forced switch).

    target: "sprite_self" (voluntary) | "sprite_opp" (forced)
    inherit: if True, incoming sprite inherits positive effects
    urgent: if True, escape happens before damage resolution
    then: effects to execute after escape
    """
    return [Escape(
        target=effect.target,
        inherit=effect.inherit,
        urgent=effect.urgent,
        then=effect.then,
    )]
