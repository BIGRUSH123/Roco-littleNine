"""VM Mutation types — the only output the VM produces.

All dataclasses are frozen (immutable). The VM produces a Journal (list of
Mutation) and the engine replays it against mutable battle state.
"""

from dataclasses import dataclass, field
from typing import Any, Union


@dataclass(frozen=True, slots=True)
class StatChange:
    """Permanent stat modification applied to a sprite."""
    target: str       # "sprite_self" | "sprite_opp"
    stat: str         # "atk" | "def" | "sp_atk" | "sp_def" | "speed" | ...
    steps: int        # positive = buff, negative = debuff
    scope: str = "battlefield"  # "battlefield" | "persistent" | "permanent"
    source: str | None = None         # trait/skill name for replace-mode clearing
    element: str | None = None        # element filter ("火", "each", etc.)
    per_element: int | None = None    # max per element when element="each"
    on_next: bool = False             # defer to next matching skill use
    if_type: str | None = None        # "attack" | "defense" | "status"
    skill_filter: str | None = None   # "attack" | "defense" | "status" | "all" | "others" | "adjacent" | "bare_*"
    skill_where: dict | None = None   # per-skill conditional {"q": ..., "op": ..., "value": ...}


@dataclass(frozen=True, slots=True)
class ModifierInjection:
    """Internal modifier for the skill pipeline (not applied to sprite state).

    Engine collects these during power/mult phases and feeds them into
    the damage formula. Examples: power_mult, damage_mult, damage_reduction,
    energy_cost modifications.
    """
    target: str       # "skill_off_0" | "sprite_self" | ...
    stat: str         # "power_mult" | "damage_mult" | "damage_reduction" | "energy_cost" | ...
    value: float
    scope: str = "battlefield"  # "battlefield" | "persistent" | "permanent"
    mode: str = "set" # "set" | "add" | "multiply"
    # Optional metadata for engine-side resolution
    name: str | None = None           # exact skill name or devotion name
    source: str | None = None         # trait/skill name for replace-mode clearing
    element: str | None = None        # element filter ("火", "each", etc.)
    per_element: int | None = None    # max per element when element="each"
    on_next: bool = False             # defer to next matching skill use
    if_type: str | None = None        # "attack" | "defense" | "status"
    skill_filter: str | None = None   # "attack" | "defense" | "status" | "all" | "others" | "adjacent" | "bare_*"
    skill_where: dict | None = None   # per-skill conditional {"q": ..., "op": ..., "value": ...}
    ttl: int = 0                      # remaining turns (0 = no expiry)
    then: list | None = None          # chained effects (devotion then-block)


@dataclass(frozen=True, slots=True)
class Damage:
    """Final computed damage to apply to a sprite.

    `hits` = 连击段数（**连击 = N 次独立命中**）：
      - `0`（缺省）= 单次结算，不参与连击段数改写（自伤/反噬/特性追加伤害等）；
      - `>=1` = 本次命中的段数，`op_hit` 填 `ctx.combo_self`，执行管线再按本次
        使用的同回合连击修正（`combo_set`/`combo`/`combo_mult`）改写成最终段数，
        由 `expand_combo_hits` 展开成 N 个独立结算。

    `amount` 一律是**单段**伤害（每段各自取整、各自最低 1 点）。
    """
    target: str       # "sprite_opp" | "sprite_self"
    amount: int
    element: str
    type: str         # "物攻" | "魔攻"
    hits: int = 0     # 0 = 单次结算；>=1 = 连击段数


@dataclass(frozen=True, slots=True)
class Heal:
    """HP restoration."""
    target: str
    amount: int


@dataclass(frozen=True, slots=True)
class EnergyChange:
    """Energy gain or loss."""
    target: str
    delta: int        # positive = gain, negative = lose
    overflow: bool = False   # true = 可突破 max_energy（盗魂铃「回复5能量（可突破上限）」）


@dataclass(frozen=True, slots=True)
class MarkChange:
    """Mark stack change on a team."""
    target_team: str  # "own" | "opp"
    name: str         # mark name
    delta: int        # positive = add stacks, negative = remove
    action: str = "apply"   # "apply" | "dispel" | "steal" | "convert"
    ratio: float = 1.0      # convert: abnormal→mark conversion ratio
    source_abnormal: str | None = None  # convert: source abnormal name


@dataclass(frozen=True, slots=True)
class AbnormalChange:
    """Abnormal status stack change on a sprite."""
    target: str       # "sprite_self" | "sprite_opp"
    name: str         # abnormal name, e.g. "中毒"
    delta: int        # stacks to add (positive) or set-to-zero (special sentinel)
    scope: str = "battlefield"  # "battlefield" | "persistent" | "permanent"


@dataclass(frozen=True, slots=True)
class WeatherSet:
    """Weather change."""
    weather: str
    turns: int
    # True = 延长语义（同天气则累加回合数，无天气则起天气，其它天气不生效）
    extend: bool = False


@dataclass(frozen=True, slots=True)
class StatRandom:
    """随机 N 层属性增益/减益（stat_random op）。

    逐层在五维（或声明的 stats）里随机挑一维 +1 步；方向由 direction 决定。
    """
    target: str
    layers: int
    direction: str = "positive"     # "positive" | "negative"
    stats: tuple[str, ...] = ()
    scope: str = "battlefield"
    source: str = ""


@dataclass(frozen=True, slots=True)
class StatConvert:
    """属性增益 ⇄ 属性减益转换（stat_convert op，层数不变、只翻符号）。"""
    target: str = "sprite_opp"
    from_: str = "positive"
    to: str = ""
    name: str = ""
    source: str = ""


@dataclass(frozen=True, slots=True)
class ReplaceSkill:
    """把对手当前技能替换为指定技能（replace_skill op，回合末还原）。"""
    target: str = "skill_opp_current"
    skill: str = ""
    scope: str = "turn"


@dataclass(frozen=True, slots=True)
class Dispel:
    """Remove effects from a target."""
    target: str
    what: str         # "positive" | "negative" | "abnormal" | "mark"
    name: str | None = None
    limit: int | None = None
    type_limit: int | None = None
    source: str | None = None  # only dispel effects from this source


@dataclass(frozen=True, slots=True)
class Steal:
    """Steal effects/energy from a target."""
    from_target: str  # "sprite_opp" | "team_opp"
    what: str         # "positive" | "mark" | "energy"
    name: str | None = None
    amount: int | None = None
    action: str = "steal"  # "steal" | "copy"


@dataclass(frozen=True, slots=True)
class Tick:
    """Trigger abnormal tick damage on a target."""
    target: str
    abnormal_name: str


@dataclass(frozen=True, slots=True)
class Double:
    """Double a mark/effect on a target."""
    target: str
    what: str
    name: str | None = None


@dataclass(frozen=True, slots=True)
class EffectDelta:
    """Add delta to all matching effects (positive/negative) on a target."""
    target: str       # "sprite_self" | "sprite_opp"
    what: str         # "positive" | "negative"
    delta: int        # stacks/steps to add


@dataclass(frozen=True, slots=True)
class Charge:
    """Enter charging state."""
    target: str       # "sprite_self"


@dataclass(frozen=True, slots=True)
class Escape:
    """Remove self from field (switch/escape)."""
    target: str
    inherit: bool = False
    urgent: bool = False
    then: list | None = None  # Effects to execute after escape


@dataclass(frozen=True, slots=True)
class Return:
    """Return to field after escape/switch."""
    target: str


@dataclass(frozen=True, slots=True)
class Lock:
    """Lock opponent from switching."""
    target: str
    turns: int


@dataclass(frozen=True, slots=True)
class Interrupt:
    """Interrupt the target's current action."""
    target: str


@dataclass(frozen=True, slots=True)
class Exchange:
    """Exchange something between sprites (HP ratio, effects, skills)."""
    target: str
    what: str         # "hp_ratio" | "effects" | "skills" | "adjacent_skills"


@dataclass(frozen=True, slots=True)
class Reset:
    """Reset a stat to base value."""
    target: str
    stat: str


@dataclass(frozen=True, slots=True)
class Redirect:
    """Redirect the next action to a different target."""
    target: str


@dataclass(frozen=True, slots=True)
class BurstGrant:
    """Grant burst effects to matching skills."""
    target: str                         # "sprite_self"
    skill_where: dict | None = None     # per-skill conditional filter
    skill_filter: str | None = None     # "attack" | "defense" | "status" | "all"
    effects: tuple = ()                 # burst IR effects (RiscIROp) to execute on first_action
    source: str = ""                    # trait name
    # from_="triggered"：忽略 effects，从本队「已触发过的迸发」池里取回效果（踏雷）
    from_: str = "explicit"             # "explicit" | "triggered"
    count: Any = 1                      # 取回条数：int（≤0 = 全部）或 "all"


@dataclass(frozen=True, slots=True)
class Replay:
    """Replay a previously used skill or burst skill."""
    from_: str        # "sprite_self" | "team_burst" (from_ avoids Python keyword)
    skill_filter: dict | None = None


@dataclass(frozen=True, slots=True)
class ReplayChoice:
    """Re-execute a branch of the current「选择」skill (replay_branch op)."""
    which: str = "other"   # "other" | "same"


@dataclass(frozen=True, slots=True)
class Borrow:
    """Borrow properties from the opponent's current skill."""
    from_skill: str   # "skill_opp_current"


@dataclass(frozen=True, slots=True)
class TeamCounterDelta:
    """Write to a team-level counter."""
    target: str        # "own" | "opp"
    key: str           # counter key name
    delta: int         # +1 or -1


@dataclass(frozen=True, slots=True)
class LivesDelta:
    """Modify player lives (魔力)."""
    target_team: str   # "own" | "opp"
    delta: int         # +1 (奉献) or -1 (魔力消耗)


@dataclass(frozen=True, slots=True)
class LevelChange:
    """Modify sprite dynamic battle level."""
    target: str
    delta: int
    source: str | None = None


@dataclass(frozen=True, slots=True)
class DiceRoll:
    """Roll 1..sides die and write to sprite.counters[key]."""
    target: str = "sprite_self"
    sides: int = 6
    key: str = "dice_roll"


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    """Register delayed effects for a future turn (RISC: defer)."""
    turns: int
    at: str = "turn_start"    # "turn_start" | "turn_end"
    then: list = field(default_factory=list)  # IR effects to execute at the delayed time


@dataclass(frozen=True, slots=True)
class InheritEffectsMutation:
    """Transfer effects between sprites on switch."""
    source_key: str             # "self" | "target"
    target_key: str             # "enemy_new" | sprite_ref
    scope: str = "battlefield"
    via_pending: bool = False   # route through battle.pending_effects
    effects: tuple = ()         # fixed effects to apply to incoming sprite
    inherit_stat_effects: bool = False  # copy dynamic stat effects


@dataclass(frozen=True, slots=True)
class TransformMutation:
    """Transform a sprite's species and optionally skills."""
    species: str
    skills: tuple[str, ...] | None = None
    reset_hp: bool = False
    reset_energy: bool = False


@dataclass(frozen=True, slots=True)
class TraitInteractionMutation:
    """Suppress, remove, or copy a trait."""
    action: str             # "suppress" | "remove" | "copy"
    target: str             # sprite ref
    copy_from: str | None = None
    new_ability: str | None = None


@dataclass(frozen=True, slots=True)
class GainSkillsMutation:
    """Grant temporary skills to a sprite from a skill pool."""
    count: int = 1
    exclude_carried: bool = True
    source: str = "learnset"   # "learnset" | "global" | "opp_last_used"
    target: str = "sprite_self"
    energy_delta: int = 0


@dataclass(slots=True)
class CounterRegister:
    """Register a persistent counter/watcher on the skill."""
    name: str | None = None
    cond: dict | None = None     # Trigger condition
    then: list = field(default_factory=list)  # IR effects to execute
    scope: str = "persistent"
    listen: frozenset | None = None  # explicit trigger set (None = auto-infer)
    once: bool = False            # fire at most once
    threshold: int = 1            # fire every N triggers
    reset_on_fire: bool = True    # reset counter after firing


@dataclass(frozen=True, slots=True)
class MechanismGrant:
    """机制声明（aura / element_convert / morph / grant_choice 的统一落点）。

    落点是一个 GrantEffect：引擎侧 `backend/engine/mechanisms.py` 按
    mechanism 名分派；payload 保存该机制的参数（字段名与 IR op 一致）。
    """
    target: str
    mechanism: str
    payload: dict = field(default_factory=dict, hash=False, compare=False)
    affects: str = "self"           # "self" | "both"（both = 场上双方）
    scope: str = "battlefield"
    source: str = ""


@dataclass(frozen=True, slots=True)
class CounterWrite:
    """精灵级计数器写入（counter op）。"""
    target: str
    key: str
    delta: int = 0
    mode: str = "add"           # "add" | "set"


@dataclass(frozen=True, slots=True)
class SkillRotate:
    """跨精灵技能轮转（skill_rotate op；过山车「己方队伍中所有精灵携带的技能跨精灵向下移动1个位置」）。

    语义见 data/IR_GUIDE.md §3C `skill_rotate`：`target` 是被轮转的队伍，
    `offset` 是轮转位数（默认 1，向下移动；末尾技能回到第一只的第一槽位）。
    """
    target: str = "team_own"
    offset: int = 1


@dataclass(frozen=True, slots=True)
class StarfallTrigger:
    """手动触发星陨印记（starfall_trigger op；引力偏转「以魔法伤害触发敌方的星陨效果」）。

    与攻击命中后的**自然结算**（`battle._execute_skill_vm` 第 6.7 步）走同一个
    `GlobalEffects.trigger_starfall()`：消耗印记层数 + 按 `X² + 24X − 24` 结算幻系伤害。
    `target` 指印记**持有方**（`sprite_opp` = 敌方队伍持有的星陨印记），
    `damage_type` 决定攻防键（物攻→atk/def，魔攻→sp_atk/sp_def，动态攻击按精灵判定）。
    """
    target: str = "sprite_opp"
    damage_type: str = "魔攻"


# Union of all mutation types the VM can produce
Mutation = Union[
    StatChange, ModifierInjection, Damage, Heal, EnergyChange,
    MarkChange, AbnormalChange, WeatherSet, Dispel, Steal, Tick,
    Double, EffectDelta, Charge, Escape, Return, Lock, Interrupt, Exchange,
    Reset, Redirect, Replay, Borrow, CounterRegister, BurstGrant,
    TeamCounterDelta, LivesDelta, LevelChange, DiceRoll, ScheduleEntry,
    InheritEffectsMutation, TransformMutation, TraitInteractionMutation,
    GainSkillsMutation,
    MechanismGrant, CounterWrite,
    StatRandom, StatConvert, ReplaceSkill, StarfallTrigger, SkillRotate,
]

# Journal is an ordered list of mutations
Journal = list[Mutation]
