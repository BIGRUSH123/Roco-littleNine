"""backend/sim/battle_turn_end.py ? ?????????? Mixin?"""

from __future__ import annotations

from typing import TYPE_CHECKING

from backend.vm.effect import AbnormalEffect

from .battle_state_io import _NO_EVENTS
from .resolver import SkillResolver
from .traits import dispatch_entry, dispatch_leave
from .traits.trait_engine import fire_hook_first

if TYPE_CHECKING:
    from .sprite import Sprite


class BattleTurnEndMixin:
    """_execute_scheduled_effects / _phase_turn_end?"""

    def _execute_scheduled_effects(self, phase: str) -> list[str]:
        """执行到期延时效果。返回事件列表。

        新格式（Skill IR Schedule opcode）: effects 列表走 VM → Replay。
        旧格式（trait_name/hook）: 已废弃，跳过。
        """
        if not self.scheduled_effects:
            return _NO_EVENTS if getattr(self, '_mcts_sim', False) else []
        due = [s for s in self.scheduled_effects
               if s['turn'] <= self.turn and s['phase'] == phase]
        if not due:
            return _NO_EVENTS if getattr(self, '_mcts_sim', False) else []

        from backend.engine.replayer import JournalReplayer
        from backend.engine.snapshot import build_ctx
        from backend.vm.executor import process_effects

        events: list[str] = _NO_EVENTS if getattr(self, '_mcts_sim', False) else []
        for sched in due:
            self.scheduled_effects.remove(sched)
            snap = sched.get('ctx_snapshot', {})
            team = snap.get('team', 'A')
            sprite = snap.get('self') or self.get_player(team).active
            if sprite is None:
                continue
            # 新格式: effects 列表 (Skill IR opcodes) → VM → Replay
            effects = sched.get('effects', [])
            if effects:
                opp_player = self.get_opponent(team)
                opp = opp_player.active if opp_player else None
                ctx = build_ctx(sprite, opp, None, None, None, team=team, turn=self.turn)
                journal = process_effects(ctx, effects)
                replayer = JournalReplayer(
                    sprite, opp, None, self._vm_engine.registry,
                    team=team, battle=self,
                )
                events.extend(replayer.replay(journal))
        return events


    def _phase_turn_end(self) -> list[str]:
        mcts_sim = getattr(self, '_mcts_sim', False)
        events: list[str] = _NO_EVENTS if mcts_sim else []

        # 延时效果结算（phase=end）
        events += self._execute_scheduled_effects('end')

        # scope="turn" 效果清除 + TTL 衰减合并为单次遍历
        for team in ('A', 'B'):
            player = self.get_player(team)
            for sprite in player.team:
                if sprite.is_fainted:
                    continue
                if sprite.active_effects or sprite._mod_scopes:
                    sprite.clear_effects('turn')
                    expired = sprite.decrement_ttl()
                else:
                    expired = ()
                if not mcts_sim:
                    for eff in expired:
                        events.append(f'{sprite.name} {eff.name} 到期消失')

        # 入梦「下回合回复的能量-5」：本回合武装的延迟修正到期（对全部精灵，
        # 含力竭者——力竭精灵不参与上面的 scope 清除循环）
        for team in ('A', 'B'):
            for sprite in self.get_player(team).team:
                sprite.clear_turn_energy_gain()

        # 正模标本：力竭 1 回合后的队友变为未完虫并复活
        for team in ('A', 'B'):
            for sprite in self.get_player(team).team:
                if not sprite.is_fainted:
                    continue
                ft = sprite.counters.get("specimen_faint_turn", 0)
                if ft > 0 and self.turn >= ft + 1:
                    sprite.counters.pop("specimen_faint_turn", None)
                    target_sp = self.lookup_species_by_number("454")
                    if target_sp is not None:
                        old_name = sprite.name
                        sprite.transform(target_sp, [])
                        sprite.current_hp = sprite.max_hp
                        sprite.energy = 10
                        if not mcts_sim:
                            events.append(f'{old_name} 延迟复活生效 → 变为{sprite.name}')

        # 借用还原
        for (team, si), original in self._borrowed_restore.items():
            sprite = self.get_player(team).active
            if si < len(sprite.skills):
                bs = sprite.skills[si]
                borrowed_name = bs.name
                bs.replaced_by = None
                if not mcts_sim:
                    events.append(f'{sprite.name} 归还 {borrowed_name}')
        self._borrowed_restore.clear()

        # 技能替换还原（replace_skill：透镜实验「被应对的技能变为透射」——本回合有效）
        # 登记的是 (队伍, 槽位)；换人/力竭后槽位归属可能变化，故遍历该队全部精灵
        # 逐个还原带 replaced_by 的槽位。只清 replaced_by，不碰 _morph_temp
        # （巧变状态由 morph 独占，见 IR_GUIDE §3C replace_skill）
        for (team, si), _flag in self._replaced_restore.items():
            player = self.get_player(team)
            for sprite in player.team:
                if si >= len(sprite.skills or ()):
                    continue
                bs = sprite.skills[si]
                if bs.replaced_by is None:
                    continue
                gone = bs.name
                bs.replaced_by = None
                if not mcts_sim:
                    events.append(f'{sprite.name} {gone} 还原')
        self._replaced_restore.clear()

        # 愿力还原（一回合后换回原技能）
        for (team, si), original in self._wish_restore.items():
            sprite = self.get_player(team).active
            if not sprite.is_fainted and si < len(sprite.skills):
                current_name = sprite.skills[si].name
                sprite.skills[si] = original
                if not mcts_sim:
                    events.append(f'{sprite.name} 愿力结束({current_name}→{original.name})')
        self._wish_restore.clear()

        # 返场结算（过载回路）：清 battlefield 效果 + 下回合双倍
        for team in ('A', 'B'):
            player = self.get_player(team)
            sprite = player.active
            if not sprite.is_fainted and sprite.pending_return:
                sprite.pending_return = False
                sprite.extra_skill_use = True
                events += self._resolve_return(team)

        sprites: dict[str, Sprite] = {}
        if not self.player_a.active.is_fainted:
            sprites['A'] = self.player_a.active
        if not self.player_b.active.is_fainted:
            sprites['B'] = self.player_b.active

        # 陨落：turn_end_block 标记（任意一方场上精灵携带）→ 本回合末双方效果全部不触发
        turn_end_blocked = any(
            sprite._modifiers.get("turn_end_block", 0) > 0
            for sprite in sprites.values()
        )
        if turn_end_blocked:
            if not mcts_sim:
                events.append('⏳ 回合末效果被抑制（陨落）')
        else:
            events += SkillResolver.turn_end(sprites, self.globals)
            # 光合治愈：回合结束时恢复 15% 最大生命，持续 3 回合（换下场已随 battlefield scope 清除）
            for _team, _sp in sprites.items():
                if _sp.is_fainted:
                    continue
                _photo_rem = int(_sp._modifiers.get('photosynthesis_turns', 0))
                if _photo_rem > 0:
                    _healed = _sp.heal(round(_sp.max_hp * 0.15))
                    if not mcts_sim and _healed > 0:
                        events.append(f'{_sp.name} 光合治愈回复 {_healed} 点生命')
                    if _photo_rem <= 1:
                        _sp._modifiers.pop('photosynthesis_turns', None)
                        _sp._mod_scopes.pop('photosynthesis_turns', None)
                    else:
                        _sp._modifiers['photosynthesis_turns'] = _photo_rem - 1

        # 双向光速：extra_turn_end flag 让回合末效果额外触发一次（被抑制时不生效）
        extra_turn = (not turn_end_blocked) and any(
            sprite._modifiers.get("extra_turn_end", 0) > 0
            for sprite in sprites.values()
        )
        if extra_turn:
            if not mcts_sim:
                events.append('⏳ 回合末效果额外触发 +1')
            events += SkillResolver.turn_end(sprites, self.globals)

        # ── 异常 tick trait 通知（只读，不修改层数/HP）──
        if not turn_end_blocked and self._vm_engine.registry.has_candidates("post_abnormal_tick"):
            for team, sprite in list(sprites.items()):
                opp_team = 'B' if team == 'A' else 'A'
                opp = self.get_opponent(team).active
                for e in sprite.active_effects:
                    if not isinstance(e, AbnormalEffect):
                        continue
                    if e.name in ('灼烧', '中毒'):
                        dmg = sprite._last_abnormal_dmg.get(e.name, 0)  # actual damage (with element multiplier)
                        # Observer: post_abnormal_tick — fire from both team perspectives
                        # so observers with of:sprite_opp can match
                        opp_team = 'B' if team == 'A' else 'A'
                        ctx_tick_self = self._make_ctx(sprite, opp, None, None, self.globals, team=team, turn=self.turn, last_tick_abnormal=e.name, last_tick_target="sprite_self", last_tick_damage_self=dmg)
                        ctx_tick_opp = self._make_ctx(opp, sprite, None, None, self.globals, team=opp_team, turn=self.turn, last_tick_abnormal=e.name, last_tick_target="sprite_opp", last_tick_damage_opp=dmg)
                        events += self._vm_engine.fire_trigger("post_abnormal_tick", ctx_tick_self, sprite, opp, self.globals, team=team, battle=self)
                        events += self._vm_engine.fire_trigger("post_abnormal_tick", ctx_tick_opp, opp, sprite, self.globals, team=opp_team, battle=self)

        # ── 引擎写入：本回合双方技能比对（合拍 等，须在 turn_end 观察者之前）──
        self._write_turn_match_counters()

        # ── Observer: turn_end（陨落 抑制时跳过）──
        for team, sprite in sprites.items():
            # Observer: turn_end
            if turn_end_blocked:
                break
            if not self._vm_engine.registry.has_candidates("turn_end", id(sprite)):
                continue
            opp_team = 'B' if team == 'A' else 'A'
            opp = self.get_opponent(team).active
            ctx_te = self._make_ctx(sprite, opp, None, None, self.globals, team=team, turn=self.turn, turn_end=True)
            events += self._vm_engine.fire_trigger("turn_end", ctx_te, sprite, opp, self.globals, team=team, battle=self)
            # 紧急脱离：observer 可能触发随机自动换宠
            if self._resolve_pending_escape_if_urgent(events):
                # 替补已上场，重建 sprites dict（后续迭代使用新 active）
                sprites = {}
                if not self.player_a.active.is_fainted:
                    sprites['A'] = self.player_a.active
                if not self.player_b.active.is_fainted:
                    sprites['B'] = self.player_b.active

        # 回合末清理单回合计数器（储备金 / 银头寸）
        for _pl in (self.player_a, self.player_b):
            for _sp in _pl.team:
                _sp.counters.pop('times_gathered_turn', None)
                _sp.counters.pop('energy_spent_turn', None)

        # 星地善良：回合末若己方能量=0，板凳星地善良替换上场
        for team in ('A', 'B'):
            player = self.get_player(team)
            active = player.active
            if active.is_fainted:
                continue
            # Hook: turn_end_bench_check — bench 精灵回合末主动替换检查
            bench_result = fire_hook_first('turn_end_bench_check', self, team, active, player)
            swap_index = bench_result[0] if isinstance(bench_result, tuple) else None
            swap_reason = bench_result[1] if isinstance(bench_result, tuple) and len(bench_result) > 1 else ''
            if swap_index is not None:
                pass  # hook already determined the swap
            elif active.energy > 0:
                continue
            if swap_index is None:
                # 特性顶层 `bench_swap_on_zero_energy`：回合末己方能量=0 时板凳持有者替换上场
                from backend.engine.trait_loader import get_sprite_trait_data
                for i, bench_sprite in enumerate(player.team):
                    if i == player.active_index or bench_sprite.is_fainted:
                        continue
                    _tdata = get_sprite_trait_data(bench_sprite)
                    if _tdata and _tdata.get("bench_swap_on_zero_energy"):
                        swap_index = i
                        swap_reason = _tdata.get("name") or getattr(bench_sprite.species, "ability", "")
                        break
            if swap_index is not None and swap_index != player.active_index:
                old = active
                player.active_index = swap_index
                self._invalidate_ctx_team_cache()
                new = player.active
                new.clear_effects('battlefield')
                new.entry_turn = self.turn
                new.first_action = True
                new.inc_counter('times_entered')
                if not mcts_sim:
                    events.append(f'{old.name} 能量0↓ {new.name}↑({swap_reason})' if swap_reason else f'{old.name}↓ {new.name}↑')
                events += dispatch_leave(old, self, team)
                events += dispatch_entry(new, self, team)
                # Observer: post_leave + post_entry
                opp_team = 'B' if team == 'A' else 'A'
                opp = self.get_opponent(team).active
                ctx_leave = self._make_ctx(old, opp, None, None, self.globals, team=team, turn=self.turn, self_switched=True)
                ctx_entry = self._make_ctx(new, opp, None, None, self.globals, team=team, turn=self.turn)
                events += self._vm_engine.fire_trigger("post_leave", ctx_leave, old, opp, self.globals, team=team, battle=self)
                # 洁癖等 post_leave observer 可能写入新的 pending_effects
                self._apply_pending_entry_effects(team, new)
                events += self._vm_engine.fire_trigger("post_entry", ctx_entry, new, opp, self.globals, team=team, battle=self)
                events += self._apply_entry_transmission(team, new, opp)

        # 冻结斩杀检查
        for team in ('A', 'B'):
            sprite = self.get_player(team).active
            if (
                not sprite.is_fainted
                and sprite.get_stacks('冻结') > 0
                and sprite.check_freeze_death()
            ):
                if not mcts_sim:
                    events.append(f'{sprite.name} 冻结斩杀(冻结{sprite.frozen_hp}HP)')

        # 回合结束力竭检查
        for team in ('A', 'B'):
            self._check_faint_interrupt(team, events)

        return events

