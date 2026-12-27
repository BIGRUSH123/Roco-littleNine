"""backend/sim/battle_skill_vm.py ? ?? VM ??????? Mixin?"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING

from backend.engine import mechanisms, morph
from backend.vm.effect import StatBuffEffect, StateEffect
from backend.vm.ir_skill import ChargeOp, CompiledSkill, WhenBlock, WhenBranch

from .action import Action
from .battle_mechanics import ActionCheck
from .battle_state_io import _NO_EVENTS
from .battleskill import BattleSkill

if TYPE_CHECKING:
    from .sprite import Sprite


def _has_charge_op(obj) -> bool:
    """Recursively search for ChargeOp in IR tree (handles WhenBlock nesting)."""
    if isinstance(obj, ChargeOp):
        return True
    if isinstance(obj, WhenBlock):
        return any(_has_charge_op(e) for e in (obj.then + obj.else_ + obj.elif_))
    if isinstance(obj, WhenBranch):
        return any(_has_charge_op(e) for e in obj.then)
    if isinstance(obj, (tuple, list)):
        return any(_has_charge_op(e) for e in obj)
    return False



class BattleSkillVMMixin:
    """_get_skill_record / _execute_skill_vm / _gate_charge_vm / _skill_has_charge?"""

    def _get_skill_record(self, skill_name: str) -> CompiledSkill:
        """Load and cache a CompiledSkill from RISC IR JSON.

        Uses two-level cache:
        1. Module-level global cache (shared across all Battle instances)
        2. Instance-level cache (for skills compiled before the global cache existed)
        """
        import json
        import os
        # ── 全局缓存优先（跨 Battle 共享，消除重复磁盘 I/O） ──
        global_cache = type(self)._global_skill_cache
        if skill_name in global_cache:
            record = global_cache[skill_name]
            # Mirror to instance cache for consistency
            self._skill_cache[skill_name] = record
            return record
        if skill_name in self._skill_cache:
            return self._skill_cache[skill_name]
        path = os.path.join('data', 'skills', f'{skill_name}.json')
        if not os.path.exists(path):
            raise FileNotFoundError(f'Skill JSON not found: {path}')
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        record = self._skill_compiler.compile(data)
        global_cache[skill_name] = record
        self._skill_cache[skill_name] = record
        return record


    def _execute_skill_vm(
        self, team: str, action: Action,
        is_countered: bool = False,
        countered_skill: BattleSkill | None = None,
        countering_skill: BattleSkill | None = None,
        is_first: bool = False,
        opponent_switched: bool = False,
        opp_skill: BattleSkill | None = None,
    ) -> list[str]:
        """VM-based skill execution — replaces SkillPipeline L0-L5."""
        mcts_sim = getattr(self, '_mcts_sim', False)
        events: list[str] = _NO_EVENTS if mcts_sim else []
        player = self.get_player(team)
        opponent = self.get_player('B' if team == 'A' else 'A')
        user = player.active
        target = opponent.active

        if user.is_fainted:
            self._last_action_check_by_team[team] = ActionCheck(False, "illegal", "fainted")
            return events

        # ── 行动合法性（唯一判据：`Battle.action_legality`）──
        # 这里只处理**与能量支付无关**的分支（力竭/眩晕/封印/冷却/蓄力锁定）：
        # 能耗相关的判定必须留在下面的能量门控处——那之前还会消费 `on_next`
        # 能耗修正，判早了会把「消费后付得起」的技能误判成付不起。
        check = self.action_legality(team, action)
        self._last_action_check_by_team[team] = check
        if check.status == "state_skip":
            # 眩晕：每层抵挡一次行动（合法但被吃掉，照规则消耗回合）
            user.remove_effect('眩晕', 'abnormal')
            if not mcts_sim:
                events.append(f'{user.name} 眩晕，无法行动!')
            return events
        if not check.ok and check.code not in ("insufficient_energy", "no_hp_price"):
            if not mcts_sim and check.code == "charging_locked" and action.kind == 'gather':
                events.append(f'{user.name} 蓄力中无法聚能')
            return events

        # ── 聚能 ──
        if action.kind == 'gather':
            opp_team = 'B' if team == 'A' else 'A'
            self.inc_team_counter(opp_team, 'enemy_gather')
            self.inc_team_counter(opp_team, 'enemy_action')
            # 「入场后首次行动」的使用次数加成对聚能行动不生效，直接消费掉
            user._modifiers.pop('use_count_bonus', None)
            # 聚能分支：由 grant_choice(action="gather") 声明（长久保存制法）
            from backend.engine import mechanisms
            gather_choices = mechanisms.choices_for(self, user, action="gather")
            if gather_choices:
                idx = action.branch if action.branch is not None else 0
                if 1 <= idx <= len(gather_choices):
                    chosen = gather_choices[idx - 1]
                    branch_effects = list(chosen.get("effects") or ())
                    branch_ctx = self._make_ctx(
                        user, target, None, None, self.globals,
                        team=team, turn=self.turn,
                    )
                    journal = self._vm_engine.execute_effects(branch_ctx, branch_effects)
                    from backend.engine.replayer import JournalReplayer as _GR
                    _gr = _GR(user, target, self.globals, self._vm_engine.registry,
                              team=team, battle=self)
                    events += _gr.replay(journal)
                    user.first_action = False
                    user.first_action_battle = False
                    user.inc_counter('times_gathered')
                    user.inc_counter('times_gathered_turn')
                    if not mcts_sim:
                        events.append(f'{user.name} 聚能·{chosen.get("name", "")}')
                    return events
            gained = user.gain_energy(5)
            user.first_action = False
            user.first_action_battle = False
            user.inc_counter('times_gathered')
            user.inc_counter('times_gathered_turn')
            if not mcts_sim:
                events.append(f'{user.name} 聚能+{gained}E(→{user.energy})')
            # Fire post_energy_change for traits like 囤积
            if gained > 0 and self._vm_engine.registry.has_candidates("post_energy_change"):
                gather_ctx = self._make_ctx(
                    user, target, None, None, self.globals,
                    team=team, turn=self.turn,
                    energy_changed_of="sprite_self",
                )
                gather_ctx.energy_delta_self = gained
                events += self._vm_engine.fire_trigger(
                    "post_energy_change", gather_ctx, user, target, self.globals,
                    team=team, battle=self,
                )
            return events

        if action.kind != 'skill' or action.skill_index is None:
            return events

        bs = self._get_skill(team, action)
        if bs is None:
            if not mcts_sim:
                events.append(f'[错误] {user.name} 无技能[{action.skill_index}]')
            return events

        # 所有 gate 检查结果都归属到此 action 内（由 to_frontend_events 统一包裹）


        # ═══ Gate: 冷却 ═══
        if bs.cooldown > 0:
            if not mcts_sim:
                events.append(f'[冷却中] {user.name} {bs.name} 还需{bs.cooldown}回合冷却')
            return events

        # Load skill record once and reuse it across charge/devotion/VM execution.
        # 巧变（replaced_by）时按**生效技能**加载，使槽位变化真正生效。
        record_name = bs.replaced_by.name if bs.replaced_by is not None else bs.base.name
        try:
            record = self._get_skill_record(record_name)
        except FileNotFoundError:
            if not mcts_sim:
                events.append(f'[错误] 技能JSON未找到: {record_name}')
            return events

        # ═══ 「选择」分支解析（技能自带 choices + 数据声明授予的 choices）═══
        branch_effects = None
        chosen_branch_name = ''
        from backend.engine import mechanisms as _mech
        choices = tuple(getattr(record, 'choices', ()) or ()) + tuple(
            _mech.choices_for(self, user, action="", bs=bs))
        if choices:
            branch_idx = action.branch if action.branch is not None else 0
            branch_idx = max(0, min(branch_idx, len(choices) - 1))
            chosen = choices[branch_idx]
            cond = chosen.get("cond")
            if cond is not None:
                # 分支 cond 在「结算时」求值：必须带上本次应对的瞬时标志与对手技能，
                # 否则「应对状态时…」这类分支（驱赶/撒花/透镜实验）永远判不成立，
                # 被强制回退到 0 号分支。
                probe_opp = countered_skill or countering_skill or opp_skill
                probe_ctx = self._make_ctx(
                    user, target, record, probe_opp, self.globals,
                    team=team, turn=self.turn,
                    was_countered=is_countered,
                    counter_succeeded=countered_skill is not None,
                )
                from backend.vm.cond import eval_one as _eval_branch
                try:
                    cond_ok = _eval_branch(probe_ctx, cond)
                except Exception:
                    cond_ok = False
                if not cond_ok:
                    # 条件分支不成立 → 回退到第一个无条件分支（或 0 号分支）
                    fallback = next((i for i, c in enumerate(choices)
                                     if c.get("cond") is None), 0)
                    branch_idx = fallback
                    chosen = choices[branch_idx]
            chosen_branch_name = chosen.get("name", "")
            branch_effects = list(chosen.get("effects") or ())

        # 分支内的「本次能耗」修正（skill_off_0 + energy_cost）只作用于本次支付：
        # 从分支效果中抽出并折进能耗，其余效果照常执行（龙守望「本次能耗-1」/异类「能耗+1」）
        branch_cost_delta = 0
        if branch_effects:
            kept_effects = []
            for _e in branch_effects:
                if (getattr(_e, 'attr', '') == "energy_cost"
                        and getattr(_e, 'target', '') == "skill_off_0"
                        and getattr(_e, 'mode', 'add') == "add"):
                    with suppress(Exception):
                        from backend.vm.resolve import resolve as _resolve
                        _ctx = self._make_ctx(user, target, record, None, self.globals,
                                              team=team, turn=self.turn)
                        branch_cost_delta += int(_resolve(_ctx, _e.delta) or 0)

                else:
                    kept_effects.append(_e)
            branch_effects = kept_effects

        # ═══ Gate: 蓄力 ═══
        charge_result = self._gate_charge_vm(user, bs, action, record)
        if charge_result is True:
            if not mcts_sim:
                events.append(f'{user.name} 开始蓄力')
            charge_ctx = self._make_ctx(
                user, target, None, None, self.globals,
                team=team, turn=self.turn,
            )
            events += self._vm_engine.fire_trigger(
                "post_charge", charge_ctx, user, target, self.globals,
                team=team, battle=self,
            )
            return events  # entering charge
        if charge_result is False:
            # 蓄力锁定：合法判据说「不合法的技能」才会走到这里（掩码已排除）
            self._last_action_check_by_team[team] = ActionCheck(False, "illegal", "charging_locked")
            return events  # blocked

        # ═══ 应对日志 ═══
        if is_countered and countering_skill and not mcts_sim:
            opp_sprite = opponent.active
            events.append(
                f'{opp_sprite.name}应对{user.name}：{user.name}使用了'
                f'{bs.name}，但被{opp_sprite.name}（{countering_skill.name}）应对了！'
            )

        # ═══ Consume on_next pending modifiers ═══
        # Must happen BEFORE energy gate so on_next energy_cost modifiers
        # are consumed and visible to the energy payment calculation.
        if user._pending_modifiers:
            skill_type = getattr(bs.base, 'skill_type', '')
            consumed = user.consume_pending_modifiers(skill_type)
            for m in consumed:
                if mcts_sim:
                    continue
                if m.stat == 'energy_cost':
                    events.append(f'{user.name} 触发待机效果: 能耗{m.value:+}')
                    continue
                label = {'power': '威力', 'combo': '连击'}.get(m.stat, m.stat)
                events.append(f'{user.name} 触发待机效果: {label}{m.value:+}')

        # ═══ Devotion consumption ═══
        devotion_triggered = False
        if getattr(record, 'use_devotion', False):
            devotion_stacks = dict(player.devotion)
            if devotion_stacks:
                from backend.engine.devotion_config import DEVOTION_TYPES
                from backend.vm.journal import AbnormalChange

                # Save pre-devotion modifier values so we can restore them
                # after the skill (devotion effects are per-skill-use only).
                _devotion_saved = {}
                for _key in ("combo", "power", "life_drain", "energy_cost"):
                    if _key in user._modifiers:
                        _devotion_saved[_key] = user._modifiers[_key]

                abnormal_mods: list = []
                for dname, dcount in devotion_stacks.items():
                    if dcount <= 0:
                        continue
                    dtype = DEVOTION_TYPES.get(dname)
                    if not dtype:
                        continue
                    if "combo" in dtype:
                        user._modifiers["combo"] = user._modifiers.get("combo", 0) + dtype["combo"] * dcount
                    if "energy_cost" in dtype:
                        user._modifiers["energy_cost"] = user._modifiers.get("energy_cost", 0) + dtype["energy_cost"] * dcount
                    if "power" in dtype:
                        user._modifiers["power"] = user._modifiers.get("power", 0) + dtype["power"] * dcount
                    if "life_drain" in dtype:
                        user._modifiers["life_drain"] = user._modifiers.get("life_drain", 0) + dtype["life_drain"] * dcount
                    if "abnormal" in dtype:
                        ab = dtype["abnormal"]
                        abnormal_mods.append(AbnormalChange(
                            target="sprite_opp", name=ab["name"],
                            delta=ab["stacks"] * dcount,
                        ))

                if abnormal_mods:
                    from backend.engine.replayer import JournalReplayer as _DevR
                    _dev_r = _DevR(user, target, self.globals,
                                   self._vm_engine.registry, team=team, battle=self)
                    devotion_events = _dev_r.replay(abnormal_mods)
                    events.extend(devotion_events)

                player.devotion.clear()
                devotion_triggered = True

        # ═══ Burst trigger: first_action + skill has burst effects ═══
        if user.first_action and bs._burst_effects:
            burst_ctx = self._make_ctx(
                user, target, None, None, self.globals,
                team=team, turn=self.turn,
            )
            burst_journal = self._vm_engine.execute_effects(burst_ctx, bs._burst_effects)
            from backend.engine.replayer import JournalReplayer as _BurstReplayer
            _burst_r = _BurstReplayer(user, target, self.globals, self._vm_engine.registry, team=team, battle=self)
            burst_events = _burst_r.replay(burst_journal)
            events.extend(burst_events)
            if not mcts_sim:
                events.append(f'💥 {user.name} {bs.name} 迸发!')

        # ═══ Gate: 能量支付 ═══
        cost = self.skill_energy_cost(team, user, bs, action.skill_index) + branch_cost_delta
        cost = max(0, cost)
        if cost > 0:
            # 付不起 → 用唯一判据给出原因码（消息文案保持历史原样）
            _check = self.action_legality(team, action)
            if not _check.ok and _check.code in ("insufficient_energy", "no_hp_price"):
                self._last_action_check_by_team[team] = _check
                if not mcts_sim:
                    if _check.code == "no_hp_price":
                        events.append(f'{user.name} HP不足无法代替能量')
                    else:
                        events.append(f'{user.name} E不足{user.energy}<{cost}')
                return events
            if user.energy >= cost:
                user.lose_energy(cost)
                user.inc_counter('energy_spent', cost)
                user.inc_counter('energy_spent_turn', cost)
                self._vm_engine._increment_counter('energy_spent', cost)
            else:
                # 生命代替能量：精灵级 blood_price，或**本技能自带**声明
                # （虚假破产/骗局首次使用时精灵级还没有该 flag → 原来整类无效）
                hp_ratio = self.hp_energy_price(user, bs, record)
                deficit = cost - user.energy
                hp_cost = round(user.max_hp * hp_ratio * deficit)
                user.lose_energy(user.energy)
                user.take_damage(hp_cost)
                if not mcts_sim:
                    events.append(f'{user.name} 消耗{hp_cost}HP代替{deficit}E')

        # 支付通过 → 本次行动合法（顶层判定可能因 `on_next` 能耗修正而偏严）
        self._last_action_check_by_team[team] = ActionCheck(True)
        if cost == 3:
            self.inc_team_counter(team, 'energy3_skill_used')
        if getattr(bs, 'base', None) is not None:
            self.last_skill_used[team] = bs.base.name

        # Clear one-shot on_next energy_cost modifier after consumption.
        # Only on_next writes to sprite._modifiers["energy_cost"];
        # non-on_next modifiers write to BattleSkill._modifiers (per-skill).
        user._modifiers.pop("energy_cost", None)

        # Fire post_energy_change for traits like 囤积
        if cost > 0 and self._vm_engine.registry.has_candidates("post_energy_change"):
            energy_ctx = self._make_ctx(
                user, target, None, None, self.globals,
                team=team, turn=self.turn,
                energy_changed_of="sprite_self",
            )
            self._vm_engine.fire_trigger(
                "post_energy_change", energy_ctx, user, target, self.globals,
                team=team, battle=self,
            )

        # ═══ Gate: 打断 ═══
        if user.interrupted:
            bs.nullified = True
            if not mcts_sim:
                events.append(f'{user.name} 被打断，技能无效')
            return events

        user.inc_counter(f'skill_used:{bs.name}')
        user.inc_counter('skills_used')
        # 使用次数加成（use_count_bonus）：下一次行动消费，喂给「每使用过 N 次」类效果
        use_bonus = int(user._modifiers.pop('use_count_bonus', 0) or 0)
        if use_bonus:
            user.inc_counter(f'skill_used:{bs.name}', use_bonus)

        # 应对成功方的效果不再在此时注入：它已经先手执行过自己那一手（见
        # `_resolve_both_skills` 的应对分支），效果（含减伤）已在其行动中落地。
        # 旧实现在这里重放应对方技能的无条件效果，会把编译期注入的隐式 HitOp
        # 一起执行，导致「一次应对打两份伤害」（被应对方多吃一次基础伤害）。

        # ═══ Load CompiledSkill + execute VM ═══
        # (record already loaded above for devotion check)

        opp_skill = countered_skill or countering_skill or opp_skill
        ctx_team_kwargs = self._ctx_team_kwargs(team, user)

        if choices:
            self._last_choice_execution = {
                "choices": choices,
                "branch": branch_idx,
                "skill_name": bs.name,
            }

        # 生效属性：element_convert 声明（展翅）把携带技能转为另一系别。
        # 以替换后的 record 参与 ctx 构建（record 缓存按名共享，故仅在生效时复制）。
        eff_element = _mech.element_for(self, user, bs) or record.element
        if eff_element != record.element:
            import dataclasses
            record = dataclasses.replace(record, element=eff_element)

        result = self._vm_engine.execute_skill(
            user, target,
            record, opp_skill, self.globals,
            effects=branch_effects,
            turn=self.turn, is_first=is_first,
            team=team,
            opp_switched=opponent_switched,
            was_countered=is_countered,
            counter_succeeded=countered_skill is not None,
            skill_index=action.skill_index or 0,
            species_lookup=self.lookup_species_by_number,
            battle_skill=bs,
            **ctx_team_kwargs,
            battle=self,
            devotion_triggered=devotion_triggered,
        )
        events.extend(result.events)

        # ═══ 「选择」分支使用计数（猫精灵的礼物：明暗各 1 次为一对） ═══
        if choices:
            self.inc_team_counter(team, f'choice_used:{chosen_branch_name}')
            # 精灵级「选择技能使用次数」：做好事/吃独食「每使用过1次选择技能」读它
            user.inc_counter('choice_skill_used')
            names = [c.get("name", f"branch{i}") for i, c in enumerate(choices)]
            if len(names) > 1 and all(
                    self.get_team_counter(team, f'choice_used:{n}') > 0 for n in names):
                self.inc_team_counter(team, 'choice_pair')
                for n in names:
                    self.team_counters[team][f'choice_used:{n}'] = 0

        # ═══ Clean up devotion modifiers after skill ═══
        # Restore pre-devotion modifier values — devotion effects are
        # per-skill-use only and must not persist.
        if devotion_triggered:
            for _key in ("combo", "life_drain", "power", "energy_cost"):
                if _key in _devotion_saved:
                    user._modifiers[_key] = _devotion_saved[_key]
                else:
                    user._modifiers.pop(_key, None)

        # ═══ Escape / Return handling ═══
        from backend.vm.journal import Escape
        for mutation in result.journal:
            if isinstance(mutation, Escape):
                if mutation.urgent:
                    # 紧急脱离：随机自动选择替补
                    if mutation.inherit:
                        self._handle_escape_inherit(team, user, events, urgent=True)
                    else:
                        self._handle_escape(team, user, events, urgent=True)
                else:
                    # 普通脱离：等待玩家选择替补 (API 检测 pending_escape)
                    self.pending_escape = {
                        "team": team,
                        "inherit": mutation.inherit,
                        "urgent": False,
                        "user_name": user.name,
                    }
                    if not mcts_sim:
                        events.append(f'{user.name} 准备脱离(请选择替补)')
                break  # Only first escape matters

        # ═══ Post-execution ═══
        user.first_action = False
        user.first_action_battle = False
        # Burst extension (连续负荷 etc.): extend first_action for one more turn
        remaining = user._modifiers.get("_burst_extended", 0)
        if remaining > 0:
            user.first_action = True
            user._modifiers["_burst_extended"] = remaining - 1
            if not mcts_sim:
                events.append(f'{user.name} 迸发延长({remaining - 1}回剩余)')
        # Clear "charged" state — consumed after the sprite acts
        user.remove_effect("charged", "state")

        # 情报遮蔽状态（木桶/月陨星，3024/3025）：「自己行动时解除」。
        # 接在**行动完成**这个点（与上面 charged 的消费同一处），只对持有者生效。
        from backend.engine.abnormal_config import release_intel_states
        _released = release_intel_states(user, on="action")
        if _released and not mcts_sim:
            events.append(f'{user.name} {("/".join(_released))}解除')

        # Defense skill cooldown
        if bs.base.is_defense:
            bs.cooldown = 2

        # Counters（按**生效属性**计数，element_convert 后即视为新系别）
        if eff_element:
            self.inc_team_counter(team, f'element:{eff_element}')
            # 大火球/大雪球 类：同系不同技能名计数（首次使用某技能名时 +1）
            seen_key = f'elem_seen:{eff_element}:{record.name}'
            if user.get_counter(seen_key) == 0:
                user.inc_counter(seen_key)
                self.inc_team_counter(team, f'distinct_elem:{eff_element}')
            # 精灵级「使用过的不同系别」标记（`elements_used_count_self` 寄存器的来源；
            # 旧玩具「己方精灵每使用过1个不同系别的技能，自己入场时获得双攻+10%」）。
            # 挂在精灵计数上 → 随精灵换人保留，与队伍级 `element:<系别>`（累计次数）不同。
            el_key = f'used_elem:{eff_element}'
            if user.get_counter(el_key) == 0:
                user.inc_counter(el_key)
            # 上回合寄存器（last_turn_element:<系别>）的本回合累计：回合末覆盖写
            turn_el = self._turn_elements.setdefault(team, {})
            turn_el[eff_element] = turn_el.get(eff_element, 0) + 1
        if record.skill_type == '防御':
            self.inc_team_counter(team, 'defense_skill')
        elif record.skill_type not in ('物攻', '魔攻', '动态攻击'):
            self.inc_team_counter(team, 'status_skill')

        # 龙噬印记等「释放指定能耗技能后获得双攻增益」印记触发
        if not user.is_fainted:
            from backend.vm.effect import MarkEffect, StatBuffEffect
            for me in self.globals.mark_effects.get(team, ()):
                if (isinstance(me, MarkEffect) and me.stacks > 0
                        and me.trigger_energy_cost > 0
                        and cost == me.trigger_energy_cost
                        and me.trigger_dual_atk_steps):
                    steps = me.trigger_dual_atk_steps * me.stacks
                    user.add_effect(StatBuffEffect(
                        name=f'{me.name}·物攻↑', source=me.name,
                        stat_key='atk', steps=steps, scope='battlefield',
                    ))
                    user.add_effect(StatBuffEffect(
                        name=f'{me.name}·魔攻↑', source=me.name,
                        stat_key='sp_atk', steps=steps, scope='battlefield',
                    ))
                    if not mcts_sim:
                        events.append(f'{user.name} {me.name}触发: 双攻+{steps * 10}%')

        # 本回合技能信息（合拍：回合末比对系别/类型/能耗；name 供
        # flag_set flag:"cooldown" target:"skill_opp_current" 定位被打断的技能）
        self._turn_skills[team] = {
            "name": bs.name,
            "element": eff_element,
            "skill_type": record.skill_type,
            "energy_cost": cost,
        }
        # 上回合能耗寄存器（last_turn_energy_sum）的本回合累计：按**实际支付**的能耗
        self._turn_energy[team] = self._turn_energy.get(team, 0) + max(0, int(cost or 0))

        # 巧变：本次为授予技能 → 变随机同类技能（能耗-1）；本次为巧变产物 → 还原原技能
        morph_event = morph.apply_after_use(self, team, user, action.skill_index or 0, bs)
        if morph_event and not mcts_sim:
            events.append(morph_event)

        return events


    def _gate_charge_vm(
        self,
        user: Sprite,
        bs: BattleSkill,
        action: Action,
        record: CompiledSkill | None = None,
    ) -> bool | None:
        """VM-compatible charge gate. Reads from RISC IR effects.
        True=entering charge, False=blocked, None=pass through.
        """
        if record is None:
            try:
                record = self._get_skill_record(bs.base.name)
            except FileNotFoundError:
                return None
        has_charge = self._skill_has_charge(record)

        is_charging = getattr(user, '_charging', False)
        charged_idx, charged_skill = self._charged_skill(user)

        if is_charging and has_charge and bs is charged_skill:
            # 释放：清掉蓄力（属性+状态效果），加上 "charged" 供条件判定
            self._cancel_charge(user)
            user.add_effect(StateEffect(
                name="charged", state_type="charged", scope="battlefield", source="charge",
            ))
            return None  # charge released

        if is_charging:
            if bs.base.usable_while_charging or user._modifiers.get("charge_any_skill", 0) > 0:
                # Cancel charging — the sprite used a different skill instead of releasing the charged one
                self._cancel_charge(user)
                return None  # pass through: skill can be used while charging
            return False  # blocked: must use charge skill

        if has_charge:
            # pre_charged flag (架势等): bypass first charge
            pre_charged = user._modifiers.get("pre_charged", 0)
            if pre_charged > 0:
                user._modifiers["pre_charged"] = pre_charged - 1
                if user._modifiers["pre_charged"] <= 0:
                    user._modifiers.pop("pre_charged", None)
                user.add_effect(StateEffect(
                    name="charged", state_type="charged", scope="battlefield", source="charge",
                ))
                return None  # charge bypassed, execute immediately as charged
            self._set_charge_target(user, bs, action.skill_index if action.skill_index is not None else -1)
            user.add_effect(StateEffect(
                name="charging", state_type="charging", scope="persistent", source="charge",
            ))
            return True  # entering charge

        return None


    def _skill_has_charge(self, record: CompiledSkill) -> bool:
        cached = self._charge_skill_cache.get(record.name)
        if cached is not None:
            return cached
        has_charge = any(_has_charge_op(e) for e in record.effects)
        self._charge_skill_cache[record.name] = has_charge
        return has_charge

