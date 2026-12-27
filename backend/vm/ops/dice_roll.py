"""dice_roll opcode — roll a deterministic 1..sides die and store into sprite counter."""

from ..ctx import Ctx
from ..journal import DiceRoll, Mutation


def op_dice_roll(ctx: Ctx, effect) -> list[Mutation]:
    sides = max(1, int(getattr(effect, "sides", 6) or 6))
    key = getattr(effect, "key", "dice_roll") or "dice_roll"
    return [DiceRoll(target=effect.target, sides=sides, key=key)]
