"""backend/vision/pipeline/abnormal_detector.py — 血条下方全量状态/异常/印记图标检测器。

支持三类官方 Bwiki `BattleStatus_*.png` 图标（共 24+ 种）：
1. 异常状态（`abnormals`）：灼烧、冻结、中毒、寄生、萌化、眩晕、引电
2. 场地/精灵印记（`marks`）：中毒印记、攻击印记、棘刺印记、光合印记、湿润印记、蓄电印记、
   风起印记、降灵印记、蓄势印记、龙噬印记、减速印记、星陨印记、萌芽印记、暗涌印记
3. 词条特殊状态（`statuses`）：迅捷、先手、吸血、禁足

两阶段架构（兼顾速度与零误报）：
- 默认同时加载 `data/vision/status_icons/` 与 `data/vision/abnormal_icons/` 下的模板；
  显式传入 `template_dir` 时仅加载该目录（便于单测与自定义目录隔离）；
- 缺失 OpenCV 或模板目录为空时自动降级（`available=False`，`detect()` 返回 `None`），绝不误清空影子状态；
- Stage 1（高速定位）：无 mask 的 SIMD/FFT `cv2.TM_CCOEFF_NORMED`；
- Stage 2（严格前景校验 + 空间 NMS）：前景 alpha mask 内独立检验结构 NCC（`>= 0.72`）、
  HSV 颜色直方图相关性（`>= 0.60`）、综合分（`>= 0.75`）及同槽位空间 NMS；
- 仅在最终命中图标时，按需将命中图标右下角层数角标拼成极小横条做单次 RapidOCR 读取层数。
"""

from __future__ import annotations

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

DEFAULT_ABNORMAL_TEMPLATE_DIR = Path(__file__).resolve().parents[3] / "data" / "vision" / "abnormal_icons"
DEFAULT_STATUS_TEMPLATE_DIR = Path(__file__).resolve().parents[3] / "data" / "vision" / "status_icons"
DEFAULT_OWN_ABNORMALS_ROI: tuple[float, float, float, float] = (0.04, 0.112, 0.22, 0.155)
DEFAULT_OPP_ABNORMALS_ROI: tuple[float, float, float, float] = (0.78, 0.112, 0.96, 0.155)

_REF_STRIP_HEIGHT = 48.0
_REF_ICON_HEIGHT = 24.0
_HUD_DARK_BG_BGR = np.array([42, 34, 30], dtype=np.float32)
_RE_STACK_INT = re.compile(r"\d{1,2}")

IconCategory = Literal["abnormal", "mark", "status"]

_FILENAME_TO_ABNORMAL: dict[str, str] = {
    "灼烧": "灼烧",
    "burn": "灼烧",
    "冻结": "冻结",
    "freeze": "冻结",
    "frost": "冻结",
    "中毒": "中毒",
    "剧毒": "中毒",
    "poison": "中毒",
    "寄生": "寄生",
    "parasite": "寄生",
    "leech": "寄生",
    "萌化": "萌化",
    "charm": "萌化",
    "眩晕": "眩晕",
    "晕眩": "眩晕",
    "stun": "眩晕",
    "引电": "引电",
    "shock": "引电",
    "electrify": "引电",
}

_FILENAME_TO_MARK: dict[str, str] = {
    "中毒印记": "中毒印记",
    "攻击印记": "攻击印记",
    "棘刺印记": "棘刺印记",
    "棘刺": "棘刺印记",
    "光合印记": "光合印记",
    "湿润印记": "湿润印记",
    "润泽印记": "润泽印记",
    "蓄电印记": "蓄电印记",
    "风起印记": "风起印记",
    "风起": "风起印记",
    "降灵印记": "降灵印记",
    "蓄势印记": "蓄势印记",
    "龙噬印记": "龙噬印记",
    "减速印记": "减速印记",
    "星陨印记": "星陨印记",
    "萌芽印记": "萌芽印记",
    "暗涌印记": "暗涌印记",
}

_FILENAME_TO_STATUS: dict[str, str] = {
    "迅捷": "迅捷",
    "先手": "先手",
    "吸血": "吸血",
    "禁足": "禁足",
}


def resolve_abnormal_name_from_stem(stem: str) -> str | None:
    """将模板文件名主干映射为标准异常状态名（不含印记与词条状态）。"""
    cleaned = stem.strip().lower()
    if not cleaned:
        return None
    if cleaned in _FILENAME_TO_ABNORMAL:
        return _FILENAME_TO_ABNORMAL[cleaned]
    prefix = re.split(r"[_\-\s.]+", cleaned, maxsplit=1)[0]
    return _FILENAME_TO_ABNORMAL.get(prefix)


def resolve_icon_spec_from_stem(stem: str) -> tuple[IconCategory, str] | None:
    """将模板文件名主干映射为 (category, canonical_name)，支持异常/印记/词条状态三类。"""
    cleaned = stem.strip().lower()
    if not cleaned:
        return None
    prefix = re.split(r"[_\-\s.]+", cleaned, maxsplit=1)[0]
    for key in (cleaned, prefix):
        if key in _FILENAME_TO_ABNORMAL:
            return ("abnormal", _FILENAME_TO_ABNORMAL[key])
        if key in _FILENAME_TO_MARK:
            return ("mark", _FILENAME_TO_MARK[key])
        if key in _FILENAME_TO_STATUS:
            return ("status", _FILENAME_TO_STATUS[key])
    return None


def _compute_masked_hsv_hist(bgr: np.ndarray, mask: np.ndarray | None) -> np.ndarray:
    """计算前景区域的归一化 H-S 二维直方图。"""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], mask, [18, 8], [0, 180, 0, 256])
    cv2.normalize(hist, hist, alpha=1.0, norm_type=cv2.NORM_L1)
    return hist


def _masked_ncc(patch_bgr: np.ndarray, tpl_bgr: np.ndarray, mask_bool: np.ndarray | None) -> float:
    """在前景像素上计算 3 通道零均值归一化互相关，同时过滤平坦低方差背景。"""
    if mask_bool is not None:
        p = patch_bgr[mask_bool].astype(np.float32).reshape(-1)
        t = tpl_bgr[mask_bool].astype(np.float32).reshape(-1)
    else:
        p = patch_bgr.astype(np.float32).reshape(-1)
        t = tpl_bgr.astype(np.float32).reshape(-1)
    if p.size < 24:
        return 0.0
    p_centered = p - p.mean()
    t_centered = t - t.mean()
    p_std = float(np.sqrt(np.mean(p_centered * p_centered)))
    t_std = float(np.sqrt(np.mean(t_centered * t_centered)))
    if p_std < 12.0 or t_std < 8.0:
        return 0.0
    denom = float(np.linalg.norm(p_centered) * np.linalg.norm(t_centered))
    if denom <= 1e-6:
        return 0.0
    return float(np.dot(p_centered, t_centered) / denom)


def _box_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return float(inter) / float(max(1, union))


@dataclass(frozen=True)
class _TemplateVariant:
    stage1_bgr: np.ndarray
    raw_bgr: np.ndarray
    mask_u8: np.ndarray | None
    mask_bool: np.ndarray | None
    hsv_hist: np.ndarray


@dataclass(frozen=True)
class AbnormalDetectResult:
    """单侧状态条的检测结果（自动拆分为异常 / 印记 / 词条状态三类）。"""

    abnormals: dict[str, int] = field(default_factory=dict)
    marks: dict[str, int] = field(default_factory=dict)
    statuses: dict[str, int] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)
    elapsed_ms: float = 0.0


class AbnormalIconDetector:
    """两阶段多尺度全量状态图标检测器（异常 + 印记 + 词条状态）。"""

    def __init__(
        self,
        template_dir: Path | str | None = None,
        *,
        extra_template_dirs: tuple[Path | str, ...] = (),
        scales: tuple[float, ...] = (0.80, 0.95, 1.10, 1.25),
        score_threshold: float = 0.75,
        ncc_threshold: float = 0.72,
        stage1_threshold: float = 0.55,
        hsv_threshold: float = 0.60,
        read_stacks: bool = True,
        max_stacks: int = 20,
    ) -> None:
        if template_dir is not None:
            dirs = [Path(template_dir), *(Path(d) for d in extra_template_dirs)]
            self.template_dir = Path(template_dir)
        else:
            dirs = [DEFAULT_STATUS_TEMPLATE_DIR, DEFAULT_ABNORMAL_TEMPLATE_DIR, *(Path(d) for d in extra_template_dirs)]
            self.template_dir = DEFAULT_STATUS_TEMPLATE_DIR
        self._template_dirs: tuple[Path, ...] = tuple(dict.fromkeys(dirs))
        self.scales = scales
        self.score_threshold = float(score_threshold)
        self.ncc_threshold = float(ncc_threshold)
        self.stage1_threshold = float(stage1_threshold)
        self.hsv_threshold = float(hsv_threshold)
        self.read_stacks = bool(read_stacks)
        self.max_stacks = max(1, int(max_stacks))
        # (category, canonical_name) -> list[_TemplateVariant]
        self._templates: dict[tuple[IconCategory, str], list[_TemplateVariant]] = {}
        self._load_templates()

    @property
    def available(self) -> bool:
        return cv2 is not None and len(self._templates) > 0

    @property
    def loaded_abnormals(self) -> tuple[str, ...]:
        return tuple(sorted(name for cat, name in self._templates if cat == "abnormal"))

    @property
    def loaded_marks(self) -> tuple[str, ...]:
        return tuple(sorted(name for cat, name in self._templates if cat == "mark"))

    @property
    def loaded_statuses(self) -> tuple[str, ...]:
        return tuple(sorted(name for cat, name in self._templates if cat == "status"))

    @property
    def loaded_all(self) -> tuple[str, ...]:
        return tuple(sorted(name for _cat, name in self._templates))

    def _load_templates(self) -> None:
        if cv2 is None:
            return
        # 若多个目录存在同名图标（如 status_icons/中毒.png 与 abnormal_icons/中毒.png），
        # 按目录顺序只加载首个，避免完全相同的图标被重复匹配两次拖慢耗时。
        loaded_keys: set[tuple[IconCategory, str]] = set()
        for tdir in self._template_dirs:
            if not tdir.is_dir():
                continue
            dir_loaded: set[tuple[IconCategory, str]] = set()
            for p in sorted(tdir.iterdir()):
                if not p.is_file() or p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                    continue
                spec = resolve_icon_spec_from_stem(p.stem)
                if spec is None:
                    continue
                if spec in loaded_keys and spec not in dir_loaded:
                    continue
                try:
                    rgba = np.asarray(Image.open(p).convert("RGBA"), dtype=np.uint8)
                except OSError:
                    continue
                if rgba.size == 0 or rgba.shape[0] < 6 or rgba.shape[1] < 6:
                    continue

                alpha = rgba[:, :, 3]
                has_transparency = bool(np.any(alpha < 128) and np.any(alpha >= 128))
                if has_transparency:
                    ys, xs = np.where(alpha >= 32)
                    if ys.size == 0 or xs.size == 0:
                        continue
                    rgba = rgba[int(ys.min()) : int(ys.max()) + 1, int(xs.min()) : int(xs.max()) + 1]
                    alpha = rgba[:, :, 3]

                raw_bgr = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2BGR)
                if has_transparency:
                    a_f = (alpha.astype(np.float32) / 255.0)[:, :, None]
                    comp_bgr = np.clip(
                        raw_bgr.astype(np.float32) * a_f + _HUD_DARK_BG_BGR * (1.0 - a_f), 0, 255
                    ).astype(np.uint8)
                    mask_u8: np.ndarray | None = np.where(alpha >= 128, np.uint8(255), np.uint8(0))
                else:
                    comp_bgr = raw_bgr
                    mask_u8 = None

                base_h, base_w = raw_bgr.shape[:2]
                if base_h > _REF_ICON_HEIGHT * 1.25:
                    ratio = _REF_ICON_HEIGHT / float(base_h)
                    new_w = max(6, int(round(base_w * ratio)))
                    new_h = max(6, int(round(base_h * ratio)))
                    raw_bgr = cv2.resize(raw_bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)
                    comp_bgr = cv2.resize(comp_bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)
                    if mask_u8 is not None:
                        mask_u8 = cv2.resize(mask_u8, (new_w, new_h), interpolation=cv2.INTER_NEAREST)

                variants = self._templates.setdefault(spec, [])
                for sc in self.scales:
                    tw = max(4, int(round(raw_bgr.shape[1] * sc)))
                    th = max(4, int(round(raw_bgr.shape[0] * sc)))
                    if abs(sc - 1.0) < 1e-6:
                        v_raw = raw_bgr
                        v_comp = comp_bgr
                        v_mask = mask_u8
                    else:
                        interp = cv2.INTER_AREA if sc < 1.0 else cv2.INTER_LINEAR
                        v_raw = cv2.resize(raw_bgr, (tw, th), interpolation=interp)
                        v_comp = cv2.resize(comp_bgr, (tw, th), interpolation=interp)
                        v_mask = (
                            cv2.resize(mask_u8, (tw, th), interpolation=cv2.INTER_NEAREST)
                            if mask_u8 is not None
                            else None
                        )
                    if v_mask is not None and int(np.count_nonzero(v_mask)) < 16:
                        v_mask = None
                    v_mask_bool = (v_mask > 0) if v_mask is not None else None
                    hsv_hist = _compute_masked_hsv_hist(v_raw, v_mask)
                    variants.append(
                        _TemplateVariant(
                            stage1_bgr=v_comp,
                            raw_bgr=v_raw,
                            mask_u8=v_mask,
                            mask_bool=v_mask_bool,
                            hsv_hist=hsv_hist,
                        )
                    )
                dir_loaded.add(spec)
            loaded_keys.update(dir_loaded)

    def _read_stack_counts(
        self,
        strip_rgb: np.ndarray,
        matched_boxes: list[tuple[IconCategory, str, int, int, int, int]],
        ocr_engine: Any,
    ) -> dict[tuple[IconCategory, str], int]:
        """将命中图标的右下角层数角标拼成单张横条，做一次轻量 OCR 读取层数。"""
        counts: dict[tuple[IconCategory, str], int] = {(cat, name): 1 for cat, name, *_ in matched_boxes}
        if not self.read_stacks or ocr_engine is None or not matched_boxes:
            return counts

        sh, sw = strip_rgb.shape[:2]
        crops: list[tuple[tuple[IconCategory, str], Image.Image]] = []
        for cat, name, x, y, tw, th in matched_boxes:
            bx0 = max(0, x + int(tw * 0.35))
            by0 = max(0, y + int(th * 0.35))
            bx1 = min(sw, x + tw + max(4, int(tw * 0.25)))
            by1 = min(sh, y + th + max(4, int(th * 0.20)))
            if bx1 - bx0 < 4 or by1 - by0 < 4:
                continue
            crop = Image.fromarray(strip_rgb[by0:by1, bx0:bx1])
            scale = max(2.0, 48.0 / float(max(1, crop.height)))
            crop = crop.resize(
                (max(8, int(round(crop.width * scale))), max(8, int(round(crop.height * scale)))),
                Image.Resampling.BICUBIC,
            )
            crops.append(((cat, name), crop))

        if not crops:
            return counts

        gap = 16
        total_w = sum(c.width for _, c in crops) + gap * (len(crops) - 1)
        max_h = max(c.height for _, c in crops)
        canvas = Image.new("RGB", (total_w, max_h), (0, 0, 0))
        spans: list[tuple[tuple[IconCategory, str], int, int]] = []
        cursor = 0
        for key, crop in crops:
            canvas.paste(crop, (cursor, 0))
            spans.append((key, cursor, cursor + crop.width))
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
            for key, sx0, sx1 in spans:
                if sx0 - 4 <= xc <= sx1 + 4:
                    counts[key] = val
                    break
        return counts

    def detect(
        self,
        img: Image.Image,
        roi: tuple[float, float, float, float],
        *,
        ocr_engine: Any | None = None,
    ) -> AbnormalDetectResult | None:
        """检测指定 ROI 条带内的异常、印记与词条状态图标及层数。不可用时返回 None。"""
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
        if arr_rgb.shape[0] < 8 or arr_rgb.shape[1] < 16:
            return AbnormalDetectResult(
                abnormals={},
                marks={},
                statuses={},
                scores={},
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        scale_h = _REF_STRIP_HEIGHT / float(arr_rgb.shape[0])
        target_w = max(1, int(round(arr_rgb.shape[1] * scale_h)))
        norm_h = int(_REF_STRIP_HEIGHT)
        interp = cv2.INTER_AREA if scale_h < 1.0 else cv2.INTER_LINEAR
        strip_rgb = cv2.resize(arr_rgb, (target_w, norm_h), interpolation=interp)
        strip_bgr = cv2.cvtColor(strip_rgb, cv2.COLOR_RGB2BGR)

        scores: dict[str, float] = {}
        candidates: list[tuple[float, IconCategory, str, int, int, int, int]] = []
        for (cat, name), variants in self._templates.items():
            best_fused = 0.0
            best_box: tuple[int, int, int, int] | None = None
            for v in variants:
                th, tw = v.stage1_bgr.shape[:2]
                if th > strip_bgr.shape[0] or tw > strip_bgr.shape[1]:
                    continue
                res = cv2.matchTemplate(strip_bgr, v.stage1_bgr, cv2.TM_CCOEFF_NORMED)
                _, max_val, _, max_loc = cv2.minMaxLoc(res)
                if float(max_val) < self.stage1_threshold:
                    continue
                x, y = int(max_loc[0]), int(max_loc[1])
                patch = strip_bgr[y : y + th, x : x + tw]
                ncc = _masked_ncc(patch, v.raw_bgr, v.mask_bool)
                if ncc < self.ncc_threshold:
                    continue
                patch_hist = _compute_masked_hsv_hist(patch, v.mask_u8)
                hsv_sim = float(cv2.compareHist(v.hsv_hist, patch_hist, cv2.HISTCMP_CORREL))
                if hsv_sim < self.hsv_threshold:
                    continue
                fused = 0.65 * ncc + 0.35 * hsv_sim
                if fused > best_fused:
                    best_fused = fused
                    best_box = (x, y, tw, th)
            if best_fused > 0.0:
                scores[name] = round(best_fused, 3)
            if best_fused >= self.score_threshold and best_box is not None:
                candidates.append((best_fused, cat, name, *best_box))

        # 空间 NMS：同一物理图标槽位最多保留得分最高的 1 种图标
        candidates.sort(key=lambda item: item[0], reverse=True)
        matched_boxes: list[tuple[IconCategory, str, int, int, int, int]] = []
        kept_rects: list[tuple[int, int, int, int]] = []
        for _score, cat, name, x, y, tw, th in candidates:
            rect = (x, y, tw, th)
            if any(_box_iou(rect, prev) > 0.35 for prev in kept_rects):
                continue
            kept_rects.append(rect)
            matched_boxes.append((cat, name, x, y, tw, th))

        counts = self._read_stack_counts(strip_rgb, matched_boxes, ocr_engine) if matched_boxes else {}
        abnormals: dict[str, int] = {}
        marks: dict[str, int] = {}
        statuses: dict[str, int] = {}
        for (cat, name), val in counts.items():
            if cat == "abnormal":
                abnormals[name] = val
            elif cat == "mark":
                marks[name] = val
            else:
                statuses[name] = val

        return AbnormalDetectResult(
            abnormals=abnormals,
            marks=marks,
            statuses=statuses,
            scores=scores,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
