"""Pass 3: SkillValidatePass — whitelist validation for all IR ops."""
from __future__ import annotations

import re

from backend.vm.compiler.context import CompileError, CompilerContext
from backend.vm.ir_skill import (
    AbnormalOp,
    AuraOp,
    CounterOp,
    ElementConvertOp,
    EnergizeOp,
    ExchangeOp,
    FlagSetOp,
    GrantChoiceOp,
    HealOp,
    HitOp,
    MarkOp,
    MorphOp,
    MultModOp,
    PowerModOp,
    ReplaceSkillOp,
    ResetOp,
    ReviveOp,
    Schedule,
    SkillIROp,
    SkillRotateOp,
    StarfallTriggerOp,
    StatConvertOp,
    StatRandomOp,
    StatStageOp,
    WhenBlock,
)

# RISC attr valid values
VALID_STAGE_STATS = frozenset({"atk", "def", "sp_atk", "sp_def", "speed", "speed_flat"})
VALID_POWER_ATTRS = frozenset({
    "power", "energy_cost", "combo", "priority",
    "energy_cost_mult", "combo_mult", "energy_cost_delta_mult",
    "max_energy",        # 突破能量上限（地脉馈赠）
    "energy_gain_delta",  # 每次回复能量的修正量（盗魂铃「在场时自己回复的能量-4」）
    "use_count_bonus",   # 技能使用次数加成（噼啪噼啪！）
    "attach_abnormal",   # 携带型「命中后追加 N 层中毒」（重金属粉尘，3013）
})
VALID_MULT_ATTRS = frozenset({
    "power_mult", "damage_mult", "damage_reduction", "life_drain",
    "atk", "def", "sp_atk", "sp_def", "speed",  # base stat multipliers
    "speed_flat",  # 速度点数（1 点 = 1 点）
    "combo_set",  # 连击数固定（无差别过滤）
})

# Trait-mode modifier attrs: traits share power_mod/mult_mod attrs plus sprite-level attrs
VALID_TRAIT_MOD_ATTRS = (
    VALID_POWER_ATTRS
    | VALID_MULT_ATTRS
    | frozenset({"starfall_consume_ratio", "immune_abnormal", "immune_stat_down", "swift"})
)

# ── Whitelists ──

VALID_TARGETS = frozenset({
    "sprite_self", "sprite_opp",
    "team_own", "own_team",
    "team_opp", "opp_team",
    "team_both",
    "team_own_benched",
    # 全队 6 只（含替补与力竭者）——当前仅 `energize` 消费，见
    # `replayer._apply_energy_change`（小型打劫「敌方队伍中所有精灵失去1能量」）
    "team_own_all", "team_opp_all",
    "team_burst",
    "skill_off_0", "skill_opp_current",
    "battle",
})

#: 特性侧额外允许的 target 拼写（replayer._target_sprite / observer 路径解析）。
VALID_TRAIT_TARGETS = frozenset({
    "self", "own", "target", "entering", "ally_new", "enemy_new", "sprite_bench",
})
_SKILL_AT_TARGET_RE = re.compile(r"^skill_at_\d+$")

#: `exchange` 的 `target` 是**对家的选择**（与 replayer.self 配对），不是普通 target
#: （见 data/IR_GUIDE.md §3C exchange）。"leaving" = 刚离场者，"entering" = 本次换入者。
VALID_EXCHANGE_TARGETS = frozenset({
    "sprite_opp", "opp", "opp_team", "team_opp", "enemy",
    "leaving", "leaver", "enemy_leaving", "sprite_leaving",
    "entering", "enemy_new", "new_sprite",
})

VALID_STATS = frozenset({
    "hp", "hp_ratio", "hp_missing_ratio", "hp_max",
    "energy", "energy_cost", "energy_cost_reduction", "energy_cost_mult",
    "atk", "def", "sp_atk", "sp_def", "speed",
    "power", "power_mult",
    "damage_reduction", "damage_reduced",
    "damage_mult",
    "heal_reverse",
    "combo", "combo_current", "combo_mult",
    "abnormal_count", "abnormal_stacks",
    "positive_count",
    "negative_count",
    "level",
    "mark_count",
    "times_entered", "times_left",
    "elements_used_count",
    "first_action",
    "charged", "is_charging", "pre_charged",
    "last_tick_damage",
    "adjacent_power_sum",
    "skills_energy_sum",
    "zero_cost_skill_count",
    "skill_count",
    "devotion",
    "fainted",
    "burst_triggered_count",
    "counter_value",
    "prev_skill_type",
    "self_koed",
    "target_fainted",
    "life_drain",
    "ignore_mods",
    "ignore_resistance",
    "survive",
    "extra_action",
    "cooldown",
    "priority",
    "use_count_bonus",
})

VALID_SCOPES = frozenset({
    "persistent", "battlefield", "permanent", "turn",
})

# 计数源（backend/engine/auras.py:COUNT_SOURCES）与巧变池类别
# （backend/engine/morph.py:POOL_BUILDERS）。注册表可扩展，这里只做非空校验，
# 具体名字由引擎在运行时解析（未知名字会被忽略而非编译失败）。
VALID_MARK_ACTIONS = frozenset({
    "apply", "dispel", "steal", "convert", "convert_all", "enhance_all",
})

VALID_SKILL_TYPES = frozenset({
    "物攻", "魔攻", "动态攻击", "防御", "状态",
})

VALID_ELEMENTS = frozenset({
    "光", "冰", "地", "幻", "幽", "恶", "普通",
    "机械", "格斗", "毒", "水", "火", "电", "翼",
    "草", "萌", "虫", "龙",
})


class SkillValidatePass:
    """Validates each IR op against whitelists.

    Checks:
    - target is a valid target
    - stat is a valid stat (for ResetOp)
    - scope is a valid scope
    - skill_type / element are valid (for informational warnings)

    When ``trait_mode=True``, also accepts trait-specific targets
    (``VALID_TRAIT_TARGETS`` / ``skill_at_N``) and trait-level modifier attrs
    (``VALID_TRAIT_MOD_ATTRS``).
    """

    def __init__(self, *, trait_mode: bool = False) -> None:
        self.trait_mode = trait_mode

    def _is_valid_target(self, target: str) -> bool:
        if target in VALID_TARGETS:
            return True
        if self.trait_mode:
            return target in VALID_TRAIT_TARGETS or bool(_SKILL_AT_TARGET_RE.fullmatch(target))
        return False

    def process(self, ctx: CompilerContext) -> None:
        for i, op in enumerate(ctx.ir):
            try:
                self._validate_op(op, i)
            except Exception as e:
                ctx.errors.append(CompileError(
                    op_index=i,
                    message=str(e),
                ))

    def _validate_op(self, op: SkillIROp, idx: int) -> None:
        if isinstance(op, WhenBlock):
            self._validate_when_block(op, idx)
            return
        if isinstance(op, Schedule):
            for child in op.then:
                if not isinstance(child, dict):
                    self._validate_op(child, idx)
            return

        # Validate target field where applicable
        if isinstance(op, ExchangeOp):
            # exchange.target = 对家选择（不是普通 target），单独校验
            self._check(op.target in VALID_EXCHANGE_TARGETS,
                        f"Invalid exchange target '{op.target}'", idx, "target")
        elif hasattr(op, "target"):
            self._check(self._is_valid_target(op.target),
                        f"Invalid target '{op.target}'", idx, "target")
        elif hasattr(op, "from_") and op.from_:
            self._check(self._is_valid_target(op.from_),
                        f"Invalid from_ '{op.from_}'", idx, "from_")

        # Validate stat field for ResetOp
        if isinstance(op, ResetOp) and op.stat:  # empty stat is allowed for damage marker
            self._check(op.stat in VALID_STATS,
                        f"Invalid stat '{op.stat}'", idx, "stat")

        # Validate scope field
        if hasattr(op, "scope") and isinstance(op.scope, str):
            s = op.scope
            if s:
                self._check(s in VALID_SCOPES,
                            f"Invalid scope '{s}'", idx, "scope")

        # Validate specific op types
        if isinstance(op, HitOp):
            self._check(op.type in VALID_SKILL_TYPES,
                        f"Invalid skill_type '{op.type}'", idx, "type")

        if isinstance(op, AbnormalOp) and op.name:
            self._check(len(op.name) > 0,
                        "AbnormalOp name cannot be empty", idx, "name")

        # RISC op validation
        if isinstance(op, StatStageOp) and op.stat and not op.stat.startswith("="):
            self._check(op.stat in VALID_STAGE_STATS,
                        f"Invalid stat_stage stat '{op.stat}'", idx, "stat")
        if isinstance(op, StatRandomOp):
            self._check(op.direction in ("positive", "negative"),
                        f"Invalid stat_random direction '{op.direction}'", idx, "direction")
            for s in op.stats:
                self._check(s in VALID_STAGE_STATS or s in ("atk", "def", "sp_atk", "sp_def", "speed"),
                            f"Invalid stat_random stat '{s}'", idx, "stats")
        if isinstance(op, StatConvertOp):
            self._check(op.from_ in ("positive", "negative"),
                        f"Invalid stat_convert from '{op.from_}'", idx, "from")
            self._check(not op.to or op.to in ("positive", "negative"),
                        f"Invalid stat_convert to '{op.to}'", idx, "to")
        if isinstance(op, ReplaceSkillOp):
            self._check(bool(op.skill), "replace_skill skill cannot be empty", idx, "skill")
            self._check(op.target == "skill_opp_current",
                        f"replace_skill target '{op.target}' not supported", idx, "target")
        if isinstance(op, PowerModOp) and op.attr:
            allowed = VALID_TRAIT_MOD_ATTRS if self.trait_mode else VALID_POWER_ATTRS
            self._check(op.attr in allowed,
                        f"Invalid power_mod attr '{op.attr}'", idx, "attr")
        if isinstance(op, MultModOp) and op.attr:
            allowed = VALID_TRAIT_MOD_ATTRS if self.trait_mode else VALID_MULT_ATTRS
            self._check(op.attr in allowed,
                        f"Invalid mult_mod attr '{op.attr}'", idx, "attr")
        if isinstance(op, HealOp) and isinstance(op.ratio, (int, float)):
            self._check(0.0 <= op.ratio <= 1.0,
                        f"heal ratio must be 0-1, got {op.ratio}", idx, "ratio")
        if isinstance(op, EnergizeOp):
            pass  # delta validated by IRValue resolution
        if isinstance(op, StarfallTriggerOp):
            self._check(op.target in ("sprite_self", "sprite_opp"),
                        f"Invalid starfall_trigger target '{op.target}'", idx, "target")
            self._check(op.damage_type in VALID_SKILL_TYPES,
                        f"Invalid starfall_trigger damage_type '{op.damage_type}'",
                        idx, "damage_type")
        if isinstance(op, SkillRotateOp):
            self._check(op.target in ("team_own", "own_team", "team_opp", "opp_team",
                                      "sprite_self", "sprite_opp"),
                        f"Invalid skill_rotate target '{op.target}'", idx, "target")
        if isinstance(op, ReviveOp):
            pass  # hp_ratio validated by IRValue resolution
        if isinstance(op, FlagSetOp) and op.flag:
            self._check(len(op.flag) > 0,
                        "flag_set flag cannot be empty", idx, "flag")

        # 机制授予类 / 计数器（IR_GUIDE §3A `aura`/`counter`、§3E）
        if isinstance(op, AuraOp):
            self._check(bool(op.stat), "aura stat cannot be empty", idx, "stat")
            self._check(op.stat in VALID_STAGE_STATS or op.stat in VALID_STATS,
                        f"Invalid aura stat '{op.stat}'", idx, "stat")
            self._check(bool(op.count), "aura count cannot be empty", idx, "count")
            self._check(op.per_unit != 0, "aura per_unit cannot be 0", idx, "per_unit")
        if isinstance(op, CounterOp):
            self._check(bool(op.key), "counter key cannot be empty", idx, "key")
            self._check(op.mode in ("add", "set"),
                        f"Invalid counter mode '{op.mode}'", idx, "mode")
        if isinstance(op, ElementConvertOp):
            self._check(bool(op.from_element), "element_convert 'from' cannot be empty", idx, "from")
            self._check(bool(op.to_element), "element_convert 'to' cannot be empty", idx, "to")
        if isinstance(op, MorphOp):
            self._check(bool(op.category), "morph category cannot be empty", idx, "category")
        if isinstance(op, GrantChoiceOp):
            self._check(bool(op.choices), "grant_choice choices cannot be empty", idx, "choices")
            self._check(op.action in ("", "gather"),
                        f"Invalid grant_choice action '{op.action}'", idx, "action")
        if isinstance(op, MarkOp) and op.action:
            self._check(op.action in VALID_MARK_ACTIONS,
                        f"Invalid mark action '{op.action}'", idx, "action")

    def _validate_when_block(self, wb: WhenBlock, idx: int) -> None:
        for _j, child in enumerate(wb.then):
            self._validate_op(child, idx)
        for _j, child in enumerate(wb.else_):
            self._validate_op(child, idx)
        for branch in wb.elif_:
            for _j, child in enumerate(branch.then):
                self._validate_op(child, idx)

    def _check(self, condition: bool, message: str, idx: int, field: str) -> None:
        if not condition:
            raise ValueError(message)
