"""验证对照洛克王国世界WIKI（wiki.biligame.com/nrc）最新正式服规则的三项引擎修改：
1. 双重弱点倍率封顶 3.0（保留 0.25 双重抗性）
2. 新增「霞光梦境」天气（反转速度比较，不影响先手度）
3. 攻击印记(+10%威力)、蓄势印记(攻击威力+30%且能耗+1)、龙噬印记(释放3能耗技能后双攻+40%)
"""

from __future__ import annotations

from backend.common.constants import normalize_weather
from backend.common.models import SpeciesStats
from backend.engine.mark_config import MARK_TEMPLATES
from backend.engine.replayer_combat import CombatReplayerMixin
from backend.engine.snapshot import _get_element_advantage, build_ctx
from backend.sim.action import Action
from backend.sim.battle import Battle
from backend.sim.battleskill import BattleSkill, SkillUse
from backend.sim.globals import WEATHER_DURATION, GlobalEffects
from backend.sim.player import Player
from backend.sim.resolver import SkillResolver
from backend.sim.skill import Skill
from backend.sim.sprite import Sprite
from backend.vm.ops.hit import _type_mult as vm_type_mult


def _make_sprite(
    name: str,
    attributes: str = "普通",
    *,
    hp: int = 300,
    atk: int = 150,
    sp_atk: int = 150,
    def_: int = 150,
    sp_def: int = 150,
    speed: int = 120,
    skills: list[Skill] | None = None,
) -> Sprite:
    sp = SpeciesStats(
        name=name,
        hp=100,
        atk=100,
        sp_atk=100,
        def_=100,
        sp_def=100,
        speed=100,
        attributes=attributes,
    )
    bs_list = [BattleSkill(base=s) for s in (skills or [])]
    return Sprite(
        species=sp,
        skills=bs_list,
        initial_stats={
            "hp": hp,
            "atk": atk,
            "sp_atk": sp_atk,
            "def": def_,
            "sp_def": sp_def,
            "speed": speed,
        },
        current_hp=hp,
        max_hp=hp,
        energy=10,
    )


def _make_skill(
    name: str,
    element: str = "普通",
    skill_type: str = "物攻",
    power: int = 100,
    energy_cost: int = 3,
    priority: int = 0,
) -> Skill:
    return Skill(
        name=name,
        element=element,
        skill_type=skill_type,
        power=power,
        energy_cost=energy_cost,
        priority=priority,
    )


# ── 1. 双重弱点封顶 3.0（保留 0.25 双重抗性） ──


def test_double_weakness_capped_at_3_and_double_resist_kept():
    attacker = _make_sprite("攻方", "冰")
    grass_ground = _make_sprite("草地双弱冰", "草,地")
    water_dragon = _make_sprite("水龙双抗火", "水,龙")
    grass_only = _make_sprite("单草", "草")

    ice_sk = _make_skill("冰击", element="冰", skill_type="物攻", power=80)
    fire_sk = _make_skill("火击", element="火", skill_type="魔攻", power=80)

    # SkillResolver._get_type_mult
    assert SkillResolver._get_type_mult(ice_sk, attacker, grass_ground) == 3.0
    assert SkillResolver._get_type_mult(ice_sk, attacker, grass_only) == 2.0
    assert SkillResolver._get_type_mult(fire_sk, attacker, water_dragon) == 0.25

    # SkillResolver._tick_multiplier（毒打草+萌 2×2 → 3.0；火打水+龙 → 0.25）
    grass_moe = _make_sprite("草萌双弱毒", "草,萌")
    assert SkillResolver._tick_multiplier(grass_moe, "中毒", "毒") == 3.0
    assert SkillResolver._tick_multiplier(water_dragon, "灼烧", "火") == 0.25

    # VM hit._type_mult
    assert vm_type_mult("冰", ("草", "地")) == 3.0
    assert vm_type_mult("火", ("水", "龙")) == 0.25

    # snapshot._get_element_advantage
    assert _get_element_advantage("冰", ["草", "地"]) == 3.0
    assert _get_element_advantage("火", ["水", "龙"]) == 0.25

    # GlobalEffects._element_mult & CombatReplayerMixin._tick_element_mult
    assert GlobalEffects._element_mult("冰", grass_ground) == 3.0
    assert GlobalEffects._element_mult("火", water_dragon) == 0.25
    assert CombatReplayerMixin._tick_element_mult(grass_ground, "冰") == 3.0
    assert CombatReplayerMixin._tick_element_mult(water_dragon, "火") == 0.25


# ── 2. 霞光梦境天气（反转速度比较，不影响先手度） ──


def test_dream_weather_reverses_speed_but_preserves_priority():
    assert normalize_weather("霞光梦境") == "dream"
    assert normalize_weather("dream") == "dream"

    sk_normal = _make_skill("普攻", power=50, energy_cost=1, priority=0)
    sk_prio = _make_skill("先手技", power=40, energy_cost=1, priority=1)

    fast = _make_sprite("高速宠", speed=200, skills=[sk_normal, sk_prio])
    slow = _make_sprite("低速宠", speed=100, skills=[sk_normal, sk_prio])
    battle = Battle(Player("A", [fast]), Player("B", [slow]))

    act_normal = Action(kind="skill", skill_index=0)
    act_prio = Action(kind="skill", skill_index=1)

    # 无天气：高速先手
    assert battle._decide_first_team(
        act_normal, act_normal, fast.skills[0], slow.skills[0], fast, slow
    ) == "A"

    # 开启霞光梦境（持续 8 回合）：同先手度下低速先手
    battle.globals.set_weather("霞光梦境")
    assert battle.globals.weather == "dream"
    assert battle.globals.weather_turns == WEATHER_DURATION == 8
    assert battle._decide_first_team(
        act_normal, act_normal, fast.skills[0], slow.skills[0], fast, slow
    ) == "B"

    # 霞光梦境不影响先手度：高速方使用先手+1 技能仍先手
    assert battle._decide_first_team(
        act_prio, act_normal, fast.skills[1], slow.skills[0], fast, slow
    ) == "A"


# ── 3. 攻击印记 / 蓄势印记 / 龙噬印记 ──


def test_attack_mark_is_10pct_power_mult():
    tpl = MARK_TEMPLATES["攻击印记"]
    assert tpl.power_bonus == 0
    assert tpl.power_mult == 0.10

    sk = _make_skill("重击", element="普通", skill_type="物攻", power=100, energy_cost=2)
    a = _make_sprite("攻方", "火", skills=[sk])
    b = _make_sprite("守方", "普通")
    g = GlobalEffects()

    resolver = SkillResolver()
    base_dmg, _ = resolver.calc_damage(a, b, SkillUse(a.skills[0]), g, "A")

    g.apply_mark("A", "攻击印记", "positive", 2)
    assert abs(g.mark_power_mult("A", a.skills[0]) - 1.20) < 1e-9

    ctx = build_ctx(a, b, sk, None, g, team="A", battle_skill=a.skills[0])
    assert abs(ctx.power_mult_self - 1.20) < 1e-9

    boosted_dmg, _ = resolver.calc_damage(a, b, SkillUse(a.skills[0]), g, "A")
    assert boosted_dmg > base_dmg


def test_xushi_mark_boosts_attack_power_and_energy_cost_only():
    atk_sk = _make_skill("猛击", element="火", skill_type="物攻", power=100, energy_cost=2)
    sta_sk = _make_skill("蓄力态", element="火", skill_type="状态", power=0, energy_cost=2)

    a = _make_sprite("攻方", "火", skills=[atk_sk, sta_sk])
    b = _make_sprite("守方", "普通")
    battle = Battle(Player("A", [a]), Player("B", [b]))
    battle.globals.apply_mark("A", "蓄势印记", "positive", 1)

    # 攻击技能：能耗 +1、威力倍率 +30%
    assert battle.skill_energy_cost("A", a, a.skills[0], 0) == 3
    assert abs(battle.globals.mark_power_mult("A", a.skills[0]) - 1.30) < 1e-9
    ctx_atk = build_ctx(a, b, atk_sk, None, battle.globals, team="A", battle_skill=a.skills[0])
    assert abs(ctx_atk.power_mult_self - 1.30) < 1e-9

    # 状态技能：能耗不变、不吃攻击威力倍率
    assert battle.skill_energy_cost("A", a, a.skills[1], 1) == 2
    assert abs(battle.globals.mark_power_mult("A", a.skills[1]) - 1.0) < 1e-9
    ctx_sta = build_ctx(a, b, sta_sk, None, battle.globals, team="A", battle_skill=a.skills[1])
    assert abs(ctx_sta.power_mult_self - 1.0) < 1e-9


def test_longshi_mark_triggers_dual_atk_plus_40pct_on_3_energy_skill():
    # 使用真实技能库里的 3 能耗技能（如「火花」/「撞击」等不一定为3，构造极简自定义 Skill + 预置缓存）
    from backend.vm.ir_skill import CompiledSkill

    sk3 = _make_skill("_test_cost3", element="龙", skill_type="物攻", power=50, energy_cost=3)
    sk2 = _make_skill("_test_cost2", element="龙", skill_type="物攻", power=50, energy_cost=2)

    a = _make_sprite("龙宠", "龙", skills=[sk3, sk2])
    b = _make_sprite("木桩", "普通", hp=1000)
    battle = Battle(Player("A", [a]), Player("B", [b]))

    battle._skill_cache["_test_cost3"] = CompiledSkill(
        id="_test_cost3", name="_test_cost3", element="龙", skill_type="物攻", power=50, energy_cost=3, effects=(),
    )
    battle._skill_cache["_test_cost2"] = CompiledSkill(
        id="_test_cost2", name="_test_cost2", element="龙", skill_type="物攻", power=50, energy_cost=2, effects=(),
    )
    battle.globals.apply_mark("A", "龙噬印记", "positive", 1)

    # 释放 2 能耗技能：不触发
    battle._execute_skill_vm("A", Action(kind="skill", skill_index=1), is_first=True)
    assert a._sum_steps("atk") == 0
    assert a._sum_steps("sp_atk") == 0

    # 释放 3 能耗技能：触发双攻 +40%（各 +4 步）
    battle._execute_skill_vm("A", Action(kind="skill", skill_index=0), is_first=True)
    assert a._sum_steps("atk") == 4
    assert a._sum_steps("sp_atk") == 4
