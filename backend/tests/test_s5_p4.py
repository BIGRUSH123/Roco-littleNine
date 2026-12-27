"""S5 P4 引擎原语（草系环境、opp_last_used + energy_delta、正模标本复活、dice_roll + 双方光环）端到端测试。"""

from __future__ import annotations

import random
from dataclasses import replace

from backend.engine import mechanisms
from backend.sim.action import Action
from backend.sim.battle import Battle
from backend.sim.factory import SimFactory
from backend.sim.traits import dispatch_entry


class _FixedAgent:
    def __init__(self, action: Action, replacement: int = 0):
        self._action = action
        self._replacement = replacement

    def choose_action(self, battle):
        return self._action

    def choose_replacement(self, battle, team: str | None = None):
        return self._replacement


def _turn(battle: Battle, act_a: Action, act_b: Action, *, rep_a: int = 0, rep_b: int = 0):
    return battle.execute_turn(_FixedAgent(act_a, rep_a), _FixedAgent(act_b, rep_b))


def _make_battle(
    skills_a: list[str] | None = None,
    skills_b: list[str] | None = None,
    trait_a: str = "",
    trait_b: str = "",
    extra_a: list[dict] | None = None,
    extra_b: list[dict] | None = None,
    seed: int = 42,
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

    random.seed(seed)
    b = Battle(player_a=p1, player_b=p2, verbose=False)
    b.species_db = factory.sprite_db
    b.skill_loader = factory._build_skill_list
    b.player_a.active_index = 0
    b.player_b.active_index = 0
    dispatch_entry(p1.team[0], b, "A")
    dispatch_entry(p2.team[0], b, "B")
    mechanisms.refresh(b)
    return b


def test_trait_autumn_harvest_grass_env_mech_power():
    """秋收：草系环境下，机械系技能威力 +50%；无草系环境不触发。"""
    # 对比组：无草系环境
    b_no_env = _make_battle(skills_a=["钢铁洪流"], skills_b=["猛烈撞击"], trait_a="秋收")
    a1, d1 = b_no_env.player_a.active, b_no_env.player_b.active
    a1.energy = 10
    hp_before_1 = d1.current_hp
    _turn(b_no_env, Action(kind="skill", skill_index=0), Action(kind="gather"))
    dmg_no_env = hp_before_1 - d1.current_hp

    # 实验组：草系环境
    b_grass = _make_battle(skills_a=["钢铁洪流"], skills_b=["猛烈撞击"], trait_a="秋收")
    b_grass.globals.weather = "草系环境"
    a2, d2 = b_grass.player_a.active, b_grass.player_b.active
    a2.energy = 10
    hp_before_2 = d2.current_hp
    _turn(b_grass, Action(kind="skill", skill_index=0), Action(kind="gather"))
    dmg_grass = hp_before_2 - d2.current_hp

    assert dmg_no_env > 0
    # 威力 +50% 应带来约 1.5 倍伤害（考虑取整误差允许 +/-2）
    assert dmg_grass >= int(dmg_no_env * 1.45)


def test_trait_rummage_trash_bin_fills_empty_slots_with_discount():
    """翻垃圾桶：入场时未携带技能的槽位变为敌方最近使用的技能，且能耗 -2。"""
    b = _make_battle(
        skills_a=["猛烈撞击"],
        skills_b=["圣龙狂斩"],
        extra_a=[{"name": "水灵", "skills": ["猛烈撞击"], "trait": "翻垃圾桶"}],
    )
    b.player_b.active.energy = 10
    # 第 1 回合：敌方使用「圣龙狂斩」，己方聚能
    _turn(b, Action(kind="gather"), Action(kind="skill", skill_index=0))
    assert b.last_skill_used["B"] == "圣龙狂斩"

    # 第 2 回合：己方换入 2 号位「翻垃圾桶」（仅带 1 个技能，3 个空槽位）
    _turn(b, Action(kind="switch", switch_index=1), Action(kind="gather"))
    rummager = b.player_a.active
    assert len(rummager.skills) == 4
    # 原始 1 号位保持不变，后 3 个槽位全部变为「圣龙狂斩」且能耗较基础值 -2
    assert rummager.skills[0].name == "猛烈撞击"
    base_cost = rummager.skills[1].base.energy_cost
    expected_cost = max(0, base_cost - 2)
    for slot in rummager.skills[1:]:
        assert slot.name == "圣龙狂斩"
        assert slot.energy_cost == expected_cost


def test_trait_holotype_specimen_revives_teammate_as_unfinished_bug():
    """正模标本：队伍中其他精灵力竭 1 回合后变为未完虫（454）并复活。"""
    b = _make_battle(
        skills_a=["猛烈撞击"],
        skills_b=["猛烈撞击"],
        extra_a=[{"name": "水灵", "skills": ["猛烈撞击"], "trait": "正模标本"}],
    )
    ally = b.player_a.team[0]
    holder = b.player_a.team[1]
    assert holder.species.ability == "正模标本"

    # 让 1 号位血量极低，被敌方击败
    ally.current_hp = 1
    b.player_b.active.energy = 10
    _turn(b, Action(kind="gather"), Action(kind="skill", skill_index=0), rep_a=1)

    # 力竭当回合尚未复活（需 1 回合后），且记录了 specimen_faint_turn
    assert ally.is_fainted
    assert "specimen_faint_turn" in ally.counters
    assert b.player_a.active is holder

    # 再过 1 回合的回合结束：1 号位变为未完虫并复活
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert not ally.is_fainted
    assert ally.species.name == "未完虫"
    assert ally.current_hp == ally.max_hp
    assert ally.energy == 10


def test_trait_essence_of_game_diliutun_all_six_faces_and_leave_cleanup():
    """游戏的本质（滴溜豚）：1~6 点全效果 + 离场后敌方光环立即回退。"""
    b = _make_battle(
        skills_a=["猛烈撞击"],
        skills_b=["猛烈撞击"],
        trait_a="游戏的本质（滴溜豚）",
        extra_a=[{"name": "水灵", "skills": ["猛烈撞击"]}],
    )
    a = b.player_a.active
    d = b.player_b.active
    rolled = a.counters.get("dice_roll", 0)
    assert 1 <= rolled <= 6

    # 逐一验证 2~6 点双方光环
    expected = {
        2: ("atk", 5),
        3: ("sp_atk", 5),
        4: ("def", -8),
        5: ("sp_def", -8),
        6: ("speed", 5),
    }
    for face, (stat, steps) in expected.items():
        a.counters["dice_roll"] = face
        mechanisms.refresh(b)
        assert a._sum_steps(stat) == steps, f"face {face} self {stat} steps mismatch"
        assert d._sum_steps(stat) == steps, f"face {face} opp {stat} steps mismatch"
        # 其他属性应归零
        for other_face, (other_stat, _) in expected.items():
            if other_face != face:
                assert a._sum_steps(other_stat) == 0
                assert d._sum_steps(other_stat) == 0

    # 验证 1 点：回合结束双方各回 10% 最大生命
    a.counters["dice_roll"] = 1
    mechanisms.refresh(b)
    assert a._sum_steps("speed") == 0
    assert d._sum_steps("speed") == 0
    a.current_hp = a.max_hp // 2
    d.current_hp = d.max_hp // 2
    hp_a_before, hp_d_before = a.current_hp, d.current_hp
    _turn(b, Action(kind="gather"), Action(kind="gather"))
    assert a.current_hp > hp_a_before
    assert d.current_hp > hp_d_before

    # 验证离场清除：切到 2 点（双方物攻 +5 步），然后滴溜豚换下场 → 敌方物攻步数应立刻回退到 0
    a.counters["dice_roll"] = 2
    mechanisms.refresh(b)
    assert d._sum_steps("atk") == 5
    _turn(b, Action(kind="switch", switch_index=1), Action(kind="gather"))
    assert d._sum_steps("atk") == 0


def test_trait_essence_of_game_diniantun_d20_roll():
    """游戏的本质（滴廿豚）：入场掷 1~20 点（可超过 6），1~6 点效果同样生效。"""
    seen: set[int] = set()
    for seed in range(1, 40):
        b = _make_battle(trait_a="游戏的本质（滴廿豚）", seed=seed)
        r = b.player_a.active.counters.get("dice_roll", 0)
        assert 1 <= r <= 20
        seen.add(r)
    assert any(v > 6 for v in seen), f"expected d20 rolls > 6, got {sorted(seen)}"

    # 验证 2 点对双方同样生效
    b = _make_battle(trait_a="游戏的本质（滴廿豚）", seed=1)
    b.player_a.active.counters["dice_roll"] = 2
    mechanisms.refresh(b)
    assert b.player_a.active._sum_steps("atk") == 5
    assert b.player_b.active._sum_steps("atk") == 5
