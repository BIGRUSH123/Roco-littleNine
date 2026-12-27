"""JournalReplayer — apply VM Mutations to mutable battle state.

Pure counterpart to the VM: takes a Journal and replays each Mutation
against the mutable Sprite/GlobalEffects objects, producing side effects
and observer-triggering events.

Domain handlers are split across three focused mixins:
  - `replayer_stats.py`  (`StatsReplayerMixin`): stats, modifiers, dispel, steal, double
  - `replayer_combat.py` (`CombatReplayerMixin`): damage, heal, energy, abnormal, tick, control
  - `replayer_field.py`  (`FieldReplayerMixin`): marks, weather, mechanisms, skills, schedule, meta
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

from backend.vm.effect import _STAT_LABELS
from backend.vm.effect import _STEP_UNITS as _STEP_UNIT
from backend.vm.journal import (
    AbnormalChange,
    Borrow,
    BurstGrant,
    Charge,
    CounterRegister,
    CounterWrite,
    Damage,
    DiceRoll,
    Dispel,
    Double,
    EffectDelta,
    EnergyChange,
    Escape,
    Exchange,
    GainSkillsMutation,
    Heal,
    InheritEffectsMutation,
    Interrupt,
    Journal,
    LevelChange,
    LivesDelta,
    Lock,
    MarkChange,
    MechanismGrant,
    ModifierInjection,
    Mutation,
    Redirect,
    ReplaceSkill,
    Replay,
    ReplayChoice,
    Reset,
    Return,
    ScheduleEntry,
    SkillRotate,
    StarfallTrigger,
    StatChange,
    StatConvert,
    StatRandom,
    Steal,
    TeamCounterDelta,
    Tick,
    TraitInteractionMutation,
    TransformMutation,
    WeatherSet,
)

if TYPE_CHECKING:
    from backend.sim.globals import GlobalEffects
    from backend.sim.sprite import Sprite

    from .observer import ObserverRegistry

from .modifiers import _MAX_COMBO_HITS
from .replayer_combat import CombatReplayerMixin
from .replayer_field import FieldReplayerMixin, apply_burst_grant_to_sprite
from .replayer_stats import (
    _NO_DIRECT_MOD_PERSIST,
    _OPP_TARGET_ALIASES,
    _OWN_TARGET_ALIASES,
    _RATIO_STATS,
    _SKILL_DISTRIBUTE_STATS,
    _SKILL_RATIO_BASE_STATS,
    _SPEED_STEP,
    _STAGE_STATS,
    _STEP_PCT,
    _TOTAL_BASED_RATIO_STATS,
    _VISIBLE_MOD_STATS,
    StatsReplayerMixin,
    _apply_to_all_skills,
    _apply_to_matching_skills,
    _matches_direction,
    _skill_attr_base,
    _write_skill_mod,
)

__all__ = [
    "JournalReplayer",
    "apply_burst_grant_to_sprite",
    "_apply_to_all_skills",
    "_apply_to_matching_skills",
    "_matches_direction",
    "_skill_attr_base",
    "_write_skill_mod",
    "_RATIO_STATS",
    "_TOTAL_BASED_RATIO_STATS",
    "_VISIBLE_MOD_STATS",
    "_STEP_PCT",
    "_SPEED_STEP",
    "_STAGE_STATS",
    "_STAT_LABELS",
    "_STEP_UNIT",
    "_OPP_TARGET_ALIASES",
    "_OWN_TARGET_ALIASES",
    "_SKILL_DISTRIBUTE_STATS",
    "_NO_DIRECT_MOD_PERSIST",
    "_SKILL_RATIO_BASE_STATS",
]


class JournalReplayer(StatsReplayerMixin, CombatReplayerMixin, FieldReplayerMixin):
    """Replays a VM Journal against mutable battle state.

    Usage:
        replayer = JournalReplayer(self_sprite, opp_sprite, globals_, registry)
        events = replayer.replay(journal)
    """

    def __init__(
        self,
        self_sprite: Sprite,
        opp_sprite: Sprite,
        globals_: GlobalEffects,
        registry: ObserverRegistry | None = None,
        team: str = "A",
        species_lookup=None,
        self_skill=None,
        battle=None,
        leaving_sprite: Sprite | None = None,
    ):
        self.self = self_sprite
        self.opp = opp_sprite
        self.globals = globals_
        self.registry = registry
        self.team = team  # "A" or "B"
        self._species_lookup = species_lookup  # callable(number) -> SpeciesStats | None
        self._self_skill = self_skill
        self._battle = battle  # optional ref for trait-level ops
        self._leaving = leaving_sprite  # for post_enemy_leave: the sprite that left
        self._trait_sourcing: bool = False  # True during trait observer then-effect replay
        self._cleared_position_stats: set[str] = set()  # per-replay batch cleanup tracking
        self._energy_deltas: dict[int, int] = {}  # id(m) -> actual delta (capped by max_energy/floor 0)
        # 附加中毒（3013）：本次 replay 批内已追加过中毒的受损精灵 id（每次行动只追加一次）
        self._attached_abnormal_done: set[int] = set()
        # MCTS 仿真模式下跳过所有 UI 显示逻辑（字符串格式化、_sync_mult_display_effect）
        self.is_headless: bool = getattr(battle, '_mcts_sim', False) if battle else False

    def _invalidate_battle_ctx_cache(self) -> None:
        if self._battle is not None and hasattr(self._battle, "_invalidate_ctx_team_cache"):
            self._battle._invalidate_ctx_team_cache()

    # ── Main entry ──

    def replay(self, journal: Journal) -> list[str]:
        """Replay all mutations. Returns event strings for logging."""
        self._cleared_position_stats.clear()
        self._energy_deltas.clear()
        self._attached_abnormal_done.clear()
        if self.is_headless:
            dispatch = self._DISPATCH
            for mutation in journal:
                if type(mutation) is Damage and mutation.hits > 1:
                    seg = Damage(
                        target=mutation.target,
                        amount=mutation.amount,
                        element=mutation.element,
                        type=mutation.type,
                        hits=1,
                    )
                    for _ in range(min(int(mutation.hits), _MAX_COMBO_HITS)):
                        self._apply_damage(seg)
                    continue
                handler = dispatch.get(type(mutation))
                if handler is not None:
                    handler(self, mutation)
            return []
        events: list[str] = []
        for mutation in journal:
            if type(mutation) is Damage and mutation.hits > 1:
                seg = Damage(
                    target=mutation.target,
                    amount=mutation.amount,
                    element=mutation.element,
                    type=mutation.type,
                    hits=1,
                )
                for _ in range(min(int(mutation.hits), _MAX_COMBO_HITS)):
                    ev = self._apply_damage(seg)
                    if ev:
                        events.append(ev)
                continue
            ev = self._apply(mutation)
            if ev:
                events.append(ev)
        return events

    # ── Dispatch ──

    _DISPATCH: dict[type, callable] = {}

    def _apply(self, m: Mutation) -> str:
        handler = self._DISPATCH.get(type(m))
        if handler is not None:
            if self.is_headless:
                handler(self, m)
                return ""
            return handler(self, m)
        return f"Unknown mutation: {type(m).__name__}"

    # ── Helpers ──

    @property
    def _opp_team(self) -> str:
        return "B" if self.team == "A" else "A"

    def _target_team(self, target: str | None, *, default_opp: bool = False) -> str:
        """Resolve a target/team alias to 'A' or 'B' (single source of truth)."""
        if not target:
            return self._opp_team if default_opp else self.team
        if target in _OPP_TARGET_ALIASES:
            return self._opp_team
        if target in _OWN_TARGET_ALIASES:
            return self.team
        return self._opp_team if default_opp else self.team

    def _target_sprite(self, target: str) -> Sprite:
        if target.startswith("skill_at_"):
            return self.self
        if target in _OWN_TARGET_ALIASES:
            return self.self
        if target == "ally_new" and self._battle is not None:
            return self._battle.get_player(self.team).active
        if target == "enemy_new" and self._battle is not None:
            return self._battle.get_opponent(self.team).active
        if target == "sprite_bench" and self._battle is not None:
            player = self._battle.get_player(self.team)
            bench = [s for i, s in enumerate(player.team) if i != player.active_index and not s.is_fainted]
            if bench:
                return random.choice(bench)
            return self.self
        return self.opp

    def _ref_skill_for(self, sprite):
        """目标精灵「本回合正在使用的技能」槽（`adjacent` / `others` 的参考技能）。"""
        if sprite is None:
            return None
        if sprite is self.self:
            return self._self_skill
        if sprite is self.opp:
            if self._battle is None:
                return None
            used = (getattr(self._battle, "_turn_skills", None) or {}).get(self._opp_team) or {}
            used_name = used.get("name", "") if isinstance(used, dict) else ""
            if not used_name:
                return None
            for bs in (getattr(sprite, "skills", None) or []):
                if getattr(bs, "name", "") == used_name:
                    return bs
        return None

    @staticmethod
    def _swap_adjacent_skills(sprite: Sprite) -> None:
        """Swap the current skill with its adjacent neighbors (left and right)."""
        skills = sprite.skills
        if not skills or len(skills) < 2:
            return
        n = len(skills)
        for i in range(0, n - 1, 2):
            skills[i], skills[i + 1] = skills[i + 1], skills[i]


# ── O(1) dispatch dict for JournalReplayer._apply ──
JournalReplayer._DISPATCH = {
    AbnormalChange: JournalReplayer._apply_abnormal_change,
    Borrow: JournalReplayer._apply_borrow,
    BurstGrant: JournalReplayer._apply_burst_grant,
    Charge: JournalReplayer._apply_charge,
    CounterRegister: JournalReplayer._apply_counter_register,
    CounterWrite: JournalReplayer._apply_counter_write,
    Damage: JournalReplayer._apply_damage,
    Dispel: JournalReplayer._apply_dispel,
    Double: JournalReplayer._apply_double,
    EffectDelta: JournalReplayer._apply_effect_delta,
    EnergyChange: JournalReplayer._apply_energy_change,
    Escape: JournalReplayer._apply_escape,
    Exchange: JournalReplayer._apply_exchange,
    GainSkillsMutation: JournalReplayer._apply_gain_skills,
    Heal: JournalReplayer._apply_heal,
    InheritEffectsMutation: JournalReplayer._apply_inherit_effects_mutation,
    Interrupt: JournalReplayer._apply_interrupt,
    LivesDelta: JournalReplayer._apply_lives_delta,
    DiceRoll: JournalReplayer._apply_dice_roll,
    LevelChange: JournalReplayer._apply_level_change,
    Lock: JournalReplayer._apply_lock,
    MarkChange: JournalReplayer._apply_mark_change,
    MechanismGrant: JournalReplayer._apply_mechanism_grant,
    ModifierInjection: JournalReplayer._apply_modifier,
    Redirect: JournalReplayer._apply_redirect,
    Replay: JournalReplayer._apply_replay,
    ReplayChoice: JournalReplayer._apply_replay_choice,
    ReplaceSkill: JournalReplayer._apply_replace_skill,
    Reset: JournalReplayer._apply_reset,
    Return: JournalReplayer._apply_return,
    ScheduleEntry: JournalReplayer._apply_schedule_entry,
    SkillRotate: JournalReplayer._apply_skill_rotate,
    StarfallTrigger: JournalReplayer._apply_starfall_trigger,
    StatChange: JournalReplayer._apply_stat_change,
    StatConvert: JournalReplayer._apply_stat_convert,
    StatRandom: JournalReplayer._apply_stat_random,
    Steal: JournalReplayer._apply_steal,
    TeamCounterDelta: JournalReplayer._apply_team_counter_delta,
    Tick: JournalReplayer._apply_tick,
    TraitInteractionMutation: JournalReplayer._apply_trait_interaction_mutation,
    TransformMutation: JournalReplayer._apply_transform_mutation,
    WeatherSet: JournalReplayer._apply_weather_set,
}
