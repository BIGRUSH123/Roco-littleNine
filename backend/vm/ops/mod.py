"""RISC modifier opcodes — one handler per opcode, no stat dispatch.

stat_stage → StatChange；power_mod/mult_mod/flag_set → ModifierInjection；
heal → Heal/Damage；energize → EnergyChange；revive/devotion → engine-side 注入。
stat_random / stat_convert 是同族的两条专用指令（随机分配 / 正负翻转）。
"""

from ..ctx import Ctx
from ..journal import (
    Damage,
    EnergyChange,
    Heal,
    ModifierInjection,
    Mutation,
    StatChange,
    StatConvert,
    StatRandom,
)
from ..resolve import resolve

_HP_MAX_MAP = {
    "sprite_self": "hp_self_max",
    "sprite_opp": "hp_opp_max",
}

#: stat_random 的默认分配维度（五维，与 3014/3018 的属性范围一致）
_RANDOM_STATS: tuple[str, ...] = ("atk", "def", "sp_atk", "sp_def", "speed")


def op_stat_random(ctx: Ctx, op) -> list[Mutation]:
    """RISC: stat_random → StatRandom（分配在 replayer 落地，需随机源）。"""
    # value（Query/RefExpr）优先于静态 layers（动态层数，如 计数器×3）
    layers = op.value if op.value is not None else op.layers
    layers = int(resolve(ctx, layers))
    direction = op.direction if op.direction in ("positive", "negative") else "positive"
    # 负值层数 = 反方向（数据面写 layers:-16 也能落到减益）
    if layers < 0:
        layers = -layers
        direction = "negative" if direction == "positive" else "positive"
    return [StatRandom(
        target=op.target, layers=layers, direction=direction,
        stats=tuple(op.stats or ()) or _RANDOM_STATS,
        scope=op.scope, source=op.source or "",
    )]


def op_stat_convert(ctx: Ctx, op) -> list[Mutation]:
    """RISC: stat_convert → StatConvert（正负翻转，层数不变）。"""
    from_ = op.from_ if op.from_ in ("positive", "negative") else "positive"
    to = op.to if op.to in ("positive", "negative") else ("negative" if from_ == "positive" else "positive")
    return [StatConvert(
        target=op.target, from_=from_, to=to, name=op.name or "", source=op.source or "",
    )]


def op_stat_stage(ctx: Ctx, op) -> list[Mutation]:
    """RISC: stat_stage → StatChange."""
    stat = op.stat
    if isinstance(stat, str) and stat.startswith("="):
        stat = str(resolve(ctx, stat))
    if op.value is not None:
        steps = int(resolve(ctx, op.value))
    elif op.steps and not isinstance(op.steps, int):
        steps = int(resolve(ctx, op.steps))
    else:
        steps = op.steps
    result = [StatChange(
        target=op.target, stat=stat, steps=steps, scope=op.scope, source=op.source,
    )]
    # 连击技能的效果一律按「每次释放」各结算一次（连击 = 释放次数）
    combo = min(max(1, ctx.combo_self), 256)
    if combo > 1:
        result = result * combo
    return result


def op_power_mod(ctx: Ctx, op) -> list[Mutation]:
    """RISC: power_mod → ModifierInjection."""
    if op.value is not None:
        value = resolve(ctx, op.value)
    else:
        value = resolve(ctx, op.delta) if op.delta is not None else 0
    # mode:"set" 的连击数走 combo_set（绝对语义）；写进 "combo" 会被当成 +N
    stat = "combo_set" if (op.attr == "combo" and op.mode == "set") else op.attr
    result = [ModifierInjection(
        target=op.target, stat=stat, value=float(value), mode=op.mode,
        scope=op.scope,
        skill_filter=op.skill_filter,
        skill_where=op.skill_where,
        element=op.element,
        source=op.source,
        name=op.name,
        ttl=op.ttl,
        on_next=getattr(op, "on_next", False),
    )]
    # 自技能参数修正（target: skill_off_0 的威力/能耗/连击/优先级…）整次使用只结算一次：
    # 连击数是释放次数，这些参数描述的是「单次释放」（引雷「迸发：本次技能威力+20」
    # = 2 段各 55 威力，不是 55+75）；其余效果（如冰捆缚给对方全技能能耗+1）按次结算
    self_param = (op.target == "skill_off_0" and stat in (
        "power", "power_mult", "energy_cost", "priority",
        "combo", "combo_set", "combo_mult", "use_count_bonus",
    ))
    combo = min(max(1, ctx.combo_self), 256)
    if not self_param and combo > 1:
        result = result * combo
    return result


def op_mult_mod(ctx: Ctx, op) -> list[Mutation]:
    """RISC: mult_mod → ModifierInjection."""
    value = resolve(ctx, op.value) if op.value is not None else 1.0
    result = [ModifierInjection(
        target=op.target, stat=op.attr, value=float(value),
        mode=op.mode, scope=op.scope,
        skill_filter=op.skill_filter,
        skill_where=op.skill_where,
        element=op.element,
        source=op.source,
        name=op.name,
        on_next=op.on_next,
        if_type=op.if_type,
        ttl=getattr(op, "ttl", 0),
    )]
    self_param = (op.target == "skill_off_0" and op.attr in (
        "power", "power_mult", "energy_cost", "priority",
        "combo", "combo_set", "combo_mult", "use_count_bonus",
    ))
    combo = min(max(1, ctx.combo_self), 256)
    if not self_param and combo > 1:
        result = result * combo
    return result


def op_flag_set(ctx: Ctx, op) -> list[Mutation]:
    """RISC: flag_set → ModifierInjection."""
    value = resolve(ctx, op.value) if op.value is not None else True
    return [ModifierInjection(
        target=op.target, stat=op.flag, value=value,
        mode="set", scope=op.scope,
        name=op.name,
        source=op.source,
        ttl=getattr(op, "ttl", 0),
        skill_filter=getattr(op, "skill_filter", None),
        skill_where=getattr(op, "skill_where", None),
    )]


def op_heal(ctx: Ctx, op) -> list[Mutation]:
    """RISC: heal → Heal (or Damage if negative)."""
    if op.ratio is not None:
        hp_max_field = _HP_MAX_MAP.get(op.target, "hp_self_max")
        hp_max = getattr(ctx, hp_max_field, 100)
        amount = max(1, round(op.ratio * hp_max))
    elif op.value is not None:
        raw = resolve(ctx, op.value)
        if isinstance(raw, float) and 0 < raw <= 1:
            hp_max_field = _HP_MAX_MAP.get(op.target, "hp_self_max")
            hp_max = getattr(ctx, hp_max_field, 100)
            amount = max(1, round(float(raw) * hp_max))
        else:
            amount = int(raw)
    else:
        amount = 0
    # 治疗也按每次释放各结算一次（聚盐「2连击，每次连击自己回复8%生命」= 16%）
    combo = min(max(1, ctx.combo_self), 256)
    if amount > 0:
        return [Heal(target=op.target, amount=amount)] * combo
    elif amount < 0:
        return [Damage(
            target=op.target, amount=abs(amount),
            element=ctx.element_self, type=ctx.skill_type_self,
        )] * combo
    return []


def op_energize(ctx: Ctx, op) -> list[Mutation]:
    """RISC: energize → EnergyChange."""
    delta = int(resolve(ctx, op.delta)) if op.delta is not None else 0
    overflow = bool(getattr(op, "overflow", False))
    # overflow=true：回复可突破 max_energy 上限（盗魂铃）；扣除不受影响
    if delta != 0:
        return [EnergyChange(target=op.target, delta=delta,
                             overflow=bool(overflow and delta > 0))]
    return []


def op_revive(ctx: Ctx, op) -> list[Mutation]:
    """RISC: revive → ModifierInjection (engine handles revive logic)."""
    hp_ratio = resolve(ctx, op.hp_ratio) if op.hp_ratio is not None else 1.0
    return [ModifierInjection(
        target=op.target, stat="revive", value=float(hp_ratio),
        mode="set",
    )]


def op_devotion(ctx: Ctx, op) -> list[Mutation]:
    """RISC: devotion → ModifierInjection (stat="devotion", with name/then/ttl)."""
    value = float(resolve(ctx, op.value)) if op.value is not None else 1.0
    return [ModifierInjection(
        target=op.target, stat="devotion", value=value,
        scope=op.scope, mode=op.mode, name=op.name, then=op.then, ttl=op.ttl, source=op.source,
    )]
