"""trait_interaction opcode — suppress, remove, or copy a trait."""

from ..ctx import Ctx
from ..journal import Mutation, TraitInteractionMutation


def op_trait_interaction(ctx: Ctx, effect) -> list[Mutation]:
    return [TraitInteractionMutation(
        action=effect.action,
        target=effect.target,
        copy_from=effect.copy_from,
        new_ability=effect.new_ability,
    )]
