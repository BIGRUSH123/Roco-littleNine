"""Stats, modifiers, dispel, steal, and buff-sync handlers for JournalReplayer."""

from __future__ import annotations

import random
from copy import copy

from backend.vm.effect import _STAT_LABELS
from backend.vm.effect import _STEP_UNITS as _STEP_UNIT
from backend.vm.journal import (
    Dispel,
    Double,
    EffectDelta,
    ModifierInjection,
    StatChange,
    StatConvert,
    StatRandom,
    Steal,
)

# Stats whose values are ratios (display as percentage)
_RATIO_STATS: frozenset[str] = frozenset({
    "power_mult", "damage_mult", "damage_reduction",
    "energy_cost_mult",
    "heal_reverse", "life_drain",
    "ignore_resistance", "ignore_mods", "survive",
})

# Ratio stats where the modifier stores the TOTAL (1.0 + bonus), not the bonus.
# When creating display effects, we convert: display_mult = delta - 1.0.
_TOTAL_BASED_RATIO_STATS: frozenset[str] = frozenset({
    "power_mult", "damage_mult",
})

# Modifier stats that should also create a visible StatBuffEffect.
# These are integer-count stats that players expect to see as buff/debuff icons.
# (power is excluded: values are direct power amounts with per-skill scope,
# not global sprite buffs.)
_VISIBLE_MOD_STATS: frozenset[str] = frozenset({
    "combo", "priority", "life_drain", "power_mod",
})

_STEP_PCT = 10        # 非速度六维：1步=10%
_SPEED_STEP = 10       # 速度：1步=10点

# Stage stats that can also appear as value-based ModifierInjections.
# Value → steps: non-speed: steps = int(value * 10); speed: steps = int(value / 10).
_STAGE_STATS: frozenset[str] = frozenset({
    "atk", "def", "sp_atk", "sp_def", "speed",
    "speed_flat",  # 速度点数（1 step = 1 点，零头通道）
})

# Canonical target/team alias sets (single source of truth for JournalReplayer)
_OPP_TARGET_ALIASES: frozenset[str] = frozenset({
    "sprite_opp", "opp", "team_opp", "opp_team", "enemy",
})
_OWN_TARGET_ALIASES: frozenset[str] = frozenset({
    "sprite_self", "self", "team_own", "own_team", "own", "skill_off_0",
})

# Stats that distribute to all BattleSkills when skill_filter="all" is used
# on a sprite-scoped target (e.g. power_mod {target: "sprite_self", skill_filter: "all"})
_SKILL_DISTRIBUTE_STATS = frozenset({"energy_cost", "power", "combo", "priority"})

#: 不进 `_PER_TURN_KEYS` 清理、也不需要「跨回合重放」的携带型技能属性。
#: `attach_abnormal`（附加中毒，3013）写在 BattleSkill._modifiers 里天然跨回合保留，
#: 若再登记进 _trait_direct_effects，每回合 _apply_direct_mods 会再加一次 → 叠加错误。
_NO_DIRECT_MOD_PERSIST = frozenset({"attach_abnormal"})

_SKILL_RATIO_BASE_STATS: frozenset[str] = frozenset({
    "power_mult", "damage_mult", "energy_cost_mult",
    "heal_reverse", "ignore_resistance", "ignore_mods", "survive",
})


def _matches_direction(stat_key: str, steps: int, what: str) -> bool:
    """该 StatBuffEffect 是否属于 `what`（"positive"/"negative"）方向。

    口径与 `JournalReplayer._match_stat_effect` 一致：`energy_cost` 的正负含义
    与其余维度相反（能耗 -N 才是增益）。
    """
    if stat_key == 'energy_cost':
        if what == "negative":
            return steps > 0
        return steps < 0
    if what == "positive":
        return steps > 0
    return steps < 0


def _skill_attr_base(bs, stat: str) -> int | None:
    """技能**自带基础值**（power / energy_cost），供 `mode:"set_base"` 反算增量。

    「基础值」= 生效技能的自带值（巧变/借用产物按替换后的技能算，与
    `BattleSkill.power` / `.energy_cost` 的 base 项口径一致）。
    非「基础值 + 增量」结构的 attr 返回 None（调用方退化为 `mode:"set"`）。
    """
    if stat not in ("power", "energy_cost"):
        return None
    skill = getattr(bs, "replaced_by", None) or getattr(bs, "base", None)
    if skill is None:
        return None
    return int(getattr(skill, stat, 0) or 0)


def _write_skill_mod(bs, bs_mods, m, delta) -> None:
    """把 MOD 写进技能槽 `_modifiers`（add/set/multiply/set_base 四种语义）。"""
    default = 1.0 if m.stat in _SKILL_RATIO_BASE_STATS else 0.0
    cur = bs_mods.get(m.stat, default)
    if m.mode == "add":
        bs_mods[m.stat] = cur + delta
    elif m.mode == "set_base":
        base = _skill_attr_base(bs, m.stat)
        bs_mods[m.stat] = delta if base is None else delta - base
    elif m.mode == "set":
        bs_mods[m.stat] = delta
    elif m.mode == "multiply":
        bs_mods[m.stat] = cur * delta if cur else delta


def _apply_to_all_skills(sprite, m, replayer=None) -> str:
    """Distribute a modifier to all BattleSkills on the sprite."""
    delta = m.value
    if m.stat == "energy_cost" and m.mode != "set_base":
        delta *= sprite._modifiers.get("energy_cost_delta_mult", 1.0)
    for bs in (sprite.skills or []):
        bs_mods = getattr(bs, '_modifiers', None)
        if bs_mods is None:
            continue
        _write_skill_mod(bs, bs_mods, m, delta)
        # Permanent scope: persist to sprite._modifiers so load_permanent_mods()
        # can restore after _SKILL_PER_TURN_KEYS cleanup each turn.
        if m.scope == "permanent" and bs.name:
            key = f"skill.{bs.name}.{m.stat}"
            sprite._modifiers[key] = bs_mods[m.stat]
    if replayer is not None and replayer.is_headless:
        return ""
    # Create display-only effect for trait tooltip (energy_cost, combo, priority, etc.)
    source = m.source or ""
    if source and replayer is not None:
        replayer._sync_mult_display_effect(
            sprite, m.stat, 0.0, m.scope, source,
            display_value=float(delta))
    label = _STAT_LABELS.get(m.stat, m.stat)
    if m.stat == "energy_cost":
        prefix = "基础" if m.mode == "set_base" else ""
        return f"{sprite.name} 全技能{prefix}能耗{delta:+.0f}"
    return f"{sprite.name} 全技能{label}{delta:+.0f}"


def _apply_to_matching_skills(sprite, m, mark_energy_mod: int = 0, replayer=None,
                              ref_bs=None, *, persist: bool = True) -> str:
    """Apply a modifier to BattleSkills matching skill_where / skill_filter / element.

    When persist=True (default), also registers the effect in sprite._trait_direct_effects
    so reapply_all_direct_mods() can restore it after _PER_TURN_KEYS cleanup.

    mark_energy_mod: team-level mark energy reduction (not in bs.energy_cost property).
    ref_bs: 目标精灵本回合正在使用的技能槽（`adjacent` / `others` 的参考技能）。
    """
    from backend.engine.modifiers import match_skill_slot

    delta = m.value
    if m.stat == "energy_cost" and m.mode != "set_base":
        delta *= sprite._modifiers.get("energy_cost_delta_mult", 1.0)
    applied = False
    battle = getattr(replayer, "_battle", None) if replayer is not None else None
    for bs in (sprite.skills or []):
        bs_mods = getattr(bs, '_modifiers', None)
        if bs_mods is None:
            continue
        if not match_skill_slot(
            bs,
            skill_where=m.skill_where,
            skill_filter=m.skill_filter,
            element=m.element,
            mark_energy_mod=mark_energy_mod,
            sprite=sprite,
            ref_bs=ref_bs,
            battle=battle,
        ):
            continue
        _write_skill_mod(bs, bs_mods, m, delta)
        applied = True

    # Register for turn-to-turn persistence (survives _PER_TURN_KEYS cleanup)
    # attach_abnormal 不在 _PER_TURN_KEYS 里、本来就不被清，且重放会跨回合叠加 → 不登记
    if (persist and applied and m.scope != "turn" and m.mode in ("add", "set", "set_base")
            and m.stat not in _NO_DIRECT_MOD_PERSIST):
        effect_dict = {
            "op": "power_mod",
            "attr": m.stat,
            "delta": m.value,
            "mode": m.mode,
            "skill_where": m.skill_where,
            "skill_filter": m.skill_filter,
            "element": m.element,
            "source": m.source,
        }
        if not m.skill_filter:
            del effect_dict["skill_filter"]
        if not m.element:
            del effect_dict["element"]
        if not m.source:
            del effect_dict["source"]
        if m.ttl > 0:
            effect_dict["ttl"] = m.ttl
        direct_effects = getattr(sprite, '_trait_direct_effects', None)
        if direct_effects is None:
            sprite._trait_direct_effects = []
        if effect_dict not in sprite._trait_direct_effects:
            sprite._trait_direct_effects.append(effect_dict)
        if replayer is not None and replayer._battle is not None:
            replayer._battle._vm_engine.trait_loader._direct_mod_sprite_ids.add(id(sprite))

    if not applied:
        return ""
    if replayer is not None and replayer.is_headless:
        return ""

    label = _STAT_LABELS.get(m.stat, m.stat)
    source = m.source or ""
    # Create display-only StatBuffEffect for trait tooltip
    if persist and source:
        from backend.vm.effect import StatBuffEffect
        eff_name = _STAT_LABELS.get(m.stat, m.stat)
        existing = next(
            (e for e in getattr(sprite, 'active_effects', [])
             if isinstance(e, StatBuffEffect) and e.stat_key == m.stat
             and e.source == source and e.steps == 0),
            None,
        )
        if m.stat == "energy_cost":
            # Absolute value: show cost reduction (negative delta = reduction)
            display_val = float(delta)
            if existing is not None:
                existing.display_value = display_val
                existing.scope = m.scope or "battlefield"
                if m.ttl > 0:
                    existing.ttl = max(existing.ttl, m.ttl)
            else:
                active = getattr(sprite, 'active_effects', None)
                if active is not None:
                    active.append(StatBuffEffect(
                        name=eff_name, source=source,
                        scope=m.scope or "battlefield",
                        stat_key=m.stat, steps=0,
                        display_value=display_val,
                        ttl=m.ttl,
                    ))
            return ""  # energy bar shows cost visually
        elif m.stat == "power_mod":
            if existing is not None:
                existing.display_value = delta * 10
                existing.scope = "battlefield"
                if m.ttl > 0:
                    existing.ttl = max(existing.ttl, m.ttl)
            else:
                active = getattr(sprite, 'active_effects', None)
                if active is not None:
                    active.append(StatBuffEffect(
                        name=eff_name, source=source, scope="battlefield",
                        stat_key=m.stat, steps=0, display_value=delta * 10,
                        ttl=m.ttl,
                    ))
            element = (m.skill_where or {}).get("element", "")
            prefix = f"{element}" if element else ""
            return f"{sprite.name} {prefix}{label}{delta * 10:+.0f}"
        elif m.stat in _RATIO_STATS:
            display_bonus = delta - 1.0 if m.stat in _TOTAL_BASED_RATIO_STATS else delta
            if existing is not None:
                existing.display_mult = display_bonus
                existing.scope = m.scope or "battlefield"
                if m.ttl > 0:
                    existing.ttl = max(existing.ttl, m.ttl)
            else:
                active = getattr(sprite, 'active_effects', None)
                if active is not None:
                    active.append(StatBuffEffect(
                        name=eff_name, source=source,
                        scope=m.scope or "battlefield",
                        stat_key=m.stat, steps=0, display_mult=display_bonus,
                        ttl=m.ttl,
                    ))
            return f"{sprite.name} {label}={delta:.0%}"
        else:
            # Non-ratio, non-stage stats: display as absolute delta
            if existing is not None:
                existing.display_value = delta
                existing.scope = m.scope or "battlefield"
                if m.ttl > 0:
                    existing.ttl = max(existing.ttl, m.ttl)
            else:
                active = getattr(sprite, 'active_effects', None)
                if active is not None:
                    active.append(StatBuffEffect(
                        name=eff_name, source=source,
                        scope=m.scope or "battlefield",
                        stat_key=m.stat, steps=0, display_value=delta,
                        ttl=m.ttl,
                    ))
            return f"{sprite.name} {label}{delta:+.0f}"
    # No source → just log, no display effect
    if m.stat == "energy_cost":
        return ""
    if m.stat == "_burst_extended":
        return ""
    if m.stat in _RATIO_STATS:
        return f"{sprite.name} {label}={delta:.0%}"
    return f"{sprite.name} {label}{delta:+.0f}"


class StatsReplayerMixin:
    """Stat stages, modifiers, dispel, steal, double, and effect-sync handlers."""

    def _apply_stat_change(self, m: StatChange) -> str:
        sprite = self._target_sprite(m.target)
        # Immunity gate: block stat debuffs (steps < 0) on stage stats
        if m.steps < 0 and m.stat in _STAGE_STATS:
            if self._check_immune(sprite, "immune_stat_down", m.stat):
                return "" if self.is_headless else f"{sprite.name} 免疫{_STAT_LABELS.get(m.stat, m.stat)}降低"
        steps = m.steps
        # 萌芽印记：携带方获得增益时，额外获得 buff_bonus_layers×层数 层
        if (steps > 0 and m.stat in _STAGE_STATS and self._battle is not None):
            team = self._target_team(m.target)
            sprout = self._battle.globals.get_mark_by_name(team, "萌芽印记")
            if sprout is not None and sprout.buff_bonus_layers:
                steps = steps + sprout.buff_bonus_layers * sprout.stacks
        # 同步战斗逻辑所需数据到 active_effects（影响编码器输入）
        self._sync_stat_buff_effect(sprite, m.stat, steps, m.scope,
                                    m.source or "skill",
                                    is_inherent=self._trait_sourcing)
        if steps < 0 and m.target in _OPP_TARGET_ALIASES and m.stat in _STAGE_STATS:
            self.self.inc_counter("opp_debuff_applied_count", 1)
        # ── 以下为纯 UI 显示逻辑，MCTS 仿真模式跳过 ──
        if self.is_headless:
            return ""
        label = _STAT_LABELS.get(m.stat, m.stat)
        unit = _STEP_UNIT.get(m.stat, 10)
        if m.stat in ('priority', 'energy_cost', 'combo'):
            display = f'{label}{steps * unit:+d}' if steps != 0 else f'{label}{steps:+d}'
        elif m.stat in ('speed', 'speed_flat', 'power'):
            display = f'{label}{steps * unit:+d}'
        else:
            display = f'{label}{steps * unit:+d}%'
        # Stage stats from traits: create display-only effect for trait tooltip
        if m.stat in _STAGE_STATS:
            source = m.source or ""
            if m.stat == "speed":
                self._sync_mult_display_effect(sprite, m.stat, 0.0, m.scope, source,
                                               display_value=float(m.steps * _SPEED_STEP),
                                               additive=True)
            elif m.stat == "speed_flat":
                self._sync_mult_display_effect(sprite, m.stat, 0.0, m.scope, source,
                                               display_value=float(m.steps),
                                               additive=True)
            else:
                mult_value = m.steps * (_STEP_PCT / 100)
                self._sync_mult_display_effect(sprite, m.stat, mult_value, m.scope, source,
                                               additive=True)
        # Non-stage stats (power, energy_cost, priority, combo): display as absolute values
        elif m.source and m.stat in ('power', 'energy_cost', 'priority', 'combo') and m.steps != 0:
            self._sync_mult_display_effect(sprite, m.stat, 0.0, m.scope, m.source,
                                           display_value=float(m.steps * unit))
        return f"{sprite.name} {display}"

    def _apply_skill_cooldown(self, sprite, m: ModifierInjection) -> str:
        """`flag:"cooldown"`：把选中技能放上/减少冷却（写 BattleSkill.cooldown）。

        口径见 data/IR_GUIDE.md：
          value=true → 设为 ttl（缺省 1）；value=false → 清 0；
          value=正数 → 设为该值（冷却 N 回合）；
          value=负数 → 在当前值上加（下限 0），用于「防御技能冷却 -1」。
        目标技能：target="skill_opp_current" 取对手本回合用过的技能；
        否则按 skill_filter / skill_where 在目标精灵的技能里筛。
        """
        from backend.engine.modifiers import match_skill_slot

        targets: list = []
        if m.target == "skill_opp_current" and self._battle is not None:
            used = (self._battle._turn_skills.get(self._opp_team) or {}).get("name", "")
            if used:
                targets = [bs for bs in sprite.skills if getattr(bs, "name", "") == used]
        if not targets and (m.skill_filter or m.skill_where or m.element):
            ref_bs = self._ref_skill_for(sprite)
            for bs in sprite.skills:
                if match_skill_slot(
                    bs,
                    skill_where=m.skill_where,
                    skill_filter=m.skill_filter,
                    element=m.element,
                    sprite=sprite,
                    ref_bs=ref_bs,
                    battle=self._battle,
                ):
                    targets.append(bs)
        if not targets:
            return ""

        value = m.value
        parts: list[str] = []
        for bs in targets:
            before = bs.cooldown
            if value is True:
                bs.cooldown = int(m.ttl or 1)
            elif value is False:
                bs.cooldown = 0
            else:
                delta = int(value or 0)
                bs.cooldown = max(0, before + delta) if delta < 0 else delta
            if not self.is_headless and bs.cooldown != before:
                parts.append(f"{bs.name} 冷却 {before}→{bs.cooldown}")
        if self.is_headless:
            return ""
        return "；".join(parts)

    def _apply_skill_drive(self, sprite, m: ModifierInjection) -> str:
        """`flag:"drive"` + `target:"skill_off_0"`：本回合额外传动 N（轮班暗分支）。"""
        bs = self._self_skill
        if bs is None or getattr(bs, "base", None) is None:
            return ""
        try:
            gain = int(m.value or 0)
        except (TypeError, ValueError):
            gain = 1
        if gain <= 0:
            gain = 1
        skills = list(sprite.skills or [])
        saved = {id(b): getattr(b, "_transmission", 0) for b in skills}
        for b in skills:
            b._transmission = min(getattr(b, "_transmission", 0), gain)
        bs._transmission = gain
        extra: list[str] = []
        if self._battle is not None and hasattr(self._battle, "_apply_transmission"):
            try:
                extra = self._battle._apply_transmission(sprite, team=self.team)
            except Exception:
                extra = []
        for b in skills:
            if id(b) in saved:
                b._transmission = saved[id(b)]
        if self.is_headless:
            return ""
        label = f"{bs.name} 传动+{gain}"
        return f"{label}（{'；'.join(extra)}）" if extra else label

    def _apply_modifier(self, m: ModifierInjection) -> str:
        """Store modifier on target sprite for later snapshot consumption."""
        # Devotion writes to team-level player.devotion, not sprite._modifiers
        if m.stat == "devotion":
            if self._battle is None:
                return ""
            t = self._target_team(m.target)
            player = self._battle.get_player(t)
            if player is None:
                return ""
            devotion_name = m.name or ""
            if not devotion_name or devotion_name == "random":
                from backend.engine.devotion_config import DEVOTION_TYPES
                if not DEVOTION_TYPES:
                    return ""
                if m.mode == "add":
                    total = min(int(m.value), 256)
                    for _ in range(max(0, total)):
                        pick = random.choice(list(DEVOTION_TYPES.keys()))
                        player.devotion[pick] = player.devotion.get(pick, 0) + 1
                    return "" if self.is_headless else f"{t}队 获得{total}次随机奉献"
                devotion_name = random.choice(list(DEVOTION_TYPES.keys()))
            cur = player.devotion.get(devotion_name, 0)
            if m.mode == "set":
                player.devotion[devotion_name] = int(m.value)
            elif m.mode == "add":
                player.devotion[devotion_name] = cur + int(m.value)
            else:
                player.devotion[devotion_name] = int(m.value)
            if self.is_headless:
                return ""
            delta = player.devotion[devotion_name] - cur
            return f"{t}队 奉献{devotion_name} {delta:+d}层"

        sprite = self._target_sprite(m.target)

        # flag:"cooldown" 写的是技能冷却，不是精灵 _modifiers（见 data/IR_GUIDE.md）
        if m.stat == "cooldown":
            return self._apply_skill_cooldown(sprite, m)

        # flag:"drive" + target:"skill_off_0"（轮班暗分支「本回合额外传动1」）：
        # 临时提升**当前技能**的传动等级并立即跑一次传动 pass，随后还原。
        if (m.stat == "drive" and m.target
                and m.target.startswith("skill_") and not m.target.startswith("skill_at_")):
            return self._apply_skill_drive(sprite, m)

        if m.on_next:
            # `attr:"energy_gain_delta"` + on_next 的相位是**回合**而不是「下一次技能」
            if m.stat == "energy_gain_delta":
                delta = int(m.value)
                sprite.queue_energy_gain_delta(delta, m.source or "")
                if self.is_headless:
                    return ""
                label = _STAT_LABELS.get(m.stat, m.stat)
                return f"{sprite.name} 下回合{label}{delta:+d}"
            sprite._pending_modifiers.append(m)
            # Track scope for cleanup when consumed (e.g. 野性感官 priority+1 → turn scope)
            skill_scoped_on = m.target.startswith("skill_") if m.target else False
            if not skill_scoped_on and m.scope in ("turn", "battlefield", "persistent"):
                sprite._mod_scopes[m.stat] = m.scope
            if self.is_headless:
                return ""
            if m.stat == 'energy_cost':
                return f"{sprite.name} 获得待机效果: 能耗{m.value:+}"
            label = _STAT_LABELS.get(m.stat, m.stat)
            return f"{sprite.name} 获得待机效果: {label}{m.value:+}"

        skill_scoped = m.target.startswith("skill_") if m.target else False

        # ── speed_flat：速度点数通道（1 点 = 1 点）──
        if m.stat == "speed_flat" and not skill_scoped:
            steps = int(m.value)
            self._sync_stat_buff_effect(sprite, "speed_flat", steps, m.scope,
                                        m.source or "skill", mode=m.mode)
            if self.is_headless:
                return ""
            return f"{sprite.name} 速度{steps:+d}"

        # ── skill_filter "all" on sprite target: distribute to every BattleSkill ──
        if not skill_scoped and m.skill_filter == "all" and m.stat in _SKILL_DISTRIBUTE_STATS:
            return _apply_to_all_skills(sprite, m, replayer=self)

        # ── skill_where / skill_filter / element on sprite target：走**技能级**落点 ──
        if not skill_scoped and (m.skill_where is not None or
                                 (m.skill_filter and m.skill_filter != "all") or
                                 m.element):
            mark_mod = 0
            if self._battle is not None and self.team:
                mark_mod = self._battle.globals.mark_energy_mod(self.team)
            return _apply_to_matching_skills(sprite, m, mark_energy_mod=mark_mod,
                                             replayer=self,
                                             ref_bs=self._ref_skill_for(sprite))

        if skill_scoped:
            if m.target.startswith("skill_at_"):
                if m.stat not in self._cleared_position_stats:
                    self._cleared_position_stats.add(m.stat)
                    for bs in sprite.skills:
                        bs._modifiers.pop(m.stat, None)
                        if m.stat == "drive":
                            bs._transmission = bs.base.transmission
                        elif m.stat == "sealed":
                            bs.sealed = False
                try:
                    pos = int(m.target.rsplit("_", 1)[-1]) - 1
                    if 0 <= pos < len(sprite.skills):
                        target_mods = sprite.skills[pos]._modifiers
                        if m.stat == "drive":
                            bs_t = sprite.skills[pos]
                            bs_t._transmission = (bs_t.base.transmission or 0) + int(m.value or 0)
                        elif m.stat == "sealed":
                            sprite.skills[pos].sealed = bool(m.value)
                    else:
                        target_mods = sprite._modifiers
                except (ValueError, IndexError):
                    target_mods = sprite._modifiers
            elif self._self_skill is not None:
                target_mods = self._self_skill._modifiers
                if m.scope == "permanent" and self._self_skill.skill:
                    skill_name = getattr(self._self_skill.skill, 'name', '')
                    if skill_name:
                        key = f"skill.{skill_name}.{m.stat}"
                        cur = sprite._modifiers.get(key, 0.0)
                        if m.mode == "set":
                            sprite._modifiers[key] = m.value
                        elif m.mode == "add":
                            sprite._modifiers[key] = cur + m.value
                        elif m.mode == "multiply":
                            sprite._modifiers[key] = (cur or 1.0) * m.value
            else:
                target_mods = sprite._modifiers
        else:
            target_mods = sprite._modifiers

        if target_mods is None:
            if self.is_headless:
                return ""
            final = m.value
            label = _STAT_LABELS.get(m.stat, m.stat)
            if m.stat in _RATIO_STATS:
                return f"{sprite.name} {label}={final:.0%}"
            if m.stat == "energy_cost":
                return ""
            return f"{sprite.name} {label}{final:+.0f}"

        cur = target_mods.get(m.stat)
        if m.mode == "set":
            target_mods[m.stat] = m.value
        elif m.mode == "set_base":
            base = (_skill_attr_base(self._self_skill, m.stat)
                    if skill_scoped and self._self_skill is not None else None)
            target_mods[m.stat] = m.value if base is None else m.value - base
        elif m.mode == "add":
            delta = m.value
            if m.stat == "energy_cost":
                delta *= sprite._modifiers.get("energy_cost_delta_mult", 1.0)
            if cur is None:
                cur = 0.0 if m.stat in ("damage_reduction", "life_drain", "combo_mult") else 1.0 if m.stat in _RATIO_STATS else 0.0
            target_mods[m.stat] = cur + delta
        elif m.mode == "multiply":
            target_mods[m.stat] = (cur or 1.0) * m.value if cur is not None else m.value
        else:
            target_mods[m.stat] = m.value
        final = target_mods[m.stat]

        # 失效属性缓存（当修改任何缓存的修正值时）
        if m.stat in ("atk", "def", "sp_atk", "sp_def",
                      "damage_reduction", "power_mult", "damage_mult",
                      "energy_cost_mult", "combo_mult", "life_drain"):
            sprite._invalidate_stat_cache()

        # Sync sprite-level attrs (max_energy, starfall_consume_ratio) to active_effects.
        from backend.engine.trait_loader import TraitLoader
        from backend.vm.effect import ModifierEffect
        if not skill_scoped and m.stat in TraitLoader._SPRITE_LEVEL_ATTRS:
            existing = None
            for e in sprite.active_effects:
                if isinstance(e, ModifierEffect) and e.attr == m.stat:
                    existing = e
                    break
            if existing is not None:
                existing.value = m.value
                if m.stat.startswith("immune_") and m.name:
                    existing.name = m.name
            else:
                effect_name = (m.name or "") if m.stat.startswith("immune_") else f"{m.source or 'trait'}-{m.stat}"
                sprite.active_effects.append(ModifierEffect(
                    name=effect_name,
                    source=m.source or "trait",
                    attr=m.stat,
                    value=m.value,
                    mode=m.mode,
                    target=m.target,
                    scope=m.scope,
                ))

        # Track invisible modifiers for scope cleanup
        if not skill_scoped and m.scope in ("turn", "battlefield", "persistent"):
            sprite._mod_scopes[m.stat] = m.scope

        # ── 以下为纯 UI 显示逻辑，MCTS 仿真模式跳过全部 ──
        if self.is_headless:
            return ""

        label = _STAT_LABELS.get(m.stat, m.stat)

        if not skill_scoped and m.value != 0:
            create_visible = False
            steps = 0
            if m.stat in _VISIBLE_MOD_STATS:
                steps = int(m.value * _STEP_UNIT.get(m.stat, 10)) if m.stat in _RATIO_STATS else int(m.value)
                create_visible = True
            if create_visible and steps != 0:
                self._sync_stat_buff_effect(sprite, m.stat, steps, m.scope,
                                            m.source or "skill", mode=m.mode)

        source = m.source or ""
        if source:
            if m.stat in _STAGE_STATS:
                self._sync_mult_display_effect(sprite, m.stat, m.value, m.scope, source,
                                               additive=(m.mode == "add"))
            elif m.stat in _VISIBLE_MOD_STATS:
                if m.stat in _RATIO_STATS:
                    self._sync_mult_display_effect(sprite, m.stat, m.value, m.scope, source)
                elif m.stat == "power_mod":
                    self._sync_mult_display_effect(
                        sprite, m.stat, 0.0, m.scope, source,
                        display_value=float(m.value) * 10)
                else:
                    self._sync_mult_display_effect(sprite, m.stat, 0, m.scope, source,
                                                   display_value=float(m.value))

        if m.stat in _RATIO_STATS:
            return f"{sprite.name} {label}={final:.0%}"
        if m.stat == "power_mod":
            return f"{sprite.name} {label}{final * 10:+.0f}"
        if m.stat == "sealed":
            if m.target.startswith("skill_at_"):
                try:
                    pos = int(m.target.rsplit("_", 1)[-1])
                except ValueError:
                    pos = "?"
                return f"{sprite.name} {pos}号位封印"
            return f"{sprite.name} 技能封印"
        if m.stat in _STAGE_STATS:
            return f"{sprite.name} {label}{final:+.0%}"
        if m.stat == "energy_cost":
            return ""
        if m.stat == "_burst_extended":
            return ""
        if m.stat == "combo_set":
            return f"{sprite.name} 连击固定为{final:.0f}"
        if m.stat in ("swift", "drive"):
            skill_name = ""
            label = _STAT_LABELS.get(m.stat, m.stat)
            if m.target == "skill_off_0" and self._self_skill is not None:
                skill_name = getattr(self._self_skill.base, 'name', '') if hasattr(self._self_skill, 'base') else ''
            elif m.target.startswith("skill_at_"):
                try:
                    pos = int(m.target.rsplit("_", 1)[-1]) - 1
                    if 0 <= pos < len(sprite.skills):
                        skill_name = sprite.skills[pos].base.name
                except (ValueError, IndexError):
                    pass
            if skill_name:
                return f"{skill_name} 获得{label}"
        return f"{sprite.name} {label}{final:+.0f}"

    def _apply_stat_random(self, m: StatRandom) -> str:
        """随机 N 层属性增益/减益（stat_random op）。"""
        sprite = self._target_sprite(m.target)
        if m.layers <= 0:
            return ""
        stats = tuple(m.stats) or ("atk", "def", "sp_atk", "sp_def", "speed")
        sign = 1 if m.direction == "positive" else -1
        tally: dict[str, int] = {}
        for _ in range(min(int(m.layers), 256)):
            stat = random.choice(stats)
            tally[stat] = tally.get(stat, 0) + sign
        for stat, steps in tally.items():
            self._apply_stat_change(StatChange(
                target=m.target, stat=stat, steps=steps,
                scope=m.scope, source=m.source or "skill",
            ))
        if self.is_headless:
            return ""
        label = "属性增益" if sign > 0 else "属性减益"
        detail = " ".join(f"{_STAT_LABELS.get(s, s)}{v:+d}" for s, v in tally.items())
        return f"{sprite.name} 随机{m.layers}层{label}({detail})"

    def _apply_stat_convert(self, m: StatConvert) -> str:
        """属性增益 ⇄ 属性减益转换（stat_convert op，掉包）。"""
        from backend.vm.effect import StatBuffEffect

        sprite = self._target_sprite(m.target)
        to_sign = 1 if m.to == "positive" else -1
        if m.to not in ("positive", "negative"):
            to_sign = -1 if m.from_ == "positive" else 1

        touched: set[str] = set()
        for e in list(getattr(sprite, 'active_effects', ())):
            if not isinstance(e, StatBuffEffect):
                continue
            if m.name and e.stat_key != m.name:
                continue
            if not e.steps:
                continue
            if not _matches_direction(e.stat_key, e.steps, m.from_):
                continue
            e.steps = -e.steps
            touched.add(e.stat_key)
        if not touched:
            return ""

        if to_sign > 0:
            self._bump_modifier_nonpositive(sprite, touched)
        else:
            self._bump_modifier_positive(sprite, touched)
        sprite._invalidate_effects_cache()
        sprite._invalidate_stat_cache()
        if self.is_headless:
            return ""
        label = "增益→减益" if to_sign < 0 else "减益→增益"
        return f"{sprite.name} 属性{label} ({', '.join(sorted(touched))})"

    @staticmethod
    def _bump_modifier_positive(sprite, keys) -> None:
        """把刚刚翻成减益的维度在 _modifiers 里同步为负值。"""
        for key in keys:
            val = sprite._modifiers.get(key)
            if isinstance(val, (int, float)) and val > 0:
                sprite._modifiers[key] = -val

    @staticmethod
    def _bump_modifier_nonpositive(sprite, keys) -> None:
        """把刚刚翻成增益的维度在 _modifiers 里同步为正值。"""
        for key in keys:
            val = sprite._modifiers.get(key)
            if isinstance(val, (int, float)) and val < 0:
                sprite._modifiers[key] = -val

    def _apply_dispel(self, m: Dispel) -> str:
        if m.what == "mark":
            if m.target == "team_both":
                teams = ['A', 'B']
            elif m.target in _OWN_TARGET_ALIASES:
                teams = [self.team]
            else:
                teams = [self._opp_team]
            parts = [p for p in (self._dispel_marks(t, m) for t in teams) if p]
            return "" if self.is_headless else "；".join(parts)

        sprite = self._target_sprite(m.target)
        if m.what == "positive":
            n = self._dispel_by_source(sprite, m.source, positive_only=True) if m.source else sprite.dispel_positive(m.limit if m.limit else -1)
            return "" if self.is_headless else f"{sprite.name} 驱散 {n} 增益"
        elif m.what == "negative":
            n = self._dispel_by_source(sprite, m.source, positive_only=False) if m.source else sprite.dispel_negative(m.limit if m.limit else -1)
            if n > 0:
                if not hasattr(self, "_dispel_actual"):
                    self._dispel_actual = {}
                self._dispel_actual[id(m)] = n
                sprite.inc_counter("self_neg_dispel_count", 1)
            return "" if self.is_headless else f"{sprite.name} 驱散 {n} 减益"
        elif m.what == "abnormal":
            if m.name == '萌化' and self._species_lookup is not None and sprite._moe_position > 0:
                class _MoeBattle:
                    def lookup_species_by_number(_self, number, appearance=''):
                        return self._species_lookup(number, appearance)
                old_name = sprite.name
                removed = sprite.remove_moe(sprite._moe_position, _MoeBattle())
                self._invalidate_battle_ctx_cache()
                return "" if self.is_headless else f"{old_name} 萌化解除 → 变为{sprite.name}(-{removed}层)"
            if m.source:
                n = self._remove_by_source(sprite, m.source, "abnormal")
                self._remove_abnormal_effect(sprite, source=m.source)
                return "" if self.is_headless else f"{sprite.name} 驱散异常(source={m.source}) x{n}"
            sprite.remove_effect(m.name, "abnormal")
            self._remove_abnormal_effect(sprite, name=m.name)
            if m.name == '萌化':
                self._invalidate_battle_ctx_cache()
            return "" if self.is_headless else f"{sprite.name} 驱散异常 {m.name}"
        return ""

    def _dispel_marks(self, team: str, m: Dispel) -> str:
        """驱散队伍印记。"""
        marks = [mk for mk in self.globals.mark_effects.get(team, [])
                 if getattr(mk, 'stacks', 0) > 0
                 and (not m.name or getattr(mk, 'name', '') == m.name)]
        if not marks:
            if self.is_headless:
                return ""
            return f"{team}队 无{m.name or '印记'}可驱散" if m.name else ""
        if m.limit:
            remaining = int(m.limit)
            removed_total = 0
            while remaining > 0 and marks:
                mk = random.choice(marks)
                removed = min(mk.stacks, remaining)
                mk.stacks -= removed
                remaining -= removed
                removed_total += removed
                if mk.stacks <= 0:
                    self.globals.mark_effects[team].remove(mk)
                    marks.remove(mk)
            return "" if self.is_headless else f"{team}队 驱散印记×{removed_total}"
        total = sum(mk.stacks for mk in marks)
        names = "" if self.is_headless else "、".join(dict.fromkeys(getattr(mk, 'name', '') for mk in marks))
        for mk in marks:
            self.globals.mark_effects[team].remove(mk)
        return "" if self.is_headless else f"{team}队 驱散全部印记（{names}×{total}）"

    @staticmethod
    def _dispel_by_source(sprite, source: str, positive_only: bool = True) -> int:
        """Remove effects from sprite matching the given source. Returns count removed."""
        from backend.vm.effect import StatBuffEffect
        removed = 0
        for e in list(getattr(sprite, 'active_effects', [])):
            if isinstance(e, StatBuffEffect) and getattr(e, 'source', '') == source:
                if positive_only and e.steps <= 0:
                    continue
                if not positive_only and e.steps >= 0:
                    continue
                sprite.active_effects.remove(e)
                removed += 1
        if removed:
            sprite._invalidate_effects_cache()
        return removed

    @staticmethod
    def _remove_by_source(sprite, source: str, category: str = '') -> int:
        """Remove effects matching source and optional category. Returns count removed."""
        from backend.vm.effect import AbnormalEffect, StatBuffEffect, StateEffect
        type_map = {'stat': StatBuffEffect, 'abnormal': AbnormalEffect, 'state': StateEffect}
        target_type = type_map.get(category)
        removed = 0
        for e in list(getattr(sprite, 'active_effects', [])):
            if getattr(e, 'source', '') != source:
                continue
            if target_type is not None and not isinstance(e, target_type):
                continue
            sprite.active_effects.remove(e)
            removed += 1
        if removed:
            sprite._invalidate_effects_cache()
        return removed

    @staticmethod
    def _remove_abnormal_effect(sprite, name: str = '', source: str = '') -> None:
        """Remove AbnormalEffect from sprite.active_effects by name or source."""
        from backend.vm.effect import AbnormalEffect
        active = getattr(sprite, 'active_effects', None)
        if not active:
            return
        to_remove = []
        for e in active:
            if not isinstance(e, AbnormalEffect):
                continue
            if name and e.name == name or source and e.source == source:
                to_remove.append(e)
        for e in to_remove:
            active.remove(e)
        if to_remove:
            sprite._invalidate_effects_cache()

    @staticmethod
    def _sync_stat_buff_effect(sprite, stat_key: str, steps: int, scope: str,
                               source: str, mode: str = "add",
                               is_inherent: bool = False) -> None:
        """Create or update StatBuffEffect on sprite.active_effects (dual-write)."""
        from backend.vm.effect import StatBuffEffect
        active = getattr(sprite, 'active_effects', None)
        if active is None:
            return

        existing = next(
            (e for e in active
             if isinstance(e, StatBuffEffect) and e.stat_key == stat_key and e.scope == scope),
            None,
        )
        if existing is not None:
            old_steps = existing.steps
            if mode == "set":
                existing.steps = steps
            else:
                existing.steps += steps
            if not getattr(sprite, '_effects_dirty', True):
                if mode == "set":
                    sprite._cached_stages[stat_key] = sprite._cached_stages.get(stat_key, 0) - old_steps + steps
                else:
                    sprite._cached_stages[stat_key] = sprite._cached_stages.get(stat_key, 0) + steps
                new_steps = existing.steps
                if old_steps <= 0 and new_steps > 0:
                    sprite._cached_positive += 1
                elif old_steps > 0 and new_steps <= 0:
                    sprite._cached_positive -= 1
            if is_inherent and not getattr(existing, 'is_inherent', False):
                existing.is_inherent = True
            return

        active.append(StatBuffEffect(
            name=f'{stat_key}', source=source, scope=scope,
            stat_key=stat_key, steps=steps, is_inherent=is_inherent,
        ))
        if not getattr(sprite, '_effects_dirty', True):
            sprite._cached_stages[stat_key] = sprite._cached_stages.get(stat_key, 0) + steps
            if steps > 0:
                sprite._cached_positive += 1

    @staticmethod
    def _sync_mult_display_effect(sprite, stat_key: str, mult_value: float,
                                  scope: str, source: str,
                                  display_value: float | None = None,
                                  additive: bool = False) -> None:
        """Create or update display-only StatBuffEffect for mult_mod values."""
        if not source:
            return
        from backend.vm.effect import StatBuffEffect
        active = getattr(sprite, 'active_effects', None)
        if active is None:
            return

        existing = next(
            (e for e in active
             if isinstance(e, StatBuffEffect) and e.stat_key == stat_key
             and e.source == source and e.steps == 0),
            None,
        )
        if existing is not None:
            if additive:
                existing.display_mult = (existing.display_mult or 0.0) + mult_value
                if display_value is not None:
                    existing.display_value = (existing.display_value or 0) + display_value
            else:
                existing.display_mult = mult_value
                if display_value is not None:
                    existing.display_value = display_value
            existing.scope = scope
            return

        active.append(StatBuffEffect(
            name=_STAT_LABELS.get(stat_key, stat_key),
            source=source, scope=scope,
            stat_key=stat_key, steps=0, display_mult=mult_value,
            display_value=display_value,
        ))

    @staticmethod
    def _sync_state_effect(sprite, state_type: str, params: dict | None = None) -> None:
        """Create or update StateEffect on sprite.active_effects (dual-write)."""
        from backend.vm.effect import StateEffect
        active = getattr(sprite, 'active_effects', None)
        if active is None:
            return

        active[:] = [e for e in active
                     if not (isinstance(e, StateEffect) and e.state_type == state_type)]

        active.append(StateEffect(
            name=state_type, source="skill", scope="turn",
            state_type=state_type, params=params or {},
        ))
        if not getattr(sprite, '_effects_dirty', True):
            if state_type == "charging":
                sprite._cached_charging = True
            elif state_type == "charged":
                sprite._cached_charged = True

    def _apply_steal(self, m: Steal) -> str:
        # Steal effects/energy/marks from target to self
        if m.what == "positive":
            from backend.vm.effect import StatBuffEffect
            target = self._target_sprite(m.from_target)
            positives = [e for e in target.active_effects
                         if isinstance(e, StatBuffEffect) and e.steps > 0]
            if m.action == "copy":
                for e in positives:
                    self.self.add_effect(copy(e))
                return "" if self.is_headless else f"{self.self.name} 复制 {len(positives)} 增益 from {target.name}"
            for e in positives:
                target.active_effects.remove(e)
                self.self.add_effect(e)
            if positives:
                target._invalidate_effects_cache()
            return "" if self.is_headless else f"{self.self.name} 偷取 {len(positives)} 增益 from {target.name}"
        elif m.what == "energy":
            amount = m.amount or 0
            if m.from_target == "team_opp" and self._battle is not None:
                opp_player = self._battle.get_opponent(self.team)
                total_stolen = 0
                names: list[str] = []
                for s in opp_player.team:
                    if s.energy <= 0:
                        continue
                    s_stolen = min(s.energy, amount)
                    s.lose_energy(s_stolen)
                    total_stolen += s_stolen
                    if not self.is_headless:
                        names.append(f"{s.name}({s_stolen})")
                self.self.gain_energy(total_stolen)
                if total_stolen > 0:
                    self.self.inc_counter("energy_stolen_count", 1)
                return "" if self.is_headless else f"{self.self.name} 偷取 {total_stolen}E from {', '.join(names)}"
            target = self._target_sprite(m.from_target)
            stolen = min(target.energy, amount)
            target.lose_energy(stolen)
            self.self.gain_energy(stolen)
            if stolen > 0:
                self.self.inc_counter("energy_stolen_count", 1)
            return "" if self.is_headless else f"{self.self.name} 偷取 {stolen}E from {target.name}"
        elif m.what == "mark":
            from_team_key = self._target_team(m.from_target, default_opp=True)
            to_team_key = self.team
            name = m.name
            if name:
                mark = self.globals.get_mark_by_name(from_team_key, name)
                if mark and mark.stacks > 0:
                    stacks = mark.stacks
                    category = mark.category
                    self.globals.mark_effects.get(from_team_key, []).remove(mark)
                    coexist = bool(self.self._modifiers.get("mark_coexist", False))
                    self.globals.apply_mark(to_team_key, name, category, stacks, coexist=coexist)
                    return "" if self.is_headless else f"{self.self.name} 偷取 {name} x{stacks}"
            return ""
        return ""

    def _apply_double(self, m: Double) -> str:
        sprite = self._target_sprite(m.target)
        if m.what == "positive":
            n = sprite.double_positive()
            return "" if self.is_headless else f"{sprite.name} 增益 ×2 ({n})"
        elif m.what == "negative":
            n = sprite.double_negative()
            return "" if self.is_headless else f"{sprite.name} 减益 ×2 ({n})"
        elif m.what == "abnormal":
            name = m.name or ""
            stacks = sprite.get_stacks(name)
            if stacks > 0:
                ae = sprite._find_abnormal(name) if hasattr(sprite, "_find_abnormal") else None
                cap = ae.max_stacks if (ae is not None and ae.max_stacks > 0) else 999
                sprite.update_stacks(name, min(stacks * 2, cap))
                return "" if self.is_headless else f"{sprite.name} {name} ×2"
        elif m.what == "mark":
            return self._double_marks(m)
        return ""

    def _double_marks(self, m: Double) -> str:
        """`what:"mark"`：把队伍印记层数 ×2（IR_GUIDE §3B double）。"""
        team = self._target_team(m.target, default_opp=True)
        doubled: list[str] = []
        for me in self.globals.mark_effects.get(team, []):
            if m.name and getattr(me, "name", "") != m.name:
                continue
            stacks = getattr(me, "stacks", 0)
            if stacks <= 0:
                continue
            me.stacks = min(stacks * 2, 999)
            if not self.is_headless:
                doubled.append(f"{me.name} {stacks}→{me.stacks}")
        if self.is_headless or not doubled:
            return ""
        return f"{team}队 印记翻倍({', '.join(doubled)})"

    def _apply_effect_delta(self, m: EffectDelta) -> str:
        from backend.vm.effect import AbnormalEffect, StatBuffEffect

        sprite = self._target_sprite(m.target)
        n = 0
        for e in list(getattr(sprite, 'active_effects', [])):
            if isinstance(e, AbnormalEffect):
                if m.what == "negative":
                    new_stacks = e.stacks + m.delta
                    if e.max_stacks and new_stacks > e.max_stacks:
                        new_stacks = e.max_stacks
                    e.stacks = new_stacks
                    n += 1
            elif isinstance(e, StatBuffEffect):
                direction = self._match_stat_effect(e, m.what)
                if direction:
                    e.steps += direction * m.delta
                    n += 1
        _INC_STATS = frozenset({"combo", "power", "priority"})
        _DEC_STATS = frozenset({"energy_cost"})
        if m.what == "positive":
            for key in _INC_STATS:
                val = sprite._modifiers.get(key, 0)
                if val > 0:
                    sprite._modifiers[key] = val + m.delta
                    n += 1
            for key in _DEC_STATS:
                val = sprite._modifiers.get(key, 0)
                if val < 0:
                    sprite._modifiers[key] = val - m.delta
                    n += 1
        if n:
            sprite._invalidate_effects_cache()
        if self.is_headless:
            return ""
        tag = "增益" if m.what == "positive" else "减益"
        return f"{sprite.name} {tag} +{m.delta}层 ({n})"

    @staticmethod
    def _match_stat_effect(e, what: str) -> int:
        """返回累加方向: +1 表示 steps+=delta, -1 表示 steps-=delta, 0 不匹配."""
        if e.stat_key == 'energy_cost':
            if what == "negative" and e.steps > 0:
                return 1
            if what == "positive" and e.steps < 0:
                return -1
        else:
            if what == "positive" and e.steps > 0:
                return 1
            if what == "negative" and e.steps < 0:
                return -1
        return 0
