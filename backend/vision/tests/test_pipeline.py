"""backend/vision/tests/test_pipeline.py — 视觉追踪管道（稳定原语、候选融合、语义推断、事件驱动 FSM）单元测试。"""

from __future__ import annotations

import pytest

from backend.vision.pipeline import (
    BattleFlowFSM,
    BattlePhase,
    CandidateFusionScorer,
    CommittedBaseline,
    ElapsedGate,
    ForcedSwitchRequired,
    FrameObservation,
    LeadTeamDetected,
    MatchEnded,
    MidturnStateChanged,
    MonotonicBallFilter,
    OwnSkillsUpdated,
    SceneKind,
    SideSnapshot,
    SideVitals,
    StableSignal,
    TransitionInferer,
    TurnCommitted,
    TurnEventBuffer,
)
from scripts import battle_fsm as legacy_battle_fsm
from scripts import hud_ocr


# ── 1. Stabilizer 原语测试 ────────────────────────────────────────────────────


def test_monotonic_ball_filter_ignores_unstable_and_never_decreases() -> None:
    f = MonotonicBallFilter(window=3, max_fainted=4)
    assert f.update(2, is_stable=False) == 0
    assert f.update(1, is_stable=True) == 0  # 单帧不足 2 帧不更新
    assert f.update(1, is_stable=True) == 1
    assert f.update(0, is_stable=True) == 1  # 单调非递减
    assert f.update(3, is_stable=True) == 1  # 中值 [1, 0, 3] -> 1
    assert f.update(3, is_stable=True) == 3  # 中值 [0, 3, 3] -> 3


def test_stable_signal_and_elapsed_gate() -> None:
    sig: StableSignal[tuple[str, int]] = StableSignal(min_frames=2)
    assert not sig.update(("A", 100))
    assert sig.update(("A", 100))
    assert sig.is_stable and sig.count == 2
    assert not sig.update(("A", 90))
    assert sig.count == 1

    gate = ElapsedGate()
    assert not gate.active
    gate.start_if_inactive(10.0)
    assert not gate.reached(12.0, 3.0)
    assert gate.reached(13.5, 3.0)
    assert gate.max_elapsed_s == pytest.approx(3.5)
    gate.reset(keep_max=True)
    assert not gate.active
    assert gate.max_elapsed_s == pytest.approx(3.5)


# ── 2. 统一候选融合器 & hud_ocr 兼容仲裁测试 ─────────────────────────────────


def test_fusion_scorer_agreement_and_form_upgrade() -> None:
    scorer = CandidateFusionScorer()

    res_agree = scorer.fuse(
        ocr_name="风暴战犬",
        ocr_score=0.95,
        vis_names=["风暴战犬"],
        vis_score=0.80,
        vis_gap=0.20,
        is_sprite=True,
        base_name_fn=hud_ocr._base_sprite_name,
    )
    assert res_agree.status == "vision_agree"
    assert res_agree.final_name == "风暴战犬"
    assert res_agree.final_score == pytest.approx(0.95)
    assert res_agree.ranked[0].name == "风暴战犬"

    res_form = scorer.fuse(
        ocr_name="火花",
        ocr_score=0.92,
        vis_names=["火花（炫彩）"],
        vis_score=0.70,
        vis_gap=0.15,
        is_sprite=True,
        base_name_fn=hud_ocr._base_sprite_name,
    )
    assert res_form.status == "vision_form_upgrade"
    assert res_form.final_name == "火花（炫彩）"


def test_fusion_override_and_shared_icon_conflict_guard() -> None:
    # 低置信 OCR + 唯一高置信视觉 → 覆写
    status, name, score, note = hud_ocr._arbitrate_ocr_vision(
        "火球",
        0.72,
        ["烈焰冲锋"],
        0.82,
        0.16,
        is_sprite=False,
    )
    assert status == "vision_override_low_ocr"
    assert name == "烈焰冲锋"
    assert score == pytest.approx(0.82)
    assert note is None

    # 共享图标多候选且无法消歧 → 禁止盲目覆写，上报冲突
    status2, name2, _score2, note2 = hud_ocr._arbitrate_ocr_vision(
        "火球",
        0.72,
        ["技能甲", "技能乙"],
        0.85,
        0.18,
        is_sprite=False,
        ocr_raw_text="完全无关",
    )
    assert status2 == "vision_conflict"
    assert name2 == "火球"
    assert note2 is not None and "视觉候选" in note2

    # 双高分冲突 → 保留 OCR 并告警
    status3, name3, _score3, note3 = hud_ocr._arbitrate_ocr_vision(
        "风暴战犬",
        0.96,
        ["深渊罗隐"],
        0.75,
        0.15,
        is_sprite=True,
    )
    assert status3 == "vision_conflict"
    assert name3 == "风暴战犬"
    assert note3 is not None and "深渊罗隐" in note3


# ── 3. TransitionInferer 语义推断测试 ─────────────────────────────────────────


def test_inferer_leader_evolution_and_midturn_detection() -> None:
    inferer = TransitionInferer(leader_sprite_names={"风暴战犬", "深渊罗隐"})
    baseline = CommittedBaseline(
        turn=1,
        own=SideSnapshot(name="火神", raw_name="火神", hp=300, max_hp=400, hp_pct=75.0, energy=4),
        opp=SideSnapshot(name="迪莫", raw_name="迪莫", hp_pct=80.0, energy=3),
    )

    # 路径 1：命中首领形态名表
    is_l, ev_to = inferer.detect_leader_evolution(
        "own",
        SideVitals(name="风暴战犬", raw_name="风暴战犬"),
        baseline,
        already_evolved=False,
    )
    assert is_l and ev_to == "风暴战犬"

    # 路径 2：长无 HUD 首领化动画 + 未换宠 + 满血上限变化 >= 8
    is_l2, ev_to2 = inferer.detect_leader_evolution(
        "own",
        SideVitals(name="火神", raw_name="火神", hp=450, max_hp=520),
        baseline,
        already_evolved=False,
        no_hud_gap_s=6.0,
        has_switch=False,
        fainted_unchanged=True,
    )
    assert is_l2 and ev_to2 is None

    # 显著变化过滤敌方 1%~2% 抖动
    jitter_opp = SideSnapshot(name="迪莫", hp_pct=78.5, energy=3)
    assert not inferer.is_major_vitals_change(baseline.own, jitter_opp, baseline)
    real_opp = SideSnapshot(name="迪莫", hp_pct=75.0, energy=3)
    assert inferer.is_major_vitals_change(baseline.own, real_opp, baseline)

    # 中盘我方道具（能量正向跳变）与敌方愿力（血量+10%以上）
    ev_item = inferer.detect_midturn_item_or_wish(
        SideSnapshot(name="火神", hp=300, energy=6),
        baseline.opp,
        ("火神", 300, 4),
        ("迪莫", 80.0, 3),
        saw_decision_ui_gone=False,
        opp_leader_evolved=False,
    )
    assert ev_item == MidturnStateChanged(reason="道具后重算", mark_item_used=True)

    ev_wish = inferer.detect_midturn_item_or_wish(
        baseline.own,
        SideSnapshot(name="迪莫", hp_pct=95.0, energy=3),
        ("火神", 300, 4),
        ("迪莫", 80.0, 3),
        saw_decision_ui_gone=False,
        opp_leader_evolved=False,
    )
    assert ev_wish == MidturnStateChanged(reason="敌方愿力后重算", mark_opp_wish_used=True)


# ── 4. BattleFlowFSM 无头事件流端到端测试 ─────────────────────────────────────


def _make_dummy_fsm() -> BattleFlowFSM:
    dummy_layout = {
        "own_status": (0.0, 0.0, 0.3, 0.2),
        "opp_status": (0.7, 0.0, 1.0, 0.2),
        "own_balls": (0.0, 0.0, 0.3, 0.1),
        "opp_balls": (0.7, 0.0, 1.0, 0.1),
        "lead_team": (0.0, 0.2, 0.3, 0.8),
        "own_skills": (0.0, 0.3, 0.3, 0.9),
    }
    return BattleFlowFSM(
        known_sprites=["火神", "风暴战犬", "水蓝蓝", "迪莫"],
        known_skills=["烈焰冲锋", "聚能", "水击炮"],
        layout=dummy_layout,
        leader_sprite_names={"风暴战犬"},
        engine=object(),  # step_observation 不触发真实 OCR
        no_hud_end_seconds=18.0,
        min_turn_gap_seconds=3.0,
    )


def test_fsm_headless_lifecycle_lead_commit_midturn_forced_switch_and_end() -> None:
    fsm = _make_dummy_fsm()

    # 1. 选首发识别
    lead_sprites = tuple(
        hud_ocr.RecognizedSprite(name=n, raw_text=n, score=1.0, y_center=float(i * 50), max_hp=400)
        for i, n in enumerate(["火神", "水蓝蓝", "迪莫", "风暴战犬"])
    )
    evs = fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=0.5,
            scene=SceneKind.LEAD_SELECT,
            hud_diff=0.0,
            lead_team=lead_sprites,
        )
    )
    assert fsm.phase == BattlePhase.LEAD_SELECT
    assert any(isinstance(e, LeadTeamDetected) for e in evs)

    # 2. 首回合开场提交（带技能栏扫描）
    skills = (
        hud_ocr.RecognizedSkill(name="烈焰冲锋", raw_text="烈焰冲锋", score=1.0, y_center=10.0, slot_index=0),
    )
    evs = fsm.step_observation(
        FrameObservation(
            frame_index=2,
            timestamp_s=2.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=1.0,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=4),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
            decision_ui_ready=True,
            corner_energy=4,
            ocr_ran=True,
            scanned_own_skills=skills,
        )
    )
    assert fsm.phase == BattlePhase.TURN_DECISION
    assert fsm.turn == 1
    assert any(isinstance(e, TurnCommitted) for e in evs)
    assert fsm.get_own_skills("火神") == ["烈焰冲锋", None, None, None]

    # 3. 决策阶段补扫第 2 个技能 → 触发 OwnSkillsUpdated
    evs = fsm.step_observation(
        FrameObservation(
            frame_index=3,
            timestamp_s=2.6,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=4),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
            decision_ui_ready=True,
            corner_energy=4,
            ocr_ran=True,
            scanned_own_skills=(
                hud_ocr.RecognizedSkill(name="水击炮", raw_text="水击炮", score=1.0, y_center=30.0, slot_index=1),
            ),
        )
    )
    assert any(isinstance(e, OwnSkillsUpdated) for e in evs)

    # 4. 播报技能 → 进入 ACTION_RESOLVING，静默 >=1.1s 且回到决策态后提交第 2 回合
    toast = hud_ocr.RecognizedActionToast(side="own", kind="skill", actor_name="火神", skill_name="烈焰冲锋", energy_cost=3)
    fsm.step_observation(
        FrameObservation(
            frame_index=4,
            timestamp_s=4.0,
            scene=SceneKind.BATTLE_ANIMATION,
            hud_diff=3.0,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=320, max_hp=400, hp_pct=80.0, energy=1),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=60.0, energy=4),
            toasts=(toast,),
            decision_ui_ready=False,
            ocr_ran=True,
        )
    )
    assert fsm.phase == BattlePhase.ACTION_RESOLVING

    evs = fsm.step_observation(
        FrameObservation(
            frame_index=5,
            timestamp_s=5.5,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.2,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=320, max_hp=400, hp_pct=80.0, energy=1),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=60.0, energy=4),
            decision_ui_ready=True,
            corner_energy=1,
            ocr_ran=True,
        )
    )
    commits = [e.commit for e in evs if isinstance(e, TurnCommitted)]
    assert len(commits) == 1
    assert commits[0].turn == 2
    assert commits[0].own_skill == "烈焰冲锋"
    assert fsm.phase == BattlePhase.TURN_DECISION

    # 5. 己方血量连续 2 帧归零 → 触发 ForcedSwitchRequired，换上水蓝蓝稳定 2 帧后退出强制换宠并提交第 3 回合
    for f_i, ts in ((6, 7.0), (7, 7.5)):
        evs = fsm.step_observation(
            FrameObservation(
                frame_index=f_i,
                timestamp_s=ts,
                scene=SceneKind.BATTLE_DECISION,
                hud_diff=0.2,
                own_balls_raw=1,
                opp_balls_raw=0,
                own=SideVitals(name="火神", raw_name="火神", hp=0, max_hp=400, hp_pct=0.0, energy=1),
                opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=60.0, energy=4),
                decision_ui_ready=True,
                ocr_ran=True,
            )
        )
    assert fsm.phase == BattlePhase.FORCED_SWITCH
    assert any(isinstance(e, ForcedSwitchRequired) for e in evs)

    all_recovery_evs = []
    for f_i, ts in ((8, 9.0), (9, 9.5)):
        evs = fsm.step_observation(
            FrameObservation(
                frame_index=f_i,
                timestamp_s=ts,
                scene=SceneKind.BATTLE_DECISION,
                hud_diff=0.2,
                own_balls_raw=1,
                opp_balls_raw=0,
                own=SideVitals(name="水蓝蓝", raw_name="水蓝蓝", hp=380, max_hp=380, hp_pct=100.0, energy=1),
                opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=60.0, energy=4),
                decision_ui_ready=True,
                ocr_ran=True,
            )
        )
        all_recovery_evs.extend(evs)
    assert fsm.phase == BattlePhase.TURN_DECISION
    assert any(isinstance(e, TurnCommitted) and e.commit.own.name == "水蓝蓝" for e in all_recovery_evs)

    # 6. 持续无 HUD 超过 18s → 触发 MatchEnded
    fsm.step_observation(FrameObservation(frame_index=10, timestamp_s=20.0, scene=SceneKind.NO_HUD, hud_diff=0.0))
    assert fsm.phase == BattlePhase.TURN_DECISION  # 未超宽限期
    evs = fsm.step_observation(FrameObservation(frame_index=11, timestamp_s=39.0, scene=SceneKind.NO_HUD, hud_diff=0.0))
    assert fsm.phase == BattlePhase.MATCH_END
    assert any(isinstance(e, MatchEnded) for e in evs)


def test_legacy_scripts_battle_fsm_facade_exports() -> None:
    assert legacy_battle_fsm.BattleFlowFSM is BattleFlowFSM
    assert legacy_battle_fsm.BattlePhase is BattlePhase
    assert legacy_battle_fsm.TurnEventBuffer is TurnEventBuffer


def test_no_phantom_turn_during_mid_animation_without_decision_ui() -> None:
    """回归：技能动画持续 3~4s 且血量在动画中途暂时稳定时，绝不能在决策 UI 未回来前拆出假回合。"""
    fsm = _make_dummy_fsm()

    # Turn 1 开场
    evs = fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=1.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=4),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
            decision_ui_ready=True,
            corner_energy=4,
            ocr_ran=True,
        )
    )
    assert fsm.turn == 1
    assert len([e for e in evs if isinstance(e, TurnCommitted)]) == 1

    # t=3.0s 我方出招播报，进入动画（decision_ui_ready=False）
    toast = hud_ocr.RecognizedActionToast(side="own", kind="skill", actor_name="火神", skill_name="烈焰冲锋", energy_cost=3)
    fsm.step_observation(
        FrameObservation(
            frame_index=2,
            timestamp_s=3.0,
            scene=SceneKind.BATTLE_ANIMATION,
            hud_diff=4.0,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=1),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=70.0, energy=4),
            toasts=(toast,),
            decision_ui_ready=False,
            ocr_ran=True,
        )
    )
    assert fsm.phase == BattlePhase.ACTION_RESOLVING

    # t=4.2s ~ t=6.2s 动画仍在播放（无新播报，血量暂稳，但 decision_ui_ready=False）→ 禁止提前结算
    for idx, ts in ((3, 4.2), (4, 5.2), (5, 6.2)):
        evs = fsm.step_observation(
            FrameObservation(
                frame_index=idx,
                timestamp_s=ts,
                scene=SceneKind.BATTLE_ANIMATION,
                hud_diff=0.3,
                own_balls_raw=0,
                opp_balls_raw=0,
                own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=1),
                opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=70.0, energy=4),
                decision_ui_ready=False,
                ocr_ran=True,
            )
        )
        assert not [e for e in evs if isinstance(e, TurnCommitted)]
        assert fsm.turn == 1

    # t=7.0s 敌方反击扣血，动画结束，t=7.5s 决策 UI 真正回来 → 只提交一次 Turn 2
    evs = fsm.step_observation(
        FrameObservation(
            frame_index=6,
            timestamp_s=7.5,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.2,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=260, max_hp=400, hp_pct=65.0, energy=1),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=70.0, energy=2),
            decision_ui_ready=True,
            corner_energy=1,
            ocr_ran=True,
        )
    )
    commits = [e.commit for e in evs if isinstance(e, TurnCommitted)]
    assert len(commits) == 1
    assert commits[0].turn == 2
    assert commits[0].commit_reason == "toast_decision_ui"
    assert commits[0].own.hp == 260


def test_no_phantom_turn_after_midturn_leader_evolution() -> None:
    """回归：回合前我方首领化过场（进化后重算）吸收基线后，决策 UI 回来不得再多算一回合。"""
    fsm = _make_dummy_fsm()

    # Turn 1 开场（火神）
    fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=1.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=4),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
            decision_ui_ready=True,
            corner_energy=4,
            ocr_ran=True,
        )
    )
    assert fsm.turn == 1

    # t=3.0s ~ t=4.5s 首领进化过场（无 HUD / 决策 UI 消失 >= 2 帧）
    for idx, ts in ((2, 3.0), (3, 4.0)):
        fsm.step_observation(
            FrameObservation(
                frame_index=idx,
                timestamp_s=ts,
                scene=SceneKind.NO_HUD,
                hud_diff=8.0,
                decision_ui_ready=False,
                ocr_ran=True,
            )
        )

    # t=6.0s ~ t=7.6s 进化过场+出招结束后变为风暴战犬，决策 UI 回来：应精准推进到 Turn 2（且只提交 1 次，无重复假回合）
    all_evs = []
    for idx, ts in ((4, 6.0), (5, 6.8), (6, 7.6), (7, 11.5)):
        all_evs.extend(
            fsm.step_observation(
                FrameObservation(
                    frame_index=idx,
                    timestamp_s=ts,
                    scene=SceneKind.BATTLE_DECISION,
                    hud_diff=0.2,
                    own_balls_raw=0,
                    opp_balls_raw=0,
                    own=SideVitals(name="风暴战犬", raw_name="风暴战犬", hp=480, max_hp=520, hp_pct=92.3, energy=4),
                    opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
                    decision_ui_ready=True,
                    corner_energy=4,
                    ocr_ran=True,
                )
            )
        )
    commits = [e.commit for e in all_evs if isinstance(e, TurnCommitted)]
    assert len(commits) == 1
    assert commits[0].turn == 2
    assert commits[0].own_evolved_to == "风暴战犬"
    assert not any(isinstance(e, MidturnStateChanged) for e in all_evs)
    assert fsm.turn == 2

    # 下一回合：玩家聚能（能量 4→8）且挨打掉血（480→300），即便漏检 UI 消失也应推进到 Turn 3，绝不能误判为“道具后重算”
    evs_turn3 = []
    for idx, ts in ((8, 15.5), (9, 16.2)):
        evs_turn3.extend(
            fsm.step_observation(
                FrameObservation(
                    frame_index=idx,
                    timestamp_s=ts,
                    scene=SceneKind.BATTLE_DECISION,
                    hud_diff=0.2,
                    own_balls_raw=0,
                    opp_balls_raw=0,
                    own=SideVitals(name="风暴战犬", raw_name="风暴战犬", hp=300, max_hp=520, hp_pct=57.7, energy=8),
                    opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
                    decision_ui_ready=True,
                    corner_energy=8,
                    ocr_ran=True,
                )
            )
        )
    commits3 = [e.commit for e in evs_turn3 if isinstance(e, TurnCommitted)]
    assert len(commits3) == 1
    assert commits3[0].turn == 3
    assert not any(isinstance(e, MidturnStateChanged) and e.reason == "道具后重算" for e in evs_turn3)
    assert fsm.turn == 3


def test_single_frame_decision_ui_flicker_does_not_latch_gone() -> None:
    """回归：决策阶段单帧 decision_ui_ready=False 抖动不得锁存 saw_decision_ui_gone，避免误触发 fallback 提交。"""
    fsm = _make_dummy_fsm()

    fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=1.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=4),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
            decision_ui_ready=True,
            corner_energy=4,
            ocr_ran=True,
        )
    )
    assert fsm.turn == 1

    # 单帧漏检 decision_ui_ready=False
    fsm.step_observation(
        FrameObservation(
            frame_index=2,
            timestamp_s=4.5,
            scene=SceneKind.BATTLE_ANIMATION,
            hud_diff=0.2,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=4),
            opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
            decision_ui_ready=False,
            ocr_ran=True,
        )
    )
    assert fsm._ctx.saw_decision_ui_gone is False

    # 下一帧恢复 decision_ui_ready=True，即使此时有非回合性的数值变化（如道具/读数修正），也不会走 fallback_decision_ui
    evs = []
    for idx, ts in ((3, 5.2), (4, 5.9)):
        evs.extend(
            fsm.step_observation(
                FrameObservation(
                    frame_index=idx,
                    timestamp_s=ts,
                    scene=SceneKind.BATTLE_DECISION,
                    hud_diff=0.2,
                    own_balls_raw=0,
                    opp_balls_raw=0,
                    own=SideVitals(name="火神", raw_name="火神", hp=400, max_hp=400, hp_pct=100.0, energy=6),
                    opp=SideVitals(name="迪莫", raw_name="迪莫", hp_pct=100.0, energy=4),
                    decision_ui_ready=True,
                    corner_energy=6,
                    ocr_ran=True,
                )
            )
        )
    assert not any(isinstance(e, TurnCommitted) for e in evs)
    assert fsm.turn == 1


def test_parse_toast_lines_relaxed_regex_and_unmatched() -> None:
    from backend.vision.pipeline.inferer import parse_toast_lines

    unmatched: list[str] = []
    toasts = parse_toast_lines(
        "own",
        [
            "•火神便出了★3烈焰冲锋!",
            "迪莫使出水击炮",
            "完全无关的界面文案",
        ],
        known_sprites=["火神", "迪莫"],
        known_skills=["烈焰冲锋", "水击炮"],
        base_map={"火神": "火神", "迪莫": "迪莫"},
        unmatched_out=unmatched,
    )
    assert len(toasts) == 2
    assert toasts[0].actor_name == "火神"
    assert toasts[0].skill_name == "烈焰冲锋"
    assert toasts[0].energy_cost == 3
    assert toasts[1].actor_name == "迪莫"
    assert toasts[1].skill_name == "水击炮"
    assert unmatched == ["完全无关的界面文案"]
