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
from .battle_skill_vm import BattleSkillVMMixin
from .battle_state_io import BattleStateIOMixin
from .battle_turn_end import BattleTurnEndMixin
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


class Battle(BattleMechanicsMixin, BattleStateIOMixin, BattleSkillVMMixin, BattleTurnEndMixin):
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


    # ═══════════════════════════════════════════════════════════════
    # Phase 4: 回合结束
    # ═══════════════════════════════════════════════════════════════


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
