"""backend/vision/pipeline/ui_detector.py — 轻量右下角决策栏模板匹配检测器。

将 `decision_ui_ready` 的界面存在性判定从 RapidOCR 剥离：
- 使用 OpenCV `TM_CCOEFF_NORMED` 在归一化灰度 ROI 中匹配 `逃跑 / 背包 / 更换 / 技能` 4 个按钮模板；
- 仅搜索 `action_menu` ROI 下半部（按钮实际所在区域），并预计算多尺度模板以兼顾 4:3 与 16:9 / DPI 缩放；
- 缺失 OpenCV 或模板资源时自动降级（`available=False`），交回 OCR 路径兜底。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image

try:
    import cv2
except Exception:  # pragma: no cover - optional runtime dependency fallback
    cv2 = None  # type: ignore[assignment]

DEFAULT_TEMPLATE_DIR = Path(__file__).resolve().parents[3] / "data" / "vision" / "ui_templates"
_TEMPLATE_NAMES = ("escape", "bag", "switch", "skill")
_REF_ROI_HEIGHT = 186.0
_SEARCH_Y_START_RATIO = 0.55


@dataclass(frozen=True)
class ActionMenuMatchResult:
    ready: bool
    hits: int
    total: int
    scores: dict[str, float] = field(default_factory=dict)
    elapsed_ms: float = 0.0


class ActionMenuDetector:
    """基于多尺度归一化互相关（NCC）的右下角决策菜单检测器。"""

    def __init__(
        self,
        template_dir: Path | str | None = None,
        *,
        scales: tuple[float, ...] = (0.85, 1.0, 1.15),
        score_threshold: float = 0.60,
        min_hits: int = 2,
    ) -> None:
        self.template_dir = Path(template_dir) if template_dir is not None else DEFAULT_TEMPLATE_DIR
        self.scales = scales
        self.score_threshold = float(score_threshold)
        self.min_hits = max(1, int(min_hits))
        self._scaled_templates: dict[str, list[np.ndarray]] = {}
        self._load_templates()

    @property
    def available(self) -> bool:
        return cv2 is not None and len(self._scaled_templates) >= self.min_hits

    def _load_templates(self) -> None:
        if cv2 is None or not self.template_dir.is_dir():
            return
        for name in _TEMPLATE_NAMES:
            p = self.template_dir / f"btn_{name}.png"
            if not p.is_file():
                continue
            try:
                tpl = np.asarray(Image.open(p).convert("L"), dtype=np.uint8)
            except OSError:
                continue
            if tpl.size == 0:
                continue
            variants: list[np.ndarray] = []
            for sc in self.scales:
                tw = max(4, int(round(tpl.shape[1] * sc)))
                th = max(4, int(round(tpl.shape[0] * sc)))
                if abs(sc - 1.0) < 1e-6:
                    variants.append(tpl)
                else:
                    variants.append(cv2.resize(tpl, (tw, th), interpolation=cv2.INTER_LINEAR))
            self._scaled_templates[name] = variants

    def detect(
        self,
        img: Image.Image,
        roi: tuple[float, float, float, float] = (0.74, 0.84, 0.99, 0.995),
    ) -> ActionMenuMatchResult | None:
        """检测右下角决策按钮栏是否可见。不可用时返回 None 以便上层回退 OCR。"""
        if not self.available or cv2 is None:
            return None

        t0 = time.perf_counter()
        iw, ih = img.size
        left = max(0, min(iw - 1, int(round(roi[0] * iw))))
        top = max(0, min(ih - 1, int(round(roi[1] * ih))))
        right = max(left + 1, min(iw, int(round(roi[2] * iw))))
        bottom = max(top + 1, min(ih, int(round(roi[3] * ih))))
        menu_crop = img.crop((left, top, right, bottom)).convert("L")

        arr = np.asarray(menu_crop, dtype=np.uint8)
        if arr.shape[0] < 16 or arr.shape[1] < 32:
            return ActionMenuMatchResult(
                ready=False,
                hits=0,
                total=len(self._scaled_templates),
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        scale_h = _REF_ROI_HEIGHT / float(arr.shape[0])
        target_w = max(1, int(round(arr.shape[1] * scale_h)))
        norm_h = int(_REF_ROI_HEIGHT)
        interp = cv2.INTER_AREA if scale_h < 1.0 else cv2.INTER_LINEAR
        arr_norm = cv2.resize(arr, (target_w, norm_h), interpolation=interp)

        # 只扫描下半部按钮区域，减少一半以上像素计算量
        y_start = int(norm_h * _SEARCH_Y_START_RATIO)
        strip = arr_norm[y_start:, :]

        scores: dict[str, float] = {}
        hits = 0
        for name, variants in self._scaled_templates.items():
            best = 0.0
            for tpl in variants:
                th, tw = tpl.shape[:2]
                if th > strip.shape[0] or tw > strip.shape[1]:
                    continue
                res = cv2.matchTemplate(strip, tpl, cv2.TM_CCOEFF_NORMED)
                mx = float(res.max())
                if mx > best:
                    best = mx
            scores[name] = round(best, 3)
            if best >= self.score_threshold:
                hits += 1

        return ActionMenuMatchResult(
            ready=hits >= self.min_hits,
            hits=hits,
            total=len(self._scaled_templates),
            scores=scores,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
