"""return opcode — leave and re-enter the field."""

from ..ctx import Ctx
from ..journal import Mutation, Return


def op_return(ctx: Ctx, effect) -> list[Mutation]:
    """Exit the battlefield and immediately re-enter.

    Distinct from escape: same sprite leaves and comes back (not a different one).
    """
    return [Return(target=effect.target)]
