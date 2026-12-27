"""backend/sim/battle.py — 对局引擎

回合 = 开始阶段 → 选择阶段 → 结算阶段 → 结束阶段
"""

from __future__ import annotations

import contextlib
import itertools
import random
from contextlib import suppress
from copy import copy
from typing import TYPE_CHECKING

from backend.common.constants import DEFAULT_LIVES

# 巧变（morph）与机制（mechanisms）——引擎侧通用服务（模块级 import 无环）
from backend.engine import mechanisms, morph
from backend.vm.effect import AbnormalEffect, StatBuffEffect, StateEffect
from backend.vm.ir_skill import ChargeOp, CompiledSkill, WhenBlock, WhenBranch

from .action import Action
from .battle_mechanics import ActionCheck, BattleMechanicsMixin
from .battleskill import BattleSkill
from .globals import GlobalEffects
from .pipeline import TurnPipeline
from .resolver import SkillResolver
from .round_record import ActionRecord, RoundRecord
from .round_record import _action_short as _rr_action_short
from .traits import dispatch_entry, dispatch_leave
from .traits.trait_engine import fire_hook_first

if TYPE_CHECKING:
    from .agent import Agent
    from .player import Player
    from .skill import Skill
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


class _HeadlessActionRecord:
    __slots__ = ("events",)

    def __init__(self) -> None:
        self.events = _NO_EVENTS


class _NoEventList(list):
    __slots__ = ()

    def append(self, item) -> None:
        return None

    def extend(self, iterable) -> None:
        return None

    def __iadd__(self, iterable):
        return self

    def insert(self, index, item) -> None:
        return None


_NO_EVENTS = _NoEventList()


class _HeadlessRoundRecord:
    __slots__ = ("turn", "first_team", "action_a", "action_b")

    def __init__(self, turn: int) -> None:
        self.turn = turn
        self.first_team = ""
        self.action_a = _HeadlessActionRecord()
        self.action_b = _HeadlessActionRecord()


_PER_TURN_KEYS = frozenset({
    "power", "power_mult", "damage_mult", "damage_reduction",
    "energy_cost", "energy_cost_mult", "priority", "combo_set",
})
_SKILL_PER_TURN_KEYS = _PER_TURN_KEYS | {"combo", "combo_mult"}


def _load_permanent_skill_mods_for_sprite(sprite: Sprite) -> None:
    skills = sprite.skills or []
    if not skills:
        return

    skill_mods = [
        (key[6:], value)
        for key, value in sprite._modifiers.items()
        if key.startswith("skill.")
    ]
    if not skill_mods:
        return

    by_name: dict[str, list[BattleSkill]] = {}
    for skill in skills:
        name = getattr(skill.base, "name", "")
        if name:
            by_name.setdefault(name, []).append(skill)
    if not by_name:
        return

    for key, value in skill_mods:
        skill_name, sep, stat = key.rpartition(".")
        if not sep or not skill_name or not stat:
            continue
        for skill in by_name.get(skill_name, ()):
            skill._modifiers[stat] = value


def _sprite_moe_stacks(sprite: Sprite) -> int:
    total = 0
    for effect in getattr(sprite, 'active_effects', ()):
        if getattr(effect, 'name', '') == '萌化':
            total += getattr(effect, 'stacks', 0)
    return total


#: 「能量不足时以生命代替能量」的**精灵级** flag 拼写。唯一名字是 `blood_price`
#: （石头大餐/盛宴/骗局/虚假破产）；旧别名 `life_as_energy` 已删除（同一机制不留两个拼写）。
_HP_ENERGY_FLAGS: tuple[str, ...] = ("blood_price",)


def sprite_hp_energy_price(sprite) -> float:
    """精灵级「生命代替能量」兑换率（HP 比例 / 1 点能量缺口）；没有则 0.0。"""
    mods = getattr(sprite, "_modifiers", None) or {}
    for key in _HP_ENERGY_FLAGS:
        try:
            v = float(mods.get(key, 0) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            return v
    return 0.0


def declared_hp_energy_price(record) -> float:
    """技能**自身**声明的「生命代替能量」比率。

    首次使用 虚假破产 / 骗局 时，精灵级 `_modifiers` 里还没有该 flag（它在技能效果里、
    能量 Gate **之后**才落地），因此 Gate 必须能读到技能自带的声明，否则首次使用
    永远无法用生命支付（「需要先有 flag」的复现）。

    只扫**顶层** `flag_set`（observer 子树是条件性的持久监听，不代表本次支付可替代），
    且只接受数值字面量（数据里的两处用例都是字面量 0.05）。
    """
    if record is None:
        return 0.0
    from backend.vm.ir_skill import FlagSetOp
    from backend.vm.ir_values import Literal
    for op in getattr(record, "effects", ()) or ():
        if not isinstance(op, FlagSetOp) or getattr(op, "flag", "") not in _HP_ENERGY_FLAGS:
            continue
        val = getattr(op, "value", None)
        if not isinstance(val, Literal):
            continue
        try:
            ratio = float(val.value)
        except (TypeError, ValueError):
            continue
        if ratio > 0:
            return ratio
    return 0.0


class Battle(BattleMechanicsMixin):
    """对局引擎。回合调度 + 动作执行。场地变动由 BattleMechanicsMixin 提供。"""

    MAX_TURNS = 150

    # ── 模块级技能 JSON 缓存（跨 Battle 实例共享，消除重复磁盘 I/O） ──
    _global_skill_cache: dict[str, CompiledSkill] = {}

    @staticmethod
    def _set_charge_target(sprite: Sprite, skill: BattleSkill, index: int) -> None:
        sprite._charging = True
        sprite._charged_skill_ref = skill
        sprite._charged_skill_index = index

    @staticmethod
    def _clear_charge_target(sprite: Sprite) -> None:
        sprite._charging = False
        sprite._charged_skill_ref = None
        sprite._charged_skill_index = -1

    @classmethod
    def _cancel_charge(cls, sprite: Sprite) -> None:
        """取消蓄力：**属性与状态效果一起清**。

        `_charging`（属性）与 `StateEffect("charging")`（快照 `is_charging` 的来源）
        是同一件事的两种表示——只清属性会让替补席/返场精灵的 `is_charging` 类数据
        条件继续为真（实测：换宠离场只清属性，状态效果留在身上）。
        """
        cls._clear_charge_target(sprite)
        sprite.remove_effect("charging", "state")

    def skill_energy_cost(
        self,
        team: str,
        user: Sprite,
        skill: BattleSkill,
        skill_index: int | None = None,
    ) -> int:
        """Return the actual payable energy cost without mutating battle state."""
        cost = skill.energy_cost

        ec_mod = user._modifiers.get("energy_cost", 0)
        if ec_mod:
            cost += round(ec_mod)

        ec_mult = user._modifiers.get("energy_cost_mult", 0)
        if ec_mult:
            cost = round(cost * (1.0 + ec_mult))

        if skill_index is not None:
            skills = user.skills
            n_skills = len(skills)
            if (skill_index > 0 and skills[skill_index - 1].name == '轴承支撑') or (
                skill_index + 1 < n_skills and skills[skill_index + 1].name == '轴承支撑'
            ):
                cost -= 1

        if hasattr(skill.base, 'element') and skill.base.element and self.globals.weather:
            cost = round(cost * self.globals.weather_energy_mod(skill.base.element))

        eff_skill = skill.replaced_by or skill.base
        cost -= self.globals.mark_energy_mod(team, eff_skill)
        # 巧变产物：能耗-1（wiki: 使用后会变为指定范围内的随机技能，且能耗-1）
        if getattr(skill, '_morph_temp', False):
            cost -= 1
        elif skill.replaced_by is not None:
            # 变身产物的声明级能耗修正（复写「该技能能耗-2」，见 IR_GUIDE「变身」）
            cost += morph.henshin_cost_delta(skill)
        return max(0, cost)

    def can_pay_skill_energy_cost(
        self,
        team: str,
        user: Sprite,
        skill: BattleSkill,
        skill_index: int | None = None,
    ) -> tuple[bool, int, int]:
        """Return (can_pay, energy_cost, hp_cost) without mutating battle state."""
        cost = self.skill_energy_cost(team, user, skill, skill_index)
        if cost <= 0 or user.energy >= cost:
            return True, cost, 0

        blood_price = self.hp_energy_price(user, skill)
        if blood_price <= 0:
            return False, cost, 0

        deficit = cost - user.energy
        hp_cost = round(user.max_hp * blood_price * deficit)
        return user.current_hp > hp_cost, cost, hp_cost

    def hp_energy_price(self, user: Sprite, skill=None, record=None) -> float:
        """「能量不足时以生命代替」的兑换率（消耗的 **HP 比例** / 1 点能量缺口）。

        两个来源，后者是 gap：技能**自带**声明（首次使用时精灵级还没写入）——
        - 精灵级 flag：`blood_price`（石头大餐/盛宴/骗局/虚假破产），
          由 `flag_set` 落到 `sprite._modifiers`；
        - 技能自带声明：扫本次技能的 flag_set（见 `declared_hp_energy_price`）。
        """
        price = sprite_hp_energy_price(user)
        if price > 0:
            return price
        if record is None and skill is not None:
            try:
                record = self._get_skill_record(getattr(skill, "name", ""))
            except Exception:
                record = None
        return declared_hp_energy_price(record)

    @staticmethod
    def _charged_skill_index(sprite: Sprite) -> int:
        skill_ref = getattr(sprite, '_charged_skill_ref', None)
        if skill_ref is not None:
            for i, skill in enumerate(sprite.skills or []):
                if skill is skill_ref:
                    sprite._charged_skill_index = i
                    return i
            sprite._charged_skill_index = -1
            return -1
        idx = getattr(sprite, '_charged_skill_index', -1)
        if 0 <= idx < len(sprite.skills or []):
            sprite._charged_skill_ref = sprite.skills[idx]
            return idx
        return -1

    @classmethod
    def _charged_skill(cls, sprite: Sprite) -> tuple[int, BattleSkill | None]:
        idx = cls._charged_skill_index(sprite)
        if idx < 0:
            return -1, None
        skill = sprite.skills[idx]
        if skill.sealed or skill.replaced_by is not None or skill.is_temporary:
            return idx, None
        return idx, skill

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

    def __init__(
        self, player_a: Player, player_b: Player,
        weather: str = '', verbose: bool = True,
        initialize_entries: bool = True,
        night: bool = False,
    ):
        self.player_a = player_a
        self.player_b = player_b
        self.globals = GlobalEffects()
        if weather:
            self.globals.set_weather(weather)
        # 王国入夜（安眠 等）：默认 False（确定性）；在线服务由 API 传入
        # kingdom_is_night() 按真实时间判定，测试/回放显式传值
        self.globals.night = bool(night)
        self.turn: int = 0
        self.log: list[RoundRecord] = []
        self.winner: str | None = None
        # 估伤（calc_damage）需要 battle 才能取「技能自身的同回合修正」：
        # 读引擎的 IR 记录 + 用 `_make_ctx` 求值同一批 delta（魔能爆等）
        self._resolver = SkillResolver(self)
        self._agent_a: Agent | None = None
        self._agent_b: Agent | None = None
        self.verbose = verbose
        self._borrowed_restore: dict[tuple[str, int], Skill] = {}
        self._wish_restore: dict[tuple[str, int], BattleSkill] = {}   # 愿力一回合后还原
        # replace_skill（透镜实验「被应对的技能变为透射」）：回合末清 replaced_by 的槽位登记
        self._replaced_restore: dict[tuple[str, int], bool] = {}
        # VM engine + skill cache
        from backend.engine.battle import BattleVMEngine
        from backend.engine.snapshot import build_ctx as _build_ctx
        from backend.vm.compiler.skill_compiler import SkillCompiler
        self._vm_engine = BattleVMEngine()
        self._build_ctx = _build_ctx  # stored for use in execute_turn etc.
        self._skill_compiler = SkillCompiler()
        self._skill_cache: dict[str, CompiledSkill] = {}
        self._charge_skill_cache: dict[str, bool] = {}
        #: 各队最近一次行动执行的合法性判定（`ActionCheck`）——回合末盖章进
        #: ActionRecord（status/code/turn_consumed），不改回合推进逻辑
        self._last_action_check_by_team: dict[str, ActionCheck] = {}
        #: 各队本轮被拒的非法动作（`_select_action` 记账，写进 ActionRecord.rejected）
        self._rejected_actions: dict[str, list[str]] = {}
        self.team_counters: dict[str, dict[str, int]] = {'A': {}, 'B': {}}  # pre-entry accumulators
        self.last_skill_used: dict[str, str] = {'A': '', 'B': ''}  # 队伍最近使用过的技能名（翻垃圾桶）
        self.pending_effects: dict[str, list] = {'A': [], 'B': []}  # leave-buff → next entry
        self.scheduled_effects: list[dict] = []  # 延时效果队列 [{turn, phase, effects, ...}]
        self.pending_escape: dict | None = None  # {team, inherit, urgent} 等待脱离处理
        self.species_db = None  # 由 SimFactory 注入，供形态变换查询
        self.skill_loader = None  # 由 SimFactory 注入，供形态变换加载技能
        self._snapshots: dict[int, dict] = {}
        # ── 回合内 Ctx 构建缓存 ──
        # 每个回合 team 级聚合值（fainted 计数、队伍元素、萌化层数）稳定不变，
        # 缓存它们避免 _make_ctx 每次调用都遍历 12 只精灵。
        self._ctx_team_cache: dict[str, dict] = {}

        # ── 本回合双方使用的技能信息（合拍 等：回合末比对系别/类型/能耗）──
        self._turn_skills: dict[str, dict] = {}

        # ── 上回合系别/能耗寄存器（data/IR_GUIDE.md §五）──
        # `_turn_*` 是本回合累计（每次技能结算后 +1/+cost），`_last_turn_*` 是回合末
        # 覆盖写下的上一回合快照，两者都由 _write_turn_match_counters 在同一时机更新。
        # 注意：与累计的 `element:<系别>` 不同，这里**绝不累加**——上一回合没用过就是 0。
        self._turn_elements: dict[str, dict[str, int]] = {'A': {}, 'B': {}}
        self._turn_energy: dict[str, int] = {'A': 0, 'B': 0}
        self._last_turn_elements: dict[str, dict[str, int]] = {'A': {}, 'B': {}}
        self._last_turn_energy: dict[str, int] = {'A': 0, 'B': 0}

        # ── 回合 0: 首发精灵 entry 特性 ──
        from backend.sim.traits import dispatch_entry
        for team, player in (('A', player_a), ('B', player_b)):
            try:
                sprite = player.active
            except (IndexError, AttributeError):
                continue
            if sprite is None:
                continue
            if not initialize_entries:
                with contextlib.suppress(Exception):
                    self._vm_engine.trait_loader.load_for_sprite(
                        sprite,
                        apply_state=False,
                    )
                continue
            dispatch_entry(sprite, self, team)
            opp_team = 'B' if team == 'A' else 'A'
            opp = None
            with contextlib.suppress(IndexError, AttributeError):
                opp = self.get_player(opp_team).active
            ctx_entry = self._make_ctx(
                sprite, opp, None, None, self.globals,
                team=team, turn=self.turn,
            )
            self._vm_engine.fire_trigger(
                "post_entry", ctx_entry, sprite, opp, self.globals,
                team=team, battle=self,
            )

        # ── 技能自带的「巧变：X」元数据（qiaobian）登记 ──
        for team in ('A', 'B'):
            for sprite in self.get_player(team).team:
                morph.register_skill_morphs(sprite)

    def lookup_species(self, name: str, appearance: str = ''):
        """形态变换时查询目标物种（appearance 为外观名，''=默认外观）。"""
        if self.species_db is None:
            return None
        return self.species_db.get(name, appearance)

    def lookup_species_by_number(self, number: str, appearance: str = ''):
        """按精灵编号查找基础阶段形态（萌化退化用）。"""
        if self.species_db is None:
            return None
        return self.species_db.lookup_by_number(number, appearance)

    def build_skills(self, skill_names: list[str]) -> list:
        """形态变换时构建技能列表。由 SimFactory 注入后可用。"""
        if self.skill_loader is None:
            return []
        return self.skill_loader(skill_names)

    @property
    def is_finished(self) -> bool:
        return self.winner is not None or self.turn >= self.MAX_TURNS

    def get_player(self, team: str) -> Player:
        return self.player_a if team == 'A' else self.player_b

    def get_opponent(self, team: str) -> Player:
        return self.player_b if team == 'A' else self.player_a

    def inc_team_counter(self, team: str, key: str, amount: int = 1) -> None:
        """增量队伍级事件计数器（供 pre-entry accumulator 特性使用）。"""
        d = self.team_counters[team]
        d[key] = d.get(key, 0) + amount

    def get_team_counter(self, team: str, key: str) -> int:
        """读取队伍级事件计数器。"""
        return self.team_counters.get(team, {}).get(key, 0)

    def _invalidate_ctx_team_cache(self) -> None:
        """Clear cached team aggregates after active/species/fainted state changes."""
        self._ctx_team_cache.clear()

    def _build_ctx_team_cache(self) -> None:
        player_a = self.player_a
        player_b = self.player_b

        fainted_a = 0
        elements_a: set[str] = set()
        moe_a = 0
        for sprite in player_a.team:
            if sprite.is_fainted:
                fainted_a += 1
                continue
            elements_a.update(sprite.species.elements)
            moe_a += _sprite_moe_stacks(sprite)

        fainted_b = 0
        elements_b: set[str] = set()
        moe_b = 0
        for sprite in player_b.team:
            if sprite.is_fainted:
                fainted_b += 1
                continue
            elements_b.update(sprite.species.elements)
            moe_b += _sprite_moe_stacks(sprite)

        frozen_elements_a = frozenset(elements_a)
        frozen_elements_b = frozenset(elements_b)

        # 队伍携带技能计数 {技能名: 携带该技能的精灵数}（虫鸣「队伍中的精灵每携带
        # 1个虫鸣，本次技能连击数+1」）。「携带」按技能表字面统计，与是否力竭无关。
        skill_count_a: dict[str, int] = {}
        for sprite in player_a.team:
            for bs in getattr(sprite, 'skills', ()) or ():
                skill_count_a[bs.name] = skill_count_a.get(bs.name, 0) + 1
        skill_count_b: dict[str, int] = {}
        for sprite in player_b.team:
            for bs in getattr(sprite, 'skills', ()) or ():
                skill_count_b[bs.name] = skill_count_b.get(bs.name, 0) + 1

        self._ctx_team_cache["A"] = {
            "fainted_own": fainted_a,
            "fainted_opp": fainted_b,
            "team_elements_own": frozen_elements_a,
            "team_elements_opp": frozen_elements_b,
            "moe_stacks_own": moe_a,
            "skill_count_own": skill_count_a,
        }
        self._ctx_team_cache["B"] = {
            "fainted_own": fainted_b,
            "fainted_opp": fainted_a,
            "team_elements_own": frozen_elements_b,
            "team_elements_opp": frozen_elements_a,
            "moe_stacks_own": moe_b,
            "skill_count_own": skill_count_b,
        }

    def _ctx_team_kwargs(self, team: str, self_sprite) -> dict:
        if team == 'A':
            opp_team = 'B'
            own_player = self.player_a
            opp_player = self.player_b
        else:
            opp_team = 'A'
            own_player = self.player_b
            opp_player = self.player_a

        if team not in self._ctx_team_cache:
            self._build_ctx_team_cache()
        cached = self._ctx_team_cache[team]

        self_moe_stacks = 0
        if cached["moe_stacks_own"] and self_sprite is not None and not self_sprite.is_fainted:
            self_moe_stacks = _sprite_moe_stacks(self_sprite)
        moe_team_stacks = max(0, cached["moe_stacks_own"] - self_moe_stacks)

        is_headless = getattr(self, '_mcts_sim', False)
        if is_headless:
            team_counters_own = self.team_counters.get(team, {})
            team_counters_opp = self.team_counters.get(opp_team, {})
            devotion_own = getattr(own_player, 'devotion', {})
            devotion_opp = getattr(opp_player, 'devotion', {})
        else:
            team_counters_own = dict(self.team_counters.get(team, {}))
            team_counters_opp = dict(self.team_counters.get(opp_team, {}))
            devotion_own = dict(getattr(own_player, 'devotion', {}))
            devotion_opp = dict(getattr(opp_player, 'devotion', {}))

        # 全场异常层数（对齐 rust snapshot.rs:299-305：仅合计双方【在场】精灵）
        abnormal_battle: dict[str, int] = {}
        for sp in (self_sprite, opp_player.active):
            if sp is None:
                continue
            if hasattr(sp, '_cached_abnormals'):
                if getattr(sp, '_effects_dirty', False):
                    sp._rebuild_effects_cache()
                for aname, stacks in sp._cached_abnormals.items():
                    if stacks:
                        abnormal_battle[aname] = abnormal_battle.get(aname, 0) + stacks
            else:
                for e in sp.active_effects:
                    if isinstance(e, AbnormalEffect) and e.stacks:
                        abnormal_battle[e.name] = abnormal_battle.get(e.name, 0) + e.stacks

        # 上回合系别/能耗寄存器（覆盖写快照；见 data/IR_GUIDE.md §1.2）。
        # own/opp 按视角换算，both 是双方合计（不是「各有」）。
        raw_el_own = self._last_turn_elements.get(team)
        raw_el_opp = self._last_turn_elements.get(opp_team)
        if is_headless:
            last_el_own = raw_el_own if raw_el_own else {}
            last_el_opp = raw_el_opp if raw_el_opp else {}
            if not last_el_opp:
                last_el_both = last_el_own
            elif not last_el_own:
                last_el_both = last_el_opp
            else:
                last_el_both = dict(last_el_own)
                for element, count in last_el_opp.items():
                    last_el_both[element] = last_el_both.get(element, 0) + count
        else:
            last_el_own = dict(raw_el_own) if raw_el_own else {}
            last_el_opp = dict(raw_el_opp) if raw_el_opp else {}
            last_el_both = dict(last_el_own)
            for element, count in last_el_opp.items():
                last_el_both[element] = last_el_both.get(element, 0) + count
        last_en_own = max(0, int(self._last_turn_energy.get(team, 0) or 0))
        last_en_opp = max(0, int(self._last_turn_energy.get(opp_team, 0) or 0))

        # 精灵级「使用过的不同系别数」（`elements_used_count_self`）。
        # 来源是该精灵的 `used_elem:<系别>` 计数（首次使用某系别技能时 +1），
        # 随精灵换人保留；此前该寄存器没有任何写入点 → 恒 0。
        elements_used_count_self = 0
        if self_sprite is not None:
            counters = getattr(self_sprite, 'counters', None)
            if counters:
                for k, v in counters.items():
                    if v and k and k[0] == 'u' and k.startswith('used_elem:'):
                        elements_used_count_self += 1

        return {
            "team_counters_own": team_counters_own,
            "team_counters_opp": team_counters_opp,
            "devotion_own": devotion_own,
            "devotion_opp": devotion_opp,
            "fainted_own": cached["fainted_own"],
            "fainted_opp": cached["fainted_opp"],
            "lives_own": getattr(own_player, 'lives', DEFAULT_LIVES),
            "lives_opp": getattr(opp_player, 'lives', DEFAULT_LIVES),
            "team_elements_own": cached["team_elements_own"],
            "team_elements_opp": cached["team_elements_opp"],
            "moe_team_stacks": moe_team_stacks,
            "abnormal_stacks_battle": abnormal_battle,
            "skill_count_own": cached["skill_count_own"],
            "last_turn_element_own": last_el_own,
            "last_turn_element_opp": last_el_opp,
            "last_turn_element_both": last_el_both,
            "last_turn_energy_sum_own": last_en_own,
            "last_turn_energy_sum_opp": last_en_opp,
            "last_turn_energy_sum_both": last_en_own + last_en_opp,
            "elements_used_count_self": elements_used_count_self,
        }

    def _make_ctx(self, self_sprite, opp_sprite, self_skill=None, opp_skill=None,
                  globals_=None, *, team: str = "A", **kwargs):
        """Build a Ctx with team_counters, devotion, fainted pre-filled from battle state.

        Per-turn caching: team-level aggregates (fainted count, team elements, moe stacks)
        are stable within a turn and computed once per team. This avoids iterating all
        12 sprites on every _make_ctx call (~4-6 times per skill execution).
        """
        if globals_ is None:
            globals_ = self.globals
        team_kwargs = self._ctx_team_kwargs(team, self_sprite)
        return self._build_ctx(
            self_sprite, opp_sprite, self_skill, opp_skill, globals_,
            team=team,
            **team_kwargs,
            **kwargs,
        )

    def _get_agent(self, team: str) -> Agent:
        return self._agent_a if team == 'A' else self._agent_b  # type: ignore

    # ═══════════════════════════════════════════════════════════════
    # 回合主入口
    # ═══════════════════════════════════════════════════════════════

    def execute_turn(
        self,
        agent_a: Agent,
        agent_b: Agent,
        *,
        fixed_action_a: Action | None = None,
        fixed_action_b: Action | None = None,
    ) -> RoundRecord:
        record_events = not getattr(self, '_mcts_sim', False)
        return self._execute_turn_core(
            agent_a,
            agent_b,
            fixed_action_a=fixed_action_a,
            fixed_action_b=fixed_action_b,
            record_events=record_events,
        )

    def execute_turn_headless(
        self,
        agent_a: Agent,
        agent_b: Agent,
        *,
        fixed_action_a: Action | None = None,
        fixed_action_b: Action | None = None,
    ) -> None:
        """Execute one turn for simulation without snapshots, logs, or full records."""
        prev_mcts_sim = getattr(self, '_mcts_sim', False)
        self._mcts_sim = True
        try:
            self._execute_turn_core(
                agent_a,
                agent_b,
                fixed_action_a=fixed_action_a,
                fixed_action_b=fixed_action_b,
                record_events=False,
            )
        finally:
            self._mcts_sim = prev_mcts_sim

    def _execute_turn_core(
        self,
        agent_a: Agent,
        agent_b: Agent,
        *,
        fixed_action_a: Action | None = None,
        fixed_action_b: Action | None = None,
        record_events: bool,
    ) -> RoundRecord:
        self.turn += 1
        if record_events:
            self.save_snapshot()  # key = turn number AFTER increment, matches frontend
        self._agent_a = agent_a
        self._agent_b = agent_b
        # 新回合一并清空 Ctx 缓存（key 含 turn 号自动失效，但清掉优化内存）
        self._ctx_team_cache.clear()

        # 每回合开始时，清空双方精灵的"每回合临时" VM modifier
        # （power_mult/damage_mult 等由 VM 每回合重新注入）
        # combo/combo_mult 等跨回合持久键不清空 sprite 级别（特性加成需保留），
        # 但技能级 _modifiers 的 combo/priority 每次使用由 effects 重新产生，必须清空。
        for team in (self.player_a.team, self.player_b.team):
            for sprite in team:
                sprite.interrupted = False
                mods = sprite._modifiers
                if mods:
                    for key in _PER_TURN_KEYS:
                        mods.pop(key, None)
                for skill in (sprite.skills or ()):
                    smods = skill._modifiers
                    if smods:
                        for key in _SKILL_PER_TURN_KEYS:
                            smods.pop(key, None)
        # Re-apply trait direct modifiers cleared by _PER_TURN_KEYS
        mark_mod_a = self.globals.mark_energy_mod("A")
        mark_mod_b = self.globals.mark_energy_mod("B")
        mark_mods: dict[int, int] | None = None
        if mark_mod_a or mark_mod_b:
            mark_mods = {}
            if mark_mod_a:
                for s in self.player_a.team:
                    mark_mods[id(s)] = mark_mod_a
            if mark_mod_b:
                for s in self.player_b.team:
                    mark_mods[id(s)] = mark_mod_b
        self._vm_engine.trait_loader.reapply_all_direct_mods(
            itertools.chain(self.player_a.team, self.player_b.team), mark_mods)
        # Restore permanent skill-scoped modifiers (observer-triggered
        # power_mod with scope=permanent, e.g. 洄游 energy_cost -1).
        for team in (self.player_a.team, self.player_b.team):
            for sprite in team:
                _load_permanent_skill_mods_for_sprite(sprite)

        s_a = self.player_a.active
        s_b = self.player_b.active

        if record_events:
            rec = RoundRecord(
                turn=self.turn,
                weather=self.globals.weather,
                sprite_a=s_a.name,
                sprite_b=s_b.name,
            )
        else:
            rec = _HeadlessRoundRecord(self.turn)

        # 1. 回合开始阶段（已内含 >>>PHASE:TURN_START 标记）
        ts_events = self._phase_turn_start()
        if record_events:
            rec.turn_start_events += ts_events

        # 2. 行动选择阶段（道具不互见）
        if fixed_action_a is None:
            action_a, item_a = self._select_action(agent_a, 'A')
        else:
            action_a, item_a = fixed_action_a, ''
        if fixed_action_b is None:
            action_b, item_b = self._select_action(agent_b, 'B')
        else:
            action_b, item_b = fixed_action_b, ''

        # 构建 ActionRecord
        if record_events:
            rec.action_a = self._build_action_record('A', action_a, item_a)
            rec.action_b = self._build_action_record('B', action_b, item_b)

        # 3. 行动结算阶段
        prev_active_a = self.player_a.active_index
        prev_active_b = self.player_b.active_index
        prev_lives_a = self.player_a.lives
        prev_lives_b = self.player_b.lives
        self._phase_resolve(action_a, action_b, rec)
        resolved_active_a = self.player_a.active_index
        resolved_active_b = self.player_b.active_index

        # 3.5 盖章：把引擎的合法性判定写进 ActionRecord（status/code/turn_consumed），
        # 以及本轮被拒的非法动作（`_select_action` 的记账）。
        if record_events:
            for _ar in (rec.action_a, rec.action_b):
                if _ar is None:
                    continue
                _chk = self._last_action_check_by_team.get(_ar.team)
                if _chk is not None:
                    _ar.status, _ar.code = _chk.status, _chk.code
                    _ar.turn_consumed = _chk.turn_consumed
                _ar.rejected = list(self._rejected_actions.get(_ar.team, ()))
        self._rejected_actions = {}

        # 4. 回合结束阶段（已内含 >>>PHASE:TURN_END 标记）
        te_events = self._phase_turn_end()
        if record_events:
            rec.turn_end_events = te_events

        # 4.5 更新双方公开因果切换历史（置于回合结束阶段之后：
        # 仅统计成功执行且本回合未掉命补位的主动换宠；若回合末被机制弹回原宠，
        # 保留连续换宠计数但禁止 last_switched_out_index 自指当前在场宠）。
        for _pl, _act, _prev_idx, _res_idx, _prev_lives in (
            (self.player_a, action_a, prev_active_a, resolved_active_a, prev_lives_a),
            (self.player_b, action_b, prev_active_b, resolved_active_b, prev_lives_b),
        ):
            if (
                _act.kind == 'switch'
                and _act.switch_index is not None
                and _act.switch_index != _prev_idx
                and _res_idx != _prev_idx
                and _pl.lives == _prev_lives
            ):
                _pl.consec_voluntary_switches += 1
                _pl.last_switched_out_index = _prev_idx if _pl.active_index != _prev_idx else -1
            else:
                _pl.consec_voluntary_switches = 0
                _pl.last_switched_out_index = -1

        if not record_events:
            return rec

        # ── 组装 frontend events ──
        a_short = _rr_action_short(rec.action_a)
        b_short = _rr_action_short(rec.action_b)
        header = f'[回合{self.turn}] {s_a.name}：{a_short} | {s_b.name}：{b_short}'
        rec._header = header

        self.log.append(rec)
        return rec

    # ═══════════════════════════════════════════════════════════════
    # 回溯 (Snapshot / Restore)
    # ═══════════════════════════════════════════════════════════════

    def save_snapshot(self) -> None:
        """保存当前回合的快照（用于回溯）。

        MCTS 仿真期间跳过 — 仿真不需要回溯功能，
        且 battle_to_dict 序列化开销占 MCTS 总耗时 ~17%。

        快照不含历史日志（内嵌日志会使每回合序列化退化为 O(T²)）：
        只记录 log_len，恢复时按其对当前对局日志截断。旧格式快照
        （含 "log" 键）仍可恢复，保持向后兼容。
        """
        if getattr(self, '_mcts_sim', False):
            return
        from backend.engine.serializer import battle_to_dict
        snap = battle_to_dict(self, include_log=False)
        snap['_log_len'] = len(self.log)
        self._snapshots[self.turn] = snap

    def restore_snapshot(self, turn: int) -> None:
        """恢复到指定回合开始前的状态。"""
        if turn not in self._snapshots:
            raise ValueError(
                f"快照不存在: 回合{turn}。"
                f"可用回合: {sorted(self._snapshots.keys())}"
            )
        from backend.engine.serializer import battle_from_dict

        snapshot = self._snapshots[turn]
        # Save snapshots before __dict__ update overwrites them
        old_snapshots = self._snapshots
        log_len = snapshot.get('_log_len')
        if log_len is None:
            # 旧格式：日志内嵌在快照里，直接由 battle_from_dict 重建
            restored = battle_from_dict(
                snapshot, self.species_db, self.skill_loader,
            )
            self.__dict__.update(restored.__dict__)
        else:
            # 新格式：按 log_len 截断当前对局日志（对局内日志只追加，
            # 快照保存在回合开始前，前 log_len 条即当时的完整历史）
            preserved_log = self.log[:log_len]
            restored = battle_from_dict(
                snapshot, self.species_db, self.skill_loader,
            )
            self.__dict__.update(restored.__dict__)
            self.log = preserved_log
        self._snapshots = {
            t: s for t, s in old_snapshots.items() if t <= turn
        }

    def clear_snapshots(self) -> None:
        """清除所有快照释放内存。"""
        self._snapshots.clear()

    @property
    def snapshots(self) -> dict[int, dict]:
        """返回所有快照（只读视图）。"""
        return dict(self._snapshots)

    # ═══════════════════════════════════════════════════════════════
    # Phase 1: 回合开始
    # ═══════════════════════════════════════════════════════════════

    def _phase_turn_start(self) -> list[str]:
        """回合开始效果（委托给 TurnPipeline）。"""
        mcts_sim = getattr(self, '_mcts_sim', False)
        events: list[str] = _NO_EVENTS if mcts_sim else []

        # 「下回合回复能量-N」（入梦）武装：待生效的延迟修正从**本回合开始**生效，
        # 覆盖本回合所有 gain_energy 路径；回合末由 clear_turn_energy_gain 归零。
        # 遍历两队全部精灵（含场下）：修正挂在精灵上，换人/返场后仍随精灵生效。
        for team in ('A', 'B'):
            for sprite in self.get_player(team).team:
                armed = sprite.arm_pending_energy_gain()
                if armed and not mcts_sim:
                    events.append(f'{sprite.name} 本回合回复能量{armed:+d}')

        events += TurnPipeline.execute_turn_start(self)
        # 变身（技能顶层 `morph` 字段）：每回合开始时把场上精灵的变身槽重掷成池中随机技能。
        # 与巧变（qiaobian，使用后变化）不同：这里不写 `_morph_temp`，产物不会被用掉后还原。
        # 见 data/IR_GUIDE.md「变身」小节。
        for team in ('A', 'B'):
            active = self.get_player(team).active
            if active is None:
                continue
            text = morph.apply_henshin(self, team, active)
            if text and not mcts_sim:
                events.append(text)
        # reset:"turn" 观察者命中计数清零（王子的诺言 等每回合限次）
        self._vm_engine.registry.reset_turn_counters()
        # 引擎机制：按声明重算 aura（和弦共振/守护之心/先知 等），幂等
        mechanisms.refresh(self)
        return events

    # ═══════════════════════════════════════════════════════════════
    # Phase 2: 行动选择（含私有道具循环）
    # ═══════════════════════════════════════════════════════════════

    def _select_action(self, agent: Agent, team: str) -> tuple[Action, str]:
        """选招循环：**道具不消耗回合**（结算道具后重新选）+ **非法动作不推进回合**
        （拒绝后重新选，被拒的尝试记进 `self._rejected_actions[team]` 以便回看）。

        非法动作按 `Battle.action_legality`（唯一判据）判定——与动作掩码同源，
        AI 的正常路径不会走到这里；走到这里说明 agent 的候选过滤漏了，或者状态
        在它决策之后变了。达到上限则用掩码兜底（顺序第一个合法动作，最后退聚能）。
        """
        item_used = ''
        rejected: list[str] = self._rejected_actions.setdefault(team, [])
        fallback: Action | None = None
        for attempt in range(8):  # 安全上限：防止无限循环卡死
            action = agent.choose_action(self)
            if action.kind == 'item':
                item_used = self._resolve_item(team, action.variant)
                continue
            check = self.action_legality(team, action)
            # `state_skip`（眩晕：「合法但被状态吃掉」）**不算拒收**——
            # 动作本身合法，交给引擎按规则消耗回合（不重复征询 agent）
            if check.ok or check.status == "state_skip":
                return action, item_used
            desc = (action.kind
                    + (f":{action.skill_index}" if action.kind == 'skill' else "")
                    + f"[{check.code}]")
            rejected.append(desc)
            if attempt == 7:
                break
        fallback = self._first_legal_action(team)
        rejected.append(f"→兜底 {fallback.kind}")
        return fallback, item_used

    def _first_legal_action(self, team: str) -> Action:
        """掩码兜底：按动作索引顺序取第一个合法动作（都没有则聚能）。"""
        with suppress(Exception):
            from backend.ai.search.mcts_actions import action_index_to_action, get_valid_actions
            player = self.get_player(team)
            valid, _mask = get_valid_actions(player, self)
            for idx in valid:
                act = action_index_to_action(player, idx)
                if act is not None and self.action_legality(team, act).ok:
                    return act

        return Action(kind='gather')

    # ═══════════════════════════════════════════════════════════════
    # Phase 3: 行动结算（优先级排序）
    # ═══════════════════════════════════════════════════════════════

    def _phase_resolve(self, action_a: Action, action_b: Action, record: RoundRecord) -> list[str]:
        """执行结算，直接填充 record.action_a / action_b / faint_check_events。"""
        a_kind = action_a.kind
        b_kind = action_b.kind

        # 双方换宠 → 随机先后；两边的迅捷都要触发（1005）
        if a_kind == 'switch' and b_kind == 'switch':
            if random.random() < 0.5:
                record.action_a.events = self._resolve_switch('A', action_a)
                if not self.is_finished:
                    record.action_b.events = self._resolve_switch('B', action_b)
            else:
                record.action_b.events = self._resolve_switch('B', action_b)
                if not self.is_finished:
                    record.action_a.events = self._resolve_switch('A', action_a)
            if not self.is_finished:
                self._resolve_swift_both(record)
            return []

        # 单方换宠 + 单方技能/聚能 → 先换宠，后技能（含迅捷自动出招）
        if a_kind == 'switch':
            record.action_a.events = self._resolve_switch('A', action_a)
            record.first_team = 'A'
            if not self.is_finished and not self.player_b.active.is_fainted:
                self._resolve_after_switch('A', 'B', action_b, record)
            return []

        if b_kind == 'switch':
            record.action_b.events = self._resolve_switch('B', action_b)
            record.first_team = 'B'
            if not self.is_finished and not self.player_a.active.is_fainted:
                self._resolve_after_switch('B', 'A', action_a, record)
            return []

        # 双方技能/聚能 → 优先级判定
        return self._resolve_both_skills(action_a, action_b, record)

    # ── 双方技能/聚能 ──

    def _resolve_both_skills(self, action_a: Action, action_b: Action, record: RoundRecord) -> list[str]:
        """执行双方技能，直接填充 record.action_a / action_b / faint_check_events。"""
        ar_a = record.action_a
        ar_b = record.action_b
        s_a = self.player_a.active
        s_b = self.player_b.active

        skill_a = self._get_skill('A', action_a)
        skill_b = self._get_skill('B', action_b)

        # 登记双方本回合要用的技能名：技能执行前就要能回答「对手当前技能是谁」
        # （flag_set flag:"cooldown" target:"skill_opp_current" 在对手行动前触发）
        self._turn_skills.setdefault('A', {})['name'] = skill_a.name if skill_a else ''
        self._turn_skills.setdefault('B', {})['name'] = skill_b.name if skill_b else ''

        # 应对判定（双向检查，冷却中的技能视为未使用，不能应对）
        counter_a = False
        counter_b = False
        if skill_a and skill_b:
            if skill_a.cooldown <= 0:
                counter_a = SkillResolver.resolve_counter(skill_b, skill_a)
            if skill_b.cooldown <= 0:
                counter_b = SkillResolver.resolve_counter(skill_a, skill_b)
        countered = counter_a or counter_b

        # countered_skill:  被我方反击的对方技能（用于 reflect_damage / interrupt）
        # countering_skill: 反击了我方的对方技能（用于 damage_reduction 注入）
        countered_skill_a = skill_b if counter_a else None
        countered_skill_b = skill_a if counter_b else None
        countering_skill_a = skill_b if counter_b else None
        countering_skill_b = skill_a if counter_a else None

        if countered:
            # 应对成功 → **应对方先手**（原文：本次行动必定先手）。
            # 双方同时应对成功时原文未规定，退回先手度/速度比较。
            if counter_a and not counter_b:
                first_team = 'A'
            elif counter_b and not counter_a:
                first_team = 'B'
            else:
                first_team = self._decide_first_team(action_a, action_b, skill_a, skill_b, s_a, s_b)
            second_team = 'B' if first_team == 'A' else 'A'
            record.first_team = first_team
            # 行动顺序确定 → fire pre_resolve（先后手条件效果按各自视角生效）
            self._fire_pre_resolve(first_team, second_team, skill_a, skill_b)

            first_ar = ar_a if first_team == 'A' else ar_b
            second_ar = ar_a if second_team == 'A' else ar_b
            first_is_countered = counter_b if first_team == 'A' else counter_a
            second_is_countered = counter_a if first_team == 'A' else counter_b
            first_countered_skill = countered_skill_a if first_team == 'A' else countered_skill_b
            second_countered_skill = countered_skill_b if first_team == 'A' else countered_skill_a
            first_countering_skill = countering_skill_a if first_team == 'A' else countering_skill_b
            second_countering_skill = countering_skill_b if first_team == 'A' else countering_skill_a

            # 先手（= 应对成功方）执行。应对方的应对效果由它自己的这一手落地
            # （counter_succeeded 分支 + 无条件效果），因此不再有「注入应对方效果」
            # 那一步——那一步会把编译期注入的隐式 HitOp 也执行一次，导致
            # 一次应对打出两份伤害。
            first_ar.events = self._execute_single_action(
                first_team, action_a if first_team == 'A' else action_b,
                is_countered=first_is_countered,
                countered_skill=first_countered_skill,
                countering_skill=first_countering_skill, is_first=True,
            )
            self._check_faint_interrupt(first_team, first_ar.events)
            self._check_faint_interrupt(second_team, first_ar.events)
            if not self.is_finished:
                second_sprite_now = self.get_player(second_team).active
                second_sprite_before = s_b if second_team == 'B' else s_a
                if not second_sprite_now.is_fainted and second_sprite_now is second_sprite_before:
                    second_ar.events = self._execute_single_action(
                        second_team, action_b if second_team == 'B' else action_a,
                        is_countered=second_is_countered,
                        countered_skill=second_countered_skill,
                        countering_skill=second_countering_skill, is_first=False,
                    )
                    self._check_faint_interrupt(second_team, second_ar.events)
            # trait: counter success hooks → 附加到对应 action
            if counter_a:
                self.inc_team_counter('A', 'counter_success')
                # Observer: post_counter
                ctx_ca = self._make_ctx(s_a, s_b, skill_a, None, self.globals, team='A', turn=self.turn, counter_succeeded=True)
                # self_skill 要传：叠势等「应对成功 → 本技能…」的 target:"skill_off_0"
                # 依赖 replayer._self_skill 定位当前技能
                ar_a.events += self._vm_engine.fire_trigger("post_counter", ctx_ca, s_a, s_b, self.globals, team='A', battle=self, self_skill=skill_a)
            if counter_b:
                self.inc_team_counter('B', 'counter_success')
                # Observer: post_counter
                ctx_cb = self._make_ctx(s_b, s_a, skill_b, None, self.globals, team='B', turn=self.turn, counter_succeeded=True)
                ar_b.events += self._vm_engine.fire_trigger("post_counter", ctx_cb, s_b, s_a, self.globals, team='B', battle=self, self_skill=skill_b)
            return []

        # 无应对 → 按优先级先后执行。skill_a/skill_b 已在上方解析过，
        # 避免为 priority 再次通过 action 查 active skill。
        first_team = self._decide_first_team(action_a, action_b, skill_a, skill_b, s_a, s_b)
        if first_team == 'A':
            first_action, second_team, second_action = action_a, 'B', action_b
        else:
            first_action, second_team, second_action = action_b, 'A', action_a

        # 记录先手方
        record.first_team = first_team

        # 行动顺序确定 → fire pre_resolve（先后手条件效果在此生效，如 展翅 后手受伤+25%）
        self._fire_pre_resolve(first_team, second_team, skill_a, skill_b)

        # Opponent skills for ctx (non-countered path)
        opp_skill_for_first = skill_b if first_team == 'A' else skill_a
        opp_skill_for_second = skill_b if second_team == 'A' else skill_a

        # 先手执行 (is_first=True)
        second_sprite_before = self.get_player(second_team).active
        first_ar = ar_a if first_team == 'A' else ar_b
        second_ar = ar_a if second_team == 'A' else ar_b
        first_ar.events = self._execute_single_action(
            first_team, first_action, is_first=True,
            opp_skill=opp_skill_for_first,
        )
        self._check_faint_interrupt(first_team, first_ar.events)
        self._check_faint_interrupt(second_team, first_ar.events)

        # 后手执行 (is_first=False)，力竭中断或已换宠则跳过
        if not self.is_finished:
            second_sprite_now = self.get_player(second_team).active
            if not second_sprite_now.is_fainted and second_sprite_now is second_sprite_before:
                second_ar.events = self._execute_single_action(
                    second_team, second_action, is_first=False,
                    opp_skill=opp_skill_for_second,
                )
                self._check_faint_interrupt(second_team, second_ar.events)

        return []

    # ── 单方行动执行 ──

    def _decide_first_team(self, action_a: Action, action_b: Action,
                           skill_a, skill_b, s_a, s_b) -> str:
        """先手判定：先手度（priority + priority_mod）→ 速度（含减速印记）→ 随机。"""
        priority_a = 0 if action_a.kind == 'gather' else (
            (skill_a.priority if skill_a else 0) + s_a.priority_mod
        )
        priority_b = 0 if action_b.kind == 'gather' else (
            (skill_b.priority if skill_b else 0) + s_b.priority_mod
        )
        if priority_a > priority_b:
            return 'A'
        if priority_b > priority_a:
            return 'B'
        speed_a = s_a.effective_stat('speed') - self.globals.mark_speed_penalty('A')
        speed_b = s_b.effective_stat('speed') - self.globals.mark_speed_penalty('B')
        if speed_a != speed_b:
            from backend.common.constants import normalize_weather
            if normalize_weather(self.globals.weather) == 'dream':
                return 'A' if speed_a < speed_b else 'B'
            return 'A' if speed_a > speed_b else 'B'
        return 'A' if random.random() < 0.5 else 'B'

    def _resolve_single_action(self, team: str, action: Action,
                               opponent_switched: bool = False) -> list[str]:
        """执行单方行动（换宠已处理，此处仅技能/聚能）。
        此路径下本侧是唯一技能方 → is_first=True。"""
        if action.kind in ('skill', 'gather'):
            return self._execute_single_action(team, action, is_first=True,
                                               opponent_switched=opponent_switched)
        return []

    def _write_turn_match_counters(self) -> None:
        """回合末结算前写入 turn_match：本回合双方技能在系别/类型/能耗上相同的项数。

        数据面用 `{"q": "team_counter", "name": "turn_match"}` 读取（合拍 等）。
        同处一并覆盖写「上一回合系别/能耗」寄存器（绝不累加）：
        `last_turn_element:<系别>` 队伍计数器 + `Battle._last_turn_*`（供 Ctx 快照）。
        """
        a = self._turn_skills.get('A')
        b = self._turn_skills.get('B')
        match = 0
        if a and b:
            for key in ("element", "skill_type", "energy_cost"):
                if a.get(key) is not None and a.get(key) == b.get(key):
                    match += 1
        for team in ('A', 'B'):
            self.team_counters.setdefault(team, {})['turn_match'] = match
        self._turn_skills = {}

        # ── 上回合系别/能耗：覆盖写（先清上一轮的键，再写本轮的键）──
        # 累计口径的 `element:<系别>` 不动；这里只描述「上一回合」。
        for team in ('A', 'B'):
            counters = self.team_counters.setdefault(team, {})
            for key in [k for k in counters if k.startswith('last_turn_element:')]:
                del counters[key]
            elements = dict(self._turn_elements.get(team) or {})
            for element, count in elements.items():
                counters[f'last_turn_element:{element}'] = count
            self._last_turn_elements[team] = elements
            energy = max(0, int(self._turn_energy.get(team, 0) or 0))
            counters['last_turn_energy_sum'] = energy
            self._last_turn_energy[team] = energy
        self._turn_elements = {'A': {}, 'B': {}}
        self._turn_energy = {'A': 0, 'B': 0}

    def _fire_pre_resolve(self, first_team: str, second_team: str,
                          skill_a, skill_b) -> list[str]:
        """行动顺序确定后、结算前 fire pre_resolve（先后手条件效果）。

        ctx 以各自视角构建：先手方 is_first=True，后手方 is_first=False。
        效果以 JSON 声明的 scope 生效（如 scope="turn" 的受伤补正）。
        """
        if not self._vm_engine.registry.has_candidates("pre_resolve"):
            return []
        events: list[str] = []
        for team, is_first in ((first_team, True), (second_team, False)):
            sprite = self.get_player(team).active
            opp = self.get_player('B' if team == 'A' else 'A').active
            if sprite is None or sprite.is_fainted:
                continue
            skill = skill_a if team == 'A' else skill_b
            ctx = self._make_ctx(sprite, opp, skill, None, self.globals,
                                 team=team, turn=self.turn, is_first=is_first)
            events += self._vm_engine.fire_trigger(
                "pre_resolve", ctx, sprite, opp, self.globals,
                team=team, battle=self,
            )
        return events

    def _execute_single_action(
        self, team: str, action: Action,
        is_countered: bool = False,
        countered_skill: BattleSkill | None = None,
        countering_skill: BattleSkill | None = None,
        is_first: bool = False,
        opponent_switched: bool = False,
        opp_skill: BattleSkill | None = None,
    ) -> list[str]:
        """执行单个玩家的技能/聚能行动。"""
        events = self._execute_skill_vm(
            team, action,
            is_countered=is_countered,
            countered_skill=countered_skill,
            countering_skill=countering_skill,
            is_first=is_first,
            opponent_switched=opponent_switched,
            opp_skill=opp_skill,
        )

        # 使用次数+1（双联脉冲「迸发：本技能使用次数+1」/ 过载回路「下回合所选技能
        # 使用次数+1」/ 返场）：同一技能再执行一次，能量照付。
        if action.kind == 'skill' and not is_countered:
            user = self.get_player(team).active
            extra = int(user._modifiers.pop('extra_action', 0) or 0)
            if getattr(user, 'extra_skill_use', False):
                extra += 1
                user.extra_skill_use = False
            for _ in range(min(max(0, extra), 16)):
                if self.is_finished or user.is_fainted:
                    break
                bs = self._get_skill(team, action)
                if bs is None or bs.sealed or bs.cooldown > 0:
                    break
                events.append(f'{user.name} {bs.name} 额外使用1次')
                events += self._execute_skill_vm(
                    team, action, is_first=False, opp_skill=opp_skill,
                )

        # 引擎机制重算（aura 类声明随行动结果变化）
        from backend.engine import mechanisms
        mechanisms.refresh(self)
        return events

    # ── VM 技能执行 ──

    def _get_skill_record(self, skill_name: str) -> CompiledSkill:
        """Load and cache a CompiledSkill from RISC IR JSON.

        Uses two-level cache:
        1. Module-level global cache (shared across all Battle instances)
        2. Instance-level cache (for skills compiled before the global cache existed)
        """
        import json
        import os
        # ── 全局缓存优先（跨 Battle 共享，消除重复磁盘 I/O） ──
        if skill_name in Battle._global_skill_cache:
            record = Battle._global_skill_cache[skill_name]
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
        Battle._global_skill_cache[skill_name] = record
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

    # ── 辅助 ──

    def _get_skill(self, team: str, action: Action) -> Skill | None:
        if action.kind != 'skill' or action.skill_index is None:
            return None
        sprite = self.get_player(team).active
        if action.skill_index < len(sprite.skills):
            return sprite.skills[action.skill_index]
        return None

    def _find_first_swift_skill(self, sprite) -> tuple[int, BattleSkill | None]:
        """入场迅捷：第一个「能量满足要求且带迅捷」的技能（游戏描述 1005）。

        - 带迅捷：特性授予的 `_modifiers["swift"]`，或技能自带的 `tag:"迅捷"`
          （此前只认特性授予，技能自带的 4 条数据整类失效）；
        - 能量满足要求：费用超过当前能量的跳过、继续看下一个（此前直接挑第一个迅捷技能，
          能量不够时整次迅捷空转）。

        Returns (skill_index, BattleSkill) or (0, None) if none found.
        """
        for i, bs in enumerate(sprite.skills):
            if bs.sealed or bs.cooldown > 0:
                continue
            has_swift = bool(bs._modifiers.get("swift")) or \
                getattr(getattr(bs, "base", None), "tag", "") == "迅捷"
            if not has_swift:
                continue
            if bs.energy_cost > getattr(sprite, "energy", 0):
                continue
            return i, bs
        return 0, None

    def _resolve_swift_both(self, record: RoundRecord) -> None:
        """双方同时主动换人：两边的迅捷都要触发。

        原文（1005）只规定「主动更换精灵入场时触发」，没说两边同时换人时谁先，
        这里按速度决定先后（与先手判定的平手口径一致）。
        """
        a_sprite, b_sprite = self.player_a.active, self.player_b.active
        ia, bs_a = self._find_first_swift_skill(a_sprite)
        ib, bs_b = self._find_first_swift_skill(b_sprite)
        order: list[tuple[str, int, BattleSkill]] = []
        if bs_a is not None:
            order.append(('A', ia, bs_a))
        if bs_b is not None:
            order.append(('B', ib, bs_b))
        if not order:
            return
        if len(order) == 2:
            speed_a = a_sprite.effective_stat('speed') - self.globals.mark_speed_penalty('A')
            speed_b = b_sprite.effective_stat('speed') - self.globals.mark_speed_penalty('B')
            if speed_b > speed_a:
                order.reverse()
        record.first_team = order[0][0]
        ar = {'A': record.action_a, 'B': record.action_b}
        first_bs: BattleSkill | None = None
        first_team: str | None = None
        for team, idx, bs in order:
            sprite = self.get_player(team).active
            other_team = 'B' if team == 'A' else 'A'
            if self.is_finished or sprite.is_fainted:
                break
            countered = (SkillResolver.resolve_counter(first_bs, bs)
                         if first_bs is not None and first_team != team else False)
            ar[team].events.append(f'{sprite.name} 迅捷：{bs.name}')
            ar[team].events += self._execute_skill_vm(
                team, Action(kind='skill', skill_index=idx),
                is_countered=countered,
                countering_skill=first_bs if countered else None,
                countered_skill=bs if (first_bs is not None and first_team != team
                                       and SkillResolver.resolve_counter(bs, first_bs)) else None,
                is_first=(first_team == team) or first_team is None,
            )
            self._check_faint_interrupt(team, ar[team].events)
            self._check_faint_interrupt(other_team, ar[team].events)
            if first_bs is None:
                first_bs, first_team = bs, team

    def _resolve_after_switch(self, switch_team: str, opp_team: str,
                              opp_action: Action, record: RoundRecord) -> None:
        """Handle swift auto-fire and opponent's action after an active switch."""
        ar = {'A': record.action_a, 'B': record.action_b}
        new_sprite = self.get_player(switch_team).active

        if new_sprite.is_fainted:
            return

        swift_idx, swift_bs = self._find_first_swift_skill(new_sprite)
        if swift_bs is None:
            ar[opp_team].events = self._resolve_single_action(opp_team, opp_action, opponent_switched=True)
            return

        # Detect if swift skill counters opponent's skill
        opp_bs = None
        swift_countered_opp = False
        if opp_action.kind == 'skill' and opp_action.skill_index is not None:
            opp_bs = self._get_skill(opp_team, opp_action)
            if opp_bs and opp_bs.cooldown <= 0:
                swift_countered_opp = SkillResolver.resolve_counter(opp_bs, swift_bs)

        # Execute swift skill first
        swift_action = Action(kind='skill', skill_index=swift_idx)
        swift_countered_skill = opp_bs if swift_countered_opp else None
        ar[switch_team].events.append(f'{new_sprite.name} 迅捷：{swift_bs.name}')
        ar[switch_team].events += self._execute_skill_vm(
            switch_team, swift_action,
            is_countered=False,
            countered_skill=swift_countered_skill,
            is_first=True,
        )
        self._check_faint_interrupt(switch_team, ar[switch_team].events)
        self._check_faint_interrupt(opp_team, ar[switch_team].events)

        # Execute opponent's skill (possibly countered by swift)
        if not self.is_finished and not self.get_player(opp_team).active.is_fainted:
            if swift_countered_opp:
                ar[opp_team].events = self._execute_single_action(
                    opp_team, opp_action,
                    is_countered=True,
                    countering_skill=swift_bs,
                    is_first=False,
                    opponent_switched=True,
                )
            else:
                ar[opp_team].events = self._resolve_single_action(opp_team, opp_action, opponent_switched=True)

    def _effective_priority(self, team: str, action: Action) -> int:
        """计算有效先手等级（聚能=0，技能=基础+修正）。"""
        if action.kind == 'gather':
            return 0
        skill = self._get_skill(team, action)
        base = skill.priority if skill else 0
        return base + self.get_player(team).active.priority_mod

    # ── 延时效果结算 ──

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

    # ═══════════════════════════════════════════════════════════════
    # Phase 4: 回合结束
    # ═══════════════════════════════════════════════════════════════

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

    # ═══════════════════════════════════════════════════════════════
    # 批量运行
    # ═══════════════════════════════════════════════════════════════

    def run(self, agent_a: Agent, agent_b: Agent) -> str | None:
        """完整对局流程：出场选择 → 回合循环 → 终局。"""
        self._agent_a = agent_a
        self._agent_b = agent_b

        # 出场选择（双方轮流选首发精灵）
        lead_a = agent_a.choose_lead(self)
        lead_b = agent_b.choose_lead(self)
        self.player_a.active_index = lead_a
        self.player_b.active_index = lead_b
        self._invalidate_ctx_team_cache()

        if self.verbose:
            print(f'\n{"═" * 50}')
            print(f'  {self.player_a.name} ({self.player_a.active.name})'
                  f'  vs  {self.player_b.name} ({self.player_b.active.name})')
            print(f'{"═" * 50}')

        # 回合循环
        while not self.is_finished:
            record = self.execute_turn(agent_a, agent_b)
            if self.verbose:
                self._print_turn(record)

        # 终局
        result = self.winner or 'draw'
        if self.verbose:
            self._print_result(result)
        agent_a.on_game_end(result)
        agent_b.on_game_end(result)
        return result

    # ── 日志输出 ──

    def _build_action_record(self, team: str, action: Action, item_used: str = '') -> ActionRecord:
        """从 Action + 道具构建 ActionRecord。"""
        actor = self.get_player(team).active.name
        if item_used:
            return ActionRecord(team=team, actor=actor, kind='item', skill_name=item_used)
        if action.kind == 'switch' and action.switch_index is not None:
            player = self.get_player(team)
            target_name = player.team[action.switch_index].name if action.switch_index < len(player.team) else '?'
            return ActionRecord(team=team, actor=actor, kind='switch', skill_name=target_name)
        if action.kind == 'gather':
            return ActionRecord(team=team, actor=actor, kind='gather', skill_name='聚能')
        if action.kind == 'skill' and action.skill_index is not None:
            sprite = self.get_player(team).active
            skill_name = sprite.skills[action.skill_index].name if action.skill_index < len(sprite.skills) else '?'
            return ActionRecord(team=team, actor=actor, kind='skill', skill_name=skill_name)
        return ActionRecord(team=team, actor=actor, kind=action.kind)

    def _print_turn(self, r: RoundRecord) -> None:
        """单回合紧凑日志。"""
        a_short = _rr_action_short(r.action_a)
        b_short = _rr_action_short(r.action_b)
        first = r.first_team or '?'

        parts = [f'T{r.turn:03d} [{first}先]']
        parts.append(f'A:{a_short}  B:{b_short}')

        all_events = (
            r.turn_start_events
            + (r.action_a.events if r.action_a else [])
            + (r.action_b.events if r.action_b else [])
            + r.turn_end_events
        )
        if all_events:
            key_events = [e for e in all_events if 'HP' in e or '力竭' in e or '脱离' in e]
            shown = key_events if key_events else all_events[:2]
            parts.append('| ' + ' '.join(shown))

        parts.append(f'(weather={r.weather})' if r.weather else '')
        print('  '.join(parts))

    def _print_result(self, result: str) -> None:
        """终局总结。"""
        print(f'\n{"═" * 50}')
        winner_name = (
            self.player_a.name if result == 'A'
            else self.player_b.name if result == 'B'
            else '平局'
        )
        print(f'  对局结束: {winner_name} 胜 ({self.turn}回合)')
        print(f'{"═" * 50}')

        # 回合详情表
        print(f'\n  {"回合":<5} {"先":<3} {"A行动":<12} {"B行动":<12}')
        print(f'  {"─" * 40}')
        for r in self.log:
            a_short = _rr_action_short(r.action_a)
            b_short = _rr_action_short(r.action_b)
            print(f'  T{r.turn:<4d} {r.first_team:<3}'
                  f' {a_short:<12} {b_short:<12}')

    def save_log(self, path: str) -> None:
        """将对局日志保存到文件（使用 RoundRecord.to_message() 格式）。"""
        from datetime import datetime
        with open(path, 'w', encoding='utf-8') as f:
            f.write(f'# 对局记录 — {datetime.now().strftime("%Y-%m-%d %H:%M")}\n')
            f.write(f'# {self.player_a.name} vs {self.player_b.name}\n')
            f.write(f'# 结果: {self.winner or "draw"} ({self.turn}回合)\n\n')
            for r in self.log:
                f.write(r.to_message())
                f.write('\n\n')
