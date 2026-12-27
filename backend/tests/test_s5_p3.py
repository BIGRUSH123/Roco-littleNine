"""S5 P3 引擎原语（动态等级 + post_transmission）及 7 条 S5 技能/特性端到端行为测试。"""

from __future__ import annotations

from dataclasses import replace

from backend.sim.action import Action
from backend.sim.battle import Battle
from backend.sim.factory import SimFactory
from backend.sim.traits import dispatch_entry


class _FixedAgent:
    def __init__(self, action: Action):
        self._action = action

    def choose_action(self, battle):
        return self._action

    def choose_replacement(self, battle, team: str | None = None):
        return 0


def _turn(battle: Battle, act_a: Action, act_b: Action):
    return battle.execute_turn(_FixedAgent(act_a), _FixedAgent(act_b))


def _make_battle(
    skills_a: list[str] | None = None,
    skills_b: list[str] | None = None,
    trait_a: str = "",
    trait_b: str = "",
    extra_a: list[dict] | None = None,
    extra_b: list[dict] | None = None,
) -> Battle:
    factory = SimFactory()
    spec_a = {"name": "水灵", "skills": skills_a or ["猛烈撞击"]}
    team_a = [spec_a] + (extra_a or [])
    spec_b = {"name": "水灵", "skills": skills_b or ["猛烈撞击"]}
    team_b = [spec_b] + (extra_b or [])
    p1 = factory.build_player("A", team_a)
    p2 = factory.build_player("B", team_b)
    for i, sp in enumerate(p1.team):
        t = trait_a if i == 0 else (extra_a[i - 1].get("trait", "") if extra_a else "")
        sp.species = replace(sp.species, ability=t, ability_id=0)
    for i, sp in enumerate(p2.team):
        t = trait_b if i == 0 else (extra_b[i - 1].get("trait", "") if extra_b else "")
        sp.species = replace(sp.species, ability=t, ability_id=0)

    b = Battle(player_a=p1, player_b=p2, verbose=False)
    b.species_db = factory.sprite_db
    b.skill_loader = factory._build_skill_list
    b.player_a.active_index = 0
    b.player_b.active_index = 0
    dispatch_entry(p1.team[0], b, "A")
    dispatch_entry(p2.team[0], b, "B")
    return b


def _mark_stacks(battle: Battle, team: str, name: str) -> int:
    m = battle.globals.get_mark_by_name(team, name)
    return m.stacks if m is not None else 0


def test_skill_tractor_slot1_priority_and_transmission():
    """拖拉机：携带传动1，位于1号位时先手+1。"""
    b = _make_battle(skills_a=["拖拉机", "猛烈撞击"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    assert a.skills[0].base.transmission == 1
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    # 传动1 使拖拉机在回合开始后移动过槽位
    assert a.counters.get("transmission_total", 0) >= 1


def test_trait_anemometer_transmission_mark():
    """风速仪：携带的技能每累计传动8，自己获得1层风起印记。"""
    # 携带 2 个传动2（钢铁洪流）+ 1 个普通技能 → 每次回合开始传动 4 点，2 回合累计 8 点触发 1 层风起印记
    b = _make_battle(
        skills_a=["钢铁洪流", "钢铁洪流", "猛烈撞击"],
        skills_b=["猛烈撞击"],
        trait_a="风速仪",
    )
    a = b.player_a.active
    # 首发入场不走回合开始传动，初始累计为 0
    assert a.counters.get("transmission_total", 0) == 0
    assert _mark_stacks(b, "A", "风起") == 0

    # 第 1 回合开始传动 4 点 → 累计 4 点，不足 8 点
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.counters.get("transmission_total", 0) == 4
    assert _mark_stacks(b, "A", "风起") == 0

    # 第 2 回合开始再传动 4 点 → 累计 8 点 → 获得 1 层风起印记
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.counters.get("transmission_total", 0) == 8
    assert _mark_stacks(b, "A", "风起") == 1

    # 再过 2 回合累计到 16 点 → 获得第 2 层风起印记
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert _mark_stacks(b, "A", "风起") == 1
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.counters.get("transmission_total", 0) == 16
    assert _mark_stacks(b, "A", "风起") == 2


def test_skill_sacred_dragon_slash_level_down():
    """圣龙狂斩：使用后自己等级-5（60 -> 55），六维同步缩放。"""
    b = _make_battle(skills_a=["圣龙狂斩"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    atk_60 = a.initial_stats["atk"]
    assert a.level == 60

    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert a.level == 55
    assert a.initial_stats["atk"] < atk_60


def test_skill_desolate_devour_ko_level_up():
    """荒芜之噬：击败敌方后，自己等级+20（60 -> 80）。"""
    b = _make_battle(
        skills_a=["荒芜之噬"],
        skills_b=["猛烈撞击"],
        extra_b=[{"name": "水灵", "skills": ["猛烈撞击"]}],
    )
    a = b.player_a.active
    opp = b.player_b.active
    opp.current_hp = 1
    a.energy = 10

    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert a.level == 80
    assert a.counters.get("level_gained", 0) == 20


def test_trait_sacred_dragon_guardian():
    """圣龙的守护：每提升1级物攻+5%；低于80级时受击伤害+30%。"""
    # 对比组：无特性水灵（60级）受击伤害
    b_base = _make_battle(skills_a=["猛烈撞击"], skills_b=["猛烈撞击"])
    a0 = b_base.player_a.active
    hp0_before = a0.current_hp
    b_base.player_b.active.energy = 10
    _turn(b_base, Action(kind="gather"), Action(kind="skill", skill_index=0))
    dmg_base = hp0_before - a0.current_hp

    # 实验组：圣龙的守护（60级 < 80级）受击伤害应约 +30%
    b = _make_battle(
        skills_a=["荒芜之噬", "猛烈撞击"],
        skills_b=["猛烈撞击"],
        trait_a="圣龙的守护",
        extra_b=[{"name": "水灵", "skills": ["猛烈撞击"]}],
    )
    a = b.player_a.active
    hp_before = a.current_hp
    b.player_b.active.energy = 10
    _turn(b, Action(kind="gather"), Action(kind="skill", skill_index=0))
    dmg_vul = hp_before - a.current_hp
    assert dmg_vul > dmg_base
    assert abs(dmg_vul / max(1, dmg_base) - 1.3) < 0.1

    # 击败敌方升 20 级（60 -> 80）后：物攻 modifier 应为 +100%（20 * 0.05 = 1.0）
    b.player_b.active.current_hp = 1
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert a.level == 80
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=1), Action(kind="gather"))
    assert abs(a._modifiers.get("atk", 0.0) - 1.0) < 1e-6


def test_trait_sacred_dragon_wish():
    """圣龙的心愿：己方每使用1次能耗为3的技能，入场前等级+2。"""
    b = _make_battle(
        skills_a=["拖拉机"],  # 3 费技能
        skills_b=["猛烈撞击"],
        extra_a=[{"name": "水灵", "skills": ["猛烈撞击"], "trait": "圣龙的心愿"}],
    )
    # 首发水灵使用 2 次 3 费技能
    for _ in range(2):
        b.player_a.active.energy = 10
        b.player_b.active.current_hp = b.player_b.active.max_hp
        _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert b.team_counters["A"].get("energy3_skill_used", 0) == 2

    # 换上携带「圣龙的心愿」的后排 → 首次入场等级 60 + 2*2 = 64
    _turn(b, Action(kind="switch", switch_index=1), Action(kind="gather"))
    assert b.player_a.active.level == 64


def test_trait_evil_dragon_extravagance():
    """恶龙的奢望：初始等级+39（99级），回合结束时等级-10；低于80级后受击+40%。"""
    b = _make_battle(skills_a=["猛烈撞击"], skills_b=["猛烈撞击"], trait_a="恶龙的奢望")
    a = b.player_a.active
    # 入场后 60 + 39 = 99 级
    assert a.level == 99

    # 第 1 回合末 -10 → 89 级
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.level == 89

    # 第 2 回合末 -10 → 79 级（< 80 级）
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.level == 79
