"""reset opcode — reset a stat to its base value (undo permanent increments)."""

from ..ctx import Ctx
from ..journal import Mutation, Reset


def op_reset(ctx: Ctx, effect) -> list[Mutation]:
    """Reset a stat to its original value, removing all permanent modifiers."""
    return [Reset(target=effect.target, stat=effect.stat)]
