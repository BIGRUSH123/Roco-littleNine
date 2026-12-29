"""backend/ai/tests/test_spire_advisor.py — SpireAdvisor（fog_of_war=True）与实时影子对局 API 测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.ai.models.spire.spire_model import SpireBattleNet
from backend.ai.service.spire_advisor import (
    DEFAULT_SPIRE_FOG_CHECKPOINT,
    LiveShadowBattle,
    SpireAdvisor,
)
from backend.sim.factory import SimFactory


@pytest.fixture(scope="module")
def factory() -> SimFactory:
    return SimFactory()


@pytest.fixture(scope="module")
def sample_species_and_skills(factory: SimFactory) -> list[dict]:
    """从当前 SpriteDB + data/skills 动态挑选 3 只真实精灵与可用技能。"""
    skill_names: list[str] = []
    for p in sorted(factory._skills_dir.glob("*.json")):
        if p.name.startswith("_"):
            continue
        sk = factory.get_skill_by_name(p.stem)
        if sk is not None:
            skill_names.append(sk.name)
        if len(skill_names) >= 8:
            break
    assert len(skill_names) >= 4, "data/skills 可用技能不足 4 个"

    picked: list[dict] = []
    for name in sorted(factory.sprite_db._by_name.keys()):
        if factory.sprite_db.get(name) is not None:
            picked.append({"name": name, "skills": skill_names[:4]})
        if len(picked) >= 3:
            break
    assert len(picked) >= 3, "SpriteDB 中可用精灵不足 3 只"
    return picked


@pytest.fixture(scope="module")
def tiny_spire_model() -> SpireBattleNet:
    return SpireBattleNet(d_model=32, num_layers=1, nhead=2).eval()


def test_live_shadow_battle_sync_and_advise_fog_of_war(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
    tiny_spire_model: SpireBattleNet,
) -> None:
    own_team = sample_species_and_skills[:2]
    opp_a = sample_species_and_skills[2]
    opp_b = sample_species_and_skills[1]

    advisor = SpireAdvisor(model=tiny_spire_model, device="cpu", fog_of_war=True)
    shadow = LiveShadowBattle(
        factory,
        own_team,
        lead_index=0,
        opp_team_size=6,
    )

    # 1. 未登记对手首发时仍可安全推理，并给出提示 note
    initial_advice = shadow.advise(advisor, top_k=3)
    assert 0.0 <= initial_advice.win_prob <= 1.0
    assert 1 <= len(initial_advice.top_actions) <= 3
    assert any("尚未登记" in n for n in initial_advice.notes)

    # 2. 同步对手首发、双方 HP%/HP、能量、我方六随机补招、已亮技能、天气与异常状态
    new_own_skills = own_team[0]["skills"][:2]
    warnings = shadow.sync(
        turn=2,
        own_hp_pct=75.0,
        own_energy=7,
        own_skills=new_own_skills,
        own_abnormals={"灼烧": 2},
        opp_active_name=opp_a["name"],
        opp_hp_pct=60.0,
        opp_energy=4,
        opp_revealed_skills=[opp_a["skills"][0]],
        opp_abnormals={"冻结": 3},
        weather="雨天",
        weather_turns=6,
    )
    assert warnings == []
    assert shadow.battle.turn == 2
    assert [bs.name for bs in shadow.battle.player_a.active.skills] == new_own_skills
    assert shadow.battle.player_a.active.energy == 7
    assert shadow.battle.player_b.active.energy == 4
    assert shadow.battle.player_b.active.name == opp_a["name"]
    assert shadow.seen_opp_sprites == {0}
    assert shadow.seen_opp_skills[0] == {opp_a["skills"][0]}
    assert any(bs.name == opp_a["skills"][0] for bs in shadow.battle.player_b.active.skills)
    assert shadow.battle.globals.weather == "rain"
    assert shadow.battle.globals.weather_turns == 6
    assert shadow.battle.player_a.active.get_stacks("灼烧") == 2
    assert shadow.battle.player_b.active.get_stacks("冻结") == 3

    advice = shadow.advise(advisor, top_k=3)
    assert 0.0 <= advice.win_prob <= 1.0
    assert 1 <= len(advice.top_actions) <= 3
    probs = [a.prob for a in advice.top_actions]
    assert probs == sorted(probs, reverse=True)
    assert advice.fog_of_war is True

    # 3. 对手换上第二只新精灵 + 清除我方灼烧 + 同步对手存活数
    warnings2 = shadow.sync(
        advance_turn=True,
        own_abnormals={"灼烧": 0},
        opp_active_name=opp_b["name"],
        opp_hp_pct=100.0,
        opp_energy=10,
        opp_revealed_skills=[opp_b["skills"][0]],
        opp_alive_count=5,
    )
    assert warnings2 == []
    assert shadow.battle.turn == 3
    assert shadow.battle.player_a.active.get_stacks("灼烧") == 0
    assert shadow.seen_opp_sprites == {0, 1}
    assert shadow.battle.player_b.active.name == opp_b["name"]
    snap = shadow.snapshot()
    assert snap["opp_unseen_count"] == 4
    assert snap["opp_alive_count"] == 5
    assert len(snap["opp_seen_team"]) == 2


def test_advisor_api_end_to_end(
    tmp_path: Path,
    sample_species_and_skills: list[dict],
    tiny_spire_model: SpireBattleNet,
) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from backend.api.main import advisor_sessions, app

    ckpt = tmp_path / "tiny_spire_fog.pt"
    tiny_spire_model.save(str(ckpt))

    client = TestClient(app)
    own_team = [
        {"name": s["name"], "skills": s["skills"], "bloodline": None, "form": ""}
        for s in sample_species_and_skills[:2]
    ]
    opp_a = sample_species_and_skills[2]

    # 空队伍 -> 400
    bad_resp = client.post("/api/advisor/session", json={"team": [], "model_path": str(ckpt)})
    assert bad_resp.status_code == 400

    # 不存在的检查点 -> 404
    miss_ckpt = client.post(
        "/api/advisor/session",
        json={"team": own_team, "model_path": str(tmp_path / "nope.pt")},
    )
    assert miss_ckpt.status_code == 404

    # 正常创建会话
    create_resp = client.post(
        "/api/advisor/session",
        json={
            "team": own_team,
            "lead_index": 0,
            "opp_team_size": 6,
            "opp_lead": opp_a["name"],
            "model_path": str(ckpt),
            "top_k": 3,
            "recommend": True,
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    created = create_resp.json()
    session_id = created["session_id"]
    assert created["advice"] is not None
    assert 1 <= len(created["advice"]["top_actions"]) <= 3
    assert len(created["state"]["opp_seen_team"]) == 1

    try:
        # 同步实机观测并获取最新 Top-3 建议
        sync_resp = client.post(
            "/api/advisor/sync",
            json={
                "session_id": session_id,
                "advance_turn": True,
                "own": {"hp_pct": 80.0, "energy": 6},
                "opp": {
                    "active_name": opp_a["name"],
                    "hp_pct": 55.0,
                    "energy": 5,
                    "revealed_skills": [opp_a["skills"][0]],
                },
                "weather": "沙暴",
                "top_k": 3,
            },
        )
        assert sync_resp.status_code == 200, sync_resp.text
        synced = sync_resp.json()
        assert synced["state"]["turn"] == 2
        assert synced["state"]["weather"] == "sand"
        assert synced["state"]["opp_seen_team"][0]["revealed_skills"] == [opp_a["skills"][0]]
        assert synced["advice"] is not None
        assert 1 <= len(synced["advice"]["top_actions"]) <= 3

        # 查询会话历史
        get_resp = client.get(f"/api/advisor/session/{session_id}")
        assert get_resp.status_code == 200
        assert len(get_resp.json()["history"]) == 2

        # 删除会话
        del_resp = client.delete(f"/api/advisor/session/{session_id}")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] == session_id

        # 再次同步已删除会话 -> 404
        gone_resp = client.post(
            "/api/advisor/sync",
            json={"session_id": session_id, "advance_turn": True},
        )
        assert gone_resp.status_code == 404
    finally:
        advisor_sessions.pop(session_id, None)


def test_real_fog_checkpoint_smoke(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
) -> None:
    """若本地存在真实雾战模型 checkpoints/spire_ppo_phase3_6m_fog/model_best.pt，验证真实前向推理。"""
    ckpt = Path(DEFAULT_SPIRE_FOG_CHECKPOINT)
    if not ckpt.exists():
        pytest.skip(f"真实雾战模型不存在: {ckpt}")

    advisor = SpireAdvisor(checkpoint=ckpt, device="cpu", fog_of_war=True)
    shadow = LiveShadowBattle(
        factory,
        sample_species_and_skills[:2],
        opp_lead=sample_species_and_skills[2]["name"],
        opp_lead_skills=[sample_species_and_skills[2]["skills"][0]],
    )
    advice = shadow.advise(advisor, top_k=3)
    assert 0.0 <= advice.win_prob <= 1.0
    assert 1 <= len(advice.top_actions) <= 3
    assert advice.top_actions[0].prob > 0.0


def test_simulate_turn_advances_battle_and_records_opp_skill(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
) -> None:
    """验证 LiveShadowBattle.simulate_turn 使用真实对战引擎推演一回合，自动推进回合并登记敌方亮招。"""
    own_team = sample_species_and_skills[:2]
    opp_a = sample_species_and_skills[2]
    shadow = LiveShadowBattle(
        factory,
        own_team,
        opp_lead=opp_a["name"],
    )
    assert shadow.battle.turn == 1
    opp_sk = opp_a["skills"][0]

    events, warnings = shadow.simulate_turn(
        own_kind="skill",
        own_skill_name=own_team[0]["skills"][0],
        opp_kind="skill",
        opp_skill_name=opp_sk,
    )
    assert shadow.battle.turn == 2
    assert isinstance(events, list) and len(events) > 0
    assert opp_sk in shadow.seen_opp_skills[0]
    assert isinstance(warnings, list)
    assert shadow.snapshot()["can_undo"] is True

    # 撤销推演后应完整恢复至 T1 状态
    assert shadow.undo_last_step() is True
    assert shadow.battle.turn == 1
    assert opp_sk not in shadow.seen_opp_skills.get(0, set())
    assert shadow.snapshot()["can_undo"] is False


def test_encoder_receives_revealed_opp_skills_and_bench_sprites(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
) -> None:
    """回归测试：LiveShadowBattle 必须将槽位转换为 id(sprite)，确保雾战编码器能看到已亮技能与退回板凳的已见敌宠。"""
    from backend.ai.models.spire.spire_encoder import encode_spire_state

    own_team = sample_species_and_skills[:2]
    opp_a = sample_species_and_skills[2]
    opp_b = sample_species_and_skills[1]

    shadow = LiveShadowBattle(
        factory,
        own_team,
        lead_index=0,
        opp_team_size=6,
        opp_lead=opp_a["name"],
        opp_lead_skills=[opp_a["skills"][0]],
    )
    seen_ids, seen_skills_by_id = shadow._encoder_seen_mappings()
    state1 = encode_spire_state(
        shadow.battle,
        perspective="A",
        fog_of_war=True,
        seen_opp_sprites=seen_ids,
        seen_opp_skills=seen_skills_by_id,
    )
    assert int(state1["opp_skill_ids"][0]) > 0, "已亮敌方技能必须被编码进 opp_skill_ids"

    # 对手换上第二只精灵后，第一只（未阵亡）应保留在编码器的对方板凳槽位 7 中
    shadow.sync(advance_turn=True, opp_active_name=opp_b["name"], opp_hp_pct=100.0)
    seen_ids2, seen_skills_by_id2 = shadow._encoder_seen_mappings()
    state2 = encode_spire_state(
        shadow.battle,
        perspective="A",
        fog_of_war=True,
        seen_opp_sprites=seen_ids2,
        seen_opp_skills=seen_skills_by_id2,
    )
    assert int(state2["sprite_ids"][7]) > 0, "退回板凳的已见敌方精灵不应在雾战编码中消失"


def test_switch_history_lives_and_alive_count_recovery(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
) -> None:
    """回归测试：我方换宠历史、双方魔力值自动同步，以及未出场存活数可恢复且不误复活已阵亡敌宠。"""
    own_team = sample_species_and_skills[:2]
    opp_a = sample_species_and_skills[2]
    opp_b = sample_species_and_skills[1]

    shadow = LiveShadowBattle(
        factory,
        own_team,
        lead_index=0,
        opp_team_size=6,
        opp_lead=opp_a["name"],
    )

    # 主动换宠：0 -> 1
    shadow.sync(advance_turn=True, own_active_index=1)
    assert shadow.battle.player_a.last_switched_out_index == 0
    assert shadow.battle.player_a.consec_voluntary_switches == 1

    # 留在场上推进回合：清空连续换宠计数
    shadow.sync(advance_turn=True, own_active_index=1)
    assert shadow.battle.player_a.last_switched_out_index == -1
    assert shadow.battle.player_a.consec_voluntary_switches == 0

    # 标记敌方首发阵亡 + 换上第二只 + 存活数误降再恢复
    shadow.sync(opp_fainted_names=[opp_a["name"]], opp_active_name=opp_b["name"], opp_alive_count=3)
    assert shadow.snapshot()["opp_alive_count"] == 3
    assert shadow.snapshot()["opp_lives"] == 1  # 4 - 3 fainted = 1

    # 回调存活数到 5：仅恢复未出场占位，绝不复活已见阵亡的 opp_a
    shadow.sync(opp_alive_count=5)
    assert shadow.snapshot()["opp_alive_count"] == 5
    assert shadow.battle.player_b.team[0].is_fainted is True
    assert shadow.snapshot()["opp_lives"] == 3  # 4 - 1 fainted = 3


def test_abnormal_aliases_and_hud_quick_abnormals(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
) -> None:
    """回归测试：异常别名（剧毒/晕眩）正确归一，且 HUD 快捷异常按钮均能被后端识别。"""
    import importlib.util

    own_team = sample_species_and_skills[:2]
    opp_a = sample_species_and_skills[2]
    shadow = LiveShadowBattle(factory, own_team, opp_lead=opp_a["name"])

    warnings = shadow.sync(
        own_abnormals={"剧毒": 2, "晕眩": 1},
        opp_abnormals={"中毒": 3},
    )
    assert warnings == []
    assert shadow.battle.player_a.active.get_stacks("中毒") == 2
    assert shadow.battle.player_a.active.get_stacks("眩晕") == 1
    assert shadow.battle.player_b.active.get_stacks("中毒") == 3

    # 通过别名传 0 应能正确清除对应异常
    warnings_clear = shadow.sync(own_abnormals={"剧毒": 0, "晕眩": 0})
    assert warnings_clear == []
    assert shadow.battle.player_a.active.get_stacks("中毒") == 0
    assert shadow.battle.player_a.active.get_stacks("眩晕") == 0


def test_simulate_turn_preserves_first_turn_number_and_entry_turn(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
) -> None:
    """回归测试：首回合推演时引擎以 turn=1 结算且双方首发 entry_turn=1，推演结束后推进至 T2。"""
    own_team = sample_species_and_skills[:2]
    opp_a = sample_species_and_skills[2]
    shadow = LiveShadowBattle(factory, own_team, opp_lead=opp_a["name"])

    assert shadow.battle.turn == 1
    assert shadow.battle.player_a.active.entry_turn == 1
    assert shadow.battle.player_b.active.entry_turn == 1

    observed_turns: list[int] = []
    orig_execute = shadow.battle.execute_turn

    def _spy_execute(*args, **kwargs):
        rec = orig_execute(*args, **kwargs)
        observed_turns.append(shadow.battle.turn)
        return rec

    shadow.battle.execute_turn = _spy_execute  # type: ignore[method-assign]
    shadow.simulate_turn(own_kind="gather", opp_kind="gather")

    assert observed_turns == [1], f"首回合结算期间 battle.turn 应为 1，实际为 {observed_turns}"
    assert shadow.battle.turn == 2


def test_sync_replace_abnormals_clears_absent_but_preserves_on_none(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
) -> None:
    """HUD 权威异常覆写：replace_abnormals=True 时空字典清空旧异常，None 则保持不动。"""
    own_team = sample_species_and_skills[:2]
    opp_a = sample_species_and_skills[2]
    shadow = LiveShadowBattle(factory, own_team, opp_lead=opp_a["name"])

    shadow.sync(
        own_abnormals={"灼烧": 2, "中毒": 1},
        opp_abnormals={"冻结": 3},
        replace_abnormals=True,
    )
    assert shadow.battle.player_a.active.get_stacks("灼烧") == 2
    assert shadow.battle.player_a.active.get_stacks("中毒") == 1
    assert shadow.battle.player_b.active.get_stacks("冻结") == 3

    # HUD 读到我方无异常（{}）、敌方仅剩中毒 1 层 -> 自动清除旧的灼烧/冻结
    shadow.sync(
        own_abnormals={},
        opp_abnormals={"中毒": 1},
        replace_abnormals=True,
    )
    assert shadow.battle.player_a.active.get_stacks("灼烧") == 0
    assert shadow.battle.player_a.active.get_stacks("中毒") == 0
    assert shadow.battle.player_b.active.get_stacks("冻结") == 0
    assert shadow.battle.player_b.active.get_stacks("中毒") == 1

    # 识别器未运行（None）时，即使 replace_abnormals=True 也不应误清已有异常
    shadow.sync(own_abnormals=None, opp_abnormals=None, replace_abnormals=True)
    assert shadow.battle.player_b.active.get_stacks("中毒") == 1


def test_sync_marks_and_statuses_override_and_replace(
    factory: SimFactory,
    sample_species_and_skills: list[dict],
) -> None:
    """HUD 权威印记与特殊状态覆写：支持别名归一、权威清空、None 保持不动及「禁足」同步到 locked_turns。"""
    own_team = sample_species_and_skills[:2]
    opp_a = sample_species_and_skills[2]
    shadow = LiveShadowBattle(factory, own_team, opp_lead=opp_a["name"])

    w = shadow.sync(
        own_marks={"攻击印记": 2, "风起印记": 1},
        opp_marks={"棘刺印记": 3, "中毒印记": 2},
        own_statuses={"禁足": 1, "迅捷": 1},
        opp_statuses={"禁足": 2},
        replace_abnormals=True,
    )
    assert w == []
    assert shadow.battle.globals.get_mark_by_name("A", "攻击印记").stacks == 2
    assert shadow.battle.globals.get_mark_by_name("A", "风起").stacks == 1
    assert shadow.battle.globals.get_mark_by_name("B", "棘刺").stacks == 3
    assert shadow.battle.globals.get_mark_by_name("B", "中毒印记").stacks == 2
    assert shadow.battle.player_a.active.locked_turns == 1
    assert shadow.battle.player_b.active.locked_turns == 2

    # 权威清空我方印记/禁足，敌方仅保留中毒印记 1 层
    shadow.sync(
        own_marks={},
        opp_marks={"中毒印记": 1},
        own_statuses={},
        opp_statuses={"先手": 1},
        replace_abnormals=True,
    )
    assert shadow.battle.globals.mark_effects["A"] == []
    assert [m.name for m in shadow.battle.globals.mark_effects["B"]] == ["中毒印记"]
    assert shadow.battle.globals.get_mark_by_name("B", "中毒印记").stacks == 1
    assert shadow.battle.player_a.active.locked_turns == 0
    assert shadow.battle.player_b.active.locked_turns == 0

    # None 不应清空既有印记
    shadow.sync(opp_marks=None, replace_abnormals=True)
    assert shadow.battle.globals.get_mark_by_name("B", "中毒印记").stacks == 1


def test_advisor_step_and_undo_api_with_presync(
    tmp_path: Path,
    sample_species_and_skills: list[dict],
    tiny_spire_model: SpireBattleNet,
) -> None:
    """回归测试：/api/advisor/step 携带 own(bench_updates=None) 与 opp(active_form/active_bloodline) 正常推演并可撤销。"""
    pytest.importorskip("fastapi")
    from backend.api import schemas
    from backend.api.main import (
        advisor_sessions,
        create_advisor_session,
        step_advisor_session,
        undo_advisor_step,
    )

    ckpt = tmp_path / "tiny_spire_step.pt"
    tiny_spire_model.save(str(ckpt))

    own_team = [
        schemas.SpriteSelection(name=s["name"], skills=s["skills"], bloodline=None, form="")
        for s in sample_species_and_skills[:2]
    ]
    opp_a = sample_species_and_skills[2]

    created = create_advisor_session(
        schemas.AdvisorSessionCreateRequest(
            team=own_team,
            lead_index=0,
            opp_team_size=6,
            opp_lead=opp_a["name"],
            model_path=str(ckpt),
            top_k=3,
            recommend=True,
        )
    )
    session_id = created["session_id"]

    try:
        stepped = step_advisor_session(
            schemas.AdvisorStepRequest(
                session_id=session_id,
                own=schemas.AdvisorOwnSync(
                    active_index=0,
                    hp_pct=95.0,
                    energy=10,
                    abnormals={"剧毒": 1},
                    skills=own_team[0].skills,
                ),
                opp=schemas.AdvisorOppSync(
                    active_name=opp_a["name"],
                    active_form="",
                    active_bloodline=None,
                    hp_pct=90.0,
                    energy=10,
                    revealed_skills=[opp_a["skills"][0]],
                ),
                weather="雨天",
                own_kind="skill",
                own_skill_name=own_team[0].skills[0],
                opp_active_name=opp_a["name"],
                opp_kind="skill",
                opp_skill_name=opp_a["skills"][0],
                top_k=3,
                recommend=True,
            )
        )
        assert stepped["state"]["turn"] == 2
        assert stepped["state"]["can_undo"] is True
        assert stepped["advice"] is not None
        assert len(stepped["sim_events"]) > 0

        undone = undo_advisor_step(
            schemas.AdvisorUndoRequest(session_id=session_id, top_k=3, recommend=True)
        )
        assert undone["state"]["turn"] == 1
        assert undone["state"]["can_undo"] is False
    finally:
        advisor_sessions.pop(session_id, None)
