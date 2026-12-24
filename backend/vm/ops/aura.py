"""aura / element_convert / morph / grant_choice / counter opcodes.

这些 opcode 把「持续型/授予型」机制表达成 IR，落到统一的机制声明 mutation：

    aura            按命名计数源持续重算的属性修饰（和弦共振/守护之心/先知）
    element_convert 在场时把命中技能的属性转换为另一属性（展翅）
    morph           巧变授予：使用后变为某类别的技能（换碟/魔术帽）
    grant_choice    给命中技能/聚能行动追加可选分支（异类/长久保存制法）
    counter         精灵级计数器读改（草木苏醒时 等累积-重置模式）

机制本身由 backend/engine/mechanisms.py 与 backend/engine/morph.py 提供，
本层只负责把 IR 转成 mutation，保持数据面与引擎解耦。
"""

from ..ctx import Ctx
from ..journal import CounterWrite, MechanismGrant, Mutation
from ..resolve import resolve


def _grant(effect, mechanism: str, payload: dict) -> list[Mutation]:
    return [MechanismGrant(
        target=effect.target,
        mechanism=mechanism,
        payload=payload,
        affects=effect.affects,
        scope=effect.scope,
        source=effect.source or "",
    )]


def op_aura(ctx: Ctx, effect) -> list[Mutation]:
    """注册属性光环：stat += per_unit × count(计数源)。"""
    return _grant(effect, "aura", {
        "stat": effect.stat,
        "count": effect.count,
        "per_unit": int(effect.per_unit or 1),
        "count_params": effect.count_params,
    })


def op_element_convert(ctx: Ctx, effect) -> list[Mutation]:
    return _grant(effect, "element_convert", {
        "from": effect.from_element,
        "to": effect.to_element,
        "skill_filter": effect.skill_filter,
        "skill_where": effect.skill_where,
    })


def op_morph(ctx: Ctx, effect) -> list[Mutation]:
    return _grant(effect, "morph", {
        "category": effect.category,
        "skill_filter": effect.skill_filter,
        "skill_where": effect.skill_where,
    })


def op_grant_choice(ctx: Ctx, effect) -> list[Mutation]:
    return _grant(effect, "grant_choice", {
        "choices": tuple(effect.choices or ()),
        "action": effect.action,
        "name": effect.name,
        "skill_filter": effect.skill_filter,
        "skill_where": effect.skill_where,
        "element": effect.element,
    })


def op_counter(ctx: Ctx, effect) -> list[Mutation]:
    """精灵级计数器：mode="set" 覆盖，mode="add" 累加。"""
    mode = effect.mode
    raw = effect.value if mode == "set" else effect.delta
    if raw is None:
        raw = effect.delta if mode == "set" else effect.value
    if raw is None:
        raw = 0
    return [CounterWrite(
        target=effect.target,
        key=effect.key,
        delta=int(resolve(ctx, raw) or 0),
        mode=mode,
    )]
