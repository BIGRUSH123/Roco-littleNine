"""tick opcode — trigger abnormal tick damage/effect."""

from ..ctx import Ctx
from ..journal import Mutation, Tick


def op_tick(ctx: Ctx, effect) -> list[Mutation]:
    """Trigger a single tick of an abnormal status on a target."""
    return [Tick(target=effect.target, abnormal_name=effect.name)]
