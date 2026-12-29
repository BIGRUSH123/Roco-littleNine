"""backend/vision/pipeline/extractor.py — 单帧视觉感知提取器与界面分类协议。

只负责把单帧 PIL.Image 转为结构化 FrameObservation（无业务状态机逻辑）：
- 2x2 拼接单次 RapidOCR 扫完顶栏、播报、左下角能量角标与右下角菜单；
- 支持静态帧跳过 OCR 与节流控制；
- 通过可插拔的 SceneClassifier 协议判定当前场景（默认规则实现，后续可无痛切换 ONNX 分类器）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
from PIL import Image

from backend.vision.pipeline.inferer import parse_toast_lines
from backend.vision.pipeline.types import (
    BattlePhase,
    FrameObservation,
    SceneKind,
    SideVitals,
)
from scripts import hud_ocr


@dataclass(frozen=True)
class RawSceneSignals:
    own_balls_raw: int | None
    opp_balls_raw: int | None
    top_bar_detected: bool
    decision_ui_ready: bool
    lead_team_found: bool


class SceneClassifier(Protocol):
    """可插拔的界面分类器协议（规则实现或轻量 ONNX 模型均可）。"""

    def classify(self, img: Image.Image, signals: RawSceneSignals) -> SceneKind: ...


class RuleSceneClassifier:
    """默认基于 HUD 锚点信号的界面分类器。"""

    def classify(self, img: Image.Image, signals: RawSceneSignals) -> SceneKind:
        if signals.lead_team_found and not signals.top_bar_detected:
            return SceneKind.LEAD_SELECT
        hud_present = (
            signals.own_balls_raw is not None
            or signals.opp_balls_raw is not None
            or signals.top_bar_detected
        )
        if not hud_present:
            return SceneKind.NO_HUD
        if signals.decision_ui_ready:
            return SceneKind.BATTLE_DECISION
        return SceneKind.BATTLE_ANIMATION


class FrameExtractor:
    """单帧观测提取器：封装所有图像裁切、L1 差分、OCR 节流与解析细节。"""

    def __init__(
        self,
        known_sprites: list[str],
        known_skills: list[str],
        layout: dict[str, tuple[float, float, float, float]],
        *,
        engine: Any | None = None,
        scene_classifier: SceneClassifier | None = None,
        scan_interval_s: float = 0.45,
    ) -> None:
        self.known_sprites = known_sprites
        self.known_skills = known_skills
        self.layout = layout
        self.engine = engine or hud_ocr.get_ocr_engine()
        self._base_map = hud_ocr._build_sprite_base_map(known_sprites)
        self._scene_classifier: SceneClassifier = scene_classifier or RuleSceneClassifier()
        self._scan_interval_s = scan_interval_s

        self._prev_hud_thumb: np.ndarray | None = None
        self._prev_ocr_canvas_thumb: np.ndarray | None = None
        self._prev_toast_thumb: np.ndarray | None = None
        self._last_full_ocr_s: float = -999.0
        self._last_toast_scan_s: float = -999.0
        self._last_scan_s: float = -999.0
        self._last_lead_probe_s: float = -999.0
        self._opp_lead_probes: int = 0
        self.last_timing_ms: dict[str, Any] = {
            "ocr_ms": 0.0,
            "skills_ms": 0.0,
            "lead_ms": 0.0,
            "mode": "none",
        }

    def _toast_strip_diff(self, img: Image.Image) -> float:
        """计算左右播报条区域的局部帧间差分，防止顶栏静止时跳过刚弹出的播报。"""
        w, h = img.size
        left_t = img.crop((int(0.03 * w), int(0.13 * h), int(0.30 * w), int(0.24 * h))).resize((48, 16))
        right_t = img.crop((int(0.67 * w), int(0.13 * h), int(0.99 * w), int(0.24 * h))).resize((48, 16))
        thumb = np.concatenate(
            [np.asarray(left_t, dtype=np.int16), np.asarray(right_t, dtype=np.int16)],
            axis=1,
        )
        if self._prev_toast_thumb is None:
            self._prev_toast_thumb = thumb
            return 999.0
        diff = float(np.abs(thumb - self._prev_toast_thumb).mean())
        self._prev_toast_thumb = thumb
        return diff

    def _scan_toast_strip_fast(
        self,
        img: Image.Image,
    ) -> tuple[tuple[hud_ocr.RecognizedActionToast, ...], list[str]]:
        """轻量播报快车道：仅裁剪左右播报条拼接一次 OCR（像素量约 2x2 画布的 1/4）。"""
        w, h = img.size
        y0, y1 = int(0.125 * h), int(0.24 * h)
        left_t = img.crop((int(0.03 * w), y0, int(0.30 * w), y1))
        right_t = img.crop((int(0.67 * w), y0, int(0.99 * w), y1))
        scale = max(1.0, 860.0 / float(max(1, h))) if h < 780 else 1.0
        if scale > 1.05:
            left_t = left_t.resize(
                (int(round(left_t.width * scale)), int(round(left_t.height * scale))),
                Image.Resampling.BICUBIC,
            )
            right_t = right_t.resize(
                (int(round(right_t.width * scale)), int(round(right_t.height * scale))),
                Image.Resampling.BICUBIC,
            )
        gap = 16
        canvas = Image.new("RGB", (left_t.width + gap + right_t.width, max(left_t.height, right_t.height)), (0, 0, 0))
        canvas.paste(left_t, (0, 0))
        canvas.paste(right_t, (left_t.width + gap, 0))
        split_x = left_t.width + gap // 2

        boxes = hud_ocr._ocr_boxes(canvas, engine=self.engine)
        l_lines: list[str] = []
        r_lines: list[str] = []
        for text, conf, _yc, x0, _y0, x1, _y1 in boxes:
            if conf < 0.40 or not re.search(r"[\u4e00-\u9fff]{2,}", text):
                continue
            xc = (x0 + x1) / 2.0
            (l_lines if xc < split_x else r_lines).append(text.strip())

        unmatched: list[str] = []
        toasts = tuple(
            [
                *parse_toast_lines(
                    "own", l_lines, self.known_sprites, self.known_skills, self._base_map, unmatched_out=unmatched
                ),
                *parse_toast_lines(
                    "opp", r_lines, self.known_sprites, self.known_skills, self._base_map, unmatched_out=unmatched
                ),
            ]
        )
        return toasts, unmatched

    def _hud_l1_diff(self, img: Image.Image) -> float:
        """只计算左右顶栏血条区域的帧间差分，屏蔽 3D 场景镜头晃动。"""
        left = hud_ocr.crop_normalized_roi(img, self.layout["own_status"]).resize((64, 24))
        right = hud_ocr.crop_normalized_roi(img, self.layout["opp_status"]).resize((64, 24))
        thumb = np.concatenate([np.asarray(left, dtype=np.int16), np.asarray(right, dtype=np.int16)], axis=1)
        if self._prev_hud_thumb is None:
            self._prev_hud_thumb = thumb
            return 0.0
        diff = float(np.abs(thumb - self._prev_hud_thumb).mean())
        self._prev_hud_thumb = thumb
        return diff

    def _scan_lead_panels(
        self,
        img: Image.Image,
        *,
        scan_own: bool,
        scan_opp: bool,
    ) -> tuple[tuple[hud_ocr.RecognizedSprite, ...], tuple[hud_ocr.RecognizedSprite, ...]]:
        own_lead: tuple[hud_ocr.RecognizedSprite, ...] = ()
        opp_lead: tuple[hud_ocr.RecognizedSprite, ...] = ()
        if scan_own:
            lead = hud_ocr.recognize_lead_team(
                img,
                self.known_sprites,
                roi=self.layout["lead_team"],
                engine=self.engine,
                save_debug=False,
            )
            if len(lead) >= 4:
                own_lead = tuple(lead)
        if scan_opp and "opp_lead_team" in self.layout:
            opp = hud_ocr.recognize_lead_team(
                img,
                self.known_sprites,
                roi=self.layout["opp_lead_team"],
                engine=self.engine,
                save_debug=False,
            )
            if len(opp) >= 3:
                opp_lead = tuple(opp)
        return own_lead, opp_lead

    def _parse_own_status_lines(self, lines: list[tuple[str, float]]) -> SideVitals:
        name: str | None = None
        raw_name = ""
        is_leader_tag = False
        hp: int | None = None
        max_hp: int | None = None
        hp_pct: float | None = None
        energy: int | None = None
        best_score = 0.0
        hp_y: float | None = None

        for text, yc in lines:
            hp_m = hud_ocr._RE_HP_PAIR.search(hud_ocr._normalize_hp_text(text))
            if hp_m and hp is None:
                cur, mx = int(hp_m.group(1)), int(hp_m.group(2))
                if mx > 0 and 0 <= cur <= mx:
                    hp, max_hp = cur, mx
                    hp_pct = round(100.0 * cur / mx, 1)
                    hp_y = yc
                continue
            norm_e = hud_ocr._normalize_energy_text(text)
            em = hud_ocr._RE_ENERGY.search(norm_e)
            if em and energy is None:
                val = int(em.group(1))
                if 0 <= val <= 10:
                    energy = val
                    continue
            bm = hud_ocr._RE_BARE_ENERGY.match(norm_e)
            if bm and energy is None and hp_y is not None and yc > hp_y + 10.0:
                val = int(bm.group(1))
                if 0 <= val <= 10:
                    energy = val
                    continue
            cleaned = hud_ocr._clean_cjk(text)
            if len(cleaned) < 2 or cleaned.endswith("级") or set(cleaned) <= {"年", "中", "母"}:
                continue
            matched, score = hud_ocr._match_sprite_name(cleaned, self.known_sprites, self._base_map, cutoff=0.72)
            if matched and score > best_score:
                best_score = score
                name = matched
                raw_name = cleaned
                is_leader_tag = "首领" in cleaned

        return SideVitals(
            name=name,
            raw_name=raw_name,
            is_leader_tag=is_leader_tag,
            hp=hp,
            max_hp=max_hp,
            hp_pct=hp_pct,
            energy=energy,
        )

    def _parse_opp_status_lines(self, lines: list[tuple[str, float]]) -> SideVitals:
        name: str | None = None
        raw_name = ""
        hp_pct: float | None = None
        energy: int | None = None
        best_score = 0.0
        hp_y: float | None = None

        for text, yc in lines:
            norm_hp = hud_ocr._normalize_hp_text(text).replace("％", "%")
            pm = hud_ocr._RE_HP_PCT.search(norm_hp)
            if pm and hp_pct is None:
                val = float(pm.group(1))
                if 0.0 <= val <= 100.0:
                    hp_pct = val
                    hp_y = yc
                    continue
            hp_m = hud_ocr._RE_HP_PAIR.search(norm_hp)
            if hp_m and hp_pct is None:
                cur, mx = int(hp_m.group(1)), int(hp_m.group(2))
                if mx > 0:
                    hp_pct = round(100.0 * cur / mx, 1)
                    hp_y = yc
                    continue
            norm_e = hud_ocr._normalize_energy_text(text)
            em = hud_ocr._RE_ENERGY.search(norm_e)
            if em and energy is None:
                val = int(em.group(1))
                if 0 <= val <= 10:
                    energy = val
                    continue
            bm = hud_ocr._RE_BARE_ENERGY.match(norm_e)
            if bm and energy is None and hp_y is not None and yc > hp_y + 10.0:
                val = int(bm.group(1))
                if 0 <= val <= 10:
                    energy = val
                    continue
            cleaned = hud_ocr._clean_cjk(text)
            if len(cleaned) < 2 or cleaned.endswith("级") or set(cleaned) <= {"年", "中", "母"}:
                continue
            matched, score = hud_ocr._match_sprite_name(cleaned, self.known_sprites, self._base_map, cutoff=0.72)
            if matched and score > best_score:
                best_score = score
                name = matched
                raw_name = cleaned

        return SideVitals(
            name=name,
            raw_name=raw_name,
            is_leader_tag="首领" in raw_name,
            hp_pct=hp_pct,
            energy=energy,
        )

    def _scan_top_strip_once(
        self,
        img: Image.Image,
        *,
        allow_static_skip: bool,
        timestamp_s: float,
    ) -> tuple[SideVitals, SideVitals, tuple[hud_ocr.RecognizedActionToast, ...], int | None, bool, dict[str, list[str]]] | None:
        """单次 RapidOCR 2x2 堆叠扫完：上排(我方+敌方顶栏) + 下排(左下角能量+右下角菜单)。"""
        w, h = img.size
        left_crop = img.crop((int(0.03 * w), int(0.03 * h), int(0.30 * w), int(0.24 * h)))
        right_crop = img.crop((int(0.67 * w), int(0.03 * h), int(0.99 * w), int(0.24 * h)))
        top_scale = max(1.0, 860.0 / float(max(1, h))) if h < 780 else 1.0
        if top_scale > 1.05:
            left_crop = left_crop.resize(
                (int(round(left_crop.width * top_scale)), int(round(left_crop.height * top_scale))),
                Image.Resampling.BICUBIC,
            )
            right_crop = right_crop.resize(
                (int(round(right_crop.width * top_scale)), int(round(right_crop.height * top_scale))),
                Image.Resampling.BICUBIC,
            )
        corner_roi = self.layout.get("own_energy_corner", (0.02, 0.89, 0.09, 0.96))
        corner_crop = hud_ocr._upscale_if_small(hud_ocr.crop_normalized_roi(img, corner_roi), min_h=120)
        menu_roi = self.layout.get("action_menu", (0.74, 0.84, 0.99, 0.995))
        menu_crop = hud_ocr.crop_normalized_roi(img, menu_roi)

        lw, lh = left_crop.size
        rw, rh = right_crop.size
        cw, ch = corner_crop.size
        mw, mh = menu_crop.size

        gap = 20
        top_h = max(lh, rh)
        row2_y0 = top_h + gap
        bot_h = max(ch, mh)
        right_x0 = lw + gap
        menu_x0 = cw + gap
        canvas_w = max(lw + gap + rw, cw + gap + mw)
        canvas_h = row2_y0 + bot_h

        canvas = Image.new("RGB", (canvas_w, canvas_h), (0, 0, 0))
        canvas.paste(left_crop, (0, 0))
        canvas.paste(right_crop, (right_x0, 0))
        canvas.paste(corner_crop, (0, row2_y0))
        canvas.paste(menu_crop, (menu_x0, row2_y0))
        split_x = lw + gap // 2
        toast_y = int(0.105 * h * top_scale)

        thumb = np.asarray(canvas.resize((96, 48), Image.Resampling.BILINEAR), dtype=np.int16)
        toast_changed = self._toast_strip_diff(img) >= 1.2
        if (
            allow_static_skip
            and not toast_changed
            and self._prev_ocr_canvas_thumb is not None
            and self._prev_ocr_canvas_thumb.shape == thumb.shape
            and (timestamp_s - self._last_full_ocr_s) < 1.8
        ):
            if float(np.abs(thumb - self._prev_ocr_canvas_thumb).mean()) < 0.8:
                return None
        self._prev_ocr_canvas_thumb = thumb
        self._last_full_ocr_s = timestamp_s

        boxes = hud_ocr._ocr_boxes(canvas, engine=self.engine)
        l_st_lines: list[tuple[str, float]] = []
        r_st_lines: list[tuple[str, float]] = []
        l_toast_lines: list[str] = []
        r_toast_lines: list[str] = []
        corner_energy: int | None = None
        action_menu_visible = False

        for text, conf, yc, x0, _y0, x1, _y1 in boxes:
            if conf < 0.40:
                continue
            xc = (x0 + x1) / 2.0
            if yc >= row2_y0 - 4:
                if xc >= menu_x0 - 4:
                    if any(k in text for k in ("技能", "精灵", "替换", "换宠", "道具", "魔方", "逃跑", "聚能", "背包")):
                        action_menu_visible = True
                elif conf >= 0.55:
                    fm = hud_ocr._RE_ENERGY_FRAC.search(hud_ocr._normalize_energy_text(text))
                    if fm and corner_energy is None:
                        val = int(fm.group(1))
                        if 0 <= val <= 10:
                            corner_energy = val
                continue

            is_left = xc < split_x
            if yc >= toast_y:
                if conf >= 0.40 and re.search(r"[\u4e00-\u9fff]{2,}", text):
                    (l_toast_lines if is_left else r_toast_lines).append(text.strip())
            else:
                (l_st_lines if is_left else r_st_lines).append((text.strip(), yc))

        raw_debug = {
            "l": [t for t, _ in l_st_lines][:6],
            "r": [t for t, _ in r_st_lines][:6],
        }
        own_vitals = self._parse_own_status_lines(l_st_lines)
        if corner_energy is not None:
            own_vitals = SideVitals(
                name=own_vitals.name,
                raw_name=own_vitals.raw_name,
                is_leader_tag=own_vitals.is_leader_tag,
                hp=own_vitals.hp,
                max_hp=own_vitals.max_hp,
                hp_pct=own_vitals.hp_pct,
                energy=corner_energy,
            )
        opp_vitals = self._parse_opp_status_lines(r_st_lines)
        unmatched_toasts: list[str] = []
        toasts = tuple(
            [
                *parse_toast_lines(
                    "own", l_toast_lines, self.known_sprites, self.known_skills, self._base_map, unmatched_out=unmatched_toasts
                ),
                *parse_toast_lines(
                    "opp", r_toast_lines, self.known_sprites, self.known_skills, self._base_map, unmatched_out=unmatched_toasts
                ),
            ]
        )
        if unmatched_toasts:
            raw_debug["toast_unmatched"] = unmatched_toasts[:6]
        return own_vitals, opp_vitals, toasts, corner_energy, action_menu_visible, raw_debug

    def extract(
        self,
        img: Image.Image,
        *,
        frame_index: int,
        timestamp_s: float,
        hint_phase: BattlePhase,
        has_lead_team: bool,
        has_opp_lead_team: bool,
        active_own_name: str | None,
        need_skill_scan: bool,
        allow_static_skip: bool,
    ) -> FrameObservation:
        """提取单帧观测。按阶段与节流策略按需触发 OCR，避免不必要的 CPU 开销。"""
        hud_diff = self._hud_l1_diff(img)
        own_balls_raw = hud_ocr.count_fainted_balls(img, self.layout["own_balls"])
        opp_balls_raw = hud_ocr.count_fainted_balls(img, self.layout["opp_balls"])
        both_balls = (own_balls_raw is not None) and (opp_balls_raw is not None)

        lead_team: tuple[hud_ocr.RecognizedSprite, ...] = ()
        opp_lead_team: tuple[hud_ocr.RecognizedSprite, ...] = ()
        own_vitals = SideVitals()
        opp_vitals = SideVitals()
        toasts: tuple[hud_ocr.RecognizedActionToast, ...] = ()
        corner_energy: int | None = None
        action_menu_visible = False
        ocr_ran = False
        raw_debug: dict[str, list[str]] = {}
        scanned_skills: tuple[hud_ocr.RecognizedSkill, ...] = ()

        # 1. 开局选宠阶段优先扫描阵容（双侧球尚未同时就绪时）
        t_lead_ms = 0.0
        t_ocr_ms = 0.0
        t_skills_ms = 0.0
        scan_mode = "none"

        if hint_phase in (BattlePhase.IDLE, BattlePhase.LEAD_SELECT) and not both_balls:
            if not has_lead_team and timestamp_s >= 0.3 and (timestamp_s - self._last_scan_s) >= 0.6:
                self._last_scan_s = timestamp_s
                tp0 = time.perf_counter()
                lead_team, opp_lead_team = self._scan_lead_panels(img, scan_own=True, scan_opp=True)
                t_lead_ms = (time.perf_counter() - tp0) * 1000.0
                scan_mode = "lead"
                self.last_timing_ms = {
                    "ocr_ms": 0.0,
                    "skills_ms": 0.0,
                    "lead_ms": round(t_lead_ms, 1),
                    "mode": scan_mode,
                }
                scene = self._scene_classifier.classify(
                    img,
                    RawSceneSignals(own_balls_raw, opp_balls_raw, False, False, bool(lead_team)),
                )
                return FrameObservation(
                    frame_index=frame_index,
                    timestamp_s=timestamp_s,
                    scene=scene,
                    hud_diff=hud_diff,
                    own_balls_raw=own_balls_raw,
                    opp_balls_raw=opp_balls_raw,
                    lead_team=lead_team,
                    opp_lead_team=opp_lead_team,
                )
            if has_lead_team and (timestamp_s - self._last_scan_s) >= 1.0:
                if not has_opp_lead_team and self._opp_lead_probes < 3:
                    self._opp_lead_probes += 1
                    tp0 = time.perf_counter()
                    _, opp_lead_team = self._scan_lead_panels(img, scan_own=False, scan_opp=True)
                    t_lead_ms += (time.perf_counter() - tp0) * 1000.0
                # 继续向下执行顶栏探测，以防单侧球条漏检导致无法进入战斗
            else:
                self.last_timing_ms = {
                    "ocr_ms": 0.0,
                    "skills_ms": 0.0,
                    "lead_ms": 0.0,
                    "mode": "none",
                }
                scene = self._scene_classifier.classify(
                    img,
                    RawSceneSignals(own_balls_raw, opp_balls_raw, False, False, has_lead_team),
                )
                return FrameObservation(
                    frame_index=frame_index,
                    timestamp_s=timestamp_s,
                    scene=scene,
                    hud_diff=hud_diff,
                    own_balls_raw=own_balls_raw,
                    opp_balls_raw=opp_balls_raw,
                )

        # 2. 节流单次拼接 OCR；若处于动作结算期且距上次全量扫描未到间隔，则走轻量播报快车道
        if (timestamp_s - self._last_scan_s) >= self._scan_interval_s:
            self._last_scan_s = timestamp_s
            self._last_toast_scan_s = timestamp_s
            tp0 = time.perf_counter()
            scan_res = self._scan_top_strip_once(
                img,
                allow_static_skip=allow_static_skip,
                timestamp_s=timestamp_s,
            )
            t_ocr_ms = (time.perf_counter() - tp0) * 1000.0
            if scan_res is None:
                scan_mode = "static_skip"
            else:
                scan_mode = "full"
                own_vitals, opp_vitals, toasts, corner_energy, action_menu_visible, raw_debug = scan_res
                ocr_ran = True

                # 选宠界面偶发同时露出双侧 6 颗未灭球但顶栏不是血条时，补扫选宠阵容
                top_bar_ok = bool(
                    own_vitals.name and own_vitals.hp is not None and opp_vitals.name and opp_vitals.hp_pct is not None
                )
                if (
                    not top_bar_ok
                    and hint_phase in (BattlePhase.IDLE, BattlePhase.LEAD_SELECT)
                    and not has_lead_team
                    and timestamp_s >= 0.3
                    and (timestamp_s - self._last_lead_probe_s) >= 1.0
                ):
                    self._last_lead_probe_s = timestamp_s
                    tl0 = time.perf_counter()
                    lead_team, opp_lead_team = self._scan_lead_panels(img, scan_own=True, scan_opp=True)
                    t_lead_ms += (time.perf_counter() - tl0) * 1000.0

                # 技能栏展开（左下角 ★N/10 可见）且槽位未补齐时扫描 4 技能
                target_own_name = own_vitals.name or active_own_name
                if (
                    corner_energy is not None
                    and target_own_name
                    and need_skill_scan
                    and "own_skills" in self.layout
                ):
                    try:
                        ts0 = time.perf_counter()
                        sk_list = hud_ocr.recognize_own_skills(
                            img,
                            self.known_skills,
                            roi=self.layout["own_skills"],
                            sprite_name=target_own_name,
                            engine=self.engine,
                            save_debug=False,
                        )
                        t_skills_ms = (time.perf_counter() - ts0) * 1000.0
                        if sk_list:
                            scanned_skills = tuple(sk_list)
                    except Exception:
                        pass
        elif (
            hint_phase == BattlePhase.ACTION_RESOLVING
            and (timestamp_s - self._last_toast_scan_s) >= 0.18
            and self._toast_strip_diff(img) >= 1.2
        ):
            self._last_toast_scan_s = timestamp_s
            tp0 = time.perf_counter()
            toasts, unmatched = self._scan_toast_strip_fast(img)
            t_ocr_ms = (time.perf_counter() - tp0) * 1000.0
            scan_mode = "toast_fast"
            if toasts:
                ocr_ran = True
            if unmatched:
                raw_debug["toast_unmatched"] = unmatched[:6]

        self.last_timing_ms = {
            "ocr_ms": round(t_ocr_ms, 1),
            "skills_ms": round(t_skills_ms, 1),
            "lead_ms": round(t_lead_ms, 1),
            "mode": scan_mode,
        }

        top_bar_detected = bool(
            own_vitals.name and own_vitals.hp is not None and opp_vitals.name and opp_vitals.hp_pct is not None
        )
        decision_ui_ready = (corner_energy is not None) or action_menu_visible
        scene = self._scene_classifier.classify(
            img,
            RawSceneSignals(
                own_balls_raw=own_balls_raw,
                opp_balls_raw=opp_balls_raw,
                top_bar_detected=top_bar_detected,
                decision_ui_ready=decision_ui_ready,
                lead_team_found=bool(lead_team),
            ),
        )
        return FrameObservation(
            frame_index=frame_index,
            timestamp_s=timestamp_s,
            scene=scene,
            hud_diff=hud_diff,
            own_balls_raw=own_balls_raw,
            opp_balls_raw=opp_balls_raw,
            own=own_vitals,
            opp=opp_vitals,
            toasts=toasts,
            decision_ui_ready=decision_ui_ready,
            corner_energy=corner_energy,
            ocr_ran=ocr_ran,
            lead_team=lead_team,
            opp_lead_team=opp_lead_team,
            scanned_own_skills=scanned_skills,
            raw_ocr_debug=raw_debug,
        )
