#!/usr/bin/env python3
"""从 data/vision/manifest.json 离线构建精灵头像与技能图标特征索引。

输出：
  - data/vision/vision_index.npz  （向量化 Masked NCC / NCC 模板矩阵 + HSV 直方图）
  - data/vision/vision_meta.json  （索引顺序对应的精灵/技能元数据）

用法：
  .\\env\\python.exe -m backend.vision.index_builder
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

from backend.vision.preprocess import (
    TEMPLATE_SIZE,
    compute_hsv_hist,
    crop_tight_rgba,
    load_image_rgba,
    make_masked_normalized_template,
    prepare_skill_rgb,
    resize_rgba,
    rgb_to_gray_float,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_VISION_DIR = ROOT / "data" / "vision"
DEFAULT_MANIFEST_PATH = DEFAULT_VISION_DIR / "manifest.json"
DEFAULT_INDEX_PATH = DEFAULT_VISION_DIR / "vision_index.npz"
DEFAULT_META_PATH = DEFAULT_VISION_DIR / "vision_meta.json"


def _encode_avatar_view(rgba: np.ndarray, size: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rgb, mask = resize_rgba(rgba, size=size)
    rgb_f = rgb.astype(np.float32) / 255.0
    gray_f = rgb_to_gray_float(rgb)

    rgb_tmpl = make_masked_normalized_template(rgb_f, mask)
    gray_tmpl = make_masked_normalized_template(gray_f, mask)
    hsv_hist = compute_hsv_hist(rgb, mask=mask)
    return rgb_tmpl, gray_tmpl, mask.astype(np.uint8), hsv_hist


def build_vision_index(
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    index_path: Path = DEFAULT_INDEX_PATH,
    meta_path: Path = DEFAULT_META_PATH,
    size: int = TEMPLATE_SIZE,
) -> dict[str, Any]:
    """读取 manifest.json，构建并持久化精灵头像与技能图标的离线特征索引。"""
    t0 = time.time()
    vision_dir = manifest_path.parent
    with manifest_path.open("r", encoding="utf-8") as f:
        manifest = json.load(f)

    # ── 1. 编码精灵头像（原生全画幅 full + 紧致外接框 tight 双视角）──
    avatar_meta: list[dict[str, Any]] = []
    av_full_rgb, av_full_gray, av_full_mask, av_full_hsv = [], [], [], []
    av_tight_rgb, av_tight_gray, av_tight_mask, av_tight_hsv = [], [], [], []

    for fname, info in sorted(manifest.get("avatars", {}).items()):
        img_path = vision_dir / info["file"]
        if not img_path.exists():
            continue
        rgba = load_image_rgba(img_path)

        f_rgb, f_gray, f_mask, f_hsv = _encode_avatar_view(rgba, size=size)
        tight_rgba = crop_tight_rgba(rgba)
        t_rgb, t_gray, t_mask, t_hsv = _encode_avatar_view(tight_rgba, size=size)

        av_full_rgb.append(f_rgb)
        av_full_gray.append(f_gray)
        av_full_mask.append(f_mask)
        av_full_hsv.append(f_hsv)

        av_tight_rgb.append(t_rgb)
        av_tight_gray.append(t_gray)
        av_tight_mask.append(t_mask)
        av_tight_hsv.append(t_hsv)

        avatar_meta.append(
            {
                "icon_file": fname,
                "file": info["file"],
                "pets": info.get("pets", []),
            }
        )

    # ── 2. 编码技能图标（固定 10% 内缩裁边）──
    skill_meta: list[dict[str, Any]] = []
    sk_rgb, sk_gray, sk_hsv = [], [], []
    full_ones_mask = np.ones((size, size), dtype=bool)

    for fname, info in sorted(manifest.get("skill_icons", {}).items()):
        img_path = vision_dir / info["file"]
        if not img_path.exists():
            continue
        rgba = load_image_rgba(img_path)
        rgb = prepare_skill_rgb(rgba, size=size)
        rgb_f = rgb.astype(np.float32) / 255.0
        gray_f = rgb_to_gray_float(rgb)

        sk_rgb.append(make_masked_normalized_template(rgb_f, full_ones_mask))
        sk_gray.append(make_masked_normalized_template(gray_f, full_ones_mask))
        sk_hsv.append(compute_hsv_hist(rgb, mask=None))

        skill_meta.append(
            {
                "icon_file": fname,
                "file": info["file"],
                "skills": info.get("skills", []),
            }
        )

    index_path.parent.mkdir(parents=True, exist_ok=True)
    # float16 存储体积减半，加载时转回 float32，精度损失 < 1e-4
    arrays = {
        "template_size": np.array([size], dtype=np.int32),
        "av_full_rgb": np.stack(av_full_rgb).astype(np.float16),
        "av_full_gray": np.stack(av_full_gray).astype(np.float16),
        "av_full_mask": np.stack(av_full_mask).astype(np.uint8),
        "av_full_hsv": np.stack(av_full_hsv).astype(np.float16),
        "av_tight_rgb": np.stack(av_tight_rgb).astype(np.float16),
        "av_tight_gray": np.stack(av_tight_gray).astype(np.float16),
        "av_tight_mask": np.stack(av_tight_mask).astype(np.uint8),
        "av_tight_hsv": np.stack(av_tight_hsv).astype(np.float16),
        "sk_rgb": np.stack(sk_rgb).astype(np.float16),
        "sk_gray": np.stack(sk_gray).astype(np.float16),
        "sk_hsv": np.stack(sk_hsv).astype(np.float16),
    }

    tmp_npz = index_path.with_suffix(".tmp.npz")
    np.savez_compressed(tmp_npz, **arrays)
    os.replace(tmp_npz, index_path)

    meta_payload = {
        "version": 1,
        "template_size": size,
        "avatar_count": len(avatar_meta),
        "skill_count": len(skill_meta),
        "avatars": avatar_meta,
        "skills": skill_meta,
    }
    tmp_meta = meta_path.with_suffix(".tmp.json")
    with tmp_meta.open("w", encoding="utf-8") as f:
        json.dump(meta_payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_meta, meta_path)

    elapsed = time.time() - t0
    size_mb = index_path.stat().st_size / (1024 * 1024)
    summary = {
        "avatar_count": len(avatar_meta),
        "skill_count": len(skill_meta),
        "template_size": size,
        "index_path": str(index_path),
        "meta_path": str(meta_path),
        "index_size_mb": round(size_mb, 2),
        "elapsed_sec": round(elapsed, 2),
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="构建精灵头像与技能图标离线特征索引")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX_PATH)
    parser.add_argument("--meta", type=Path, default=DEFAULT_META_PATH)
    parser.add_argument("--size", type=int, default=TEMPLATE_SIZE)
    args = parser.parse_args()

    info = build_vision_index(
        manifest_path=args.manifest,
        index_path=args.index,
        meta_path=args.meta,
        size=args.size,
    )
    print(
        f"索引构建完成: 精灵头像 {info['avatar_count']} 张, 技能图标 {info['skill_count']} 张 "
        f"(size={info['template_size']}x{info['template_size']}, 索引体积 {info['index_size_mb']} MB, 耗时 {info['elapsed_sec']}s)"
    )
    print(f"  特征文件: {info['index_path']}")
    print(f"  元数据:   {info['meta_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
