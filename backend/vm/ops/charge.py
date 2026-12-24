"""charge opcode — enter charging state."""

from ..ctx import Ctx
from ..journal import Charge, Mutation


def op_charge(ctx: Ctx, effect) -> list[Mutation]:
    """Put self into charging state for next-turn release."""
    return [Charge(target=effect.target)]
