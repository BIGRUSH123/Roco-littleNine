"""weather opcode — set or change battlefield weather.

`extend: true` = 延长语义（IR_GUIDE §3B weather）：
  同天气 → 回合数累加；无天气 → 起天气；其它天气 → 不生效。
非 extend（默认）= 重设，行为与旧版一致。
"""

from ..ctx import Ctx
from ..journal import Mutation, WeatherSet


def op_weather(ctx: Ctx, effect) -> list[Mutation]:
    """Set battlefield weather for a number of turns (or extend the current one)."""
    return [WeatherSet(
        weather=effect.weather,
        turns=effect.turns,
        extend=bool(effect.extend),
    )]
