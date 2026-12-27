"""backend/sim/battle_state_io.py ? MCTS ????????? Mixin?"""

from __future__ import annotations

from copy import copy

from backend.vm.effect import StatBuffEffect


class _NoEventList(list):
    """?? headless / mcts_sim ???????????"""

    def append(self, item) -> None:
        pass

    def extend(self, iterable) -> None:
        pass

    def __iadd__(self, iterable):
        return self

    def insert(self, index, item) -> None:
        pass


_NO_EVENTS = _NoEventList()


class BattleStateIOMixin:
    """save_mutable_state / restore_mutable_state ?????"""

    def save_mutable_state(self) -> dict:
        """保存对战可变状态，用于 MCTS 仿真回滚。只用浅拷贝，不用 deepcopy。"""
        # ── 精灵状态 ──
        sprites: list[dict] = []
        for player in (self.player_a, self.player_b):
            for sprite in player.team:
                sprites.append({
                    "sprite": sprite,
                    "species": sprite.species,
                    "species_ability": getattr(sprite.species, 'ability', ''),
                    "species_ability_id": getattr(sprite.species, 'ability_id', 0),
                    "bloodline": sprite.bloodline,
                    "bloodline_skills": getattr(sprite, 'bloodline_skills', {}).copy(),
                    "initial_stats": sprite.initial_stats.copy(),
                    "max_hp": sprite.max_hp,
                    "hp": sprite.current_hp,
                    "energy": sprite.energy,
                    "nature": sprite.nature,
                    "iv": sprite.iv.copy(),
                    "modifiers": sprite._modifiers.copy(),
                    "entry_turn": sprite.entry_turn,
                    "charging": getattr(sprite, '_charging', False),
                    "charged_idx": getattr(sprite, '_charged_skill_index', -1),
                    "charged_ref": getattr(sprite, '_charged_skill_ref', None),
                    "counters": getattr(sprite, 'counters', {}).copy(),
                    "aura_applied": getattr(sprite, 'aura_applied', {}).copy(),
                    "first_action": sprite.first_action,
                    "first_action_battle": sprite.first_action_battle,
                    "locked_turns": getattr(sprite, 'locked_turns', 0),
                    "interrupted": getattr(sprite, 'interrupted', False),
                    "pending_return": getattr(sprite, 'pending_return', False),
                    "extra_skill_use": getattr(sprite, 'extra_skill_use', False),
                    "last_abnormal_dmg": getattr(sprite, '_last_abnormal_dmg', {}).copy(),
                })
                # 效果快照：按位置保存，避免 id() 复用导致的错乱
                eff_snap = []
                for e in sprite.active_effects:
                    snap = (
                        e,
                        e.ttl,
                        getattr(e, 'stacks', 0),
                        getattr(e, 'scope', ''),
                        getattr(e, 'steps', None),
                        getattr(e, 'cooldown', 0),
                        getattr(e, 'display_mult', None),
                        getattr(e, 'display_value', None),
                        getattr(e, 'is_inherent', False),
                        getattr(e, 'value', None),
                        copy(getattr(e, 'params', None)),
                    )
                    eff_snap.append(snap)
                sprites[-1]["effects"] = eff_snap
                # 技能级可变状态：MCTS 回滚会高频调用，顺序列表比多个索引 dict 更少分配。
                skills = list(sprite.skills or [])
                sprites[-1]["skill_refs"] = skills
                sprites[-1]["skill_states"] = [
                    (
                        sk._modifiers.copy(),
                        sk.cooldown,
                        sk.sealed,
                        sk.replaced_by,
                        sk.next_attack_mult,
                        sk.nullified,
                        sk.is_temporary,
                        sk._transmission,
                        sk._element_override,
                        sk._mech_energy_reduction,
                        list(sk._burst_effects),
                        sk._morph_temp,
                    )
                    for sk in skills
                ]
                # 精灵级可变状态（此前遗漏，MCTS 仿真残留会泄漏到真实对局）
                sprites[-1]["mod_scopes"] = getattr(sprite, '_mod_scopes', {}).copy()
                sprites[-1]["pending_mods"] = [
                    copy(m) for m in getattr(sprite, '_pending_modifiers', [])
                ]
                # 入梦「下回合回复能量-N」的两个字段（待生效队列 / 本回合已武装）：
                # 与 _pending_modifiers 同理，不保存会让仿真中的修正泄漏到真实对局。
                sprites[-1]["pending_energy_gain"] = list(
                    getattr(sprite, '_pending_energy_gain_delta', []))
                sprites[-1]["energy_gain_turn"] = getattr(
                    sprite, '_energy_gain_delta_turn', 0)
                sprites[-1]["trait_suppressed"] = getattr(sprite, '_trait_suppressed', False)
                trait_direct_effects = getattr(sprite, '_trait_direct_effects', None)
                sprites[-1]["trait_direct_effects"] = (
                    None if trait_direct_effects is None
                    else [copy(e) for e in trait_direct_effects]
                )
                direct_mod_tracked = getattr(sprite, '_direct_mod_tracked', None)
                sprites[-1]["direct_mod_tracked"] = (
                    None if direct_mod_tracked is None
                    else {name: dict(mods) for name, mods in direct_mod_tracked.items()}
                )
                sprites[-1]["moe_chain"] = list(getattr(sprite, '_moe_chain', []))
                sprites[-1]["moe_position"] = getattr(sprite, '_moe_position', 0)
                sprites[-1]["moe_origin"] = getattr(sprite, '_moe_origin', None)
                sprites[-1]["moe_origin_skills"] = list(getattr(sprite, '_moe_origin_skills', []))
        # ── 印记：用 copy.copy 替代 deepcopy（MarkEffect 全字段为 primitive，
        # 浅拷贝已足够隔离 MCTS 仿真中的 stacks 修改 / list append-remove） ──
        mark_snap = {team: [copy(me) for me in lst]
                     for team, lst in self.globals.mark_effects.items()}
        # ── VM 引擎：浅拷贝字典/集合 ──
        vm = self._vm_engine
        vm_state = {
            "burst_effects": {t: list(v) for t, v in vm._burst_effects.items()},
            "burst_names": {t: set(v) for t, v in vm._burst_names.items()},
            "counter_values": dict(vm._counter_values),
            "skill_history": {k: list(v) for k, v in vm._skill_history.items()},
            "skill_tags": {k: dict(v) for k, v in vm._skill_tags.items()},
            "registry": vm.registry.save_state(),
            "trait_sprite_sources": {
                k: set(v) for k, v in vm.trait_loader._sprite_sources.items()
            },
            "direct_mod_sprite_ids": set(getattr(vm.trait_loader, '_direct_mod_sprite_ids', set())),
        }
        # ── 日志截断：只保留当前回合之前的记录（MCTS 仿真会追加额外回合） ──
        log_len = len(self.log)
        return {
            "sprites": sprites,
            "turn": self.turn,
            "winner": self.winner,
            "log_len": log_len,
            "weather": self.globals.weather,
            "weather_turns": self.globals.weather_turns,
            "marks": mark_snap,
            "team_counters": {t: dict(c) for t, c in self.team_counters.items()},
            "last_skill_used": dict(self.last_skill_used),
            # pending/scheduled effects 的元素均为 primitive-field dataclass/dict，
            # copy.copy 已足够隔离 MCTS 仿真中的增删（无需深拷贝嵌套结构）
            "pending_effects": {team: [copy(e) for e in lst]
                                for team, lst in self.pending_effects.items()},
            "scheduled_effects": [copy(s) for s in self.scheduled_effects],
            "pending_escape": self.pending_escape,
            "borrowed_restore": dict(self._borrowed_restore),
            "wish_restore": dict(self._wish_restore),
            "replaced_restore": dict(self._replaced_restore),
            "active_a": self.player_a.active_index,
            "active_b": self.player_b.active_index,
            "lives_a": self.player_a.lives,
            "lives_b": self.player_b.lives,
            "item_a": copy(self.player_a.item) if self.player_a.item is not None else None,
            "item_b": copy(self.player_b.item) if self.player_b.item is not None else None,
            "devotion_a": dict(getattr(self.player_a, 'devotion', {})),
            "devotion_b": dict(getattr(self.player_b, 'devotion', {})),
            "consec_sw_a": int(getattr(self.player_a, 'consec_voluntary_switches', 0)),
            "consec_sw_b": int(getattr(self.player_b, 'consec_voluntary_switches', 0)),
            "last_sw_out_a": int(getattr(self.player_a, 'last_switched_out_index', -1)),
            "last_sw_out_b": int(getattr(self.player_b, 'last_switched_out_index', -1)),
            # 上回合系别/能耗寄存器（MCTS 仿真会跑完整回合，必须能回滚）
            "last_turn_elements": {t: dict(v) for t, v in self._last_turn_elements.items()},
            "last_turn_energy": dict(self._last_turn_energy),
            "vm": vm_state,
        }


    def restore_mutable_state(self, saved: dict) -> None:
        """从 save_mutable_state 恢复可变状态（MCTS 仿真回滚）。"""
        # ── 精灵状态 ──
        idx = 0
        for player in (self.player_a, self.player_b):
            for sprite in player.team:
                s = saved["sprites"][idx]
                idx += 1
                sprite.species = s["species"]
                if "species_ability" in s:
                    sprite.species.ability = s["species_ability"]
                    sprite.species.ability_id = s.get("species_ability_id", 0)
                    sprite._trait_handler = None
                sprite.bloodline = s["bloodline"]
                sprite.bloodline_skills = s["bloodline_skills"].copy()
                sprite.initial_stats = s["initial_stats"].copy()
                sprite.max_hp = s["max_hp"]
                sprite.current_hp = s["hp"]
                sprite.energy = s["energy"]
                sprite.nature = s["nature"]
                sprite.iv = s["iv"].copy()
                sprite._modifiers = s["modifiers"].copy()
                sprite.entry_turn = s["entry_turn"]
                sprite._charging = s["charging"]
                sprite._charged_skill_index = s["charged_idx"]
                sprite._charged_skill_ref = s.get("charged_ref")
                sprite.counters = s["counters"].copy()
                if "aura_applied" in s:
                    sprite.aura_applied = s["aura_applied"].copy()
                sprite.first_action = s["first_action"]
                sprite.first_action_battle = s["first_action_battle"]
                sprite.locked_turns = s["locked_turns"]
                sprite.interrupted = s["interrupted"]
                sprite.pending_return = s["pending_return"]
                sprite.extra_skill_use = s["extra_skill_use"]
                if "last_abnormal_dmg" in s:
                    sprite._last_abnormal_dmg = s["last_abnormal_dmg"].copy()
                # 效果：先清空再按保存顺序重建。旧实现的「缺失则 append」会把
                # 仿真中被替换过（如换宠 clear_effects+load_for_sprite 重建
                # ObserverEffect）的效果对象追加到列表末尾，顺序污染跨 sim 泄漏。
                saved_effects = s["effects"]
                sprite.active_effects = [snap[0] for snap in saved_effects]
                # 派生缓存必须失效：`_cached_stages`（以及 abnormals/positive 等）由
                # `replayer._sync_stat_buff_effect` 增量维护，**不在快照里**。仿真（MCTS /
                # 规划层 rollout）里加过/减过属性效果后，缓存会停在仿真后的值；
                # 不回滚缓存的话，恢复出的真实局面会按仿真中的层数算六维。
                sprite._effects_dirty = True
                # 恢复保存的效果状态（TTL/stacks/scope/steps）
                for snap in saved_effects:
                    e = snap[0]
                    e.ttl = snap[1]
                    if hasattr(e, 'stacks'):
                        e.stacks = snap[2]
                    if hasattr(e, 'scope'):
                        e.scope = snap[3]
                    if isinstance(e, StatBuffEffect):
                        e.steps = snap[4]
                        e.display_mult = snap[6]
                        e.display_value = snap[7]
                        e.is_inherent = snap[8]
                    if hasattr(e, 'cooldown'):
                        e.cooldown = snap[5]
                    if hasattr(e, 'value'):
                        e.value = snap[9]
                    if hasattr(e, 'params'):
                        e.params = copy(snap[10])
                # 技能状态
                if "skill_refs" in s:
                    sprite.skills = list(s["skill_refs"])
                if "skill_states" in s:
                    for sk, state in zip(sprite.skills or [], s["skill_states"], strict=False):
                        (
                            modifiers,
                            cooldown,
                            sealed,
                            replaced_by,
                            next_attack_mult,
                            nullified,
                            is_temporary,
                            transmission,
                            element_override,
                            mech_energy_reduction,
                            burst_effects,
                            morph_temp,
                        ) = state
                        sk._modifiers = modifiers.copy()
                        sk.cooldown = cooldown
                        sk.sealed = sealed
                        sk.replaced_by = replaced_by
                        sk.next_attack_mult = next_attack_mult
                        sk.nullified = nullified
                        sk.is_temporary = is_temporary
                        sk._transmission = transmission
                        sk._element_override = element_override
                        sk._mech_energy_reduction = mech_energy_reduction
                        sk._burst_effects = list(burst_effects)
                        sk._morph_temp = morph_temp
                else:
                    for si, sk in enumerate(sprite.skills or []):
                        if si in s.get("skill_mods", {}):
                            sk._modifiers = s["skill_mods"][si].copy()
                        if si in s.get("skill_cd", {}):
                            sk.cooldown = s["skill_cd"][si]
                        if si in s.get("skill_sealed", {}):
                            sk.sealed = s["skill_sealed"][si]
                # 精灵级可变状态回滚（此前遗漏，MCTS 仿真残留会泄漏到真实对局）
                if "mod_scopes" in s:
                    sprite._mod_scopes = s["mod_scopes"].copy()
                if "pending_mods" in s:
                    sprite._pending_modifiers = [copy(m) for m in s["pending_mods"]]
                if "pending_energy_gain" in s:
                    sprite._pending_energy_gain_delta = list(s["pending_energy_gain"])
                if "energy_gain_turn" in s:
                    sprite._energy_gain_delta_turn = s["energy_gain_turn"]
                if "trait_suppressed" in s:
                    sprite._trait_suppressed = s["trait_suppressed"]
                if "trait_direct_effects" in s:
                    saved_direct = s["trait_direct_effects"]
                    sprite._trait_direct_effects = (
                        None if saved_direct is None else [copy(e) for e in saved_direct]
                    )
                if "direct_mod_tracked" in s:
                    saved_tracked = s["direct_mod_tracked"]
                    sprite._direct_mod_tracked = (
                        None if saved_tracked is None
                        else {name: mods.copy() for name, mods in saved_tracked.items()}
                    )
                if "moe_chain" in s:
                    sprite._moe_chain = list(s["moe_chain"])
                    sprite._moe_position = s["moe_position"]
                    sprite._moe_origin = s["moe_origin"]
                    sprite._moe_origin_skills = list(s["moe_origin_skills"])
                # 效果缓存失效：active_effects 已恢复为新列表，缓存必须重建
                if hasattr(sprite, '_invalidate_effects_cache'):
                    sprite._invalidate_effects_cache()
                if hasattr(sprite, '_invalidate_stat_cache'):
                    sprite._invalidate_stat_cache()
        # ── 印记：完整恢复（MCTS 仿真可能新增/移除 MarkEffect 对象） ──
        # 必须**重新拷贝**再装回 live：若把快照里的对象直接装回，仿真期的
        # `stacks += n` / `remove` 会就地写坏快照本身，同一快照被反复 restore 时
        # 层数逐次累加（实测星陨印记 140 → 43140 → … → 2.5e9，触发 C 溢出）。
        self.globals.mark_effects = {
            team: [copy(me) for me in lst] for team, lst in saved["marks"].items()
        }
        # ── 全局状态 ──
        self.turn = saved["turn"]
        self.winner = saved["winner"]
        # 截断 MCTS 仿真期间追加的日志
        if "log_len" in saved:
            del self.log[saved["log_len"]:]
        self.globals.weather = saved["weather"]
        self.globals.weather_turns = saved["weather_turns"]
        # 下面这些容器一律「拷回 live」而不是「把快照装回 live」：引擎对它们是就地
        # 改（计数器 +=、pending/scheduled 增删、VM 的 burst/counter/history 追加）。
        # 直接装快照对象 = 快照被仿真写坏，第二次 restore 起就回不到原局面。
        self.team_counters = {t: dict(c) for t, c in saved["team_counters"].items()}
        self.last_skill_used = dict(saved.get("last_skill_used", {'A': '', 'B': ''}))
        self.pending_effects = {team: [copy(e) for e in lst]
                                for team, lst in saved["pending_effects"].items()}
        self.scheduled_effects = [copy(s) for s in saved["scheduled_effects"]]
        self.pending_escape = saved["pending_escape"]
        self._borrowed_restore = dict(saved["borrowed_restore"])
        self._wish_restore = dict(saved["wish_restore"])
        self._replaced_restore = dict(saved.get("replaced_restore", {}))
        self.player_a.active_index = saved["active_a"]
        self.player_b.active_index = saved["active_b"]
        self.player_a.lives = saved["lives_a"]
        self.player_b.lives = saved["lives_b"]
        self.player_a.item = copy(saved["item_a"]) if saved["item_a"] is not None else None
        self.player_b.item = copy(saved["item_b"]) if saved["item_b"] is not None else None
        if hasattr(self.player_a, 'devotion'):
            self.player_a.devotion = dict(saved["devotion_a"])
        if hasattr(self.player_b, 'devotion'):
            self.player_b.devotion = dict(saved["devotion_b"])
        if "consec_sw_a" in saved:
            self.player_a.consec_voluntary_switches = int(saved["consec_sw_a"])
            self.player_b.consec_voluntary_switches = int(saved["consec_sw_b"])
            self.player_a.last_switched_out_index = int(saved["last_sw_out_a"])
            self.player_b.last_switched_out_index = int(saved["last_sw_out_b"])
        # 上回合系别/能耗（旧快照无该键 → 保持当前值，向后兼容）
        if "last_turn_elements" in saved:
            self._last_turn_elements = {
                t: dict(v) for t, v in saved["last_turn_elements"].items()
            }
        if "last_turn_energy" in saved:
            self._last_turn_energy = dict(saved["last_turn_energy"])
        # ── VM 引擎状态 ──
        vs = saved["vm"]
        self._vm_engine._burst_effects = {
            t: list(v) for t, v in vs["burst_effects"].items()
        }
        self._vm_engine._burst_names = {t: set(v) for t, v in vs["burst_names"].items()}
        self._vm_engine._counter_values = dict(vs["counter_values"])
        self._vm_engine._skill_history = {
            k: list(v) for k, v in vs["skill_history"].items()
        }
        self._vm_engine._skill_tags = {k: dict(v) for k, v in vs["skill_tags"].items()}
        self._vm_engine.registry.restore_state(vs["registry"])
        self._vm_engine.trait_loader._sprite_sources = {
            k: set(v) for k, v in vs["trait_sprite_sources"].items()
        }
        self._vm_engine.trait_loader._direct_mod_sprite_ids = set(
            vs.get("direct_mod_sprite_ids", set())
        )
        self._ctx_team_cache.clear()

