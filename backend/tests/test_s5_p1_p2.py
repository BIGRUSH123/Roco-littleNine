"""S5 P1 + P2 引擎原语、observer 语义修复及 10 条 S5 技能/特性行为测试。"""

from __future__ import annotations

from dataclasses import replace

from backend.sim.action import Action
from backend.sim.battle import Battle
from backend.sim.factory import SimFactory
from backend.sim.traits import dispatch_entry
from backend.vm.effect import StatBuffEffect
from backend.vm.journal import CounterRegister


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
) -> Battle:
    factory = SimFactory()
    spec_a = {"name": "水灵", "skills": skills_a or ["猛烈撞击"]}
    team_a = [spec_a] + (extra_a or [])
    spec_b = {"name": "水灵", "skills": skills_b or ["猛烈撞击"]}
    p1 = factory.build_player("A", team_a)
    p2 = factory.build_player("B", [spec_b])
    # 复制 species 避免污染 factory 缓存，同时清零 ability_id 以防加载水灵默认特性「浸润」
    for i, sp in enumerate(p1.team):
        sp.species = replace(sp.species, ability=trait_a if i == 0 else "", ability_id=0)
    for sp in p2.team:
        sp.species = replace(sp.species, ability=trait_b, ability_id=0)

    b = Battle(player_a=p1, player_b=p2, verbose=False)
    b.species_db = factory.sprite_db
    b.skill_loader = factory._build_skill_list
    b.player_a.active_index = 0
    b.player_b.active_index = 0
    dispatch_entry(p1.team[0], b, "A")
    dispatch_entry(p2.team[0], b, "B")
    return b


def _stat_stage(sprite, stat: str) -> int:
    return sum(
        e.steps for e in sprite.active_effects
        if isinstance(e, StatBuffEffect) and e.stat_key == stat
    )


def _mark_stacks(battle: Battle, team: str, name: str) -> int:
    m = battle.globals.get_mark_by_name(team, name)
    return m.stacks if m is not None else 0


def test_observer_once_and_explicit_listen():
    """验证技能级 observer 的显式 listen 与 once=True 只触发一次。"""
    b = _make_battle(skills_a=["猛烈撞击"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    b._vm_engine.register_counter(
        CounterRegister(
            cond={"cond": "compare", "q": "energy", "of": "sprite_self", "op": "gte", "value": 0},
            then=[{"op": "counter", "target": "sprite_self", "key": "test_once_hits", "mode": "add", "delta": 1}],
            scope="permanent",
            listen=("turn_end",),
            once=True,
        ),
        owner_sprite=a,
    )
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.counters.get("test_once_hits", 0) == 1
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.counters.get("test_once_hits", 0) == 1


def test_skill_overcharge():
    """过充电：聚能至少1次后，本技能威力永久+30（不重复叠加）。"""
    b = _make_battle(skills_a=["过充电"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    opp = b.player_b.active
    a.energy = 10
    sk = a.skills[0]
    assert sk.power == 65

    # 未聚能时使用不触发
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.power == 65

    # 聚能 1 次
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.counters.get("times_gathered", 0) == 1

    # 再次使用过充电 → 永久 +30 = 95
    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.power == 95

    # 再使用一次，不应重复叠加
    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.power == 95


def test_skill_lingrao_combo():
    """灵扰：偷取敌方能量至少1次后，本技能连击数永久+1（3 -> 4）。"""
    b = _make_battle(skills_a=["灵扰"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    opp = b.player_b.active
    sk = a.skills[0]
    assert sk.combo == 3

    # 未偷取能量前使用不增加连击
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.combo == 3

    # 偷取能量后使用灵扰 → 永久 +1 = 4
    a.counters["energy_stolen_count"] = 1
    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.combo == 4

    # 再用一次不重复叠加
    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.combo == 4


def test_skill_vascular_reconstruct():
    """维管束重构：累计回复至少40%生命后，每次使用回复3能量。"""
    b = _make_battle(skills_a=["维管束重构", "休息回复"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    opp = b.player_b.active

    # 累计回复 < 40% 时使用不额外回能（4费净耗4）
    a.energy = 6
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert a.energy == 2

    # 压低血量后使用 2 次休息回复（每次 30%，累计 60% >= 40%）
    for _ in range(2):
        a.current_hp = max(1, int(a.max_hp * 0.2))
        a.energy = 10
        _turn(b, Action(kind="skill", skill_index=1), Action(kind="gather"))
    assert a.counters.get("heal_pct_milli", 0) >= 400

    # 再次使用维管束重构：消耗4能量 + 回复3能量 = 净耗1能量
    a.energy = 6
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert a.energy == 5


def test_skill_geyser_negative_cost_reduction():
    """间歇泉：自己每有1层减益，本技能能耗-1。"""
    b = _make_battle(skills_a=["间歇泉"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    opp = b.player_b.active
    sk = a.skills[0]
    assert sk.energy_cost == 4

    # 给自己挂 2 条减益
    a.add_effect(StatBuffEffect(name="atk_down", stat_key="atk", steps=-1, scope="battlefield", source="test"))
    a.add_effect(StatBuffEffect(name="def_down", stat_key="def", steps=-1, scope="battlefield", source="test"))
    assert a.get_effects_snapshot()["negative"] == 2

    # 使用间歇泉：2 层减益使本技能能耗 -2（4 -> 2）
    a.energy = 6
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.energy_cost == 2


def test_skill_lingering_affection():
    """恋恋不舍：使敌方获得至少3次减益后，本技能威力永久+30（110 -> 140）。"""
    b = _make_battle(skills_a=["恋恋不舍", "霜冻"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    opp = b.player_b.active
    sk = a.skills[0]
    assert sk.power == 110

    # 使用霜冻给敌方降属性 2 次 → 仍未达到 3 次
    for _ in range(2):
        a.energy = 10
        opp.current_hp = opp.max_hp
        _turn(b, Action(kind="skill", skill_index=1), Action(kind="gather"))
    assert a.counters.get("opp_debuff_applied_count", 0) == 2

    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.power == 110

    # 第 3 次给敌方施加减益
    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=1), Action(kind="gather"))
    assert a.counters.get("opp_debuff_applied_count", 0) == 3

    # 使用恋恋不舍 → 威力永久 +30 = 140
    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert sk.power == 140


def test_skill_blueshift_starfall():
    """蓝移：使敌方获得至少4层星陨后，每次使用使敌方获得1层星陨印记。"""
    b = _make_battle(skills_a=["蓝移", "超维投射"], skills_b=["猛烈撞击"])
    a = b.player_a.active
    opp = b.player_b.active

    # 尚未施加星陨时使用蓝移，不给敌方星陨印记
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert _mark_stacks(b, "B", "星陨印记") == 0

    # 使用超维投射给敌方 4 层星陨印记
    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=1), Action(kind="gather"))
    assert a.counters.get("opp_starfall_stacks", 0) >= 4
    before = _mark_stacks(b, "B", "星陨印记")

    # 再使用蓝移 → 敌方星陨印记 +1
    a.energy = 10
    opp.current_hp = opp.max_hp
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert _mark_stacks(b, "B", "星陨印记") == before + 1


def test_trait_reserve_fund():
    """储备金：自己每使用1次聚能，回合结束时获得物攻+50%（+5阶），次回合清零。"""
    b = _make_battle(skills_a=["猛烈撞击"], skills_b=["猛烈撞击"], trait_a="储备金")
    a = b.player_a.active
    assert _stat_stage(a, "atk") == 0

    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert _stat_stage(a, "atk") == 5
    assert a.counters.get("times_gathered_turn", 0) == 0

    # 下一回合未聚能（直接攻击），物攻不应再次 +5
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert _stat_stage(a, "atk") == 5


def test_trait_silver_position():
    """银头寸：自己每消耗1点能量，回合结束时获得魔攻+10%（+1阶），次回合清零。"""
    b = _make_battle(skills_a=["过充电"], skills_b=["猛烈撞击"], trait_a="银头寸")
    a = b.player_a.active
    a.energy = 10
    assert _stat_stage(a, "sp_atk") == 0

    # 过充电消耗 2 能量 → 回合末魔攻 +2 阶
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert _stat_stage(a, "sp_atk") == 2
    assert a.counters.get("energy_spent_turn", 0) == 0

    # 下一回合聚能（消耗 0 能量）→ 魔攻保持 +2 阶
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert _stat_stage(a, "sp_atk") == 2


def test_trait_shedding_teeth():
    """换牙：驱散1次自己的减益后，获得物攻永久+50%（最多触发1次）。"""
    b = _make_battle(skills_a=["洗礼"], skills_b=["猛烈撞击"], trait_a="换牙")
    a = b.player_a.active
    assert _stat_stage(a, "atk") == 0

    # 没有减益时驱散不触发换牙
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert _stat_stage(a, "atk") == 0

    # 挂 1 个减益再使用洗礼驱散 → 永久物攻 +5 阶
    a.add_effect(StatBuffEffect(name="def_down", stat_key="def", steps=-1, scope="battlefield", source="test"))
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert _stat_stage(a, "atk") == 5

    # 再挂减益再驱散 → 受 once=True 限制，不再触发
    a.add_effect(StatBuffEffect(name="def_down", stat_key="def", steps=-1, scope="battlefield", source="test"))
    a.energy = 10
    _turn(b, Action(kind="skill", skill_index=0), Action(kind="gather"))
    assert _stat_stage(a, "atk") == 5


def test_trait_circumzenithal_arc():
    """环天顶弧：在场且暴风雪时，回合结束敌方不获得冻结，而是获得3层星陨印记。"""
    b = _make_battle(
        skills_a=["猛烈撞击"],
        skills_b=["猛烈撞击"],
        trait_a="环天顶弧",
        extra_a=[{"name": "水灵", "skills": ["猛烈撞击"]}],
    )
    b.globals.set_weather("暴风雪")
    opp = b.player_b.active

    # 环天顶弧在场：回合末敌方无冻结，且获得 3 层星陨印记
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert opp.get_effects_snapshot()["abnormals"].get("冻结", 0) == 0
    assert _mark_stacks(b, "B", "星陨印记") == 3

    # 换下环天顶弧后：回合末敌方恢复常规冻结，星陨印记不再增加
    _turn(b, Action(kind="switch", switch_index=1), Action(kind="gather"))
    assert opp.get_effects_snapshot()["abnormals"].get("冻结", 0) >= 1
    assert _mark_stacks(b, "B", "星陨印记") == 3
