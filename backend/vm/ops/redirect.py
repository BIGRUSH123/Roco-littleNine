"""redirect opcode — redirect damage target."""

from ..ctx import Ctx
from ..journal import Mutation, Redirect


def op_redirect(ctx: Ctx, effect) -> list[Mutation]:
    """Redirect this skill's damage to a different target."""
    return [Redirect(target=effect.target)]
