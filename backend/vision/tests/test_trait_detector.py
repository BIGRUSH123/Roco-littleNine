"""backend/vision/tests/test_trait_detector.py — 脚下状态栏槽位切分与特性检测单元测试。"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from backend.vision.pipeline import (
    DEFAULT_OWN_GROUND_STATUS_ROI,
    AbnormalIconDetector,
    BattleContext,
    FrameObservation,
    GroundStatusTraitDetector,
    SceneKind,
    SideVitals,
    SpriteTraitRegistry,
    TransitionInferer,
)


def _draw_synthetic_badge(
    canvas_bgr: np.ndarray,
    cx: int,
    cy: int,
    r: int,
    bg_bgr: tuple[int, int, int],
    fg_bgr: tuple[int, int, int],
) -> None:
    cv2.circle(canvas_bgr, (cx, cy), r, bg_bgr, -1, lineType=cv2.LINE_AA)
    cv2.circle(canvas_bgr, (cx, cy), r, (25, 25, 25), 1, lineType=cv2.LINE_AA)
    cv2.circle(canvas_bgr, (cx, cy + 2), max(4, r // 2), fg_bgr, -1, lineType=cv2.LINE_AA)
    cv2.rectangle(canvas_bgr, (cx - 3, cy - r + 4), (cx + 3, cy), fg_bgr, -1)


def _make_arena_frame() -> np.ndarray:
    """生成 1920x1080 浅灰地砖背景。"""
    return np.full((1080, 1920, 3), (150, 155, 165), dtype=np.uint8)


def test_sprite_trait_registry_loads_known_sprites() -> None:
    reg = SpriteTraitRegistry()
    assert len(reg) > 100
    cat = reg.get_trait("黑猫巫师")
    assert cat is not None
    assert cat.trait_name == "预警"
    assert cat.ability_id == 200222

    balloon = reg.get_trait("气球猫")
    assert balloon is not None
    assert balloon.trait_name == "鼓气"
    assert balloon.ability_id == 20141


def test_ground_detector_1v1_ingame_template_and_buff_filter(tmp_path: Path) -> None:
    tpl_dir = tmp_path / "trait_icons_ingame"
    tpl_dir.mkdir()
    tpl_bgr = np.full((28, 28, 3), (150, 155, 165), dtype=np.uint8)
    _draw_synthetic_badge(tpl_bgr, 14, 14, 13, (65, 35, 60), (210, 150, 215))
    Image.fromarray(cv2.cvtColor(tpl_bgr, cv2.COLOR_BGR2RGB)).save(tpl_dir / "200222_预警.png")

    frame_bgr = _make_arena_frame()
    _draw_synthetic_badge(frame_bgr, 740, 830, 14, (65, 35, 60), (210, 150, 215))
    _draw_synthetic_badge(frame_bgr, 782, 830, 14, (145, 225, 105), (90, 150, 50))
    frame_pil = Image.fromarray(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB))

    det = GroundStatusTraitDetector(
        ingame_trait_dir=tpl_dir,
        abnormal_detector=AbnormalIconDetector(template_dir=tmp_path / "empty_abn"),
        read_stacks=False,
    )
    res = det.detect(frame_pil, DEFAULT_OWN_GROUND_STATUS_ROI, sprite_name="黑猫巫师")
    assert res is not None
    assert res.traits == {"预警": 1}
    assert res.buffs == {"能力提升": 1}
    trait_slots = [s for s in res.slots if s.kind == "trait"]
    assert len(trait_slots) == 1
    assert trait_slots[0].source == "ingame_template"


def test_ground_detector_fallback_and_auto_harvest(tmp_path: Path) -> None:
    empty_tpl = tmp_path / "empty_ingame"
    harvest_dir = tmp_path / "harvest"

    frame_bgr = _make_arena_frame()
    _draw_synthetic_badge(frame_bgr, 740, 830, 14, (60, 40, 75), (220, 160, 230))
    _draw_synthetic_badge(frame_bgr, 782, 830, 14, (145, 225, 105), (90, 150, 50))
    frame_pil = Image.fromarray(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB))

    det = GroundStatusTraitDetector(
        ingame_trait_dir=empty_tpl,
        abnormal_detector=AbnormalIconDetector(template_dir=tmp_path / "empty_abn"),
        allow_unmatched_fallback=True,
        auto_harvest_dir=harvest_dir,
        read_stacks=False,
    )
    res = det.detect(frame_pil, DEFAULT_OWN_GROUND_STATUS_ROI, sprite_name="黑猫巫师")
    assert res is not None
    assert res.traits == {"预警": 1}
    assert res.buffs == {"能力提升": 1}
    assert (harvest_dir / "200222_预警_pending.png").is_file()


def test_fsm_propagates_and_clears_traits_on_switch() -> None:
    ctx = BattleContext(TransitionInferer(["黑猫巫师", "魔力猫", "气球猫"]))
    obs1 = FrameObservation(
        frame_index=1,
        timestamp_s=1.0,
        scene=SceneKind.BATTLE_DECISION,
        hud_diff=0.5,
        own_balls_raw=0,
        opp_balls_raw=0,
        own=SideVitals(name="黑猫巫师", hp=474, max_hp=474, hp_pct=100.0, energy=8, traits={"预警": 1}),
        opp=SideVitals(name="气球猫", hp_pct=100.0, energy=7, traits={"鼓气": 2}),
        decision_ui_ready=True,
        ocr_ran=True,
    )
    ctx.ingest_vitals(obs1)
    assert ctx.own.traits == {"预警": 1}
    assert ctx.opp.traits == {"鼓气": 2}

    committed = ctx.emit_commit(frame_index=1, timestamp_s=1.0, is_opening=True, reason="test")
    assert committed.commit.sync_payload["own"]["traits"] == {"预警": 1}
    assert committed.commit.sync_payload["opp"]["traits"] == {"鼓气": 2}

    obs2 = FrameObservation(
        frame_index=2,
        timestamp_s=2.0,
        scene=SceneKind.BATTLE_DECISION,
        hud_diff=0.5,
        own_balls_raw=0,
        opp_balls_raw=0,
        own=SideVitals(name="魔力猫", hp=500, max_hp=500, hp_pct=100.0, energy=5, traits=None),
        opp=SideVitals(name="气球猫", hp_pct=100.0, energy=7, traits=None),
        decision_ui_ready=True,
        ocr_ran=True,
    )
    ctx.ingest_vitals(obs2)
    assert ctx.own.traits is None
    assert ctx.opp.traits == {"鼓气": 2}


def test_extractor_gates_ground_trait_detection_on_skill_bar_visible(monkeypatch) -> None:
    from backend.vision.pipeline import BattlePhase, FrameExtractor, GroundTraitDetectResult

    class _SpyTraitDetector:
        available = True

        def __init__(self) -> None:
            self.calls: list[str | None] = []

        def detect(self, img, roi, *, sprite_name=None, ocr_engine=None):
            self.calls.append(sprite_name)
            return GroundTraitDetectResult(traits={"预警": 1} if sprite_name == "黑猫巫师" else {"鼓气": 1})

    class _StubAbnormal:
        available = False

    class _StubUI:
        available = False

    spy = _SpyTraitDetector()
    ext = FrameExtractor(
        known_sprites=["黑猫巫师", "气球猫"],
        known_skills=["午夜噪音"],
        layout={
            "own_status": (0.00, 0.02, 0.18, 0.14),
            "opp_status": (0.82, 0.02, 1.00, 0.14),
            "own_balls": (0.05, 0.09, 0.13, 0.12),
            "opp_balls": (0.89, 0.09, 0.97, 0.12),
        },
        engine=object(),
        ui_detector=_StubUI(),
        abnormal_detector=_StubAbnormal(),
        trait_detector=spy,
        scan_interval_s=0.0,
    )
    from scripts import hud_ocr

    monkeypatch.setattr(hud_ocr, "count_fainted_balls", lambda *a, **kw: 0)
    dummy_img = Image.new("RGB", (1920, 1080), (0, 0, 0))

    # 1) 技能栏尚未出现（corner_energy=None）时，不应触发脚下特性检测
    monkeypatch.setattr(
        ext,
        "_scan_top_strip_once",
        lambda *a, **kw: (
            SideVitals(name="黑猫巫师", hp=474, max_hp=474, hp_pct=100.0, energy=8),
            SideVitals(name="气球猫", hp_pct=100.0, energy=7),
            (),
            None,
            False,
            {},
        ),
    )
    obs_no_skills = ext.extract(
        dummy_img,
        frame_index=1,
        timestamp_s=1.0,
        hint_phase=BattlePhase.ACTION_RESOLVING,
        has_lead_team=True,
        has_opp_lead_team=True,
        active_own_name="黑猫巫师",
        need_skill_scan=False,
        allow_static_skip=False,
    )
    assert spy.calls == []
    assert obs_no_skills.own.traits is None
    assert obs_no_skills.opp.traits is None

    # 2) 我方技能栏展开（corner_energy=8）后，立刻触发双侧脚下特性检测
    monkeypatch.setattr(
        ext,
        "_scan_top_strip_once",
        lambda *a, **kw: (
            SideVitals(name="黑猫巫师", hp=474, max_hp=474, hp_pct=100.0, energy=8),
            SideVitals(name="气球猫", hp_pct=100.0, energy=7),
            (),
            8,
            True,
            {},
        ),
    )
    obs_with_skills = ext.extract(
        dummy_img,
        frame_index=2,
        timestamp_s=2.0,
        hint_phase=BattlePhase.TURN_DECISION,
        has_lead_team=True,
        has_opp_lead_team=True,
        active_own_name="黑猫巫师",
        need_skill_scan=False,
        allow_static_skip=False,
    )
    assert spy.calls == ["黑猫巫师", "气球猫"]
    assert obs_with_skills.own.traits == {"预警": 1}
    assert obs_with_skills.opp.traits == {"鼓气": 1}


def test_shadow_battle_sync_and_snapshot_traits() -> None:
    from backend.ai.service.spire_advisor import LiveShadowBattle
    from backend.sim.factory import SimFactory

    factory = SimFactory()
    shadow = LiveShadowBattle(
        factory,
        own_team_specs=[{"name": "黑猫巫师", "skills": ["午夜噪音", "羽化加速", "聚能爆", "嗜痛"]}],
        opp_lead="气球猫",
    )
    shadow.sync(
        turn=1,
        own_traits={"预警": 1},
        opp_traits={"鼓气": 2},
        replace_abnormals=True,
    )
    snap = shadow.snapshot()
    assert snap["own_traits"] == {"预警": 1}
    assert snap["opp_traits"] == {"鼓气": 2}
    assert snap["own_team"][0]["hud_traits"] == {"预警": 1}
    assert snap["opp_seen_team"][0]["hud_traits"] == {"鼓气": 2}

    # 空字典 + replace_abnormals=True 清除已结束的特性状态
    shadow.sync(turn=2, own_traits={}, opp_traits={"鼓气": 0}, replace_abnormals=True)
    snap2 = shadow.snapshot()
    assert snap2["own_traits"] == {}
    assert snap2["opp_traits"] == {}
