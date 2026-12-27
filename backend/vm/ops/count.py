"""count opcode — register a persistent counter/watcher.

Unlike other opcodes, count does not execute immediately. It registers a
Counter that fires when future events match the condition. The engine
evaluates counters after each relevant event (skill use, damage, KO, etc.).
"""

from ..ctx import Ctx
from ..journal import CounterRegister, Mutation


def op_count(ctx: Ctx, effect) -> list[Mutation]:
    """Register a persistent counter that fires on matching events."""
    listen = None
    listen_raw = getattr(effect, "listen", None)
    if listen_raw is not None:
        listen = frozenset([listen_raw]) if isinstance(listen_raw, str) else frozenset(listen_raw)

    return [CounterRegister(
        name=effect.name,
        cond=effect.when,
        then=effect.then,
        scope=effect.scope,
        listen=listen,
        once=bool(getattr(effect, "once", False)),
        threshold=effect.threshold,
        reset_on_fire=effect.reset_on_fire,
    )]
