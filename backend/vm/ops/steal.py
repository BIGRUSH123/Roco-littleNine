"""steal opcode — steal effects/energy from a target to self."""

from ..ctx import Ctx
from ..journal import Mutation, Steal


def op_steal(ctx: Ctx, effect) -> list[Mutation]:
    """Steal effects or energy from a target.

    what: "positive" | "mark" | "energy"
    name: optional, specific mark name (all if omitted)
    amount: for energy steal, max amount to steal
    """
    return [Steal(
        from_target=effect.target,
        what=effect.what,
        name=effect.name,
        amount=effect.amount,
        action=effect.action,
    )]
