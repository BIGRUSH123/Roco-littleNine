"""backend/vision/pipeline/trait_detector.py — 精灵脚下状态栏槽位切分与特性图标检测器。

实测战斗画面规律：
1. 战斗内的异常/印记/能力升降/特性图标横向排列在精灵脚下（而非顶部血条下方），
   在 1920×1080 基准下，单个图标为直径约 26–30 px 的扁平圆形徽章，相邻中心距约 41 px；
   同对局镜头下位置固定，新图标插入时按固定步长将右侧图标顺次推开；不同体型精灵换场时
   纵向略有 ±8% 机位偏移。
2. 游戏内特性图标是扁平双色圆形小徽章，与 Bwiki 特性图鉴的 256×256 `Feature_*.png` 不同。
   但战斗中每只精灵的特性唯一固定（`data/sprites/*.json` 的 `ability` / `ability_id`），
   且顶部血条 OCR 已先给出当前精灵名，因此无需 1-vs-260 分类，只需两级识别：
   - 第 1 级（固定槽位切分）：在脚下 ROI 内定位水平成排的圆形徽章槽位；
   - 第 2 级（已知状态优先 + 已知精灵特性绑定）：
     a) 先匹配通用异常/印记/词条模板（复用 `AbnormalIconDetector` 模板库）；
     b) 再过滤通用能力升降圆标（绿 `↑` / 红 `↓` 或自定义 `buff_icons/` 模板），防止误判为特性；
     c) 剩余槽位：若 `data/vision/trait_icons_ingame/` 已有该精灵特性的游戏内实拍小图标，
        直接做 1-vs-1 圆形前景 NCC + HSV 校验；若尚无实拍模板且开启 `allow_unmatched_fallback`，
        则基于当前精灵先验归因为该特性（并可选自动落盘待审核小图，持续积累真实模板库）。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image

try:
    import cv2
except Exception:  # pragma: no cover - optional runtime dependency fallback
    cv2 = None  # type: ignore[assignment]

from backend.vision.pipeline.abnormal_detector import (
    AbnormalIconDetector,
    IconCategory,
    _compute_masked_hsv_hist,
    _masked_ncc,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SPRITES_DIR = _REPO_ROOT / "data" / "sprites"
DEFAULT_INGAME_TRAIT_DIR = _REPO_ROOT / "data" / "vision" / "trait_icons_ingame"
DEFAULT_BUFF_TEMPLATE_DIR = _REPO_ROOT / "data" / "vision" / "buff_icons"

# 1080p 基准下的精灵脚下状态栏搜索区（留有足够纵向余量兼容不同体型换场机位）
DEFAULT_OWN_GROUND_STATUS_ROI: tuple[float, float, float, float] = (0.32, 0.64, 0.56, 0.86)
DEFAULT_OPP_GROUND_STATUS_ROI: tuple[float, float, float, float] = (0.60, 0.48, 0.84, 0.68)

# 1080p 基准尺度常数
_REF_FRAME_HEIGHT = 1080.0
_REF_ICON_DIAMETER = 28
_REF_MIN_RADIUS = 11
_REF_MAX_RADIUS = 17
_REF_SLOT_STRIDE_MIN = 30.0
_REF_SLOT_STRIDE_MAX = 54.0
_REF_ROW_Y_TOL = 7.0
_RE_STACK_INT = re.compile(r"\d{1,2}")

SlotKind = Literal["abnormal", "mark", "status", "buff", "trait", "unknown"]


@dataclass(frozen=True)
class SpriteTraitInfo:
    """精灵与固有特性的静态映射条目。"""

    sprite_name: str
    trait_name: str
    ability_id: int | None = None


@dataclass(frozen=True)
class DetectedGroundSlot:
    """精灵脚下状态栏中切分并归类后的单个圆形槽位。"""

    kind: SlotKind
    name: str
    stacks: int = 1
    score: float = 0.0
    source: str = ""
    # 归一化到整帧 [0, 1] 的 (x0, y0, x1, y1)
    norm_box: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)


@dataclass(frozen=True)
class GroundTraitDetectResult:
    """单侧精灵脚下状态栏的完整检测结果。"""

    traits: dict[str, int] = field(default_factory=dict)
    abnormals: dict[str, int] = field(default_factory=dict)
    marks: dict[str, int] = field(default_factory=dict)
    statuses: dict[str, int] = field(default_factory=dict)
    buffs: dict[str, int] = field(default_factory=dict)
    slots: tuple[DetectedGroundSlot, ...] = ()
    elapsed_ms: float = 0.0


@dataclass(frozen=True)
class _CircleTemplate:
    name: str
    bgr: np.ndarray
    mask_u8: np.ndarray
    mask_bool: np.ndarray
    hsv_hist: np.ndarray


def _make_circle_mask(size: int, margin_ratio: float = 0.08) -> tuple[np.ndarray, np.ndarray]:
    """生成去掉最外圈 1~2px 抗锯齿边缘的圆形前景 mask。"""
    yy, xx = np.ogrid[:size, :size]
    center = (size - 1) / 2.0
    radius = (size / 2.0) * (1.0 - margin_ratio)
    dist2 = (xx - center) ** 2 + (yy - center) ** 2
    mask_bool = dist2 <= (radius * radius)
    mask_u8 = np.where(mask_bool, np.uint8(255), np.uint8(0))
    return mask_u8, mask_bool


class SpriteTraitRegistry:
    """从 `data/sprites/*.json` 构建精灵名 → 固有特性（ability / ability_id）查询表。"""

    def __init__(self, sprites_dir: Path | str | None = None) -> None:
        self.sprites_dir = Path(sprites_dir) if sprites_dir is not None else DEFAULT_SPRITES_DIR
        self._by_name: dict[str, SpriteTraitInfo] = {}
        self._by_base_name: dict[str, SpriteTraitInfo] = {}
        self._load()

    def _load(self) -> None:
        if not self.sprites_dir.is_dir():
            return
        for p in sorted(self.sprites_dir.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            name = str(data.get("name") or "").strip()
            ability = str(data.get("ability") or "").strip()
            if not name or not ability:
                continue
            raw_id = data.get("ability_id")
            ability_id = int(raw_id) if isinstance(raw_id, (int, float)) else None
            info = SpriteTraitInfo(sprite_name=name, trait_name=ability, ability_id=ability_id)
            self._by_name[name] = info
            base = re.sub(r"[（(].*?[)）]", "", name).strip()
            if base and base not in self._by_base_name:
                self._by_base_name[base] = info

    def __len__(self) -> int:
        return len(self._by_name)

    def get_trait(self, sprite_name: str | None) -> SpriteTraitInfo | None:
        if not sprite_name:
            return None
        cleaned = sprite_name.strip()
        if cleaned in self._by_name:
            return self._by_name[cleaned]
        base = re.sub(r"[（(].*?[)）]", "", cleaned).strip()
        return self._by_base_name.get(base)


def _classify_generic_stat_arrow(patch_bgr: np.ndarray, mask_bool: np.ndarray) -> tuple[str, float] | None:
    """启发式识别通用能力升降圆形图标（青绿色向上箭头 `↑` / 暗红色向下箭头 `↓`）。

    防止未收录的通用能力升降 buff 被排除法误判为精灵特性。
    """
    if cv2 is None:
        return None
    hsv = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2HSV)
    fg = hsv[mask_bool]
    if fg.size == 0:
        return None
    h = fg[:, 0]
    s = fg[:, 1]
    v = fg[:, 2]

    # 青绿色能力提升圆标（实测两张截图：H≈65..98, S>=85, V>=105）
    green_ratio = float(np.mean((h >= 62) & (h <= 100) & (s >= 80) & (v >= 100)))
    if green_ratio >= 0.52:
        return ("能力提升", round(min(0.99, 0.65 + 0.35 * green_ratio), 3))

    # 橘红/玫红能力下降圆标（注意与粉色萌化区分：萌化已先由 status_icons 模板匹配拦截）
    red_ratio = float(np.mean(((h <= 10) | (h >= 170)) & (s >= 115) & (v >= 90)))
    if red_ratio >= 0.55:
        return ("能力下降", round(min(0.99, 0.65 + 0.35 * red_ratio), 3))

    return None


class GroundStatusTraitDetector:
    """精灵脚下状态栏槽位切分 + 异常/印记/通用增益/特性联合检测器。"""

    def __init__(
        self,
        *,
        ingame_trait_dir: Path | str | None = None,
        buff_template_dir: Path | str | None = None,
        sprites_dir: Path | str | None = None,
        abnormal_detector: AbnormalIconDetector | None = None,
        registry: SpriteTraitRegistry | None = None,
        trait_score_threshold: float = 0.72,
        trait_ncc_threshold: float = 0.66,
        trait_hsv_threshold: float = 0.55,
        status_score_threshold: float = 0.68,
        allow_unmatched_fallback: bool = True,
        singleton_fallback_min_quality: float = 1.15,
        auto_harvest_dir: Path | str | None = None,
        read_stacks: bool = True,
        max_stacks: int = 20,
    ) -> None:
        self.ingame_trait_dir = Path(ingame_trait_dir) if ingame_trait_dir is not None else DEFAULT_INGAME_TRAIT_DIR
        self.buff_template_dir = Path(buff_template_dir) if buff_template_dir is not None else DEFAULT_BUFF_TEMPLATE_DIR
        self.registry = registry if registry is not None else SpriteTraitRegistry(sprites_dir=sprites_dir)
        self._abnormal_detector = abnormal_detector
        self.trait_score_threshold = float(trait_score_threshold)
        self.trait_ncc_threshold = float(trait_ncc_threshold)
        self.trait_hsv_threshold = float(trait_hsv_threshold)
        self.status_score_threshold = float(status_score_threshold)
        self.allow_unmatched_fallback = bool(allow_unmatched_fallback)
        self.singleton_fallback_min_quality = float(singleton_fallback_min_quality)
        self.auto_harvest_dir = Path(auto_harvest_dir) if auto_harvest_dir is not None else None
        self.read_stacks = bool(read_stacks)
        self.max_stacks = max(1, int(max_stacks))

        self._circle_mask_u8, self._circle_mask_bool = _make_circle_mask(_REF_ICON_DIAMETER)
        # ability_id (str) 或 trait_name -> list[_CircleTemplate]
        self._ingame_trait_templates: dict[str, list[_CircleTemplate]] = {}
        self._buff_templates: list[_CircleTemplate] = []
        self._status_circle_templates: list[tuple[IconCategory, str, _CircleTemplate]] = []
        self._harvested_keys: set[str] = set()

        self._load_ingame_trait_templates()
        self._load_buff_templates()
        self._build_status_circle_templates()

    @property
    def available(self) -> bool:
        return cv2 is not None

    @property
    def loaded_ingame_traits(self) -> tuple[str, ...]:
        return tuple(sorted(self._ingame_trait_templates.keys()))

    def _load_circle_template(self, path: Path, name: str) -> _CircleTemplate | None:
        if cv2 is None:
            return None
        try:
            rgba = np.asarray(Image.open(path).convert("RGBA"), dtype=np.uint8)
        except OSError:
            return None
        if rgba.size == 0 or rgba.shape[0] < 8 or rgba.shape[1] < 8:
            return None
        bgr = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2BGR)
        resized = cv2.resize(bgr, (_REF_ICON_DIAMETER, _REF_ICON_DIAMETER), interpolation=cv2.INTER_AREA)
        hsv_hist = _compute_masked_hsv_hist(resized, self._circle_mask_u8)
        return _CircleTemplate(
            name=name,
            bgr=resized,
            mask_u8=self._circle_mask_u8,
            mask_bool=self._circle_mask_bool,
            hsv_hist=hsv_hist,
        )

    def _load_ingame_trait_templates(self) -> None:
        if cv2 is None or not self.ingame_trait_dir.is_dir():
            return
        for p in sorted(self.ingame_trait_dir.iterdir()):
            if not p.is_file() or p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                continue
            stem = p.stem.strip()
            if not stem or stem.endswith("_pending"):
                continue
            tpl = self._load_circle_template(p, stem)
            if tpl is None:
                continue
            # 支持 "{ability_id}.png"、"{ability_id}_{trait_name}.png"、"{trait_name}.png"
            parts = re.split(r"[_\-\s]+", stem, maxsplit=1)
            keys = {stem}
            if parts[0].isdigit():
                keys.add(parts[0])
                if len(parts) > 1 and parts[1]:
                    keys.add(parts[1])
            for k in keys:
                self._ingame_trait_templates.setdefault(k, []).append(tpl)

    def _load_buff_templates(self) -> None:
        if cv2 is None or not self.buff_template_dir.is_dir():
            return
        for p in sorted(self.buff_template_dir.iterdir()):
            if not p.is_file() or p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                continue
            tpl = self._load_circle_template(p, p.stem.strip())
            if tpl is not None:
                self._buff_templates.append(tpl)

    def _build_status_circle_templates(self) -> None:
        """从已加载的 AbnormalIconDetector 复用 28x28 圆形标准化模板，实现单槽位快速比对。"""
        if cv2 is None or self._abnormal_detector is None or not self._abnormal_detector.available:
            return
        for (cat, name), variants in self._abnormal_detector._templates.items():
            if not variants:
                continue
            # 选尺寸最接近 28px 的变体
            best_v = min(variants, key=lambda v: abs(v.raw_bgr.shape[0] - _REF_ICON_DIAMETER))
            resized = cv2.resize(
                best_v.stage1_bgr,
                (_REF_ICON_DIAMETER, _REF_ICON_DIAMETER),
                interpolation=cv2.INTER_AREA,
            )
            hsv_hist = _compute_masked_hsv_hist(resized, self._circle_mask_u8)
            tpl = _CircleTemplate(
                name=name,
                bgr=resized,
                mask_u8=self._circle_mask_u8,
                mask_bool=self._circle_mask_bool,
                hsv_hist=hsv_hist,
            )
            self._status_circle_templates.append((cat, name, tpl))

    def _score_patch_vs_template(self, patch_bgr: np.ndarray, tpl: _CircleTemplate) -> tuple[float, float, float]:
        ncc = _masked_ncc(patch_bgr, tpl.bgr, tpl.mask_bool)
        if ncc <= 0.0:
            return 0.0, 0.0, 0.0
        patch_hist = _compute_masked_hsv_hist(patch_bgr, tpl.mask_u8)
        hsv_sim = float(cv2.compareHist(tpl.hsv_hist, patch_hist, cv2.HISTCMP_CORREL))
        fused = 0.65 * ncc + 0.35 * max(0.0, hsv_sim)
        return fused, ncc, hsv_sim

    def _detect_circle_slots(self, roi_bgr: np.ndarray) -> list[tuple[int, int, int, float]]:
        """在 1080p 归一化后的脚下 ROI 内定位水平成排的圆形徽章槽位，返回 [(cx, cy, r, quality), ...]。"""
        rh, rw = roi_bgr.shape[:2]
        if rh < _REF_ICON_DIAMETER or rw < _REF_ICON_DIAMETER:
            return []

        gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
        blurred = cv2.GaussianBlur(gray, (3, 3), 0.8)
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)

        raw_circles = cv2.HoughCircles(
            blurred,
            cv2.HOUGH_GRADIENT,
            dp=1.2,
            minDist=26,
            param1=90,
            param2=18,
            minRadius=_REF_MIN_RADIUS,
            maxRadius=_REF_MAX_RADIUS,
        )
        candidates: list[tuple[int, int, int, float]] = []
        if raw_circles is not None and raw_circles.size > 0:
            for cx_f, cy_f, r_f in raw_circles[0]:
                cx, cy, r = int(round(cx_f)), int(round(cy_f)), int(round(r_f))
                if cx - r < 1 or cy - r < 1 or cx + r >= rw - 1 or cy + r >= rh - 1:
                    continue
                q = self._evaluate_badge_quality(roi_bgr, hsv, gray, cx, cy, r)
                if q > 0.0:
                    candidates.append((cx, cy, r, q))

        # 补充高饱和度紧凑色块中心（兜底霍夫漏检的亮色纯圆标，如粉色萌化、青绿↑）
        sat_mask = ((hsv[:, :, 1] >= 75) & (hsv[:, :, 2] >= 90)).astype(np.uint8)
        num_cc, _labels, stats, centroids = cv2.connectedComponentsWithStats(sat_mask)
        for i in range(1, num_cc):
            area = int(stats[i, cv2.CC_STAT_AREA])
            bw = int(stats[i, cv2.CC_STAT_WIDTH])
            bh = int(stats[i, cv2.CC_STAT_HEIGHT])
            if not (180 <= area <= 1100 and 16 <= bw <= 38 and 16 <= bh <= 38):
                continue
            aspect = bw / float(max(1, bh))
            if not (0.68 <= aspect <= 1.45):
                continue
            cx = int(round(float(centroids[i][0])))
            cy = int(round(float(centroids[i][1])))
            r = int(round(min(max(bw, bh) / 2.0, float(_REF_MAX_RADIUS))))
            r = max(_REF_MIN_RADIUS, min(_REF_MAX_RADIUS, r))
            if cx - r < 1 or cy - r < 1 or cx + r >= rw - 1 or cy + r >= rh - 1:
                continue
            if any((cx - ox) ** 2 + (cy - oy) ** 2 < 18 * 18 for ox, oy, _, _ in candidates):
                continue
            q = self._evaluate_badge_quality(roi_bgr, hsv, gray, cx, cy, r)
            if q > 0.0:
                candidates.append((cx, cy, r, q))

        if not candidates:
            return []

        # 按质量降序做圆形去重
        candidates.sort(key=lambda c: c[3], reverse=True)
        dedup: list[tuple[int, int, int, float]] = []
        for c in candidates:
            if any((c[0] - d[0]) ** 2 + (c[1] - d[1]) ** 2 < 22 * 22 for d in dedup):
                continue
            dedup.append(c)

        # 水平行聚类：同一排图标具有几乎一致的 cy 和 ~30..54px 的整数倍水平间距
        best_row: list[tuple[int, int, int, float]] = []
        best_row_score = -1.0
        for anchor in dedup:
            row = [c for c in dedup if abs(c[1] - anchor[1]) <= _REF_ROW_Y_TOL]
            row.sort(key=lambda c: c[0])
            # 按水平间距连成连续槽位链
            chains: list[list[tuple[int, int, int, float]]] = []
            for item in row:
                if not chains:
                    chains.append([item])
                    continue
                dx = item[0] - chains[-1][-1][0]
                if _REF_SLOT_STRIDE_MIN <= dx <= _REF_SLOT_STRIDE_MAX * 2.1:
                    chains[-1].append(item)
                else:
                    chains.append([item])
            for chain in chains:
                # 优先多图标成排链，其次按视觉质量之和排序
                row_score = sum(c[3] for c in chain) + (0.45 * (len(chain) - 1))
                if row_score > best_row_score:
                    best_row_score = row_score
                    best_row = chain

        best_row.sort(key=lambda c: c[0])
        return best_row

    def _evaluate_badge_quality(
        self,
        roi_bgr: np.ndarray,
        roi_hsv: np.ndarray,
        roi_gray: np.ndarray,
        cx: int,
        cy: int,
        r: int,
    ) -> float:
        """过滤场地地砖纹理伪圆：真实状态徽章内部具有高对比度/鲜明色彩且与外环背景有明显分界。"""
        rh, rw = roi_gray.shape[:2]
        pad = r + 4
        x0, y0 = max(0, cx - pad), max(0, cy - pad)
        x1, y1 = min(rw, cx + pad + 1), min(rh, cy + pad + 1)
        patch_bgr = roi_bgr[y0:y1, x0:x1]
        patch_hsv = roi_hsv[y0:y1, x0:x1]
        patch_gray = roi_gray[y0:y1, x0:x1]

        yy, xx = np.ogrid[y0:y1, x0:x1]
        dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
        inner = dist <= (r * 0.88)
        outer = (dist >= (r + 1.5)) & (dist <= (r + 4.0))
        if int(np.count_nonzero(inner)) < 40 or int(np.count_nonzero(outer)) < 20:
            return 0.0

        inner_gray = patch_gray[inner].astype(np.float32)
        inner_std = float(inner_gray.std())
        if inner_std < 14.0:
            return 0.0

        inner_mean_bgr = patch_bgr[inner].astype(np.float32).mean(axis=0)
        outer_mean_bgr = patch_bgr[outer].astype(np.float32).mean(axis=0)
        bg_contrast = float(np.linalg.norm(inner_mean_bgr - outer_mean_bgr))
        if bg_contrast < 28.0:
            return 0.0

        inner_sat = float(patch_hsv[inner, 1].mean())
        # 既允许亮色高饱和图标，也允许深暗底+亮图案（如深紫底骷髅）
        dark_badge = float(inner_gray.mean()) < 95.0 and bg_contrast >= 45.0
        if inner_sat < 35.0 and not dark_badge:
            return 0.0

        return round(min(2.0, bg_contrast / 90.0 + inner_std / 60.0 + inner_sat / 180.0), 3)

    def _read_slot_stacks(
        self,
        roi_rgb: np.ndarray,
        slot_boxes: list[tuple[int, int, int, int]],
        ocr_engine: Any | None,
    ) -> list[int]:
        """复用轻量横条拼接 OCR 读取每个槽位右下角层数。"""
        counts = [1] * len(slot_boxes)
        if not self.read_stacks or ocr_engine is None or not slot_boxes:
            return counts

        sh, sw = roi_rgb.shape[:2]
        crops: list[tuple[int, Image.Image]] = []
        for idx, (x, y, tw, th) in enumerate(slot_boxes):
            bx0 = max(0, x + int(tw * 0.35))
            by0 = max(0, y + int(th * 0.35))
            bx1 = min(sw, x + tw + max(5, int(tw * 0.30)))
            by1 = min(sh, y + th + max(4, int(th * 0.25)))
            if bx1 - bx0 < 4 or by1 - by0 < 4:
                continue
            crop = Image.fromarray(roi_rgb[by0:by1, bx0:bx1])
            scale = max(2.0, 48.0 / float(max(1, crop.height)))
            crop = crop.resize(
                (max(8, int(round(crop.width * scale))), max(8, int(round(crop.height * scale)))),
                Image.Resampling.BICUBIC,
            )
            crops.append((idx, crop))

        if not crops:
            return counts

        gap = 16
        total_w = sum(c.width for _, c in crops) + gap * (len(crops) - 1)
        max_h = max(c.height for _, c in crops)
        canvas = Image.new("RGB", (total_w, max_h), (0, 0, 0))
        spans: list[tuple[int, int, int]] = []
        cursor = 0
        for idx, crop in crops:
            canvas.paste(crop, (cursor, 0))
            spans.append((idx, cursor, cursor + crop.width))
            cursor += crop.width + gap

        try:
            from scripts import hud_ocr

            boxes = hud_ocr._ocr_boxes(canvas, engine=ocr_engine)
        except Exception:
            return counts

        for text, conf, _yc, x0, _y0, x1, _y1 in boxes:
            if conf < 0.45:
                continue
            m = _RE_STACK_INT.search(text)
            if not m:
                continue
            val = int(m.group(0))
            if not (1 <= val <= self.max_stacks):
                continue
            xc = (x0 + x1) / 2.0
            for idx, sx0, sx1 in spans:
                if sx0 - 4 <= xc <= sx1 + 4:
                    counts[idx] = val
                    break
        return counts

    def _maybe_harvest_trait_crop(self, trait_info: SpriteTraitInfo, patch_bgr: np.ndarray) -> None:
        if self.auto_harvest_dir is None:
            return
        key = f"{trait_info.ability_id or 'na'}_{trait_info.trait_name}"
        if key in self._harvested_keys:
            return
        self._harvested_keys.add(key)
        try:
            self.auto_harvest_dir.mkdir(parents=True, exist_ok=True)
            out_path = self.auto_harvest_dir / f"{key}_pending.png"
            if not out_path.exists():
                rgb = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2RGB)
                Image.fromarray(rgb).save(out_path)
        except OSError:
            pass

    def _get_ingame_templates_for_trait(self, trait_info: SpriteTraitInfo) -> list[_CircleTemplate]:
        templates: list[_CircleTemplate] = []
        if trait_info.ability_id is not None:
            templates.extend(self._ingame_trait_templates.get(str(trait_info.ability_id), ()))
        if trait_info.trait_name in self._ingame_trait_templates:
            for tpl in self._ingame_trait_templates[trait_info.trait_name]:
                if tpl not in templates:
                    templates.append(tpl)
        return templates

    def detect(
        self,
        img: Image.Image,
        roi: tuple[float, float, float, float],
        *,
        sprite_name: str | None = None,
        ocr_engine: Any | None = None,
    ) -> GroundTraitDetectResult | None:
        """检测单侧精灵脚下状态栏内的特性、异常、印记与通用增益。不可用时返回 None。"""
        if not self.available or cv2 is None:
            return None

        t0 = time.perf_counter()
        iw, ih = img.size
        left = max(0, min(iw - 1, int(round(roi[0] * iw))))
        top = max(0, min(ih - 1, int(round(roi[1] * ih))))
        right = max(left + 1, min(iw, int(round(roi[2] * iw))))
        bottom = max(top + 1, min(ih, int(round(roi[3] * ih))))
        crop = img.crop((left, top, right, bottom)).convert("RGB")

        arr_rgb = np.asarray(crop, dtype=np.uint8)
        if arr_rgb.shape[0] < 16 or arr_rgb.shape[1] < 16:
            return GroundTraitDetectResult(elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2))

        # 统一缩放到 1080p 等效像素尺度，使圆形半径与步长在不同分辨率下保持常数
        scale = _REF_FRAME_HEIGHT / float(max(1, ih))
        norm_w = max(1, int(round(arr_rgb.shape[1] * scale)))
        norm_h = max(1, int(round(arr_rgb.shape[0] * scale)))
        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
        roi_rgb = cv2.resize(arr_rgb, (norm_w, norm_h), interpolation=interp)
        roi_bgr = cv2.cvtColor(roi_rgb, cv2.COLOR_RGB2BGR)

        circles = self._detect_circle_slots(roi_bgr)
        if not circles:
            return GroundTraitDetectResult(elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2))

        expected_trait = self.registry.get_trait(sprite_name)
        ingame_tpls = self._get_ingame_templates_for_trait(expected_trait) if expected_trait is not None else []

        slot_boxes: list[tuple[int, int, int, int]] = []
        classified: list[tuple[SlotKind, str, float, str, tuple[float, float, float, float]]] = []
        unmatched_slots: list[tuple[int, np.ndarray, float]] = []

        for cx, cy, r, quality in circles:
            x0 = max(0, cx - r)
            y0 = max(0, cy - r)
            x1 = min(norm_w, cx + r)
            y1 = min(norm_h, cy + r)
            raw_patch = roi_bgr[y0:y1, x0:x1]
            if raw_patch.shape[0] < 8 or raw_patch.shape[1] < 8:
                continue
            patch_28 = cv2.resize(raw_patch, (_REF_ICON_DIAMETER, _REF_ICON_DIAMETER), interpolation=cv2.INTER_AREA)

            norm_box = (
                round((left + x0 / scale) / float(iw), 4),
                round((top + y0 / scale) / float(ih), 4),
                round((left + x1 / scale) / float(iw), 4),
                round((top + y1 / scale) / float(ih), 4),
            )
            slot_idx = len(slot_boxes)
            slot_boxes.append((x0, y0, x1 - x0, y1 - y0))

            # 1) 优先匹配已知异常 / 印记 / 词条状态模板
            best_status: tuple[float, IconCategory, str] | None = None
            for cat, name, tpl in self._status_circle_templates:
                fused, ncc, hsv_sim = self._score_patch_vs_template(patch_28, tpl)
                if ncc >= 0.62 and hsv_sim >= 0.50 and fused >= self.status_score_threshold:
                    if best_status is None or fused > best_status[0]:
                        best_status = (fused, cat, name)
            if best_status is not None:
                sc, cat, name = best_status
                classified.append((cat, name, round(sc, 3), "status_template", norm_box))
                continue

            # 2) 匹配通用能力升降圆标（自定义 buff 模板优先，其次颜色启发式）
            best_buff: tuple[float, str] | None = None
            for tpl in self._buff_templates:
                fused, ncc, hsv_sim = self._score_patch_vs_template(patch_28, tpl)
                if ncc >= 0.65 and hsv_sim >= 0.55 and fused >= 0.72:
                    if best_buff is None or fused > best_buff[0]:
                        best_buff = (fused, tpl.name)
            if best_buff is not None:
                classified.append(("buff", best_buff[1], round(best_buff[0], 3), "buff_template", norm_box))
                continue

            arrow = _classify_generic_stat_arrow(patch_28, self._circle_mask_bool)
            if arrow is not None:
                classified.append(("buff", arrow[0], arrow[1], "stat_arrow_heuristic", norm_box))
                continue

            # 3) 若当前精灵已有游戏内实拍特性模板，直接做 1-vs-1 精确验证
            if expected_trait is not None and ingame_tpls:
                best_tr = 0.0
                for tpl in ingame_tpls:
                    fused, ncc, hsv_sim = self._score_patch_vs_template(patch_28, tpl)
                    if ncc >= self.trait_ncc_threshold and hsv_sim >= self.trait_hsv_threshold and fused > best_tr:
                        best_tr = fused
                if best_tr >= self.trait_score_threshold:
                    classified.append(("trait", expected_trait.trait_name, round(best_tr, 3), "ingame_template", norm_box))
                    continue

            # 暂标记为 unknown，稍后决定是否按零样本排除法归因为当前精灵特性
            classified.append(("unknown", "", quality, "unmatched", norm_box))
            unmatched_slots.append((slot_idx, patch_28, quality))

        # 4) 零样本排除法：尚无实拍模板时，将质量最高的一个未匹配圆形槽位归因为当前精灵固有特性；
        # 若整行只有单个孤立候选（无已验证状态图标共行），提高质量门槛以防场地背景伪圆误报。
        if (
            expected_trait is not None
            and not ingame_tpls
            and self.allow_unmatched_fallback
            and unmatched_slots
            and not any(k == "trait" for k, *_ in classified)
        ):
            best_idx, best_patch, best_q = max(unmatched_slots, key=lambda item: item[2])
            has_verified_peer = any(k in ("abnormal", "mark", "status", "buff") for k, *_ in classified)
            if has_verified_peer or best_q >= self.singleton_fallback_min_quality:
                _, _, _, _, norm_box = classified[best_idx]
                classified[best_idx] = (
                    "trait",
                    expected_trait.trait_name,
                    round(min(0.95, 0.55 + 0.2 * best_q), 3),
                    "slot_fallback",
                    norm_box,
                )
                self._maybe_harvest_trait_crop(expected_trait, best_patch)

        stacks = self._read_slot_stacks(roi_rgb, slot_boxes, ocr_engine)

        traits: dict[str, int] = {}
        abnormals: dict[str, int] = {}
        marks: dict[str, int] = {}
        statuses: dict[str, int] = {}
        buffs: dict[str, int] = {}
        final_slots: list[DetectedGroundSlot] = []

        for (kind, name, score, source, norm_box), stack_val in zip(classified, stacks):
            final_slots.append(
                DetectedGroundSlot(
                    kind=kind,
                    name=name,
                    stacks=stack_val,
                    score=score,
                    source=source,
                    norm_box=norm_box,
                )
            )
            if not name:
                continue
            if kind == "trait":
                traits[name] = max(traits.get(name, 0), stack_val)
            elif kind == "abnormal":
                abnormals[name] = max(abnormals.get(name, 0), stack_val)
            elif kind == "mark":
                marks[name] = max(marks.get(name, 0), stack_val)
            elif kind == "status":
                statuses[name] = max(statuses.get(name, 0), stack_val)
            elif kind == "buff":
                buffs[name] = max(buffs.get(name, 0), stack_val)

        return GroundTraitDetectResult(
            traits=traits,
            abnormals=abnormals,
            marks=marks,
            statuses=statuses,
            buffs=buffs,
            slots=tuple(final_slots),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
