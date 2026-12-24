"""inherit_effects opcode — transfer effects between sprites on switch."""

from ..ctx import Ctx
from ..journal import InheritEffectsMutation, Mutation


def op_inherit_effects(ctx: Ctx, effect) -> list[Mutation]:
    return [InheritEffectsMutation(
        source_key=effect.source,
        target_key=effect.inherit_target,
        scope=effect.scope,
        via_pending=effect.via_pending,
        effects=tuple(effect.effects) if effect.effects else (),
        inherit_stat_effects=effect.inherit_stat_effects,
    )]
