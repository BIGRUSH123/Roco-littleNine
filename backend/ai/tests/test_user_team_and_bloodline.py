"""backend/ai/tests/test_user_team_and_bloodline.py — 本地队伍库解析/自动匹配与局内血脉覆写重算单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.ai.service.spire_advisor import LiveShadowBattle
from backend.ai.service.user_team_store import (
    NON_LEADER_MARKER,
    UserAdvisorStore,
    normalize_bloodline_name,
    parse_game_team_code,
)
from backend.sim.factory import SimFactory


def test_parse_game_team_code_and_bloodline_normalization() -> None:
    assert normalize_bloodline_name("首领血脉") == "首领"
    assert normalize_bloodline_name("火系血脉") == "火"
    assert normalize_bloodline_name("幽系血脉") == "幽"
    assert normalize_bloodline_name("首领") == "首领"

    code = """
    ### 春兔爱火神
    # 魔法：进化之力
    #
    # 春花兔：幽系血脉、{甜心续航、勾魂、抽枝、移花接木}
    # 冰钻布鲁斯：地系血脉、{冰雹、倾泻、跺地、先发制人}
    # 火神：首领血脉、{火云车、吹火、防御、暗突袭}
    # 岚鸟：地系血脉、{水刃、扇风、跺地、泥浆铠甲}
    """
    parsed = parse_game_team_code(code)
    assert parsed["name"] == "春兔爱火神"
    assert parsed["item"] == "进化之力"
    assert len(parsed["team"]) == 4
    assert parsed["team"][0] == {
        "name": "春花兔",
        "bloodline": "幽",
        "skills": ["甜心续航", "勾魂", "抽枝", "移花接木"],
        "form": "",
    }
    assert parsed["team"][2]["name"] == "火神"
    assert parsed["team"][2]["bloodline"] == "首领"


def test_user_advisor_store_crud_match_and_bloodline_overrides(tmp_path: Path) -> None:
    store = UserAdvisorStore(tmp_path / "user_store.json")

    code = """
    ### 测试首领队
    # 魔法：进化之力
    # 火神：首领血脉、{火云车、吹火、防御、暗突袭}
    # 迪莫：光系血脉、{光影斩杀、聚能、防御、光之矛}
    # 水蓝蓝：水系血脉、{水击炮、水泡盾、防御、天洪}
    # 喵喵：草系血脉、{光合作用、防御、藤蔓、寄生种子}
    # 岚鸟：地系血脉、{水刃、扇风、跺地、泥浆铠甲}
    # 獠牙猪：冰系血脉、{地刺、丢冰块、冰墙、力量增效}
    """
    saved = store.import_team_code(code)
    assert saved["name"] == "测试首领队"
    assert len(store.list_teams()) == 1

    # 识别到其中 4 只宠 → 自动命中
    matched = store.match_team(["火神", "迪莫", "水蓝蓝", "喵喵", "无关宠"])
    assert matched is not None
    assert matched["name"] == "测试首领队"
    assert matched["item"] == "进化之力"

    # 重合不足 3 只 → 不误匹配
    assert store.match_team(["火神", "迪莫"]) is None

    # 单宠血脉记忆覆写与清除
    ov = store.set_bloodline_override("火神", NON_LEADER_MARKER)
    assert ov["火神"] == NON_LEADER_MARKER
    ov2 = store.set_bloodline_override("火神", None)
    assert "火神" not in ov2

    assert store.delete_team(saved["id"]) is True
    assert store.list_teams() == []


def test_shadow_battle_set_own_bloodline_disables_and_restores_leader_evolution() -> None:
    factory = SimFactory()
    # 找一只带首领形态的基础精灵
    leader_base_name = None
    for name in sorted(factory.sprite_db._by_name.keys()):
        sp = factory.sprite_db.get(name)
        if sp is not None and not sp.is_leader_stage() and factory.sprite_db.leader_form_candidates(sp.number, sp.appearance):
            leader_base_name = sp.name
            break
    if leader_base_name is None:
        pytest.skip("当前图鉴无带首领形态的精灵")

    shadow = LiveShadowBattle(
        factory,
        [{"name": leader_base_name, "bloodline": "首领", "skills": []}],
        lead_index=0,
        own_item="进化之力",
    )
    snap_before = shadow.snapshot()
    assert snap_before["own_team"][0]["bloodline"] == "首领"
    assert snap_before["own_team"][0]["has_leader_form"] is True
    assert snap_before["own_team"][0]["can_leader_evolve"] is True
    assert shadow.battle.item_usable("A") is True

    # 一键剥离首领血脉（Alt+E 语义）→ 引擎动作掩码立即禁止进化之力，但不销毁队伍道具
    warnings = shadow.set_own_bloodline(0, allow_leader=False)
    assert warnings == []
    snap_after = shadow.snapshot()
    assert snap_after["own_team"][0]["bloodline"] != "首领"
    assert snap_after["own_team"][0]["can_leader_evolve"] is False
    assert snap_after["own_item"] == "进化之力"
    assert shadow.battle.item_usable("A") is False

    # 抽屉点击恢复首领血脉 → 立即恢复可用
    warnings2 = shadow.set_own_bloodline(0, allow_leader=True)
    assert warnings2 == []
    assert shadow.snapshot()["own_team"][0]["can_leader_evolve"] is True
    assert shadow.battle.item_usable("A") is True
