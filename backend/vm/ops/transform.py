"""transform opcode — change sprite species and optionally skills."""

from ..ctx import Ctx
from ..journal import Mutation, TransformMutation


def op_transform(ctx: Ctx, effect) -> list[Mutation]:
    return [TransformMutation(
        species=effect.species,
        skills=tuple(effect.skills) if effect.skills else None,
        reset_hp=effect.reset_hp,
        reset_energy=effect.reset_energy,
    )]
