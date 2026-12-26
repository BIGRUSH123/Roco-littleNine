"""abnormal opcode — apply abnormal status stacks to a sprite."""

from ..ctx import Ctx
from ..journal import AbnormalChange, Mutation
from ..resolve import resolve


def op_abnormal(ctx: Ctx, effect) -> list[Mutation]:
    """Apply abnormal status stacks to a sprite.

    Uses 'stacks' for fixed stacks or 'value' (query) for dynamic stacks.
    """
    delta = resolve(ctx, effect.value) if effect.value is not None else effect.stacks
    result = [AbnormalChange(
        target=effect.target,
        name=effect.name,
        delta=int(delta),
        scope=effect.scope,
    )]

    combo = min(max(1, ctx.combo_self), 256)
    if combo > 1 and result:
        result = result * combo

    return result
