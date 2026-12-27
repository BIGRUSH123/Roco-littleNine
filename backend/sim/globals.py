"""backend/sim/globals.py — 全局效果（天气 + 双方印记 + 场地）"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from backend.vm.effect import MarkEffect, ModifierEffect

if TYPE_CHECKING:
    from .skill import Skill
    from .sprite import Sprite


WEATHER_DURATION = 8  # 天气持续回合


def kingdom_is_night(now=None) -> bool:
    """王国是否入夜：每日 23:00–次日 4:00（nrc wiki 游戏内说明）。

    世界状态，只在建立对局时判定一次；测试/回放请显式传 night=...
    以保持确定性。
    """
    if now is None:
        import datetime
        now = datetime.datetime.now()
    hour = now.hour
    return hour >= 23 or hour < 4


@dataclass
class GlobalEffects:
    """全局战场效果：天气 + 双方印记 + 场地。"""

    # 天气
    weather: str = ''           # "" | "rain" | "sand" | "snow" | "thunder" | "dream"
    weather_turns: int = 0

    # 世界状态：王国入夜（安眠 等特性以 is_night 条件读取）
    night: bool = False

    # 双方印记（MarkEffect 对象列表）
    mark_effects: dict[str, list] = field(default_factory=dict)
    # mark_effects["A"] / mark_effects["B"] → list[MarkEffect]

    # ── 天气查询 ──

    def weather_damage_mult(self, element: str) -> float:
        """天气对技能伤害的倍率（雨天水系 ×1.75，见 游戏描述 3008）。"""
        from backend.common.constants import weather_damage_mult as _wdm
        return _wdm(self.weather, element)

    def weather_energy_mod(self, element: str) -> float:
        """天气对技能耗能的倍率（沙暴地系 ×0.5，见 游戏描述 3006）。"""
        from backend.common.constants import weather_energy_mod as _wem
        return _wem(self.weather, element)

    def weather_turn_effects(self, sprites: list[Sprite], sprites_by_team: dict[str, Sprite] | None = None) -> list[str]:
        """回合末天气效果（双方对称、按系别免疫过滤）。

        - 暴风雪：双方每回合结束获得 2 层冻结（冰系免疫，游戏描述 3007）；
          若敌方在场精灵携带 `snow_override_starfall`（环天顶弧），跳过冻结改为己方获得 3 层星陨印记
        - 雷鸣：双方每回合结束获得 1 层引电（电系免疫，游戏描述 3021）
        """
        from copy import copy

        from backend.common.constants import normalize_weather
        from backend.engine.abnormal_config import ABNORMAL_TEMPLATES, is_element_immune

        events: list[str] = []
        weather = normalize_weather(self.weather)
        stacks = {'snow': ('冻结', 2), 'thunder': ('引电', 1)}.get(weather)
        if stacks is None:
            return events
        name, n = stacks
        template = ABNORMAL_TEMPLATES.get(name)
        if template is None:
            return events
        if weather == 'snow' and sprites_by_team:
            for team_key, s in sprites_by_team.items():
                if s.is_fainted:
                    continue
                opp_key = 'B' if team_key == 'A' else 'A'
                opp_sp = sprites_by_team.get(opp_key)
                if opp_sp is not None and not opp_sp.is_fainted and opp_sp._modifiers.get('snow_override_starfall', 0) > 0:
                    coexist = bool(opp_sp._modifiers.get('mark_coexist', False))
                    self.apply_mark(team_key, '星陨印记', self.classify_mark('星陨印记'), 3, coexist=coexist)
                    events.append(f'{team_key}队 环天顶弧+3星陨印记')
                    continue
                if is_element_immune(s, name):
                    continue
                ae = copy(template)
                ae.stacks = n
                ae.source = '暴风雪'
                s.add_effect(ae)
                total = s.get_stacks(name)
                events.append(f'{s.name} {ae.source}+{n}{name}(共{total}层)')
            return events
        for s in sprites:
            if s.is_fainted or is_element_immune(s, name):
                continue
            ae = copy(template)
            ae.stacks = n
            ae.source = '暴风雪' if weather == 'snow' else '雷鸣'
            s.add_effect(ae)
            total = s.get_stacks(name)
            events.append(f'{s.name} {ae.source}+{n}{name}(共{total}层)')
        return events

    def tick_weather(self) -> None:
        if self.weather_turns > 0:
            self.weather_turns -= 1
            if self.weather_turns == 0:
                self.weather = ''

    # ── 印记查询 ──

    def get_marks(self, team: str) -> tuple[list, list]:
        """返回 (pos_marks, neg_marks) as MarkEffect lists."""
        pos, neg = [], []
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect):
                if me.is_positive:
                    pos.append(me)
                else:
                    neg.append(me)
        return pos, neg

    def get_mark_by_name(self, team: str, name: str):
        """获取指定名称的印记（MarkEffect）。"""
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.name == name:
                return me
        return None

    def mark_power_bonus(self, team: str, skill: Skill) -> int:
        """印记固定威力加成。"""
        total = 0
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.is_positive and me.power_bonus:
                if me.condition == 'is_attack' and not skill.is_attack:
                    continue
                total += me.power_bonus * me.stacks
        return total

    def mark_power_mult(self, team: str, skill: Skill | None = None) -> float:
        """印记威力倍率加成（如攻击印记 +10%/层、蓄势印记 攻击技能 +30%/层）。"""
        bonus = 0.0
        is_atk = bool(getattr(skill, 'is_attack', False)) if skill is not None else False
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.power_mult:
                if me.condition == 'is_attack' and not is_atk:
                    continue
                bonus += me.power_mult * me.stacks
        return 1.0 + bonus

    def mark_damage_mult(self, team: str, is_first: bool) -> float:
        """印记伤害倍率。"""
        mult = 1.0
        for me in self.mark_effects.get(team, []):
            if not isinstance(me, MarkEffect) or not me.damage_mult:
                continue
            cond = me.condition
            if cond == '' or (cond == 'is_first' and is_first) or (cond == 'not_first' and not is_first):
                mult += me.damage_mult * me.stacks
        return mult

    def mark_speed_penalty(self, team: str) -> int:
        """减速印记速度惩罚。"""
        total = 0
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.speed_penalty:
                total += me.speed_penalty * me.stacks
        return total

    def mark_energy_mod(self, team: str, skill: Skill | None = None) -> int:
        """印记能耗减免（正值减耗，负值加耗；带 is_attack 条件的仅作用于攻击技能）。"""
        total = 0
        is_atk = bool(getattr(skill, 'is_attack', False)) if skill is not None else False
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.energy_mod:
                if me.condition == 'is_attack' and not is_atk:
                    continue
                total += me.energy_mod * me.stacks
        return total

    def mark_switch_damage(self, team: str, sprite: Sprite) -> int:
        """印记进场伤害。"""
        total = 0
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.switch_damage_pct:
                total += max(0, round(sprite.max_hp * me.switch_damage_pct * me.stacks))
        return total

    def mark_switch_energy_loss(self, team: str) -> int:
        """印记进场扣能。"""
        total = 0
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.switch_energy_loss:
                total += me.switch_energy_loss * me.stacks
        return total

    def mark_leave_random_debuffs(self, team: str) -> int:
        """暗涌印记：持有方精灵离场时，换入者应得的随机属性减益总层数。"""
        total = 0
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.leave_random_debuffs:
                total += me.leave_random_debuffs * me.stacks
        return total

    def mark_turn_end_effects(self, sprites: dict[str, Sprite]) -> list[str]:
        """回合末印记效果。"""
        events: list[str] = []
        for team_key in ('A', 'B'):
            sprite = sprites.get(team_key)
            if not sprite or sprite.is_fainted:
                continue
            for me in self.mark_effects.get(team_key, []):
                if me.turn_end_energy:
                    gained = sprite.gain_energy(me.turn_end_energy * me.stacks)
                    if gained:
                        events.append(f'{sprite.name} {me.name}+{gained}E')
                if me.turn_end_damage_pct:
                    dmg = max(1, round(sprite.max_hp * me.turn_end_damage_pct * me.stacks))
                    element = getattr(me, 'turn_end_damage_element', '') or ''
                    if element:
                        # 与异常 tick 同口径：印记伤害也走系别克制
                        from backend.sim.resolver import SkillResolver
                        dmg = max(1, round(dmg * SkillResolver._tick_multiplier(
                            sprite, me.name, element)))
                    sprite.take_damage(dmg)
                    events.append(f'{sprite.name} {me.name}-{dmg}HP')
        return events

    # ── 印记增删 ──

    def apply_mark(self, team: str, name: str, category: str, stacks: int = 1,
                   coexist: bool = False) -> list[str]:
        """应用印记。
        若 coexist=True → 共存（同名叠加，异名新增）。
        否则 → 替换（同类别清空后新增）。
        返回事件列表。"""
        from dataclasses import replace as _dc_replace

        from backend.engine.mark_config import canonical_mark_name, mark_template
        from backend.vm.effect import MarkEffect

        self.mark_effects.setdefault(team, [])
        me_list = self.mark_effects[team]

        # 别名归一（数据面用词条全名，模板键用短名）
        name = canonical_mark_name(name)
        existing = next((e for e in me_list if e.name == name), None)
        if existing is not None:
            existing.stacks += stacks
            return []

        template = mark_template(name)
        if template is not None:
            # 通用克隆：新增模板字段无需再改这里（此前逐个枚举导致
            # leave_random_debuffs / buff_bonus_layers 被漏拷，暗涌/萌芽整条失效）
            new_me = _dc_replace(
                template, stacks=stacks, source=template.source or name,
            )
        else:
            new_me = MarkEffect(
                name=name, source="skill", scope="persistent",
                stacks=stacks, category=category,
            )

        if not coexist:
            me_list[:] = [e for e in me_list if e.category != category]
        me_list.append(new_me)
        return []

    def remove_mark(self, team: str, category: str) -> None:
        """Remove all marks of a category from a team."""
        me_list = self.mark_effects.get(team, [])
        me_list[:] = [e for e in me_list if e.category != category]

    def consume_starfall_stacks(self, team: str, amount: int, sprite: Sprite) -> int:
        """消耗星陨印记层数。若 sprite 有守望星 → 只消耗一半。

        `sprite` 必须是**印记持有方**（防守方）的在场精灵：守望星是防守方特性
        （「触发星陨印记时仅消耗一半层数」），传攻击方则半耗永远不生效。
        返回实际消耗层数（用于伤害计算）。"""
        for me in self.mark_effects.get(team, []):
            if isinstance(me, MarkEffect) and me.name == '星陨印记' and me.stacks > 0:
                total = me.stacks
                consume = amount
                if sprite is not None:
                    for e in getattr(sprite, 'active_effects', []):
                        if isinstance(e, ModifierEffect) and e.attr == "starfall_consume_ratio":
                            consume = max(1, int(amount * e.value))
                            break
                consumed = min(consume, total)
                me.stacks -= consumed
                if me.stacks <= 0:
                    self.mark_effects[team].remove(me)
                return consumed
        return 0

    def trigger_starfall(
        self,
        team: str,
        attacker: Sprite,
        defender: Sprite,
        trigger_skill: Skill | None = None,
    ) -> int:
        """触发星陨印记：非幻攻击后消耗全部层数并追加幻系伤害。

        星陨威力 = X^2 + 24X - 24，其中 X 为触发前层数。
        攻防属性类型跟随触发技能：物攻→物攻/物防，魔攻→魔攻/魔防，
        动态攻击沿用技能的动态攻防判定。返回实际伤害值。

        守望星（361 半耗）：特性属于**防守方**（`defender`，即印记持有方），
        「仅消耗一半层数，仍造成满层伤害」——消耗量按 `defender` 上的
        `starfall_consume_ratio` 折算，威力仍用 `total_stacks` 全层计算。
        （修复前读的是 `attacker`，该特性从不生效。）
        """
        skill_type = getattr(trigger_skill, 'skill_type', '魔攻') if trigger_skill is not None else '魔攻'
        if skill_type not in ('物攻', '魔攻', '动态攻击'):
            return 0

        atk_key = 'sp_atk'
        def_key = 'sp_def'
        if trigger_skill is not None:
            get_keys = getattr(trigger_skill, 'get_atk_def_keys', None)
            if callable(get_keys):
                keys = get_keys(attacker)
                if keys is None:
                    return 0
                atk_key, def_key = keys
            elif skill_type == '物攻':
                atk_key, def_key = 'atk', 'def'
            elif skill_type == '动态攻击':
                if attacker.effective_stat('atk') >= attacker.effective_stat('sp_atk'):
                    atk_key, def_key = 'atk', 'def'

        for me in self.mark_effects.get(team, []):
            if not isinstance(me, MarkEffect) or me.name != '星陨印记' or me.stacks <= 0:
                continue

            total_stacks = me.stacks
            consume = total_stacks
            # 守望星：印记持有方（防守方）才有半耗；防守方缺失时退化为全耗
            if defender is not None:
                for e in getattr(defender, 'active_effects', []):
                    if isinstance(e, ModifierEffect) and e.attr == "starfall_consume_ratio":
                        consume = max(1, int(total_stacks * e.value))
                        break
            consumed = min(consume, total_stacks)
            me.stacks -= consumed
            if me.stacks <= 0:
                self.mark_effects[team].remove(me)
            if consumed <= 0:
                return 0

            power = total_stacks * total_stacks + 24 * total_stacks - 24
            if power <= 0:
                return 0
            atk = attacker.effective_stat(atk_key)
            defense = max(1, defender.effective_stat(def_key))
            type_mult = self._element_mult('幻', defender)
            damage_reduction = min(1.0, max(0.0, defender._modifiers.get("damage_reduction", 0.0)))
            if damage_reduction >= 1.0:
                return 0
            raw = round(power * atk / defense * (37.0 / 41.0) * type_mult * (1.0 - damage_reduction))
            return defender.take_damage(max(1, raw))
        return 0

    @staticmethod
    def _element_mult(element: str, defender: Sprite) -> float:
        if not element:
            return 1.0
        from backend.sim.resolver import _TYPE_CHART

        attrs = getattr(defender.species, 'attributes', '')
        mult = 1.0
        for attr in (attrs.split(',') if attrs else []):
            attr = attr.strip()
            if attr:
                mult *= _TYPE_CHART.get(element, {}).get(attr, 1.0)
        return 3.0 if mult > 3.0 else mult

    def set_weather(self, weather: str, turns: int = WEATHER_DURATION) -> None:
        from backend.common.constants import normalize_weather
        self.weather = normalize_weather(weather)
        self.weather_turns = turns

    def extend_weather(self, weather: str, turns: int) -> str:
        """延长当前天气的回合数（汇流：「雨天的回合数延长4回合」）。

        口径（见 data/IR_GUIDE.md §3B weather `extend`）：
          - 当前天气与 `weather` 相同 → 回合数累加，返回归一后的天气名；
          - 当前无天气 → 按 `set_weather` 起 `turns` 回合（兜底，技能不空转）；
          - 当前是其它天气 → 返回 ""（不生效），避免「延长」被读成「覆盖对手天气」。
        """
        from backend.common.constants import normalize_weather
        target = normalize_weather(weather)
        current = normalize_weather(self.weather) if self.weather else ""
        if current and current != target:
            return ""
        if not current:
            self.set_weather(weather, turns)
            return self.weather
        self.weather_turns += int(turns)
        return current

    @staticmethod
    def classify_mark(name: str) -> str:
        """根据名称判断印记正负（含别名；模板优先，未知名字按 negative 兜底）。"""
        from backend.engine.mark_config import (
            NEGATIVE_MARK_NAMES,
            POSITIVE_MARK_NAMES,
            canonical_mark_name,
            mark_template,
        )
        key = canonical_mark_name(name)
        template = mark_template(key)
        if template is not None:
            return template.category
        if key in POSITIVE_MARK_NAMES:
            return 'positive'
        if key in NEGATIVE_MARK_NAMES:
            return 'negative'
        return 'negative'  # 安全默认
