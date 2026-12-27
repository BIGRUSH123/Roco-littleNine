"""Field, mark, weather, skill-slot, schedule, and meta-state handlers for JournalReplayer."""

from __future__ import annotations

import random
from copy import copy

from backend.vm.effect import _STAT_LABELS
from backend.vm.executor import assert_ir_effects, normalize_effects
from backend.vm.journal import (
    BurstGrant,
    CounterRegister,
    CounterWrite,
    Exchange,
    GainSkillsMutation,
    InheritEffectsMutation,
    DiceRoll,
    LevelChange,
    LivesDelta,
    MarkChange,
    MechanismGrant,
    ReplaceSkill,
    Reset,
    ScheduleEntry,
    SkillRotate,
    TeamCounterDelta,
    TraitInteractionMutation,
    TransformMutation,
    WeatherSet,
)

from .replayer_stats import _OPP_TARGET_ALIASES

_MAX_BURST_EFFECTS_PER_SKILL = 64


def _contains_burst_grant(op) -> bool:
    """递归检查 IR 节点是否含 BurstGrantOp，避免 `from:"triggered"` 自反馈指数膨胀。"""
    from backend.vm.ir_skill import BurstGrantOp, WhenBlock

    if isinstance(op, BurstGrantOp):
        return True
    if isinstance(op, WhenBlock):
        return any(_contains_burst_grant(sub) for sub in (*op.then, *op.else_))
    return False


def apply_burst_grant_to_sprite(
    sprite,
    m: BurstGrant,
    *,
    vm=None,
    team: str = "",
    dedup_source: bool = False,
    ref_bs=None,
    battle=None,
) -> str:
    """Write burst effects to matching BattleSkills on a sprite.

    Unified entry point shared by `JournalReplayer._apply_burst_grant` and
    `TraitLoader._apply_direct_mods` (via `BurstGrant` mutation):
    - `from_ == "triggered"`: pull recent `count` entries from `vm._burst_effects[team]`
      (`count <= 0` or `"all"` pulls all).
    - `from_ == "explicit"` (default): use compiled IR `m.effects`.
    - `dedup_source=True`: strip existing entries with the same `source` before appending
      (used by repeatable trait direct-mod reapplication).
    """
    from backend.engine.modifiers import match_skill_slot

    if m.from_ == "triggered":
        if vm is None:
            return ""
        pool = vm._burst_effects.get(team, [])
        if not pool:
            return ""
        if isinstance(m.count, int) and m.count > 0:
            entries = pool[-m.count:]
        else:
            entries = pool
        grant_effects: list = []
        for skill_name, effs in entries:
            if m.source and skill_name == m.source:
                continue
            for eff in effs:
                if not _contains_burst_grant(eff):
                    grant_effects.append(eff)
    else:
        grant_effects = list(m.effects)

    if not grant_effects:
        return ""

    assert_ir_effects(grant_effects, where=f"burst_grant 写入({m.source or m.from_})")

    applied = 0
    for bs in (sprite.skills or []):
        if not match_skill_slot(
            bs,
            skill_where=m.skill_where,
            skill_filter=m.skill_filter,
            sprite=sprite,
            ref_bs=ref_bs,
            battle=battle,
        ):
            continue
        if dedup_source and m.source:
            bs._burst_effects = [
                e for e in bs._burst_effects
                if getattr(e, "source", None) != m.source
            ]
        bs._burst_effects.extend(grant_effects)
        if len(bs._burst_effects) > _MAX_BURST_EFFECTS_PER_SKILL:
            bs._burst_effects = bs._burst_effects[-_MAX_BURST_EFFECTS_PER_SKILL:]
        bs._modifiers["burst"] = float(len(bs._burst_effects) > 0)
        applied += 1

    if applied:
        return f"{sprite.name} 赋予迸发×{applied}"
    return ""


class FieldReplayerMixin:
    """Marks, weather, mechanisms, counters, skill-slot manipulation, and meta mutations."""

    def _apply_mechanism_grant(self, m: MechanismGrant) -> str:
        """挂载机制声明（aura / element_convert / morph / grant_choice）。"""
        from backend.vm.effect import GrantEffect

        sprite = self._target_sprite(m.target)
        if sprite is None:
            return ""
        for e in sprite.active_effects:
            if isinstance(e, GrantEffect) and e.mechanism == m.mechanism \
                    and e.source == m.source and e.payload == m.payload:
                e.scope = m.scope or e.scope
                e.ttl = 0
                return ""
        sprite.active_effects.append(GrantEffect(
            name=f"{m.mechanism}:{m.source}", source=m.source, scope=m.scope,
            mechanism=m.mechanism, affects=m.affects, payload=dict(m.payload),
        ))
        sprite._invalidate_effects_cache()
        return ""

    def _apply_counter_write(self, m: CounterWrite) -> str:
        """精灵级计数器写入（add / set）。"""
        sprite = self._target_sprite(m.target)
        if sprite is None:
            return ""
        if m.mode == "set":
            sprite.counters[m.key] = m.delta
        else:
            sprite.counters[m.key] = sprite.counters.get(m.key, 0) + m.delta
        if self.is_headless:
            return ""
        return f"{sprite.name} 计数 {m.key}={sprite.counters.get(m.key, 0)}"

    def _apply_mark_change(self, m: MarkChange) -> str:
        """Apply, dispel, steal, or convert marks."""
        if m.action == "apply":
            team = self.team if m.target_team == "own" else self._opp_team
            category = self.globals.classify_mark(m.name)
            coexist = bool(self.self._modifiers.get("mark_coexist", False))
            self.globals.apply_mark(team, m.name, category, m.delta, coexist=coexist)
            if team == self._opp_team and m.name == "星陨印记" and m.delta > 0:
                self.self.inc_counter("opp_starfall_stacks", int(m.delta))
            return "" if self.is_headless else f"{team}队 {m.name} {m.delta:+d}层"

        if m.action == "enhance_all":
            from backend.vm.effect import MarkEffect

            if m.target_team == "both":
                teams = ["A", "B"]
            else:
                teams = [self.team if m.target_team == "own"
                         else self._opp_team]
            gain = int(m.delta or 1)
            parts: list[str] = []
            for t in teams:
                marks = [mk for mk in self.globals.mark_effects.get(t, [])
                         if isinstance(mk, MarkEffect) and getattr(mk, 'stacks', 0) > 0]
                if not marks:
                    continue
                for mk in marks:
                    mk.stacks += gain
                if not self.is_headless:
                    names = "、".join(f"{mk.name}×{mk.stacks}" for mk in marks)
                    parts.append(f"{t}队 印记增层 +{gain}（{names}）")
            return "" if self.is_headless else "；".join(parts)

        if m.action == "dispel":
            team = self.team if m.target_team == "own" else self._opp_team
            pos, neg = self.globals.get_marks(team)
            all_marks = pos + neg
            count = m.delta or 1
            for mark in all_marks:
                if mark.name == m.name and mark.stacks > 0:
                    removed = min(mark.stacks, count)
                    mark.stacks -= removed
                    if mark.stacks <= 0:
                        self.globals.mark_effects.get(team, []).remove(mark)
                    return "" if self.is_headless else f"{self.self.name} 驱散{team}方{m.name}×{removed}"
            return ""

        if m.action == "convert_all":
            from backend.vm.effect import MarkEffect

            team = self.team if m.target_team == "own" else self._opp_team
            marks = self.globals.mark_effects.get(team, [])
            total = sum(getattr(mk, 'stacks', 0) for mk in marks
                        if isinstance(mk, MarkEffect))
            target_total = int(m.delta) if m.delta else total
            if total <= 0 and target_total <= 0:
                return ""
            self.globals.mark_effects[team] = []
            if target_total > 0:
                category = self.globals.classify_mark(m.name)
                coexist = bool(self.self._modifiers.get("mark_coexist", False))
                self.globals.apply_mark(team, m.name, category, target_total, coexist=coexist)
            return "" if self.is_headless else f"{team}队 印记合并 → {m.name}×{target_total}"

        if m.action == "steal":
            opp_team = self._opp_team
            team = self.team if m.target_team == "own" else opp_team
            from_team = opp_team if team == self.team else self.team
            pos, neg = self.globals.get_marks(from_team)
            all_marks = pos + neg
            count = m.delta or 1
            if m.name:
                for mark in all_marks:
                    if mark.name == m.name and mark.stacks > 0:
                        removed = min(mark.stacks, count)
                        mark.stacks -= removed
                        if mark.stacks <= 0:
                            self.globals.mark_effects.get(from_team, []).remove(mark)
                        category = self.globals.classify_mark(m.name)
                        coexist = bool(self.self._modifiers.get("mark_coexist", False))
                        self.globals.apply_mark(team, m.name, category, removed, coexist=coexist)
                        return "" if self.is_headless else f"{self.self.name} 偷取{m.name}×{removed}"
            else:
                available = [mk for mk in all_marks if mk.stacks > 0]
                if available:
                    mark = random.choice(available)
                    removed = min(mark.stacks, count)
                    mark.stacks -= removed
                    if mark.stacks <= 0:
                        self.globals.mark_effects.get(from_team, []).remove(mark)
                    category = self.globals.classify_mark(mark.name)
                    coexist = bool(self.self._modifiers.get("mark_coexist", False))
                    self.globals.apply_mark(team, mark.name, category, removed, coexist=coexist)
                    return "" if self.is_headless else f"{self.self.name} 偷取{mark.name}×{removed}"
            return ""

        if m.action == "convert":
            from backend.vm.effect import AbnormalEffect
            source_name = m.source_abnormal
            if not source_name:
                return ""
            effects_list = [e for e in self.self.active_effects
                            if isinstance(e, AbnormalEffect)
                            and e.name == source_name]
            total_stacks = sum(getattr(e, 'stacks', 0) for e in effects_list)
            if total_stacks <= 0:
                return ""
            marks = max(1, int(total_stacks * m.ratio))
            consumed = int(marks / m.ratio) if m.ratio > 0 else total_stacks
            for e in effects_list:
                remove_stacks = min(getattr(e, 'stacks', 0), consumed)
                e.stacks -= remove_stacks
                consumed -= remove_stacks
                if e.stacks <= 0 and e in self.self.active_effects:
                    self.self.active_effects.remove(e)
                if consumed <= 0:
                    break
            if hasattr(self.self, '_invalidate_effects_cache'):
                self.self._invalidate_effects_cache()
            team = self.team if m.target_team == "own" else self._opp_team
            category = self.globals.classify_mark(m.name)
            coexist = bool(self.self._modifiers.get("mark_coexist", False))
            self.globals.apply_mark(team, m.name, category, marks, coexist=coexist)
            return "" if self.is_headless else f"{self.self.name} {source_name}→{m.name}×{marks}"

        return ""

    def _apply_replace_skill(self, m: ReplaceSkill) -> str:
        """把对手本回合正在使用的技能替换为指定技能（replace_skill op）。"""
        if self._battle is None:
            return ""
        from backend.engine import morph

        opp_team = self._opp_team
        used = (self._battle._turn_skills.get(opp_team) or {}).get("name", "")
        sprite = self.opp
        if sprite is None or not used:
            return ""
        target_bs = None
        idx = -1
        for i, bs in enumerate(sprite.skills or ()):
            if getattr(bs, "name", "") == used:
                target_bs, idx = bs, i
                break
        if target_bs is None:
            return ""

        replaced = morph.load_skill(m.skill)
        if replaced is None:
            return ""
        old_name = target_bs.name
        target_bs.replaced_by = replaced
        self._battle._replaced_restore[(opp_team, idx)] = True
        if self.is_headless:
            return ""
        return f"{sprite.name} 的{old_name} 变为{m.skill}"

    def _apply_weather_set(self, m: WeatherSet) -> str:
        if not m.extend:
            self.globals.set_weather(m.weather, m.turns)
            return "" if self.is_headless else f"天气 → {m.weather} ({m.turns}t)"
        result = self.globals.extend_weather(m.weather, m.turns)
        if not result or self.is_headless:
            return ""
        return f"天气 {result} ({self.globals.weather_turns}t)"

    def _apply_skill_rotate(self, m: SkillRotate) -> str:
        """跨精灵技能轮转（过山车）——委托可复用 pass `Battle.rotate_team_skills()`。"""
        if self._battle is None:
            return ""
        team = self._target_team(m.target)
        events = self._battle.rotate_team_skills(team, int(getattr(m, "offset", 1) or 1))
        return "" if self.is_headless else "；".join(events)

    def _exchange_partner(self, target: str):
        """`exchange` 的对家选择（与 `replayer.self` 配对的那一只）。"""
        key = (target or "sprite_opp").strip()
        if key in _OPP_TARGET_ALIASES:
            return self.opp
        if key in ("leaving", "leaver", "enemy_leaving", "sprite_leaving"):
            return self._leaving
        if key in ("entering", "enemy_new", "new_sprite"):
            return self.opp if self._leaving is not None else None
        return self.opp

    def _apply_exchange(self, m: Exchange) -> str:
        if m.what == "adjacent_skills":
            pre_pos = {id(bs): i for i, bs in enumerate(self.self.skills or [])}
            self._swap_adjacent_skills(self.self)
            position_events = []
            if self._battle is not None:
                for i, bs in enumerate(self.self.skills or []):
                    if pre_pos.get(id(bs), -1) != i:
                        position_events += self._battle._fire_skill_position_changed(
                            self.team, self.self, bs
                        )
            if self.is_headless:
                return ""
            if position_events:
                return " | ".join(["交换相邻技能位置", *position_events])
            return "交换相邻技能位置"

        other = self._exchange_partner(m.target)
        if other is None or other is self.self:
            return ""
        if m.what == "hp_ratio":
            self.self.current_hp, other.current_hp = \
                round(other.current_hp / other.max_hp * self.self.max_hp) if other.max_hp else 0, \
                round(self.self.current_hp / self.self.max_hp * other.max_hp) if self.self.max_hp else 0
            if self.is_headless:
                return ""
            if other is not self.opp:
                return f"交换HP比例（{self.self.name} ↔ {other.name}）"
            return "交换HP比例"
        elif m.what == "effects":
            self.self.active_effects, other.active_effects = other.active_effects, self.self.active_effects
            self.self._invalidate_effects_cache()
            other._invalidate_effects_cache()
            return "" if self.is_headless else "交换增益减益"
        elif m.what == "skills":
            self.self.skills, other.skills = other.skills, self.self.skills
            return "" if self.is_headless else "交换技能"
        return ""

    def _apply_reset(self, m: Reset) -> str:
        """`reset`：把指定 stat 还原到基础值（消除永久增量）。"""
        stat = m.stat
        if not stat:
            return ""
        target = m.target or "skill_off_0"

        if target.startswith("skill_"):
            bs = None
            if target == "skill_off_0":
                bs = self._self_skill
            elif target.startswith("skill_at_"):
                try:
                    pos = int(target.rsplit("_", 1)[-1]) - 1
                except (ValueError, IndexError):
                    pos = -1
                skills = list(getattr(self.self, "skills", None) or [])
                if 0 <= pos < len(skills):
                    bs = skills[pos]
            if bs is None:
                return ""
            sprite = self.self
            had = bs._modifiers.pop(stat, None)
            skill_name = getattr(getattr(bs, "base", None), "name", "") or getattr(bs, "name", "")
            perm_removed = None
            if skill_name:
                key = f"skill.{skill_name}.{stat}"
                perm_removed = sprite._modifiers.pop(key, None)
            if self.is_headless:
                return ""
            if had is None and perm_removed is None:
                return f"{skill_name} {stat} 已为基础值"
            label = _STAT_LABELS.get(stat, stat)
            return f"{skill_name} {label}重置（{had if had is not None else perm_removed:+}→0）"

        sprite = self._target_sprite(target)
        if sprite is None:
            return ""
        had = sprite._modifiers.pop(stat, None)
        if had is None or self.is_headless:
            return ""
        label = _STAT_LABELS.get(stat, stat)
        return f"{sprite.name} {label}重置（{had:+}→0）"

    def _apply_burst_grant(self, m: BurstGrant) -> str:
        """Write burst effects to matching BattleSkills on the target sprite."""
        sprite = self._target_sprite(m.target)
        vm = getattr(self._battle, '_vm_engine', None) if self._battle is not None else None
        ev = apply_burst_grant_to_sprite(
            sprite, m, vm=vm, team=self.team,
            ref_bs=self._ref_skill_for(sprite), battle=self._battle,
        )
        return "" if self.is_headless else ev

    def _apply_team_counter_delta(self, m: TeamCounterDelta) -> str:
        """Write to a team-level counter. Requires battle reference."""
        if self._battle is None:
            return ""
        t = self._target_team(m.target)
        self._battle.inc_team_counter(t, m.key, m.delta)
        return ""

    def _apply_lives_delta(self, m: LivesDelta) -> str:
        """Modify player lives. Requires battle reference."""
        if self._battle is None:
            return ""
        t = self._target_team(m.target_team)
        player = self._battle.get_player(t)
        if player is None:
            return ""
        if m.delta < 0 and player.lives <= 0:
            return ""
        player.lives += m.delta
        if self.is_headless or not self.self:
            return ""
        label = f"奉献{m.delta}" if m.delta > 0 else f"魔力{m.delta}"
        return f"{self.self.name} {label}→{player.lives}"

    def _apply_level_change(self, m: LevelChange) -> str:
        """Modify sprite dynamic battle level."""
        sprite = self._target_sprite(m.target)
        if sprite is None or not hasattr(sprite, "change_level"):
            return ""
        actual = sprite.change_level(m.delta)
        if actual == 0 or self.is_headless:
            return ""
        sign = "+" if actual > 0 else ""
        return f"{sprite.name} 等级{sign}{actual}→{sprite.level}"

    def _apply_dice_roll(self, m: DiceRoll) -> str:
        """Roll a deterministic 1..sides die and write to sprite.counters[key]."""
        sprite = self._target_sprite(m.target)
        if sprite is None:
            return ""
        sides = max(1, int(m.sides))
        rolled = random.choice(range(1, sides + 1))
        sprite.counters[m.key] = rolled
        if self.is_headless:
            return ""
        return f"{sprite.name} 掷骰获得 {rolled} 点(1~{sides})"

    def _apply_schedule_entry(self, m: ScheduleEntry) -> str:
        """Register delayed effects. Requires battle reference."""
        if self._battle is None:
            return ""
        effects = list(normalize_effects(m.then))
        assert_ir_effects(effects, where="scheduled_effects 写入")
        self._battle.scheduled_effects.append({
            'turn': self._battle.turn + m.turns,
            'phase': m.at,
            'effects': effects,
            'source': self.self,
            'ctx_snapshot': {'team': self.team, 'target': 'self'},
        })
        if self.is_headless or not self.self:
            return ""
        return f"{self.self.name}: 延时效果({m.turns}回合后)"

    def _resolve_source(self, source_key: str):
        """Resolve a source key to a sprite reference."""
        if source_key == "self":
            return self.self
        if source_key == "sprite_opp" and self._leaving is not None:
            return self._leaving
        return self.opp

    def _apply_inherit_effects_mutation(self, m: InheritEffectsMutation) -> str:
        """Transfer effects between sprites. Requires battle reference."""
        if self._battle is None:
            return ""
        source_sprite = self._resolve_source(m.source_key)

        from backend.vm.effect import StatBuffEffect

        declared: list = []
        if m.effects:
            from backend.vm.effect_factory import from_dict as _effect_from_dict
            for eff in m.effects:
                src = eff.get("source", "") if isinstance(eff, dict) else getattr(eff, "source", "") or ""
                obj = _effect_from_dict(eff, source=src)
                if obj is not None:
                    declared.append(obj)

        if declared:
            inherited = declared
            source_name = source_sprite.name if source_sprite is not None else self.team
        else:
            if source_sprite is None:
                return ""
            source_name = source_sprite.name
            if m.inherit_stat_effects:
                inherited = [copy(e) for e in getattr(source_sprite, 'active_effects', [])
                             if isinstance(e, StatBuffEffect)
                             and not getattr(e, 'is_inherent', False)]
            else:
                inherited = [copy(e) for e in getattr(source_sprite, 'active_effects', [])
                             if getattr(e, 'scope', '') == m.scope]
        if not inherited:
            return ""
        if m.via_pending:
            self._battle.pending_effects.setdefault(self.team, [])
            self._battle.pending_effects[self.team].extend(inherited)
            return "" if self.is_headless else f"{source_name}→next({self.team}) 继承{len(inherited)}个效果"
        else:
            target_sprite = self.opp if m.target_key == "enemy_new" else self.self
            if target_sprite is None:
                return ""
            for e in inherited:
                target_sprite.add_effect(e)
            return "" if self.is_headless else f"{source_name}→{target_sprite.name} 继承{len(inherited)}个效果"

    def _apply_transform_mutation(self, m: TransformMutation) -> str:
        """Transform a sprite's species. Requires battle reference for species lookup."""
        if self._battle is None:
            return ""
        from backend.common.models import SpeciesStats
        sprite = self.self
        new_species = self._battle.lookup_species(m.species)
        if new_species is None:
            s = sprite.species
            new_species = SpeciesStats(
                name=m.species, form='',
                hp=s.hp, atk=s.atk, sp_atk=s.sp_atk,
                def_=s.def_, sp_def=s.sp_def, speed=s.speed,
                attributes=s.attributes, ability=s.ability,
            )
        skill_names = list(m.skills) if m.skills else []
        new_skills = self._battle.build_skills(skill_names) if skill_names else []
        if m.reset_hp:
            sprite.current_hp = sprite.max_hp
        if m.reset_energy:
            sprite.energy = getattr(sprite, 'max_energy', 10)
        result = sprite.transform(new_species, new_skills) if hasattr(sprite, 'transform') else f"{sprite.name} → {m.species}"
        self._invalidate_battle_ctx_cache()
        if self.is_headless:
            return ""
        if isinstance(result, list):
            return ' | '.join(str(x) for x in result)
        return result

    def _apply_trait_interaction_mutation(self, m: TraitInteractionMutation) -> str:
        """Suppress, remove, or copy a trait on a sprite."""
        target = self.self if m.target in ("sprite_self", "self") else self.opp
        if target is None:
            return ""

        def replace_ability(sprite, ability: str, ability_id: int = 0) -> None:
            species = copy(sprite.species)
            species.ability = ability
            species.ability_id = ability_id
            sprite.species = species
            sprite._trait_handler = None

        if m.action == 'suppress':
            target._trait_suppressed = True
            target._trait_handler = None
            return "" if self.is_headless else f'{target.name} 特性被压制'
        if m.action == 'remove':
            target._trait_suppressed = True
            target._trait_handler = None
            if m.new_ability:
                replace_ability(target, m.new_ability)
                target._trait_suppressed = False
                return "" if self.is_headless else f'{target.name} 特性变为 {m.new_ability}'
            return "" if self.is_headless else f'{target.name} 特性被移除'
        if m.action == 'copy':
            source = self.opp if m.copy_from == "sprite_opp" else self.self
            if source is None or target is source:
                return ""
            source_ability = source.species.ability
            source_ability_id = getattr(source.species, 'ability_id', 0)
            if not source_ability and not source_ability_id:
                return ""
            replace_ability(target, source_ability, source_ability_id)
            target._trait_suppressed = False
            return "" if self.is_headless else f'{target.name} 复制特性 → {source_ability or source_ability_id}'
        return ""

    def _apply_gain_skills(self, m: GainSkillsMutation) -> str:
        """Grant temporary skills to a sprite from a skill pool."""
        sprite = self._target_sprite(m.target)
        if sprite is None:
            return ""

        if m.source == "opp_last_used":
            if self._battle is None or self._battle.skill_loader is None:
                return ""
            # 清理先前由翻垃圾桶填充的临时技能，重新按当前空槽位补齐至 4 个
            sprite.skills = [bs for bs in (sprite.skills or []) if not getattr(bs, 'is_temporary', False)]
            opp_team = 'B' if self.team == 'A' else 'A'
            last_name = getattr(self._battle, 'last_skill_used', {}).get(opp_team, '')
            if not last_name:
                return ""
            missing = max(0, 4 - len(sprite.skills))
            if missing <= 0:
                return ""
            new_skills = self._battle.skill_loader([last_name] * missing)
            for bs in new_skills:
                bs.is_temporary = True
                if m.energy_delta:
                    bs._modifiers["energy_cost"] = bs._modifiers.get("energy_cost", 0) + m.energy_delta
                sprite.skills.append(bs)
            if self.is_headless:
                return ""
            return f"{sprite.name} 翻垃圾桶获得 {missing} 个 {last_name}(能耗{m.energy_delta:+d})"

        if self._battle is not None and hasattr(self._battle, 'list_all_skill_names'):
            all_names = self._battle.list_all_skill_names()
        else:
            return "" if self.is_headless else f"{sprite.name} gain_skills: no skill pool available"

        if not all_names:
            return "" if self.is_headless else f"{sprite.name} gain_skills: empty skill pool"

        carried = {getattr(bs.base, 'name', '') for bs in (sprite.skills or []) if bs.base}

        candidates = all_names
        if m.exclude_carried:
            candidates = [n for n in all_names if n not in carried]

        if m.source == "learnset":
            species_elements = set(getattr(sprite.species, 'elements', []))
            if species_elements and self._battle is not None and hasattr(self._battle, 'skill_element_map'):
                elem_map = self._battle.skill_element_map()
                candidates = [n for n in candidates
                              if set(elem_map.get(n, [])) & species_elements]

        if not candidates:
            return "" if self.is_headless else f"{sprite.name} gain_skills: no candidates"

        count = min(m.count, len(candidates))
        chosen = random.sample(candidates, count)

        if self._battle is not None and self._battle.skill_loader is not None:
            new_skills = self._battle.skill_loader(chosen)
        else:
            return "" if self.is_headless else f"{sprite.name} gain_skills: no skill loader"

        for bs in new_skills:
            bs.is_temporary = True
            sprite.skills.append(bs)

        if self.is_headless:
            return ""
        names = ', '.join(getattr(bs, 'name', str(bs)) for bs in new_skills)
        return f"{sprite.name} 获得临时技能: {names}"

    def _apply_counter_register(self, m: CounterRegister) -> str:
        if not self.is_headless and self.registry and m.name and m.name.strip():
            return f"注册计次器: {m.name}"
        return ""
