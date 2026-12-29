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


def test_action_menu_detector_fallback_and_real_samples(tmp_path) -> None:
    from pathlib import Path
    from PIL import Image
    from backend.vision.pipeline.ui_detector import ActionMenuDetector

    empty_det = ActionMenuDetector(template_dir=tmp_path)
    assert not empty_det.available
    blank = Image.new("RGB", (1280, 720), (30, 30, 30))
    assert empty_det.detect(blank) is None

    det = ActionMenuDetector()
    if not det.available:
        pytest.skip("OpenCV or UI templates unavailable")

    assert det.detect(blank).ready is False

    pos_path = Path("logs/hud_ocr/calibration_preview_1600x1200.png")
    if pos_path.is_file():
        pos_img = Image.open(pos_path).convert("RGB")
        res = det.detect(pos_img)
        assert res is not None and res.ready is True and res.hits >= 3
        pos_711 = pos_img.resize((int(round(pos_img.width * 711 / 1200)), 711))
        res_711 = det.detect(pos_711)
        assert res_711 is not None and res_711.ready is True and res_711.hits >= 3

    for neg_p in (Path("logs/wgc_test.png"), Path("logs/pw_test.png")):
        if neg_p.is_file():
            neg_res = det.detect(Image.open(neg_p).convert("RGB"))
            assert neg_res is not None and neg_res.ready is False


def test_parse_own_status_prefers_lead_team_and_leader_exact() -> None:
    from backend.vision.pipeline.extractor import FrameExtractor

    ext = FrameExtractor(
        known_sprites=["恶魔狼", "音速犬", "风暴战犬", "化蝶", "巨噬针鼹", "卡瓦重", "黑猫巫师", "巨噬兽"],
        known_skills=[],
        layout={},
        engine=object(),
    )
    roster = ["恶魔狼", "音速犬", "化蝶", "巨噬针鼹", "卡瓦重", "黑猫巫师"]

    # 密集汉字错字/截断：优先只在 6 宠阵容内宽松匹配，精准锁回巨噬针鼹
    v1 = ext._parse_own_status_lines([("巨噬针服", 10.0), ("405/405", 25.0)], own_team_names=roster)
    assert v1.name == "巨噬针鼹"
    v2 = ext._parse_own_status_lines([("巨噬针", 10.0), ("405/405", 25.0)], own_team_names=roster)
    assert v2.name == "巨噬针鼹"

    # 首领进化新形态不在初始 6 宠阵容中，全库精确匹配仍可命中
    v3 = ext._parse_own_status_lines([("风暴战犬", 10.0), ("152/366", 25.0)], own_team_names=roster)
    assert v3.name == "风暴战犬"


def test_forced_switch_recovery_waits_for_new_sprite_energy_and_drops_stale() -> None:
    """回归：强制换宠恢复帧若漏读新宠能量，不得继承阵亡宠的旧能量提前提交。"""
    from backend.vision.pipeline.types import BattlePhase

    fsm = _make_dummy_fsm()
    # T1 开局：卡瓦重 10 费在场
    fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=1.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="卡瓦重", raw_name="卡瓦重", hp=121, max_hp=301, hp_pct=40.2, energy=7),
            opp=SideVitals(name="燃薪虫", raw_name="燃薪虫", hp_pct=55.0, energy=5),
            decision_ui_ready=True,
            corner_energy=7,
            ocr_ran=True,
        )
    )
    assert fsm.turn == 1

    # 卡瓦重阵亡，进入 FORCED_SWITCH
    for idx, ts in ((2, 5.0), (3, 5.6)):
        fsm.step_observation(
            FrameObservation(
                frame_index=idx,
                timestamp_s=ts,
                scene=SceneKind.BATTLE_DECISION,
                hud_diff=0.2,
                own_balls_raw=1,
                opp_balls_raw=0,
                own=SideVitals(name="卡瓦重", raw_name="卡瓦重", hp=0, max_hp=301, hp_pct=0.0, energy=7),
                opp=SideVitals(name="燃薪虫", raw_name="燃薪虫", hp_pct=48.0, energy=5),
                decision_ui_ready=False,
                ocr_ran=True,
            )
        )
    assert fsm.phase == BattlePhase.FORCED_SWITCH

    # 换上音速犬第一帧：decision_ui_ready=True，但能量漏读（None），不应继承卡瓦重的 7 费提交
    evs_missing_energy = fsm.step_observation(
        FrameObservation(
            frame_index=4,
            timestamp_s=8.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=1.0,
            own_balls_raw=1,
            opp_balls_raw=0,
            own=SideVitals(name="音速犬", raw_name="音速犬", hp=148, max_hp=366, hp_pct=40.4, energy=None),
            opp=SideVitals(name="燃薪虫", raw_name="燃薪虫", hp_pct=48.0, energy=5),
            decision_ui_ready=True,
            ocr_ran=True,
        )
    )
    assert not any(isinstance(e, TurnCommitted) for e in evs_missing_energy)
    assert fsm.own.energy is None

    # 下一帧读到真实能量 0：立即以 own_energy=0 恢复提交
    evs_ready = fsm.step_observation(
        FrameObservation(
            frame_index=5,
            timestamp_s=8.7,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.2,
            own_balls_raw=1,
            opp_balls_raw=0,
            own=SideVitals(name="音速犬", raw_name="音速犬", hp=148, max_hp=366, hp_pct=40.4, energy=0),
            opp=SideVitals(name="燃薪虫", raw_name="燃薪虫", hp_pct=48.0, energy=1),
            decision_ui_ready=True,
            corner_energy=0,
            ocr_ran=True,
        )
    )
    commits = [e for e in evs_ready if isinstance(e, TurnCommitted)]
    assert len(commits) == 1
    assert commits[0].commit.sync_payload["own"]["active_name"] == "音速犬"
    assert commits[0].commit.sync_payload["own"]["energy"] == 0


def test_gather_excluded_from_seen_opp_skills_and_single_char_toast_filtered() -> None:
    """回归：敌方「聚能」不写入 seen_opp_skills；单字未知技能播报（如「了」）直接丢弃。"""
    from backend.vision.pipeline.inferer import parse_toast_lines
    from scripts import hud_ocr

    unmatched: list[str] = []
    toasts = parse_toast_lines(
        "own",
        ["黑猫巫师使出了", "黑猫巫师使出聚能"],
        known_sprites=["黑猫巫师"],
        known_skills=["魔能爆"],
        base_map={"黑猫巫师": "黑猫巫师"},
        unmatched_out=unmatched,
    )
    assert [t.skill_name for t in toasts] == ["聚能"]
    assert "黑猫巫师使出了" in unmatched

    fsm = _make_dummy_fsm()
    fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=1.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="音速犬", raw_name="音速犬", hp=366, max_hp=366, hp_pct=100.0, energy=10),
            opp=SideVitals(name="咔咔鸟", raw_name="咔咔鸟", hp_pct=100.0, energy=5),
            decision_ui_ready=True,
            ocr_ran=True,
        )
    )
    fsm.step_observation(
        FrameObservation(
            frame_index=2,
            timestamp_s=5.0,
            scene=SceneKind.BATTLE_ANIMATION,
            hud_diff=2.0,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="音速犬", raw_name="音速犬", hp=366, max_hp=366, hp_pct=100.0, energy=5),
            opp=SideVitals(name="咔咔鸟", raw_name="咔咔鸟", hp_pct=70.0, energy=10),
            toasts=(
                hud_ocr.RecognizedActionToast(side="opp", kind="skill", actor_name="咔咔鸟", skill_name="聚能", raw_text="咔咔鸟使出聚能"),
            ),
            decision_ui_ready=False,
            ocr_ran=True,
        )
    )
    for idx, ts in ((3, 6.0), (4, 6.6)):
        fsm.step_observation(
            FrameObservation(
                frame_index=idx,
                timestamp_s=ts,
                scene=SceneKind.BATTLE_DECISION,
                hud_diff=0.1,
                own_balls_raw=0,
                opp_balls_raw=0,
                own=SideVitals(name="音速犬", raw_name="音速犬", hp=366, max_hp=366, hp_pct=100.0, energy=5),
                opp=SideVitals(name="咔咔鸟", raw_name="咔咔鸟", hp_pct=70.0, energy=10),
                decision_ui_ready=True,
                ocr_ran=True,
            )
        )
    assert "聚能" not in fsm._ctx.seen_opp_skills.get("咔咔鸟", [])


def test_opponent_long_think_after_pivot_skill_does_not_auto_advance() -> None:
    """回归：对手使用脱离/换宠技后长思考（>6.5s）期间 decision_ui_ready=False，绝不得提前推进回合。"""
    from scripts import hud_ocr

    fsm = _make_dummy_fsm()
    fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=1.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="月牙雪熊", raw_name="月牙雪熊", hp=409, max_hp=435, hp_pct=94.0, energy=10),
            opp=SideVitals(name="裘卡", raw_name="裘卡", hp_pct=100.0, energy=10),
            decision_ui_ready=True,
            corner_energy=10,
            ocr_ran=True,
        )
    )
    assert fsm.turn == 1

    # 对手先手「恶意逃离」后进入长思考，右下角操作菜单未出现（decision_ui_ready=False）
    evs_mid: list[object] = []
    evs_mid.extend(
        fsm.step_observation(
            FrameObservation(
                frame_index=2,
                timestamp_s=5.0,
                scene=SceneKind.BATTLE_ANIMATION,
                hud_diff=2.0,
                own_balls_raw=0,
                opp_balls_raw=0,
                own=SideVitals(name="月牙雪熊", raw_name="月牙雪熊", hp=409, max_hp=435, hp_pct=94.0, energy=10),
                opp=SideVitals(name="裘卡", raw_name="裘卡", hp_pct=100.0, energy=9),
                toasts=(
                    hud_ocr.RecognizedActionToast(
                        side="opp", kind="skill", actor_name="裘卡", skill_name="恶意逃离", energy_cost=1, raw_text="裘卡使出★1恶意逃离"
                    ),
                ),
                decision_ui_ready=False,
                ocr_ran=True,
            )
        )
    )
    # 模拟对手持续思考 15 秒，期间双方血量/能量静止且无新播报
    for idx, ts in ((3, 8.0), (4, 12.0), (5, 16.0), (6, 20.0)):
        evs_mid.extend(
            fsm.step_observation(
                FrameObservation(
                    frame_index=idx,
                    timestamp_s=ts,
                    scene=SceneKind.BATTLE_ANIMATION,
                    hud_diff=0.1,
                    own_balls_raw=0,
                    opp_balls_raw=0,
                    own=SideVitals(name="月牙雪熊", raw_name="月牙雪熊", hp=409, max_hp=435, hp_pct=94.0, energy=10),
                    opp=SideVitals(name="裘卡", raw_name="裘卡", hp_pct=100.0, energy=9),
                    decision_ui_ready=False,
                    ocr_ran=True,
                )
            )
        )
    assert not any(isinstance(e, TurnCommitted) for e in evs_mid)
    assert fsm.turn == 1

    # 对手完成换宠且本回合结算完毕、右下角决策菜单恢复后，才正常推进至 T2
    evs_done = fsm.step_observation(
        FrameObservation(
            frame_index=7,
            timestamp_s=23.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=1.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="月牙雪熊", raw_name="月牙雪熊", hp=383, max_hp=435, hp_pct=88.0, energy=6),
            opp=SideVitals(name="机幕方舟", raw_name="机幕方舟", hp_pct=69.0, energy=10),
            decision_ui_ready=True,
            corner_energy=6,
            ocr_ran=True,
        )
    )
    assert any(isinstance(e, TurnCommitted) for e in evs_done)
    assert fsm.turn == 2


def test_stale_switch_toast_after_forced_switch_recovery_does_not_recommit() -> None:
    """回归：forced_switch_recovery 提交后，屏幕上残留的同目标换宠播报不得再次触发重复提交。"""
    from backend.vision.pipeline.types import BattlePhase
    from scripts import hud_ocr

    fsm = _make_dummy_fsm()
    fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=1.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=0,
            opp_balls_raw=0,
            own=SideVitals(name="月牙雪熊", raw_name="月牙雪熊", hp=167, max_hp=435, hp_pct=38.4, energy=6),
            opp=SideVitals(name="厉毒修萝", raw_name="厉毒修萝", hp_pct=69.0, energy=5),
            decision_ui_ready=True,
            corner_energy=6,
            ocr_ran=True,
        )
    )
    for idx, ts in ((2, 5.0), (3, 5.6)):
        fsm.step_observation(
            FrameObservation(
                frame_index=idx,
                timestamp_s=ts,
                scene=SceneKind.BATTLE_DECISION,
                hud_diff=0.2,
                own_balls_raw=1,
                opp_balls_raw=0,
                own=SideVitals(name="月牙雪熊", raw_name="月牙雪熊", hp=0, max_hp=435, hp_pct=0.0, energy=6),
                opp=SideVitals(name="厉毒修萝", raw_name="厉毒修萝", hp_pct=69.0, energy=5),
                decision_ui_ready=False,
                ocr_ran=True,
            )
        )
    assert fsm.phase == BattlePhase.FORCED_SWITCH

    # 换上雪影娃娃，触发 forced_switch_recovery（T2）
    evs_rec = fsm.step_observation(
        FrameObservation(
            frame_index=4,
            timestamp_s=9.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=1.0,
            own_balls_raw=1,
            opp_balls_raw=0,
            own=SideVitals(name="雪影娃娃", raw_name="雪影娃娃", hp=391, max_hp=391, hp_pct=100.0, energy=10),
            opp=SideVitals(name="厉毒修萝", raw_name="厉毒修萝", hp_pct=69.0, energy=5),
            decision_ui_ready=True,
            corner_energy=10,
            ocr_ran=True,
        )
    )
    assert any(isinstance(e, TurnCommitted) for e in evs_rec)
    assert fsm.turn == 2

    # 提交后 3.5 秒内屏幕仍残留「换上了雪影娃娃」播报，不得触发重复的 T3 提交
    evs_dup: list[object] = []
    for idx, ts in ((5, 9.6), (6, 13.0)):
        evs_dup.extend(
            fsm.step_observation(
                FrameObservation(
                    frame_index=idx,
                    timestamp_s=ts,
                    scene=SceneKind.BATTLE_DECISION,
                    hud_diff=0.1,
                    own_balls_raw=1,
                    opp_balls_raw=0,
                    own=SideVitals(name="雪影娃娃", raw_name="雪影娃娃", hp=391, max_hp=391, hp_pct=100.0, energy=10),
                    opp=SideVitals(name="厉毒修萝", raw_name="厉毒修萝", hp_pct=69.0, energy=5),
                    toasts=(
                        hud_ocr.RecognizedActionToast(
                            side="own", kind="switch", switch_target="雪影娃娃", raw_text="换上了雪影娃娃"
                        ),
                    ),
                    decision_ui_ready=True,
                    corner_energy=10,
                    ocr_ran=True,
                )
            )
        )
    assert not any(isinstance(e, TurnCommitted) for e in evs_dup)
    assert fsm.turn == 2


def test_zero_lives_skips_forced_switch_and_fast_ends_match() -> None:
    """回归：我方 4 点魔力值耗尽（own_balls=4 -> lives=0）时不得触发强制换宠推荐，且无 HUD 3 秒即速退。"""
    from backend.vision.pipeline.types import BattlePhase, ForcedSwitchRequired, MatchEnded

    fsm = _make_dummy_fsm()
    fsm.step_observation(
        FrameObservation(
            frame_index=1,
            timestamp_s=1.0,
            scene=SceneKind.BATTLE_DECISION,
            hud_diff=0.5,
            own_balls_raw=3,
            opp_balls_raw=1,
            own=SideVitals(name="雪影娃娃", raw_name="雪影娃娃", hp=391, max_hp=391, hp_pct=100.0, energy=10),
            opp=SideVitals(name="厉毒修萝", raw_name="厉毒修萝", hp_pct=69.0, energy=5),
            decision_ui_ready=True,
            corner_energy=10,
            ocr_ran=True,
        )
    )
    assert fsm.turn == 1

    # 雪影娃娃阵亡且第 4 点魔力值耗尽（own_balls_raw=4 -> lives=0）
    evs_faint: list[object] = []
    for idx, ts in ((2, 5.0), (3, 5.6)):
        evs_faint.extend(
            fsm.step_observation(
                FrameObservation(
                    frame_index=idx,
                    timestamp_s=ts,
                    scene=SceneKind.BATTLE_DECISION,
                    hud_diff=0.2,
                    own_balls_raw=4,
                    opp_balls_raw=1,
                    own=SideVitals(name="雪影娃娃", raw_name="雪影娃娃", hp=0, max_hp=391, hp_pct=0.0, energy=10),
                    opp=SideVitals(name="厉毒修萝", raw_name="厉毒修萝", hp_pct=69.0, energy=4),
                    decision_ui_ready=False,
                    ocr_ran=True,
                )
            )
        )
    assert fsm.own.lives == 0
    assert not any(isinstance(e, ForcedSwitchRequired) for e in evs_faint)

    # 结算界面隐藏 HUD，3.2 秒后即速退（不需等 18 秒）
    evs_end: list[object] = []
    for idx, ts in ((4, 7.0), (5, 10.2)):
        evs_end.extend(
            fsm.step_observation(
                FrameObservation(
                    frame_index=idx,
                    timestamp_s=ts,
                    scene=SceneKind.NO_HUD,
                    hud_diff=5.0,
                    ocr_ran=False,
                )
            )
        )
    assert any(isinstance(e, MatchEnded) for e in evs_end)
    assert fsm.phase == BattlePhase.MATCH_END


def test_handle_forced_switch_restores_pre_ko_lives_and_hp() -> None:
    """回归：_handle_forced_switch 仅临时同步 hp=0 与扣命后的 lives 供换宠推理，结束后必须恢复，避免后续 simulate_turn 重复扣命。"""
    import threading
    from types import SimpleNamespace
    from backend.ai.service.auto_tracker import BattleAutoTracker

    active_sp = SimpleNamespace(name="月牙雪熊", current_hp=167)
    battle = SimpleNamespace(
        player_a=SimpleNamespace(active=active_sp, lives=2),
        player_b=SimpleNamespace(lives=4),
    )
    seen_during_advise: dict[str, int] = {}

    class _FakeShadow:
        def __init__(self) -> None:
            self.battle = battle

        def sync(self, **kwargs):
            if kwargs.get("own_hp") is not None:
                self.battle.player_a.active.current_hp = kwargs["own_hp"]
            if kwargs.get("own_lives") is not None:
                self.battle.player_a.lives = kwargs["own_lives"]
            if kwargs.get("opp_lives") is not None:
                self.battle.player_b.lives = kwargs["opp_lives"]
            return []

        def advise(self, _advisor, top_k=3):
            seen_during_advise["hp"] = self.battle.player_a.active.current_hp
            seen_during_advise["own_lives"] = self.battle.player_a.lives
            seen_during_advise["opp_lives"] = self.battle.player_b.lives
            best = SimpleNamespace(label="换宠 → 雪影娃娃", prob=0.8)
            return SimpleNamespace(best_action=best, top_actions=[best], win_prob=0.35)

    tracker = BattleAutoTracker.__new__(BattleAutoTracker)
    tracker._lock = threading.Lock()
    tracker._sessions_lock = threading.Lock()
    tracker._session_id = "sid-test"
    tracker._advisor_sessions = {"sid-test": {"shadow": _FakeShadow()}}
    tracker._top_k = 3
    tracker._append_diag_log = lambda _rec: None
    tracker._set_activity = lambda *_a, **_kw: None

    fake_fsm = SimpleNamespace(
        turn=34,
        own=SimpleNamespace(name="月牙雪熊", lives=1, fainted_count=3),
        opp=SimpleNamespace(name="厉毒修萝", hp_pct=69.0, energy=5, lives=4, fainted_count=0),
    )

    tracker._handle_forced_switch(fake_fsm, advisor=object())

    # 推理瞬间看到的是阵亡后的状态（hp=0, own_lives=1）
    assert seen_during_advise == {"hp": 0, "own_lives": 1, "opp_lives": 4}
    # 推理结束后已恢复为阵亡前状态（hp=167, own_lives=2），后续 forced_switch_recovery 不会重复扣命
    assert active_sp.current_hp == 167
    assert battle.player_a.lives == 2
    assert battle.player_b.lives == 4


def test_auto_tracker_skips_duplicate_same_slot_switch_simulate_turn():
    """T31→T32（commit_wait_skills 后补读技能）与 T35→T36（forced_switch_recovery 后重复帧）
    均以同槽位 switch 提交且敌方无动作时，应跳过 simulate_turn，避免误报“我方换宠目标槽位不可用”。"""
    import threading
    from types import SimpleNamespace
    from backend.ai.service.auto_tracker import BattleAutoTracker

    active_sp = SimpleNamespace(
        name="雪影娃娃",
        current_hp=391,
        max_hp=391,
        energy=10,
        skills=[SimpleNamespace(name="超级糖果", sealed=False)],
        species=SimpleNamespace(is_leader_stage=lambda: False),
    )
    player_a = SimpleNamespace(
        active=active_sp,
        active_index=1,
        item=SimpleNamespace(is_exhausted=False),
    )
    battle = SimpleNamespace(player_a=player_a)
    sim_called: list[dict] = []
    sync_called: list[dict] = []

    class _FakeShadow:
        def __init__(self):
            self.battle = battle
            self._confirmed_own_skill_slots = {1: {0}}
            self._awaiting_own_skills = False

        def _resolve_own_index(self, *, name=None, index=None):
            return 1 if name == "雪影娃娃" else None

        def simulate_turn(self, **kwargs):
            sim_called.append(kwargs)
            return [], ["我方换宠目标槽位 1 不可用，已回退为聚能"]

        def sync(self, **kwargs):
            sync_called.append(kwargs)
            return []

        def advise(self, _advisor, top_k=3):
            best = SimpleNamespace(label="技能: 超级糖果（耗能3/威力100）", prob=0.97)
            return SimpleNamespace(best_action=best, top_actions=[best], win_prob=0.42, post_item=None)

    tracker = BattleAutoTracker.__new__(BattleAutoTracker)
    tracker._lock = threading.Lock()
    tracker._sessions_lock = threading.Lock()
    tracker._session_id = "sid-dup"
    tracker._advisor_sessions = {"sid-dup": {"shadow": _FakeShadow()}}
    tracker._top_k = 3
    tracker._commits_count = 0
    tracker._last_ocr_ms = 10
    tracker._last_cap_ms = 2
    tracker._append_diag_log = lambda _rec: None
    tracker._set_activity = lambda *_a, **_kw: None
    tracker._use_shadow_simulation = True

    commit = SimpleNamespace(
        turn=36,
        commit_reason="toast_decision_ui",
        own=SimpleNamespace(name="雪影娃娃", raw_name="雪影娃娃", hp=391, max_hp=391, energy=10),
        opp=SimpleNamespace(name="厉毒修萝", hp_pct=69.0, energy=5),
        own_skill=None,
        own_switched_to="雪影娃娃",
        opp_skill=None,
        step_payload={
            "own_kind": "switch",
            "own_switch_name": "雪影娃娃",
            "opp_kind": "gather",
            "opp_skill_name": None,
            "opp_switch_name": None,
        },
        sync_payload={
            "own": {
                "active_name": "雪影娃娃",
                "hp": 391,
                "max_hp": 391,
                "energy": 10,
                "skills": ["超级糖果"],
            },
            "opp": {"active_name": "厉毒修萝", "hp_pct": 69.0, "energy": 5},
        },
    )

    tracker._handle_commit(commit, lead_team=[], advisor=object())

    assert sim_called == []
    assert len(sync_called) == 1
    assert tracker._last_warnings == []


def test_auto_tracker_defaults_to_hud_authoritative_without_simulate_turn():
    """默认 HUD 权威模式（use_shadow_simulation=False）下，普通技能回合提交不调用 simulate_turn，
    直接幂等 sync + advise，避免影子引擎脱节污染实机状态。"""
    import threading
    from types import SimpleNamespace
    from backend.ai.service.auto_tracker import BattleAutoTracker

    active_sp = SimpleNamespace(
        name="尖嘴狐仙",
        current_hp=417,
        max_hp=417,
        energy=4,
        skills=[SimpleNamespace(name="炎枪", sealed=False)],
        species=SimpleNamespace(is_leader_stage=lambda: False),
    )
    player_a = SimpleNamespace(
        active=active_sp,
        active_index=0,
        item=SimpleNamespace(is_exhausted=False),
    )
    battle = SimpleNamespace(player_a=player_a)
    sim_called: list[dict] = []
    sync_called: list[dict] = []

    class _FakeShadow:
        def __init__(self):
            self.battle = battle
            self._confirmed_own_skill_slots = {0: {0}}
            self._awaiting_own_skills = False

        def _resolve_own_index(self, *, name=None, index=None):
            return 0 if name == "尖嘴狐仙" else None

        def simulate_turn(self, **kwargs):
            sim_called.append(kwargs)
            return [], ["不应在默认 HUD 模式下触发 simulate_turn"]

        def sync(self, **kwargs):
            sync_called.append(kwargs)
            return []

        def advise(self, _advisor, top_k=3):
            best = SimpleNamespace(label="技能: 炎枪（耗能3/威力100）", prob=0.95)
            return SimpleNamespace(best_action=best, top_actions=[best], win_prob=0.55, post_item=None)

    tracker = BattleAutoTracker(
        factory=object(),
        advisor_sessions={"sid-hud": {"shadow": _FakeShadow()}},
        is_night_fn=lambda: False,
    )
    tracker._session_id = "sid-hud"
    tracker._append_diag_log = lambda _rec: None
    tracker._set_activity = lambda *_a, **_kw: None

    commit = SimpleNamespace(
        turn=5,
        commit_reason="toast_decision_ui",
        own=SimpleNamespace(name="尖嘴狐仙", raw_name="尖嘴狐仙", hp=417, max_hp=417, energy=1),
        opp=SimpleNamespace(name="机幕方舟", hp_pct=44.0, energy=10),
        own_skill="炎枪",
        own_switched_to=None,
        opp_skill="捆缚",
        step_payload={
            "own_kind": "skill",
            "own_skill_name": "炎枪",
            "opp_active_name": "机幕方舟",
            "opp_kind": "skill",
            "opp_skill_name": "捆缚",
        },
        sync_payload={
            "own": {
                "active_name": "尖嘴狐仙",
                "hp": 417,
                "max_hp": 417,
                "energy": 1,
                "skills": ["炎枪"],
            },
            "opp": {
                "active_name": "机幕方舟",
                "hp_pct": 44.0,
                "energy": 10,
                "revealed_skills_by_sprite": {"机幕方舟": ["捆缚"]},
            },
        },
    )

    assert tracker._use_shadow_simulation is False
    tracker._handle_commit(commit, lead_team=[], advisor=object())

    assert sim_called == []
    assert len(sync_called) == 1
    assert sync_called[0]["own_energy"] == 1
    assert sync_called[0]["opp_revealed_skills_by_sprite"] == {"机幕方舟": ["捆缚"]}
    assert tracker._last_warnings == []


def test_midturn_energy_catchup_triggers_resync_without_consuming_item():
    """换宠入场首帧漏读能量（advised_own[2] is None）后，下一帧读出真实能量时应触发重算且不扣道具次数。"""
    from backend.vision.pipeline.inferer import TransitionInferer
    from backend.vision.pipeline.types import MidturnStateChanged, SideVitals

    cur_own = SideVitals(name="月牙雪熊", hp=193, max_hp=435, energy=6)
    cur_opp = SideVitals(name="厉毒修萝", hp_pct=69.0, energy=7)
    ev = TransitionInferer.detect_midturn_item_or_wish(
        cur_own,
        cur_opp,
        advised_own=("月牙雪熊", 193, None),
        advised_opp=("厉毒修萝", 69.0, 7),
        saw_decision_ui_gone=False,
        opp_leader_evolved=False,
    )
    assert ev == MidturnStateChanged(reason="补读能量后重算", mark_item_used=False)


def test_abnormal_icon_detector_matches_and_degrades_cleanly(tmp_path):
    """异常图标检测器：空目录优雅降级为 None；放入合成彩色模板后能准确命中并在空条带返回 {}。"""
    import numpy as np
    from PIL import Image

    from backend.vision.pipeline.abnormal_detector import (
        AbnormalIconDetector,
        resolve_abnormal_name_from_stem,
    )

    assert resolve_abnormal_name_from_stem("burn_v2") == "灼烧"
    assert resolve_abnormal_name_from_stem("剧毒") == "中毒"
    assert resolve_abnormal_name_from_stem("晕眩_1") == "眩晕"
    assert resolve_abnormal_name_from_stem("中毒印记") is None
    assert resolve_abnormal_name_from_stem("unknown_icon") is None

    # 空目录自动降级
    empty_det = AbnormalIconDetector(template_dir=tmp_path / "missing")
    assert empty_det.available is False
    blank = Image.new("RGB", (640, 360), (20, 24, 32))
    assert empty_det.detect(blank, (0.04, 0.11, 0.22, 0.16)) is None

    # 构造两个可区分的彩色小图标模板（灼烧=橙红斜纹，中毒=紫色十字）
    tpl_dir = tmp_path / "icons"
    tpl_dir.mkdir()
    burn = np.zeros((24, 24, 3), dtype=np.uint8)
    burn[:, :] = (30, 20, 20)
    for i in range(24):
        burn[i, i] = (255, 110, 20)
        burn[i, max(0, i - 1)] = (255, 180, 40)
    Image.fromarray(burn).save(tpl_dir / "灼烧.png")

    poison = np.zeros((24, 24, 3), dtype=np.uint8)
    poison[:, :] = (25, 15, 35)
    poison[10:14, 3:21] = (180, 60, 230)
    poison[3:21, 10:14] = (210, 90, 255)
    Image.fromarray(poison).save(tpl_dir / "poison_1.png")

    det = AbnormalIconDetector(template_dir=tpl_dir, score_threshold=0.70, read_stacks=False)
    assert det.available is True
    assert det.loaded_abnormals == ("中毒", "灼烧")

    # 构造 1000x1000 画面，ROI=(0.04, 0.112, 0.22, 0.160) -> 180x48（与 _REF_STRIP_HEIGHT=48 一致）
    frame = Image.new("RGB", (1000, 1000), (18, 22, 30))
    frame.paste(Image.fromarray(burn), (52, 122))
    res = det.detect(frame, (0.04, 0.112, 0.22, 0.160))
    assert res is not None
    assert res.abnormals == {"灼烧": 1}

    # 无异常时返回空字典（而非 None），用于权威清空旧异常
    clean_frame = Image.new("RGB", (1000, 1000), (18, 22, 30))
    clean_res = det.detect(clean_frame, (0.04, 0.112, 0.22, 0.160))
    assert clean_res is not None
    assert clean_res.abnormals == {}


def test_fsm_propagates_abnormals_to_sync_payload_and_clears_on_switch():
    """FSM 应将 obs.own/opp.abnormals 透传进 sync_payload，且换宠时清空上一只精灵的旧异常。"""
    from backend.vision.pipeline.fsm import BattleContext
    from backend.vision.pipeline.inferer import TransitionInferer
    from backend.vision.pipeline.types import FrameObservation, SceneKind, SideVitals

    ctx = BattleContext(TransitionInferer())
    obs1 = FrameObservation(
        frame_index=1,
        timestamp_s=1.0,
        scene=SceneKind.BATTLE_DECISION,
        hud_diff=0.0,
        own_balls_raw=0,
        opp_balls_raw=0,
        own=SideVitals(name="尖嘴狐仙", hp=400, max_hp=417, energy=5, abnormals={"灼烧": 2}),
        opp=SideVitals(name="机幕方舟", hp_pct=80.0, energy=6, abnormals={"中毒": 3}),
        decision_ui_ready=True,
        ocr_ran=True,
    )
    ctx.ingest_vitals(obs1)
    ev1 = ctx.emit_commit(frame_index=1, timestamp_s=1.0, is_opening=True)
    assert ev1.commit.sync_payload["own"]["abnormals"] == {"灼烧": 2}
    assert ev1.commit.sync_payload["opp"]["abnormals"] == {"中毒": 3}

    # 我方换上月牙雪熊且当帧未读到异常（None）时，不应继承尖嘴狐仙的灼烧
    obs2 = FrameObservation(
        frame_index=2,
        timestamp_s=5.0,
        scene=SceneKind.BATTLE_DECISION,
        hud_diff=0.0,
        own_balls_raw=0,
        opp_balls_raw=0,
        own=SideVitals(name="月牙雪熊", hp=435, max_hp=435, energy=4, abnormals=None),
        opp=SideVitals(name="机幕方舟", hp_pct=70.0, energy=5, abnormals={}),
        decision_ui_ready=True,
        ocr_ran=True,
    )
    ctx.ingest_vitals(obs2)
    assert ctx.own.abnormals is None
    assert ctx.opp.abnormals == {}
    ev2 = ctx.emit_commit(frame_index=2, timestamp_s=5.0, is_opening=False)
    assert "abnormals" not in ev2.commit.sync_payload["own"]
    assert ev2.commit.sync_payload["opp"]["abnormals"] == {}


def test_detector_classifies_all_three_icon_categories_and_fsm_switch_semantics(tmp_path):
    """检测器应同时识别异常/印记/特殊状态并严格区分「中毒」与「中毒印记」；换宠时清状态但保留队伍级印记。"""
    import numpy as np
    from PIL import Image

    from backend.vision.pipeline.abnormal_detector import (
        AbnormalIconDetector,
        resolve_icon_spec_from_stem,
    )
    from backend.vision.pipeline.fsm import BattleContext
    from backend.vision.pipeline.inferer import TransitionInferer
    from backend.vision.pipeline.types import FrameObservation, SceneKind, SideVitals

    assert resolve_icon_spec_from_stem("中毒") == ("abnormal", "中毒")
    assert resolve_icon_spec_from_stem("中毒印记") == ("mark", "中毒印记")
    assert resolve_icon_spec_from_stem("棘刺印记") == ("mark", "棘刺印记")
    assert resolve_icon_spec_from_stem("禁足") == ("status", "禁足")
    assert resolve_icon_spec_from_stem("先手") == ("status", "先手")

    tpl_dir = tmp_path / "all_icons"
    tpl_dir.mkdir()
    # 3 个视觉显著区分的 24x24 模板：中毒（紫十字）、中毒印记（绿三角）、禁足（黄横条）
    poison = np.full((24, 24, 3), (20, 15, 30), dtype=np.uint8)
    poison[10:14, 3:21] = (190, 60, 240)
    poison[3:21, 10:14] = (210, 90, 255)
    Image.fromarray(poison).save(tpl_dir / "中毒.png")

    poison_mark = np.full((24, 24, 3), (15, 28, 18), dtype=np.uint8)
    for r in range(4, 20):
        poison_mark[r, 12 - (r - 4) // 2 : 13 + (r - 4) // 2] = (50, 230, 90)
    Image.fromarray(poison_mark).save(tpl_dir / "中毒印记.png")

    root_st = np.full((24, 24, 3), (28, 22, 12), dtype=np.uint8)
    root_st[5:9, 3:21] = (250, 210, 40)
    root_st[15:19, 3:21] = (250, 160, 30)
    Image.fromarray(root_st).save(tpl_dir / "禁足.png")

    det = AbnormalIconDetector(template_dir=tpl_dir, score_threshold=0.70, read_stacks=False)
    assert det.loaded_abnormals == ("中毒",)
    assert det.loaded_marks == ("中毒印记",)
    assert det.loaded_statuses == ("禁足",)

    frame = Image.new("RGB", (1000, 1000), (18, 22, 30))
    frame.paste(Image.fromarray(poison), (48, 122))
    frame.paste(Image.fromarray(poison_mark), (84, 122))
    frame.paste(Image.fromarray(root_st), (120, 122))
    res = det.detect(frame, (0.04, 0.112, 0.22, 0.160))
    assert res is not None
    assert res.abnormals == {"中毒": 1}
    assert res.marks == {"中毒印记": 1}
    assert res.statuses == {"禁足": 1}

    # FSM 换宠语义：精灵级 statuses 清空，队伍级 marks 在下一帧为 None 时保持不丢
    ctx = BattleContext(TransitionInferer())
    obs1 = FrameObservation(
        frame_index=1,
        timestamp_s=1.0,
        scene=SceneKind.BATTLE_DECISION,
        hud_diff=0.0,
        own_balls_raw=0,
        opp_balls_raw=0,
        own=SideVitals(
            name="尖嘴狐仙",
            hp=400,
            max_hp=417,
            energy=5,
            abnormals={"中毒": 1},
            marks={"攻击印记": 2},
            statuses={"禁足": 1},
        ),
        opp=SideVitals(name="机幕方舟", hp_pct=80.0, energy=6, marks={"棘刺印记": 1}, statuses={"先手": 1}),
        decision_ui_ready=True,
        ocr_ran=True,
    )
    ctx.ingest_vitals(obs1)
    ev1 = ctx.emit_commit(frame_index=1, timestamp_s=1.0, is_opening=True)
    assert ev1.commit.sync_payload["own"]["marks"] == {"攻击印记": 2}
    assert ev1.commit.sync_payload["own"]["statuses"] == {"禁足": 1}
    assert ev1.commit.sync_payload["opp"]["marks"] == {"棘刺印记": 1}
    assert ev1.commit.sync_payload["opp"]["statuses"] == {"先手": 1}

    obs2 = FrameObservation(
        frame_index=2,
        timestamp_s=4.0,
        scene=SceneKind.BATTLE_DECISION,
        hud_diff=0.0,
        own_balls_raw=0,
        opp_balls_raw=0,
        own=SideVitals(name="月牙雪熊", hp=435, max_hp=435, energy=4, abnormals=None, marks=None, statuses=None),
        opp=SideVitals(name="机幕方舟", hp_pct=75.0, energy=5, marks={}, statuses={}),
        decision_ui_ready=True,
        ocr_ran=True,
    )
    ctx.ingest_vitals(obs2)
    assert ctx.own.abnormals is None
    assert ctx.own.statuses is None
    assert ctx.own.marks == {"攻击印记": 2}
    assert ctx.opp.marks == {}
    assert ctx.opp.statuses == {}
