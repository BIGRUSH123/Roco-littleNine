"""精灵头像与技能图标的统一图像加载与预处理工具。

两类素材结构不同，预处理分开设计：
- 精灵头像（128x128 RGBA，约 72% 透明留白）：保留 Alpha 前景掩码，生成原生全画幅与紧致外接框双视角。
- 技能图标（128x128 RGBA，铺满圆角方图）：固定内缩 10% 裁边，避开圆角透明区与游戏 UI 边框/角标。
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Union

import cv2
import numpy as np
from PIL import Image

ImageSource = Union[str, Path, bytes, bytearray, Image.Image, np.ndarray]

TEMPLATE_SIZE = 48
ALPHA_THRESHOLD = 15
SKILL_INSET_RATIO = 0.10
AVATAR_TIGHT_PAD_RATIO = 0.06

# HSV 直方图参数（H: 18 bins, S: 8 bins, V: 4 bins -> 576 维，轻量且对明暗鲁棒）
HSV_H_BINS = 18
HSV_S_BINS = 8
HSV_V_BINS = 4


def load_image_rgba(source: ImageSource) -> np.ndarray:
    """安全加载任意来源图片为 (H, W, 4) uint8 RGBA 数组，兼容 Windows 中文路径。"""
    if isinstance(source, np.ndarray):
        arr = source
        if arr.ndim == 2:
            return cv2.cvtColor(arr, cv2.COLOR_GRAY2RGBA)
        if arr.shape[2] == 3:
            alpha = np.full((arr.shape[0], arr.shape[1], 1), 255, dtype=np.uint8)
            return np.concatenate([arr.astype(np.uint8, copy=False), alpha], axis=2)
        if arr.shape[2] == 4:
            return arr.astype(np.uint8, copy=False)
        raise ValueError(f"不支持的图像通道数: {arr.shape}")

    if isinstance(source, Image.Image):
        return np.asarray(source.convert("RGBA"), dtype=np.uint8)

    if isinstance(source, (bytes, bytearray)):
        with Image.open(io.BytesIO(source)) as im:
            return np.asarray(im.convert("RGBA"), dtype=np.uint8)

    path = Path(source)
    if not path.exists():
        raise FileNotFoundError(f"图片文件不存在: {path}")
    with Image.open(path) as im:
        return np.asarray(im.convert("RGBA"), dtype=np.uint8)


def crop_tight_rgba(rgba: np.ndarray, alpha_thresh: int = ALPHA_THRESHOLD, pad_ratio: float = AVATAR_TIGHT_PAD_RATIO) -> np.ndarray:
    """按非透明区域外接框裁紧，并保持等比居中补齐为正方形。"""
    h, w = rgba.shape[:2]
    alpha = rgba[:, :, 3]
    ys, xs = np.where(alpha > alpha_thresh)
    if len(xs) == 0:
        return rgba

    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    bw, bh = x1 - x0, y1 - y0
    side = max(bw, bh)
    pad = max(1, int(round(side * pad_ratio)))
    canvas_side = side + 2 * pad

    canvas = np.zeros((canvas_side, canvas_side, 4), dtype=np.uint8)
    oy = (canvas_side - bh) // 2
    ox = (canvas_side - bw) // 2
    canvas[oy : oy + bh, ox : ox + bw] = rgba[y0:y1, x0:x1]
    return canvas


def resize_rgba(rgba: np.ndarray, size: int = TEMPLATE_SIZE) -> tuple[np.ndarray, np.ndarray]:
    """将 RGBA 图像缩放至 size x size，返回 (rgb_uint8, mask_bool)。"""
    interp = cv2.INTER_AREA if min(rgba.shape[0], rgba.shape[1]) >= size else cv2.INTER_LINEAR
    resized = cv2.resize(rgba, (size, size), interpolation=interp)
    rgb = resized[:, :, :3]
    mask = resized[:, :, 3] > ALPHA_THRESHOLD
    if not np.any(mask):
        mask = np.ones((size, size), dtype=bool)
    return rgb, mask


def inset_crop_rgb(rgb: np.ndarray, inset_ratio: float = SKILL_INSET_RATIO) -> np.ndarray:
    """对满画布图标四周按比例内缩裁边，避开圆角与边缘边框。"""
    h, w = rgb.shape[:2]
    dy = int(round(h * inset_ratio))
    dx = int(round(w * inset_ratio))
    if h - 2 * dy < 8 or w - 2 * dx < 8:
        return rgb
    return rgb[dy : h - dy, dx : w - dx]


def prepare_skill_rgb(rgba: np.ndarray, size: int = TEMPLATE_SIZE, inset_ratio: float = SKILL_INSET_RATIO) -> np.ndarray:
    """将技能图标内缩裁边后缩放至标准 RGB 尺寸。"""
    rgb = rgba[:, :, :3]
    cropped = inset_crop_rgb(rgb, inset_ratio=inset_ratio)
    interp = cv2.INTER_AREA if min(cropped.shape[0], cropped.shape[1]) >= size else cv2.INTER_LINEAR
    return cv2.resize(cropped, (size, size), interpolation=interp)


def rgb_to_gray_float(rgb: np.ndarray) -> np.ndarray:
    """RGB uint8 -> [0, 1] 浮点灰度图。"""
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255.0


def compute_hsv_hist(rgb: np.ndarray, mask: np.ndarray | None = None) -> np.ndarray:
    """计算 L2 归一化的 HSV 颜色直方图（可选前景掩码）。"""
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    mask_u8 = None
    if mask is not None:
        mask_u8 = (mask.astype(np.uint8) * 255)
    hist = cv2.calcHist(
        [hsv],
        [0, 1, 2],
        mask_u8,
        [HSV_H_BINS, HSV_S_BINS, HSV_V_BINS],
        [0, 180, 0, 256, 0, 256],
    ).astype(np.float32).ravel()
    norm = float(np.linalg.norm(hist))
    if norm > 1e-8:
        hist /= norm
    return hist


def is_low_saturation(rgb: np.ndarray, mask: np.ndarray | None = None, sat_thresh: float = 32.0) -> bool:
    """检测查询图是否为灰化/低饱和度状态（如阵亡精灵或不可用技能）。"""
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    sat = hsv[:, :, 1]
    if mask is not None and np.any(mask):
        mean_sat = float(sat[mask].mean())
    else:
        mean_sat = float(sat.mean())
    return mean_sat < sat_thresh


def generate_query_variants(
    rgb: np.ndarray,
    size: int = TEMPLATE_SIZE,
    scales: tuple[float, ...] = (0.90, 1.0, 1.08),
    shifts: tuple[tuple[int, int], ...] = ((0, 0), (-3, 0), (3, 0), (0, -3), (0, 3)),
) -> list[np.ndarray]:
    """为查询图生成保持宽高比的偏心滑窗 + 多尺度/小平移候选变体。

    实机截图常因包含左下角属性角标或右侧边距而呈非正方形（如 87x72、99x78），
    直接缩放会压扁主体；这里优先沿长边切出等比正方形窗口（左/中/右 或 上/中/下），
    同时保留等比补边整图以兼容窄边裁切（如 39x65）。
    """
    h, w = rgb.shape[:2]
    aspect = max(h, w) / max(min(h, w), 1)

    square_bases: list[np.ndarray] = []
    if aspect <= 1.06:
        square_bases.append(rgb)
    else:
        short = min(h, w)
        if w > h:
            max_x = w - short
            xs = sorted({0, max_x // 2, max_x})
            if aspect >= 1.22:
                xs = sorted({0, max_x // 4, max_x // 2, (3 * max_x) // 4, max_x})
            for x0 in xs:
                square_bases.append(rgb[:, x0 : x0 + short])
        else:
            max_y = h - short
            ys = sorted({0, max_y // 2, max_y})
            for y0 in ys:
                square_bases.append(rgb[y0 : y0 + short, :])

        long_side = max(h, w)
        pad_top = (long_side - h) // 2
        pad_bot = long_side - h - pad_top
        pad_left = (long_side - w) // 2
        pad_right = long_side - w - pad_left
        square_bases.append(
            cv2.copyMakeBorder(rgb, pad_top, pad_bot, pad_left, pad_right, cv2.BORDER_REPLICATE)
        )

    variants: list[np.ndarray] = []
    for sq in square_bases:
        sh, sw = sq.shape[:2]
        for scale in scales:
            if abs(scale - 1.0) < 1e-4:
                base = cv2.resize(
                    sq, (size, size), interpolation=cv2.INTER_AREA if min(sh, sw) >= size else cv2.INTER_LINEAR
                )
            elif scale < 1.0:
                ch = max(8, int(round(sh * scale)))
                cw = max(8, int(round(sw * scale)))
                y0 = (sh - ch) // 2
                x0 = (sw - cw) // 2
                crop = sq[y0 : y0 + ch, x0 : x0 + cw]
                base = cv2.resize(
                    crop, (size, size), interpolation=cv2.INTER_AREA if min(ch, cw) >= size else cv2.INTER_LINEAR
                )
            else:
                inner = max(8, int(round(size / scale)))
                small = cv2.resize(
                    sq, (inner, inner), interpolation=cv2.INTER_AREA if min(sh, sw) >= inner else cv2.INTER_LINEAR
                )
                pad_total = size - inner
                top = pad_total // 2
                left = pad_total // 2
                base = cv2.copyMakeBorder(
                    small, top, pad_total - top, left, pad_total - left, cv2.BORDER_REPLICATE
                )

            active_shifts = shifts if (abs(scale - 1.0) < 1e-4 or len(square_bases) == 1) else ((0, 0),)
            for dx, dy in active_shifts:
                if dx == 0 and dy == 0:
                    variants.append(base)
                else:
                    mat = np.float32([[1, 0, dx], [0, 1, dy]])
                    shifted = cv2.warpAffine(base, mat, (size, size), borderMode=cv2.BORDER_REPLICATE)
                    variants.append(shifted)

    return variants


def make_masked_normalized_template(arr: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """将图像数组在前景掩码内做零均值 + 单位 L2 归一化，供向量化 Masked NCC 使用。

    arr: (H, W) 或 (H, W, C) float32
    mask: (H, W) bool
    返回展平后的 1D float32 向量。
    """
    if arr.ndim == 2:
        m = mask.astype(np.float32)
        denom = float(m.sum())
        if denom < 1.0:
            return np.zeros(arr.size, dtype=np.float32)
        mean = float((arr * m).sum()) / denom
        centered = (arr - mean) * m
        norm = float(np.linalg.norm(centered))
        if norm > 1e-8:
            centered /= norm
        return centered.ravel()

    # 多通道：在所有前景像素和通道上联合零均值 + 单位归一化
    c = arr.shape[2]
    m = mask[:, :, None].astype(np.float32)
    denom = float(mask.sum()) * c
    if denom < 1.0:
        return np.zeros(arr.size, dtype=np.float32)
    mean = float((arr * m).sum()) / denom
    centered = (arr - mean) * m
    norm = float(np.linalg.norm(centered))
    if norm > 1e-8:
        centered /= norm
    return centered.ravel()
