"""Combat, damage, healing, energy, abnormal, and control-flow handlers for JournalReplayer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from backend.vm.executor import execute as vm_execute
from backend.vm.journal import (
    AbnormalChange,
    Borrow,
    Charge,
    Damage,
    EnergyChange,
    Escape,
    Heal,
    Interrupt,
    Lock,
    Redirect,
    Replay,
    Return,
    StarfallTrigger,
    Tick,
)

if TYPE_CHECKING:
    from backend.sim.sprite import Sprite


class CombatReplayerMixin:
    """Damage, healing, energy, abnormal states, ticks, and action control handlers."""

    def _apply_replay_choice(self, m) -> str:
        """replay_branch: 重放本次「选择」技能的目标分支（有求必应/一意孤行）。"""
        battle = self._battle
        info = getattr(battle, "_last_choice_execution", None) if battle else None
        if not info:
            return ""
        choices = info.get("choices") or ()
        if not choices:
            return ""
        cur = info.get("branch", 0)
        idx = cur if m.which == "same" else (cur + 1) % len(choices)
        chosen = choices[idx]
        if chosen.get("cond") is not None:
            return ""  # 条件分支不自动重放
        effects = list(chosen.get("effects") or ())
        if not effects:
            return ""
        try:
            record = battle._get_skill_record(info.get("skill_name", ""))
        except Exception:
            record = None
        ctx = battle._make_ctx(self.self, self.opp, record, None, self.globals,
                               team=self.team, turn=battle.turn)
        sub_journal = vm_execute(ctx, effects)
        vm_engine = getattr(battle, "_vm_engine", None)
        if vm_engine is not None:
            sub_journal = vm_engine._handle_borrow(sub_journal, ctx)
            sub_journal = vm_engine._handle_redirect(sub_journal)
        from backend.engine.modifiers import apply_modifiers_to_journal
        sub_journal = apply_modifiers_to_journal(sub_journal, ctx)
        ev = self.replay(sub_journal)
        if self.is_headless:
            return ""
        return " ".join(ev) if ev else ""

    def _apply_damage(self, m: Damage) -> str:
        sprite = self._target_sprite(m.target)
        # on_fatal_damage hook: 致命伤落地前拦截（如 不死鸟 锁血），返回 True 表示已处理
        if m.amount >= sprite.current_hp and self._battle is not None:
            from backend.sim.traits.trait_engine import fire_hook_first
            handled = fire_hook_first('on_fatal_damage', sprite, m.amount, self._battle, self.team)
            if handled:
                return "" if self.is_headless else f"{sprite.name} 保留1HP!"
        actual = sprite.take_damage(m.amount)

        # Life drain: attacker heals by a percentage of damage dealt.
        healed = 0
        if m.target != "sprite_self":
            drain_pct = self.self._modifiers.get("life_drain", 0.0)
            if self._self_skill is not None:
                drain_pct = max(drain_pct, self._self_skill._modifiers.get("life_drain", 0.0))
            if drain_pct > 0:
                healed = self.self.heal(round(actual * drain_pct))

        extra: list[str] = []
        # 信息遮蔽状态（木桶/月陨星）「被敌方攻击时解除」——只对受击方生效
        if m.target != "sprite_self":
            from backend.engine.abnormal_config import release_intel_states
            released = release_intel_states(sprite, on="damage")
            if released and not self.is_headless:
                extra.append(f"{sprite.name} {('/'.join(released))}解除")

        if actual > 0 and m.target != "sprite_self":
            # 附加中毒（3013）：携带的攻击技能命中后追加 N 层中毒
            attach = self.self._modifiers.get("attach_abnormal", 0.0)
            if self._self_skill is not None:
                attach = max(attach, self._self_skill._modifiers.get("attach_abnormal", 0.0))
            attach = int(attach)
            if attach > 0 and id(sprite) not in self._attached_abnormal_done:
                self._attached_abnormal_done.add(id(sprite))
                ev = self._apply_abnormal_change(AbnormalChange(
                    target=m.target, name="中毒", delta=attach, scope="battlefield",
                ))
                if ev and not self.is_headless:
                    extra.append(ev)

        if self.is_headless:
            return ""
        result = f"{sprite.name} -{actual}HP"
        if sprite.is_fainted:
            result += " (fainted)"
        if healed:
            result += f" [吸血+{healed}HP]"
        if extra:
            result = " ".join([result, *extra])
        return result

    def _apply_heal(self, m: Heal) -> str:
        sprite = self._target_sprite(m.target)
        actual = sprite.heal(m.amount)
        if actual > 0 and sprite.max_hp > 0:
            sprite.inc_counter("heal_pct_milli", actual * 1000 // sprite.max_hp)
        return "" if self.is_headless else f"{sprite.name} +{actual}HP"

    def _apply_energy_change(self, m: EnergyChange) -> str:
        overflow = bool(getattr(m, "overflow", False))
        # ── Team-level targets ──
        if m.target in ("team_own_all", "team_opp_all") and self._battle is not None:
            if m.target == "team_own_all":
                player = self._battle.get_player(self.team)
            else:
                player = self._battle.get_opponent(self.team)
            parts: list[str] = []
            total = 0
            for sp in list(player.team):
                actual = (sp.gain_energy(m.delta, overflow=True) if overflow
                          else sp.gain_energy(m.delta)) if m.delta > 0 \
                    else sp.lose_energy(-m.delta)
                total += actual
                if not self.is_headless:
                    parts.append(f"{sp.name} {'+' if m.delta > 0 else '-'}{actual}E")
            self._energy_deltas[id(m)] = total if m.delta > 0 else -total
            return "" if self.is_headless else (" ".join(parts) if parts else "")
        if m.target in ("team_own", "team_own_benched", "team_both") and self._battle is not None:
            player = self._battle.get_player(self.team)
            if m.target == "team_own_benched":
                targets = [s for i, s in enumerate(player.team) if i != player.active_index]
            else:
                targets = list(player.team)
            if m.target == "team_both":
                targets += list(self._battle.get_opponent(self.team).team)
            parts = []
            total = 0
            for sp in targets:
                if sp.is_fainted:
                    continue
                actual = (sp.gain_energy(m.delta, overflow=True) if overflow
                          else sp.gain_energy(m.delta)) if m.delta > 0 \
                    else sp.lose_energy(-m.delta)
                total += actual
                if not self.is_headless:
                    parts.append(f"{sp.name} {'+' if m.delta > 0 else '-'}{actual}E")
            self._energy_deltas[id(m)] = total if m.delta > 0 else -total
            return "" if self.is_headless else (" ".join(parts) if parts else "")
        sprite = self._target_sprite(m.target)
        if m.delta > 0:
            actual = sprite.gain_energy(m.delta, overflow=overflow)
            self._energy_deltas[id(m)] = actual
            return "" if self.is_headless else f"{sprite.name} +{actual}E"
        else:
            actual = sprite.lose_energy(-m.delta)
            self._energy_deltas[id(m)] = -actual
            return "" if self.is_headless else f"{sprite.name} -{actual}E"

    @staticmethod
    def _check_immune(sprite, immune_type: str, target_name: str = "") -> bool:
        """Check if sprite has immunity to a specific abnormal or stat debuff.

        immune_type: "immune_abnormal" or "immune_stat_down"
        target_name: specific name ("灼烧", "atk") — empty name on effect = blanket immunity
        """
        from backend.vm.effect import ModifierEffect
        for e in getattr(sprite, 'active_effects', []):
            if isinstance(e, ModifierEffect) and e.attr == immune_type:
                if not e.name or e.name == target_name:
                    return True
        return False

    def _apply_abnormal_change(self, m: AbnormalChange) -> str:
        from backend.engine.abnormal_config import is_element_immune
        sprite = self._target_sprite(m.target)
        # 萌化: trigger form devolution via apply_moe (needs species lookup)
        if m.name == '萌化' and self._species_lookup is not None and m.delta > 0:
            return self._apply_moe_via_replayer(sprite, m)
        # Immunity gate: only block application (delta > 0), never block removal
        if m.delta > 0 and (
            self._check_immune(sprite, "immune_abnormal", m.name)
            or is_element_immune(sprite, m.name)
        ):
            return "" if self.is_headless else f"{sprite.name} 免疫{m.name}"
        self._sync_abnormal_effect(sprite, m.name, m.delta, m.scope, self.team)
        if m.name == '萌化':
            self._invalidate_battle_ctx_cache()
        if self.is_headless:
            if m.delta > 0:
                self._apply_abnormal_threshold(sprite, m.name)
            return ""
        events = [f"{sprite.name} {m.name} +{m.delta}层"]
        if m.delta > 0:
            ev = self._apply_abnormal_threshold(sprite, m.name)
            if ev:
                events.append(ev)
        return " ".join(events)

    def _apply_abnormal_threshold(self, sprite, name: str) -> str:
        """异常的层数阈值效果（模板字段 threshold_* 驱动，通用规则）。"""
        from backend.engine.abnormal_config import ABNORMAL_TEMPLATES

        template = ABNORMAL_TEMPLATES.get(name)
        if template is None or not getattr(template, 'threshold_stacks', 0):
            return ""
        stacks = sprite.get_stacks(name)
        if stacks < template.threshold_stacks:
            return ""
        immune = getattr(template, 'threshold_immune_element', '')
        if immune and immune in (getattr(sprite.species, 'elements', ()) or ()):
            return ""
        events: list[str] = []
        if template.threshold_damage_pct:
            base = max(1, round(sprite.max_hp * template.threshold_damage_pct))
            mult = self._tick_element_mult(sprite, template.threshold_element)
            dmg = sprite.take_damage(max(1, round(base * mult)))
            if not self.is_headless:
                events.append(f"{sprite.name} {name}触发-{dmg}HP")
        if template.threshold_consume:
            sprite.update_stacks(name, max(0, stacks - template.threshold_consume))
            if not self.is_headless:
                events.append(f"失去{template.threshold_consume}层{sprite.name}的{name}")
        return "" if self.is_headless else " ".join(events)

    @staticmethod
    def _sync_abnormal_effect(sprite, name: str, delta: int, scope: str,
                              origin_team: str = "") -> None:
        """Create or update AbnormalEffect on sprite.active_effects (dual-write)."""
        from backend.engine.abnormal_config import ABNORMAL_TEMPLATES
        from backend.vm.effect import AbnormalEffect

        active = getattr(sprite, 'active_effects', None)
        if active is None:
            return

        existing = next(
            (e for e in active if isinstance(e, AbnormalEffect) and e.name == name), None
        )
        if existing is not None:
            old_stacks = existing.stacks
            new_stacks = old_stacks + delta
            if delta > 0 and existing.max_stacks > 0:
                new_stacks = min(existing.max_stacks, new_stacks)
            existing.stacks = new_stacks
            actual_delta = new_stacks - old_stacks
            if not getattr(sprite, '_effects_dirty', True):
                sprite._cached_abnormals[name] = sprite._cached_abnormals.get(name, 0) + actual_delta
            if existing.stacks <= 0:
                active.remove(existing)
                sprite._invalidate_effects_cache()
            return

        if delta <= 0:
            return

        template = ABNORMAL_TEMPLATES.get(name)
        if template is not None:
            initial_stacks = min(template.max_stacks, delta) if template.max_stacks > 0 else delta
            new_effect = AbnormalEffect(
                name=template.name,
                source=template.source,
                scope=scope or template.scope,
                ttl=template.ttl,
                stacks=initial_stacks,
                tick_damage_pct=template.tick_damage_pct,
                tick_element=template.tick_element,
                decay_on_tick=template.decay_on_tick,
                max_stacks=template.max_stacks,
                tick_per_stack=template.tick_per_stack,
                threshold_stacks=template.threshold_stacks,
                threshold_damage_pct=template.threshold_damage_pct,
                threshold_element=template.threshold_element,
                threshold_consume=template.threshold_consume,
                threshold_immune_element=template.threshold_immune_element,
                absorb_to_source=template.absorb_to_source,
                origin_team=origin_team,
                release_on_action=template.release_on_action,
                release_on_damage=template.release_on_damage,
            )
        else:
            initial_stacks = delta
            new_effect = AbnormalEffect(
                name=name, source="skill", scope=scope, stacks=initial_stacks,
                origin_team=origin_team,
            )
        active.append(new_effect)
        if not getattr(sprite, '_effects_dirty', True):
            sprite._cached_abnormals[name] = sprite._cached_abnormals.get(name, 0) + initial_stacks

    def _apply_moe_via_replayer(self, sprite: Sprite, m: AbnormalChange) -> str:
        """Apply 萌化 form devolution through the replayer path."""
        class _MoeBattle:
            def lookup_species_by_number(_self, number, appearance=''):
                return self._species_lookup(number, appearance)
        events = sprite.apply_moe(m.delta, _MoeBattle())
        self._invalidate_battle_ctx_cache()
        if self.is_headless:
            return ""
        return ' | '.join(events) if events else f"{sprite.name} {m.name} +{m.delta}层"

    def _apply_tick(self, m: Tick) -> str:
        sprite = self._target_sprite(m.target)
        stacks = sprite.get_stacks(m.abnormal_name)
        if stacks <= 0:
            return ""

        from backend.vm.effect import AbnormalEffect
        active = getattr(sprite, 'active_effects', None)
        dmg_pct = 0.03
        tick_element = ""
        tick_per_stack = True
        if active:
            ae = next(
                (e for e in active if isinstance(e, AbnormalEffect) and e.name == m.abnormal_name),
                None,
            )
            if ae is not None:
                dmg_pct = ae.tick_damage_pct or dmg_pct
                tick_element = ae.tick_element
                tick_per_stack = ae.tick_per_stack

        raw = max(1, round(sprite.max_hp * dmg_pct * stacks)) if tick_per_stack else max(1, round(sprite.max_hp * dmg_pct))
        mult = self._tick_element_mult(sprite, tick_element)
        dmg = max(1, round(raw * mult))
        sprite.take_damage(dmg)
        return "" if self.is_headless else f"{sprite.name} {m.abnormal_name} tick -{dmg}HP"

    @staticmethod
    def _tick_element_mult(sprite, element: str) -> float:
        """元素克制乘数，与 SkillResolver._tick_multiplier 一致。"""
        if not element:
            return 1.0
        from backend.sim.resolver import _TYPE_CHART
        attrs = getattr(sprite.species, 'attributes', '')
        mult = 1.0
        for attr in (attrs.split(',') if attrs else []):
            mult *= _TYPE_CHART.get(element, {}).get(attr.strip(), 1.0)
        return 3.0 if mult > 3.0 else mult

    def _apply_starfall_trigger(self, m: StarfallTrigger) -> str:
        """手动触发星陨印记（starfall_trigger op）。"""
        if self._battle is None or self.self is None or self.opp is None:
            return ""
        mark_team = self._target_team(m.target, default_opp=True)
        held_by_opp = mark_team != self.team
        attacker = self.self
        defender = self.opp if held_by_opp else self.self
        damage_type = m.damage_type or "魔攻"
        from backend.sim.skill import Skill
        trigger_skill = Skill(name="(星陨触发)", skill_type=damage_type)
        dmg = self._battle.globals.trigger_starfall(
            mark_team, attacker, defender, trigger_skill)
        if dmg <= 0 or self.is_headless:
            return ""
        return f"星陨印记引爆({damage_type}): {defender.name} -{dmg}HP"

    def _apply_charge(self, m: Charge) -> str:
        sprite = self._target_sprite(m.target)
        self._sync_state_effect(sprite, "charging")
        return "" if self.is_headless else f"{sprite.name} 开始蓄力"

    def _apply_escape(self, m: Escape) -> str:
        sprite = self._target_sprite(m.target)
        name = sprite.name if sprite else m.target
        if self._battle:
            self._battle.pending_escape = {
                "team": self.team,
                "inherit": m.inherit,
                "urgent": m.urgent,
                "user_name": name,
            }
        return "" if self.is_headless else f"{name} 脱离 (inherit={m.inherit}, urgent={m.urgent})"

    def _apply_return(self, m: Return) -> str:
        sprite = self._target_sprite(m.target)
        sprite.pending_return = True
        return "" if self.is_headless else f"{sprite.name} 准备返场"

    def _apply_lock(self, m: Lock) -> str:
        sprite = self._target_sprite(m.target)
        if getattr(sprite, 'locked_turns', 0) > 0:
            return "" if self.is_headless else f"{sprite.name} 已有禁足（{sprite.locked_turns}t），不再刷新"
        sprite.locked_turns = m.turns
        self._sync_state_effect(sprite, "locked", {"turns": m.turns})
        return "" if self.is_headless else f"{sprite.name} 锁定 {m.turns}t"

    def _apply_interrupt(self, m: Interrupt) -> str:
        sprite = self._target_sprite(m.target)
        sprite.interrupted = True
        self._sync_state_effect(sprite, "interrupted")
        return "" if self.is_headless else f"{sprite.name} 被打断"

    def _apply_redirect(self, m: Redirect) -> str:
        self.self._redirect_target = m.target
        return "" if self.is_headless else f"伤害重定向 → {m.target}"

    def _apply_replay(self, m: Replay) -> str:
        return "" if self.is_headless else f"重放技能 from={m.from_}"

    def _apply_borrow(self, m: Borrow) -> str:
        return "" if self.is_headless else f"借用技能 from={m.from_skill}"
