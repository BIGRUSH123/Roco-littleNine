"""backend/tests/test_items_wish_and_photosynthesis.py — 愿力强化与光合治愈引擎机制测试。"""
from __future__ import annotations

import sys
from pathlib import Path

_PROJ = Path(__file__).resolve().parent.parent.parent
if str(_PROJ) not in sys.path:
    sys.path.insert(0, str(_PROJ))

from backend.sim.action import Action
from backend.sim.factory import SimFactory
from backend.sim.player import Item

factory = SimFactory()


def _make_battle(item_a: Item, bloodline_a: str = "火",
                 team_a: list[dict] | None = None,
                 team_b: list[dict] | None = None):
    specs_a = team_a or [
        {"name": "草衣虫", "skills": ["猛烈撞击", "甩水"], "bloodline": bloodline_a},
        {"name": "水灵", "skills": ["猛烈撞击", "甩水"], "bloodline": "水"},
    ]
    specs_b = team_b or [
        {"name": "花衣蝶", "skills": ["力量增效", "猛烈撞击"], "bloodline": "虫"},
    ]
    pa = factory.build_player("A", specs_a, item=item_a)
    pb = factory.build_player("B", specs_b)
    return factory.build_battle(pa, pb)


def test_wish_replaces_slot0_with_wish_impact_and_restores():
    """愿力强化将槽0替换为血脉属性的愿力冲击（2费80威力动态攻击、应对状态），回合末还原。"""
    b = _make_battle(Item.wish(), bloodline_a="火")
    b.turn = 1
    sp = b.player_a.active
    orig_name = sp.skills[0].name

    res = b._resolve_item("A")
    assert "愿力冲击" in res
    slot0 = sp.skills[0]
    assert slot0.name == "愿力冲击"
    assert slot0.element == "火"
    assert slot0.skill_type == "动态攻击"
    assert slot0.power == 80
    assert slot0.energy_cost == 2
    assert slot0.counter == "状态"
    assert b.player_a.item.uses == 1
    assert not b.player_a.item.can_use(4)
    assert b.player_a.item.can_use(5)

    # 回合末还原
    b._phase_turn_end()
    assert sp.skills[0].name == orig_name


def test_wish_impact_counter_status_adds_150_percent_power():
    """愿力冲击应对状态技能时威力 +150%（即 2.5 倍 = 200 威力）。"""
    b1 = _make_battle(Item.wish(), bloodline_a="普通")
    b2 = _make_battle(Item.wish(), bloodline_a="普通")
    b1.turn = b2.turn = 1
    b1._resolve_item("A")
    b2._resolve_item("A")

    # 统一能量与血量，排除随机波动（固定高血量，让 A 先手打 B）
    for b in (b1, b2):
        b.player_a.active.energy = 10
        b.player_b.active.energy = 10
        b.player_b.active.max_hp = 5000
        b.player_b.active.current_hp = 5000

    # b1: B 使用攻击技能（未应对状态）
    b1._execute_skill_vm("A", Action(kind="skill", skill_index=0),
                         is_countered=False, countered_skill=None)
    dmg_normal = 5000 - b1.player_b.active.current_hp

    # b2: B 使用状态技能（力量增效），A 应对状态成功
    status_sk = b2.player_b.active.skills[0]
    assert status_sk.is_status
    b2._execute_skill_vm("A", Action(kind="skill", skill_index=0),
                         is_countered=False, countered_skill=status_sk,
                         opp_skill=status_sk)
    dmg_counter = 5000 - b2.player_b.active.current_hp

    assert dmg_normal > 0
    ratio = dmg_counter / dmg_normal
    assert 2.4 <= ratio <= 2.6, f"应对状态倍率应约为 2.5x，实际 {ratio:.3f} ({dmg_counter}/{dmg_normal})"


def test_wish_impact_dynamic_attack_picks_higher_atk():
    """愿力冲击动态攻击：物攻高走物攻，魔攻高走魔攻。"""
    b = _make_battle(Item.wish(), bloodline_a="火")
    b.turn = 1
    sp = b.player_a.active
    b._resolve_item("A")
    sk = sp.skills[0].skill

    sp.initial_stats["atk"] = 300
    sp.initial_stats["sp_atk"] = 100
    sp._invalidate_stat_cache()
    assert sk.get_atk_def_keys(sp) == ("atk", "def")

    sp.initial_stats["atk"] = 100
    sp.initial_stats["sp_atk"] = 300
    sp._invalidate_stat_cache()
    assert sk.get_atk_def_keys(sp) == ("sp_atk", "sp_def")


def test_wish_blocked_for_leader_bloodline():
    """首领化血脉无法使用愿力强化。"""
    b = _make_battle(Item.wish(), bloodline_a="首领")
    b.turn = 1
    assert not b.item_usable("A")
    assert b._resolve_item("A") == ""


def test_photosynthesis_immediate_and_3_turn_end_heals():
    """光合治愈：全场1次、任意血脉可用、立即回15%、随后连续3回合末各回15%，第4回合末不再回。"""
    b = _make_battle(Item.photosynthesis(), bloodline_a="首领")
    b.turn = 1
    sp = b.player_a.active
    sp.max_hp = 1000
    sp.current_hp = 100

    assert b.item_usable("A")
    res = b._resolve_item("A")
    assert "光合治愈" in res
    assert sp.current_hp == 250  # +150 立即回复
    assert b.player_a.item.uses == 1
    assert not b.item_usable("A")  # 全场仅 1 次

    # 第 1、2、3 回合末各回复 150
    for expected_hp in (400, 550, 700):
        b._phase_turn_end()
        assert sp.current_hp == expected_hp
        b.turn += 1

    # 第 4 回合末不再回复
    b._phase_turn_end()
    assert sp.current_hp == 700


def test_photosynthesis_cleared_on_switch_out():
    """光合治愈持续回复在精灵换下场后不保留。"""
    b = _make_battle(Item.photosynthesis(), bloodline_a="火")
    b.turn = 1
    sp0 = b.player_a.team[0]
    sp0.max_hp = 1000
    sp0.current_hp = 200

    b._resolve_item("A")
    assert sp0.current_hp == 350
    assert sp0._modifiers.get("photosynthesis_turns") == 3

    # 换下场再换回来
    b._resolve_switch("A", Action(kind="switch", switch_index=1))
    assert "photosynthesis_turns" not in sp0._modifiers
    b._resolve_switch("A", Action(kind="switch", switch_index=0))
    assert "photosynthesis_turns" not in sp0._modifiers

    # 回合末不再触发回复
    b._phase_turn_end()
    assert sp0.current_hp == 350
