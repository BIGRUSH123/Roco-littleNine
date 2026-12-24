"""team_counter_write opcode — write to team-level counters."""

from ..ctx import Ctx
from ..journal import Mutation, TeamCounterDelta


def op_team_counter_write(ctx: Ctx, effect) -> list[Mutation]:
    return [TeamCounterDelta(
        target=effect.target,
        key=effect.key,
        delta=int(effect.delta),
    )]
