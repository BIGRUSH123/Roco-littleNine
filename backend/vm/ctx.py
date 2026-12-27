"""Ctx — turn snapshot (read-only register set) + ADDRESS_MAP.

All query expressions resolve against this flat dataclass. The engine
builds a fresh Ctx per skill invocation so skill #2 observes skill #1's effects.
"""

from dataclasses import dataclass, field

from backend.common.constants import DEFAULT_LIVES


@dataclass(slots=True)
class EventContext:
    """Per-trigger event flags — what just happened this action/tick.

    These are NOT snapshot state. They describe the event that caused the
    current Observer trigger to fire. Outside of Observer evaluation
    (e.g. during VM when-block processing), all fields are at their
    defaults (False / "").
    """
    counter_succeeded: bool = False
    was_countered: bool = False
    prev_counter_succeeded: bool = False
    target_fainted: bool = False
    self_koed: bool = False
    opp_switched: bool = False
    self_switched: bool = False
    sprite_left_of: str = ""
    turn_end: bool = False
    skill_position_changed: bool = False
    devotion_triggered: bool = False
    last_tick_abnormal: str = ""
    last_tick_target: str = ""
    abnormal_changed_name: str = ""
    abnormal_changed_target: str = ""
    abnormal_applied_name: str = ""
    abnormal_applied_target: str = ""
    skills_energy_changed_of: str = ""
    positive_changed_of: str = ""
    positive_changed_stat: str = ""
    positive_changed_steps: int = 0
    energy_changed_of: str = ""
    heal_of: str = ""
    damage_taken_of: str = ""
    dispel_what: str = ""
    dispel_target: str = ""


@dataclass(slots=True)
class Ctx:
    """Turn snapshot — read-only register set.

    Fields map to IR register names. Every query expression resolves via
    ADDRESS_MAP -> getattr(ctx, field_name). Dict registers use 'name'
    parameter for sub-indexing.

    All fields have sensible defaults so tests can construct minimal Ctx objects.
    """

    # ── 事件上下文（由引擎在每个触发点构建） ──
    event: EventContext = field(default_factory=EventContext)

    # ── 己方精灵 ──
    hp_self: int = 0
    hp_self_ratio: float = 1.0
    hp_self_max: int = 100
    energy_self: int = 0
    atk_self: int = 100
    def_self: int = 100
    sp_atk_self: int = 100
    sp_def_self: int = 100
    speed_self: int = 100
    priority_self: int = 0               # action priority modifier
    damage_reduction_self: float = 0.0  # 0.0=no reduction, 1.0=immune
    abnormal_count_self: int = 0
    abnormal_stacks_self: dict[str, int] = field(default_factory=dict)
    positive_count_self: int = 0
    negative_count_self: int = 0
    level_self: int = 60
    first_action_self: bool = False
    first_action_battle_self: bool = False
    charged_self: bool = False
    is_charging_self: bool = False       # charging (not yet released)
    is_charging_opp: bool = False
    times_entered_self: int = 0          # cumulative entry count
    times_left_self: int = 0             # cumulative leave count
    elements_used_count_self: int = 0    # distinct elements used
    skills_energy_sum_self: int = 0      # sum of all skill energy costs
    just_entered: bool = False           # entered this turn (for sprite_entered cond)
    just_acted_self: bool = False        # self just used a skill (for sprite_acted cond)
    skill_elements_self: frozenset = frozenset()  # elements of carried skills
    stat_stages_self: dict[str, int] = field(default_factory=dict)  # {stat: stage} positive=boost
    energy_cost_sum_self: dict[str, int] = field(default_factory=dict)  # {type/element/tag: total energy}
    zero_cost_skill_count_self: int = 0  # number of 0-cost skills carried
    # VM modifier injections (cross-skill, read from _modifiers by build_ctx)
    power_mult_self: float = 1.0
    damage_mult_self: float = 1.0
    energy_cost_mult_self: float = 0.0
    combo_mult_self: float = 0.0
    life_drain_self: float = 0.0
    mark_bonus_own: float = 0.0  # damage bonus from own team marks

    # ── 血脉 / 属性 ──
    bloodline_self: str = ""             # own sprite bloodline (e.g. "首领")
    bloodline_opp: str = ""              # opponent sprite bloodline
    # 混血（游戏内文本 3015）：非本系血脉 / 首领 / 污染 / 奇异血脉。
    # 判定在 backend/engine/bloodline.py:is_mixed_blood()，由 snapshot 预计算，
    # 条件 is_mixed_blood 只读寄存器（backend/vm/cond.py）。
    is_mixed_blood_self: bool = False
    is_mixed_blood_opp: bool = False
    elements_self: tuple[str, ...] = ()  # own sprite species elements (e.g. ("水", "冰"))
    elements_opp: tuple[str, ...] = ()   # opponent sprite species elements
    # 体重（kg）：`SpeciesStats.weight`（sidecar `data/sprites/_weights.json`，
    # 由 nrc Catalog.lua 区间**取中点**）。派生查询 `weight_diff` = 自己 − 对方
    # （带符号；取绝对值的写法见 data/IR_GUIDE.md §1.2）。
    weight_self: float = 0.0
    weight_opp: float = 0.0

    # ── 敌方精灵 ──
    hp_opp: int = 0
    hp_opp_ratio: float = 1.0
    hp_opp_max: int = 100
    energy_opp: int = 0
    atk_opp: int = 100
    def_opp: int = 100
    sp_atk_opp: int = 100
    sp_def_opp: int = 100
    speed_opp: int = 100
    damage_reduction_opp: float = 0.0
    abnormal_count_opp: int = 0
    abnormal_stacks_opp: dict[str, int] = field(default_factory=dict)
    positive_count_opp: int = 0
    negative_count_opp: int = 0
    level_opp: int = 60
    charged_opp: bool = False
    skill_elements_opp: frozenset = frozenset()
    skill_element_count_self: int = 0     # distinct skill elements carried
    skill_element_count_opp: int = 0
    stat_stages_opp: dict[str, int] = field(default_factory=dict)  # {stat: stage} positive=boost
    skills_energy_sum_opp: int = 0
    power_mult_opp: float = 1.0
    damage_mult_opp: float = 1.0

    # ── 双方队伍 ──
    mark_count_own: int = 0              # total mark stacks on own team
    mark_stacks_own: dict[str, int] = field(default_factory=dict)  # {name: stacks}
    mark_count_opp: int = 0              # total mark stacks on opponent team
    mark_stacks_opp: dict[str, int] = field(default_factory=dict)  # {name: stacks}
    mark_count_both: int = 0             # mark_count_own + mark_count_opp
    skill_count_own: dict[str, int] = field(default_factory=dict)  # {skill_name: count}
    skill_element_counts_self: dict[str, int] = field(default_factory=dict)  # {element: count}
    skill_element_counts_opp: dict[str, int] = field(default_factory=dict)  # {element: count}
    team_counters_own: dict[str, int] = field(default_factory=dict)  # {key: count}
    team_counters_opp: dict[str, int] = field(default_factory=dict)  # {key: count}
    team_elements_own: frozenset = frozenset()  # elements of all sprites on own team
    team_elements_opp: frozenset = frozenset()  # elements of all sprites on opponent team
    devotion_own: dict[str, int] = field(default_factory=dict)     # {name: stacks}
    devotion_opp: dict[str, int] = field(default_factory=dict)
    abnormal_stacks_battle: dict[str, int] = field(default_factory=dict)  # {name: total across both sides}
    fainted_own: int = 0                 # own team fainted count
    fainted_opp: int = 0                 # opponent team fainted count
    lives_own: int = DEFAULT_LIVES          # own team lives (魔力值)
    lives_opp: int = DEFAULT_LIVES          # opponent team lives
    burst_triggered_count_own: int = 0   # distinct burst types triggered by own team
    moe_team_stacks: int = 0             # total 萌化 stacks on own team (excluding self)
    counters_self: dict[str, int] = field(default_factory=dict)  # sprite counters {key: n}
    counters_opp: dict[str, int] = field(default_factory=dict)   # opponent sprite counters

    # ── 上回合系别/能耗寄存器（覆盖写快照，见 IR_GUIDE §1.2 / §五）──
    # 与 team_counters 的 `element:<系别>`（累计、从不清零）不同：这几项只描述
    # **上一回合**，由 sim/battle.py:_write_turn_match_counters 在回合末覆盖写入。
    last_turn_element_own: dict[str, int] = field(default_factory=dict)   # {系别: 使用次数}
    last_turn_element_opp: dict[str, int] = field(default_factory=dict)
    last_turn_element_both: dict[str, int] = field(default_factory=dict)  # own + opp 逐键求和
    last_turn_energy_sum_own: int = 0    # 上一回合己方使用技能的能耗之和
    last_turn_energy_sum_opp: int = 0
    last_turn_energy_sum_both: int = 0

    # ── 技能（当前发动的技能） ──
    power_self: int = 0                  # skill base power
    adjacent_power_sum: int = 0          # sum of adjacent skill powers
    adjacent_power_diff: int = 0         # |left adjacent power − right adjacent power|
    power_opp: int = 0                   # opponent current skill base power
    skill_type_self: str = ""            # "物攻" | "魔攻" | "动态攻击" | "防御" | "状态"
    skill_type_opp: str = ""             # opponent skill type
    element_self: str = ""               # current skill element
    element_opp: str = ""                # opponent current skill element
    element_advantage: float = 1.0       # type effectiveness: 0.5=resist, 1.0=neutral, 2.0=SE
    skill_tag_self: str = ""             # current skill tag
    combo_self: int = 0                  # current combo count
    energy_cost_self: int = 0            # current skill energy cost
    energy_cost_reduction_self: int = 0  # cumulative energy cost reduction (base - current)
    energy_cost_opp: int = 0             # opponent skill total energy cost
    energy_delta_self: int = 0           # energy change delta this event
    heal_delta_self: int = 0             # heal delta this event
    heal_delta_opp: int = 0              # opponent heal delta this event
    skill_name_self: str = ""            # current skill name
    damage_taken_this_turn: int = 0      # number of hits taken this turn (accumulated)
    damage_reduced_self: int = 0         # damage reduced this turn (accumulated)
    prev_skill_type: str = ""            # previous skill type (for prev_skill_is)
    prev_damage_taken_self: bool = False # self took damage last turn
    prev_damage_taken_opp: bool = False  # opponent took damage last turn

    # ── 技能追踪 ──
    skill_index: int = 0                 # position in skill list (0-indexed)
    last_tick_damage_self: int = 0       # most recent tick damage taken
    last_tick_damage_opp: int = 0        # most recent tick damage dealt

    # ── 战场 ──
    weather: str = ""                    # current weather
    turn: int = 0
    is_first: bool = False               # this skill is first action this turn
    is_night: bool = False               # 王国入夜（世界状态，由对局配置写入）

    # ── 计次器快照 ──
    counter_values: dict[str, int] = field(default_factory=dict)  # {name: count}

    def swapped_view(self) -> "Ctx":
        """Return a new Ctx with self ↔ opp and own ↔ opp fields swapped.

        Used for post_damage observer replay: when the observer's owner is the
        defender, the replayer swaps self/opp so that "sprite_opp" resolves to
        the attacker. The ctx must be swapped too so stat reads (atk_self,
        def_opp, etc.) match the replayer's perspective.
        """
        import copy

        other = copy.copy(self)
        other.event = copy.copy(self.event)

        # --- self ↔ opp (mirrored fields) ---
        for suffix_self, suffix_opp in [
            ("_self", "_opp"),
        ]:
            for base in ("hp", "hp_max", "hp_ratio", "energy",
                         "atk", "def", "sp_atk", "sp_def", "speed",
                         "damage_reduction", "abnormal_count", "positive_count", "negative_count", "level",
                         "charged", "skills_energy_sum",
                         "power_mult", "damage_mult",
                         "last_tick_damage", "prev_damage_taken",
                         "bloodline", "elements", "is_mixed_blood",
                         "heal_delta", "energy_delta", "weight"):
                field_self = f"{base}{suffix_self}"
                field_opp = f"{base}{suffix_opp}"
                if hasattr(other, field_self) and hasattr(other, field_opp):
                    setattr(other, field_self, getattr(self, field_opp))
                    setattr(other, field_opp, getattr(self, field_self))

        # --- dict fields ---
        other.abnormal_stacks_self = dict(self.abnormal_stacks_opp)
        other.abnormal_stacks_opp = dict(self.abnormal_stacks_self)
        other.stat_stages_self = dict(self.stat_stages_opp)
        other.stat_stages_opp = dict(self.stat_stages_self)
        other.skill_elements_self = frozenset(self.skill_elements_opp)
        other.skill_elements_opp = frozenset(self.skill_elements_self)
        other.skill_element_counts_self = dict(self.skill_element_counts_opp)
        other.skill_element_counts_opp = dict(self.skill_element_counts_self)
        other.skill_element_count_self, other.skill_element_count_opp = (
            self.skill_element_count_opp, self.skill_element_count_self)

        # --- event 标志也要跟着换视角 ---
        # `on_ko` / `on_self_ko` 分别是 `event.target_fainted` / `event.self_koed`
        # （cond.py），它们是**方向敏感**的：换到对方视角后，"我打赢了它"与
        # "我被它打赢"必须互换，否则两个条件会同时为真（实测「付给恶魔的赎价」
        # 一次力竭触发 3 条 lives 变更、双方各挨一刀）。
        other.event.target_fainted, other.event.self_koed = (
            self.event.self_koed, self.event.target_fainted)

        # --- skill fields ---
        other.power_self, other.power_opp = self.power_opp, self.power_self
        other.skill_type_self, other.skill_type_opp = self.skill_type_opp, self.skill_type_self
        other.element_self, other.element_opp = self.element_opp, self.element_self
        other.energy_cost_self, other.energy_cost_opp = self.energy_cost_opp, self.energy_cost_self

        # --- team own ↔ opp ---
        other.mark_count_own, other.mark_count_opp = self.mark_count_opp, self.mark_count_own
        other.mark_stacks_own = dict(self.mark_stacks_opp)
        other.mark_stacks_opp = dict(self.mark_stacks_own)
        other.team_counters_own = dict(self.team_counters_opp)
        other.team_counters_opp = dict(self.team_counters_own)
        other.team_elements_own = frozenset(self.team_elements_opp)
        other.team_elements_opp = frozenset(self.team_elements_own)
        other.devotion_own = dict(self.devotion_opp)
        other.devotion_opp = dict(self.devotion_own)
        other.fainted_own, other.fainted_opp = self.fainted_opp, self.fainted_own
        other.lives_own, other.lives_opp = self.lives_opp, self.lives_own
        other.counters_self = dict(self.counters_opp)
        other.counters_opp = dict(self.counters_self)
        # 上回合系别/能耗的 own ↔ opp（both 是对称量，不参与换视角）
        other.last_turn_element_own = dict(self.last_turn_element_opp)
        other.last_turn_element_opp = dict(self.last_turn_element_own)
        other.last_turn_energy_sum_own, other.last_turn_energy_sum_opp = (
            self.last_turn_energy_sum_opp, self.last_turn_energy_sum_own)

        return other


# ── ADDRESS_MAP ──
# Maps (of, q) tuples to Ctx field names. The resolve() function uses this
# for O(1) field lookup instead of linear search.

ADDRESS_MAP: dict[tuple[str, str], str] = {
    # sprite_self
    ("sprite_self", "hp"):                 "hp_self",
    ("sprite_self", "hp_ratio"):           "hp_self_ratio",
    ("sprite_self", "energy"):             "energy_self",
    ("sprite_self", "energy_cost"):        "energy_cost_self",
    ("sprite_self", "skills_energy_sum"):  "skills_energy_sum_self",
    ("sprite_self", "abnormal_count"):     "abnormal_count_self",
    ("sprite_self", "abnormal_stacks"):    "abnormal_stacks_self",
    ("sprite_self", "times_entered"):      "times_entered_self",
    ("sprite_self", "times_left"):         "times_left_self",
    ("sprite_self", "elements_used_count"):"elements_used_count_self",
    ("sprite_self", "positive_count"):     "positive_count_self",
    ("sprite_self", "negative_count"):     "negative_count_self",
    ("sprite_self", "level"):              "level_self",
    ("sprite_self", "zero_cost_skill_count"): "zero_cost_skill_count_self",
    ("sprite_self", "priority"):           "priority_self",
    ("sprite_self", "atk"):               "atk_self",
    ("sprite_self", "def"):               "def_self",
    ("sprite_self", "sp_atk"):            "sp_atk_self",
    ("sprite_self", "sp_def"):            "sp_def_self",
    ("sprite_self", "speed"):             "speed_self",
    ("sprite_self", "hp_max"):            "hp_self_max",
    ("sprite_self", "adjacent_power_sum"): "adjacent_power_sum",
    ("sprite_self", "adjacent_power_diff"): "adjacent_power_diff",
    ("sprite_self", "weight"):             "weight_self",
    ("sprite_opp",  "weight"):             "weight_opp",
    ("sprite_self", "damage_reduced"):     "damage_reduced_self",
    ("sprite_self", "damage_reduction"):   "damage_reduction_self",
    ("sprite_self", "last_tick_damage"):   "last_tick_damage_self",
    ("sprite_self", "charged"):            "charged_self",
    ("sprite_self", "is_charging"):        "is_charging_self",
    ("sprite_self", "_charging"):          "is_charging_self",
    ("sprite_opp",  "is_charging"):        "is_charging_opp",
    ("sprite_opp",  "_charging"):          "is_charging_opp",
    ("sprite_self", "first_action"):       "first_action_self",
    ("sprite_self", "first_action_battle"): "first_action_battle_self",
    ("sprite_self", "bloodline"):          "bloodline_self",
    ("sprite_self", "is_mixed_blood"):     "is_mixed_blood_self",
    ("sprite_self", "elements"):           "elements_self",
    ("sprite_self", "element_advantage"):  "element_advantage",
    ("sprite_self", "energy_cost_sum"):    "energy_cost_sum_self",
    ("sprite_self", "power_mult"):         "power_mult_self",
    ("sprite_self", "damage_mult"):        "damage_mult_self",
    ("sprite_self", "energy_cost_mult"):   "energy_cost_mult_self",
    ("sprite_self", "combo_mult"):         "combo_mult_self",
    ("sprite_self", "life_drain"):         "life_drain_self",
    ("sprite_self", "mark_bonus"):         "mark_bonus_own",
    ("sprite_self", "energy_delta"):       "energy_delta_self",
    ("sprite_self", "heal_delta"):         "heal_delta_self",

    # sprite_opp
    ("sprite_opp", "bloodline"):           "bloodline_opp",
    ("sprite_opp", "is_mixed_blood"):      "is_mixed_blood_opp",
    ("sprite_opp", "elements"):            "elements_opp",
    ("sprite_opp", "hp"):                  "hp_opp",
    ("sprite_opp", "hp_ratio"):            "hp_opp_ratio",
    ("sprite_opp", "energy"):             "energy_opp",
    ("sprite_opp", "energy_cost"):         "energy_cost_opp",
    ("sprite_opp", "abnormal_count"):      "abnormal_count_opp",
    ("sprite_opp", "abnormal_stacks"):     "abnormal_stacks_opp",
    ("sprite_opp", "positive_count"):      "positive_count_opp",
    ("sprite_opp", "negative_count"):      "negative_count_opp",
    ("sprite_opp", "level"):               "level_opp",
    ("sprite_opp", "last_tick_damage"):    "last_tick_damage_opp",
    ("sprite_opp", "atk"):                 "atk_opp",
    ("sprite_opp", "def"):                 "def_opp",
    ("sprite_opp", "sp_atk"):              "sp_atk_opp",
    ("sprite_opp", "sp_def"):              "sp_def_opp",
    ("sprite_opp", "speed"):              "speed_opp",
    ("sprite_opp", "charged"):             "charged_opp",
    ("sprite_opp", "damage_reduction"):    "damage_reduction_opp",
    ("sprite_opp", "hp_max"):             "hp_opp_max",
    ("sprite_opp", "skills_energy_sum"):   "skills_energy_sum_opp",
    ("sprite_opp", "power_mult"):          "power_mult_opp",
    ("sprite_opp", "damage_mult"):         "damage_mult_opp",
    ("sprite_opp", "heal_delta"):          "heal_delta_opp",

    # battle
    ("battle", "abnormal_stacks"):         "abnormal_stacks_battle",
    ("battle", "weather"):                 "weather",

    # team_both
    ("team_both", "mark_count"):           "mark_count_both",

    # team_own
    ("team_own", "mark_count"):            "mark_count_own",
    ("team_own", "mark_stacks"):          "mark_stacks_own",
    ("team_own", "skill_count"):           "skill_count_own",
    ("team_own", "team_counter"):          "team_counters_own",
    ("team_own", "devotion"):              "devotion_own",
    ("team_own", "fainted"):              "fainted_own",
    ("team_own", "burst_triggered_count"): "burst_triggered_count_own",
    ("team_own", "lives"):               "lives_own",
    ("team_own", "elements"):              "team_elements_own",
    ("team_own", "moe_stacks"):          "moe_team_stacks",
    ("sprite_self", "lives"):            "lives_own",
    ("sprite_self", "counter"):          "counters_self",

    # team_opp
    ("team_opp", "mark_count"):            "mark_count_opp",
    ("team_opp", "mark_stacks"):          "mark_stacks_opp",
    ("team_opp", "team_counter"):          "team_counters_opp",
    ("team_opp", "devotion"):              "devotion_opp",
    ("team_opp", "fainted"):              "fainted_opp",
    ("team_opp", "lives"):               "lives_opp",
    ("team_opp", "elements"):              "team_elements_opp",
    ("sprite_opp", "lives"):             "lives_opp",
    ("sprite_opp", "counter"):           "counters_opp",

    # battle (世界状态)
    ("battle", "is_night"):                "is_night",

    # 上回合系别/能耗（覆盖写寄存器；last_turn_element 需 name 子索引）
    ("team_own", "last_turn_element"):      "last_turn_element_own",
    ("team_opp", "last_turn_element"):      "last_turn_element_opp",
    ("team_both", "last_turn_element"):     "last_turn_element_both",
    ("team_own", "last_turn_energy_sum"):   "last_turn_energy_sum_own",
    ("team_opp", "last_turn_energy_sum"):   "last_turn_energy_sum_opp",
    ("team_both", "last_turn_energy_sum"):  "last_turn_energy_sum_both",

    # skill_off_0 (current attacking skill)
    ("skill_off_0", "power_base"):         "power_self",
    ("skill_off_0", "element"):            "element_self",
    ("skill_off_0", "adjacent_power_sum"): "adjacent_power_sum",
    ("skill_off_0", "adjacent_power_diff"): "adjacent_power_diff",
    ("skill_off_0", "combo_current"):      "combo_self",
    ("skill_off_0", "energy_cost"):        "energy_cost_self",
    ("skill_off_0", "counter_value"):      "counter_values",
    ("skill_off_0", "energy_cost_reduction"): "energy_cost_reduction_self",

    # skill_opp_current
    ("skill_opp_current", "power_base"):   "power_opp",
    ("skill_opp_current", "element"):       "element_opp",
    ("skill_opp_current", "energy_total"): "energy_cost_opp",
}


def _validate_address_map() -> None:
    """Verify every ADDRESS_MAP entry points to an actual Ctx field."""
    valid_fields = set(Ctx.__dataclass_fields__)
    for (of, q), field_name in ADDRESS_MAP.items():
        if field_name not in valid_fields:
            raise AttributeError(
                f"ADDRESS_MAP ({of}, {q}) -> '{field_name}' is not a Ctx field"
            )


_validate_address_map()
