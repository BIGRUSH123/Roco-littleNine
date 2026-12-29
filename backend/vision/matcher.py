#!/usr/bin/env python3
"""精灵头像与技能图标在线相似度匹配器（纯 OpenCV + NumPy 向量化实现）。

核心机制：
1. 精灵头像：向量化 Alpha-Masked NCC（只对精灵前景像素计分，免疫圆框/背景色/角标干扰），
   支持 full（原生 UI 头像框）与 tight（紧致手截）双视角，Top-20 候选叠加前景 HSV 颜色直方图重排；
   自动检测阵亡灰化状态，灰化时自动切灰度主导并降权颜色分。
2. 技能图标：10% 内缩裁边 + 向量化 RGB/灰度 NCC + HSV 颜色重排，支持传入当前精灵的可学技能池做硬过滤。

用法示例：
  .\\env\\python.exe -m backend.vision.matcher --kind avatar path\\to\\crop.png --top-k 5
  .\\env\\python.exe -m backend.vision.matcher --kind skill path\\to\\skill.png --top-k 5
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from backend.vision.index_builder import DEFAULT_INDEX_PATH, DEFAULT_META_PATH
from backend.vision.preprocess import (
    SKILL_INSET_RATIO,
    ImageSource,
    compute_hsv_hist,
    generate_query_variants,
    inset_crop_rgb,
    is_low_saturation,
    load_image_rgba,
    rgb_to_gray_float,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


@dataclass(frozen=True)
class MatchResult:
    """单条识别候选结果。"""

    icon_file: str
    score: float
    ncc_score: float
    hsv_score: float
    view: str
    is_grayscale_query: bool
    entries: list[dict[str, Any]]

    def primary_names(self) -> list[str]:
        return [e.get("name", "") for e in self.entries if e.get("name")]

    def to_dict(self) -> dict[str, Any]:
        return {
            "icon_file": self.icon_file,
            "score": round(self.score, 4),
            "ncc_score": round(self.ncc_score, 4),
            "hsv_score": round(self.hsv_score, 4),
            "view": self.view,
            "is_grayscale_query": self.is_grayscale_query,
            "names": self.primary_names(),
            "entries": self.entries,
        }


class VisionMatcher:
    """常驻内存的精灵头像与技能图标相似度检索器。"""

    def __init__(
        self,
        index_path: Path = DEFAULT_INDEX_PATH,
        meta_path: Path = DEFAULT_META_PATH,
    ) -> None:
        if not index_path.exists() or not meta_path.exists():
            raise FileNotFoundError(
                f"未找到视觉特征索引 ({index_path} / {meta_path})，请先运行 `python -m backend.vision.index_builder`。"
            )

        with meta_path.open("r", encoding="utf-8") as f:
            meta = json.load(f)

        self.size: int = int(meta["template_size"])
        self.avatars: list[dict[str, Any]] = meta["avatars"]
        self.skills: list[dict[str, Any]] = meta["skills"]

        data = np.load(index_path)

        # 精灵头像（full / tight 双视角）
        self._av_views: dict[str, dict[str, np.ndarray]] = {}
        for view in ("full", "tight"):
            mask_u8 = data[f"av_{view}_mask"]  # (N, H, W) uint8
            mask_flat = mask_u8.reshape(mask_u8.shape[0], -1).astype(np.float32)  # (N, HW)
            mask_rgb_flat = np.repeat(mask_flat, 3, axis=1)  # (N, 3*HW)
            self._av_views[view] = {
                "rgb": data[f"av_{view}_rgb"].astype(np.float32),
                "gray": data[f"av_{view}_gray"].astype(np.float32),
                "mask_2d": mask_u8.astype(bool),
                "mask_gray": mask_flat,
                "mask_gray_sum": np.maximum(mask_flat.sum(axis=1, keepdims=True), 1.0),
                "mask_rgb": mask_rgb_flat,
                "mask_rgb_sum": np.maximum(mask_rgb_flat.sum(axis=1, keepdims=True), 1.0),
                "hsv": data[f"av_{view}_hsv"].astype(np.float32),
            }

        # 技能图标（额外预构建 32x32 2D 模板供多尺度 cv2.matchTemplate 滑窗使用，零额外磁盘 I/O）
        self._sk_rgb = data["sk_rgb"].astype(np.float32)
        self._sk_gray = data["sk_gray"].astype(np.float32)
        self._sk_hsv = data["sk_hsv"].astype(np.float32)
        self._sk_tpl_size = 32
        n_sk = len(self.skills)
        self._sk_tpl_rgb = np.empty((n_sk, self._sk_tpl_size, self._sk_tpl_size, 3), dtype=np.float32)
        self._sk_tpl_gray = np.empty((n_sk, self._sk_tpl_size, self._sk_tpl_size), dtype=np.float32)
        for i in range(n_sk):
            self._sk_tpl_rgb[i] = cv2.resize(
                self._sk_rgb[i].reshape(self.size, self.size, 3),
                (self._sk_tpl_size, self._sk_tpl_size),
                interpolation=cv2.INTER_AREA,
            )
            self._sk_tpl_gray[i] = cv2.resize(
                self._sk_gray[i].reshape(self.size, self.size),
                (self._sk_tpl_size, self._sk_tpl_size),
                interpolation=cv2.INTER_AREA,
            )

    @staticmethod
    def _masked_ncc_batch(
        templates: np.ndarray,
        masks: np.ndarray,
        mask_sums: np.ndarray,
        queries: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """批量计算 Masked NCC。

        templates: (N, D) 已在 mask 内零均值 + 单位归一化
        masks:     (N, D) 0/1 浮点掩码
        mask_sums: (N, 1) 每行掩码像素总数
        queries:   (V, D) V 个尺度/平移查询变体
        返回: (best_scores [N], best_variant_idx [N])
        """
        # 分子: T @ Q^T -> (N, V)
        num = templates @ queries.T
        # 分母: sqrt( sum(M * Q^2) - (sum(M * Q))^2 / sum(M) )
        sum_q = masks @ queries.T
        sum_q2 = masks @ (queries * queries).T
        var = np.maximum(sum_q2 - (sum_q * sum_q) / mask_sums, 1e-8)
        scores = num / np.sqrt(var)
        best_v = np.argmax(scores, axis=1)
        best_s = scores[np.arange(scores.shape[0]), best_v]
        return best_s, best_v

    @staticmethod
    def _unmasked_ncc_batch(templates: np.ndarray, queries: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """无掩码向量化 NCC（用于满画布技能图标）。"""
        q_centered = queries - queries.mean(axis=1, keepdims=True)
        q_norm = np.maximum(np.linalg.norm(q_centered, axis=1, keepdims=True), 1e-8)
        q_unit = q_centered / q_norm
        scores = templates @ q_unit.T  # (N, V)
        best_v = np.argmax(scores, axis=1)
        best_s = scores[np.arange(scores.shape[0]), best_v]
        return best_s, best_v

    def identify_avatar(
        self,
        image: ImageSource,
        *,
        top_k: int = 5,
        crop_mode: str = "auto",
        enable_shift: bool = True,
        rerank_top_n: int = 20,
    ) -> list[MatchResult]:
        """识别精灵头像截图，返回按综合相关度降序排列的 Top-K 候选。"""
        rgba = load_image_rgba(image)
        rgb = rgba[:, :, :3]
        gray_query = is_low_saturation(rgb)

        scales = (0.92, 1.0, 1.08) if enable_shift else (1.0,)
        shifts = ((0, 0), (-2, 0), (2, 0), (0, -2), (0, 2)) if enable_shift else ((0, 0),)
        variants = generate_query_variants(rgb, size=self.size, scales=scales, shifts=shifts)

        q_rgb = np.stack([v.astype(np.float32).ravel() / 255.0 for v in variants], axis=0)
        q_gray = np.stack([rgb_to_gray_float(v).ravel() for v in variants], axis=0)

        views_to_run = ("full", "tight") if crop_mode == "auto" else (crop_mode,)
        n = len(self.avatars)
        best_ncc = np.full(n, -2.0, dtype=np.float32)
        best_var_idx = np.zeros(n, dtype=np.int32)
        best_view_arr = [""] * n

        for view_name in views_to_run:
            vdata = self._av_views[view_name]
            s_gray, v_gray = self._masked_ncc_batch(
                vdata["gray"], vdata["mask_gray"], vdata["mask_gray_sum"], q_gray
            )
            if gray_query:
                s_comb = s_gray
                v_comb = v_gray
            else:
                s_rgb, v_rgb = self._masked_ncc_batch(
                    vdata["rgb"], vdata["mask_rgb"], vdata["mask_rgb_sum"], q_rgb
                )
                s_comb = 0.65 * s_rgb + 0.35 * s_gray
                v_comb = v_rgb

            better = s_comb > best_ncc
            best_ncc[better] = s_comb[better]
            best_var_idx[better] = v_comb[better]
            for i in np.where(better)[0]:
                best_view_arr[int(i)] = view_name

        # Top-N 候选叠加前景 HSV 颜色直方图重排（精准区分换色/季节形态）
        cand_count = min(max(rerank_top_n, top_k), n)
        top_indices = np.argpartition(-best_ncc, cand_count - 1)[:cand_count]

        results: list[MatchResult] = []
        hsv_weight = 0.05 if gray_query else 0.22
        ncc_weight = 1.0 - hsv_weight

        for idx in top_indices:
            i = int(idx)
            view_name = best_view_arr[i] or "full"
            vdata = self._av_views[view_name]
            matched_var = variants[int(best_var_idx[i])]
            mask_2d = vdata["mask_2d"][i]

            q_hsv = compute_hsv_hist(matched_var, mask=mask_2d)
            hsv_sim = float(np.dot(q_hsv, vdata["hsv"][i]))
            ncc_val = float(best_ncc[i])
            final_score = ncc_weight * ncc_val + hsv_weight * hsv_sim

            results.append(
                MatchResult(
                    icon_file=self.avatars[i]["icon_file"],
                    score=final_score,
                    ncc_score=ncc_val,
                    hsv_score=hsv_sim,
                    view=view_name,
                    is_grayscale_query=gray_query,
                    entries=self.avatars[i]["pets"],
                )
            )

        results.sort(key=lambda r: r.score, reverse=True)
        return results[:top_k]

    def identify_skill(
        self,
        image: ImageSource,
        *,
        top_k: int = 5,
        allowed_skills: Iterable[str] | None = None,
        enable_shift: bool = True,
        enable_multiscale: bool = True,
        rerank_top_n: int = 20,
    ) -> list[MatchResult]:
        """识别技能图标截图（全图 NCC + 多尺度 cv2.matchTemplate 滑窗融合），可选传入技能白名单过滤。"""
        rgba = load_image_rgba(image)
        rgb_raw = rgba[:, :, :3]
        h_raw, w_raw = rgb_raw.shape[:2]
        rgb_cropped = inset_crop_rgb(rgb_raw, inset_ratio=SKILL_INSET_RATIO)
        gray_query = is_low_saturation(rgb_cropped)

        scales = (0.94, 1.0, 1.06) if enable_shift else (1.0,)
        shifts = ((0, 0), (-2, 0), (2, 0), (0, -2), (0, 2)) if enable_shift else ((0, 0),)
        variants = generate_query_variants(rgb_cropped, size=self.size, scales=scales, shifts=shifts)

        q_rgb = np.stack([v.astype(np.float32).ravel() / 255.0 for v in variants], axis=0)
        q_gray = np.stack([rgb_to_gray_float(v).ravel() for v in variants], axis=0)

        s_gray, v_gray = self._unmasked_ncc_batch(self._sk_gray, q_gray)
        if gray_query:
            s_ncc = s_gray
            v_best = v_gray
        else:
            s_rgb, v_rgb = self._unmasked_ncc_batch(self._sk_rgb, q_rgb)
            s_ncc = 0.70 * s_rgb + 0.30 * s_gray
            v_best = v_rgb

        allowed_set = {s.strip() for s in allowed_skills if s and s.strip()} if allowed_skills is not None else None
        n = len(self.skills)

        if allowed_set:
            valid_indices = [
                i for i, rec in enumerate(self.skills)
                if any(sk.get("name") in allowed_set for sk in rec["skills"])
            ]
            # 若过滤后为空，自动回退全库避免空结果
            if valid_indices:
                cand_pool = np.array(valid_indices, dtype=np.int32)
            else:
                cand_pool = np.arange(n, dtype=np.int32)
        else:
            cand_pool = np.arange(n, dtype=np.int32)

        pool_ncc = s_ncc[cand_pool]
        use_mt = enable_multiscale and min(h_raw, w_raw) >= 8
        if use_mt:
            # 结构 Top-N 与颜色 Top-M 取并集，避免图标偏小/偏心时在全图 NCC 粗筛阶段漏召回
            n_ncc = min(max(rerank_top_n, top_k, 35), len(cand_pool))
            top_ncc_local = np.argpartition(-pool_ncc, n_ncc - 1)[:n_ncc]
            if not gray_query:
                cy1, cy2 = int(h_raw * 0.12), max(int(h_raw * 0.88), int(h_raw * 0.12) + 1)
                cx1, cx2 = int(w_raw * 0.12), max(int(w_raw * 0.88), int(w_raw * 0.12) + 1)
                center_hsv = compute_hsv_hist(rgb_raw[cy1:cy2, cx1:cx2], mask=None)
                pool_hsv = self._sk_hsv[cand_pool] @ center_hsv
                n_hsv = min(max(rerank_top_n, top_k, 45), len(cand_pool))
                top_hsv_local = np.argpartition(-pool_hsv, n_hsv - 1)[:n_hsv]
                top_local = np.unique(np.concatenate([top_ncc_local, top_hsv_local]))
            else:
                top_local = top_ncc_local
        else:
            cand_count = min(max(rerank_top_n, top_k), len(cand_pool))
            top_local = np.argpartition(-pool_ncc, cand_count - 1)[:cand_count]

        top_indices = cand_pool[top_local]

        # 构建多尺度查询金字塔（以 32x32 模板在原图上滑动定位真实图标区域）
        mt_queries: list[tuple[float, np.ndarray, np.ndarray]] = []
        if use_mt:
            t_size = self._sk_tpl_size
            min_dim = float(min(h_raw, w_raw))
            rgb_f = rgb_raw.astype(np.float32) / 255.0
            gray_f = rgb_to_gray_float(rgb_raw)
            for scale in (0.62, 0.74, 0.80, 0.88, 0.96):
                factor = t_size / (scale * min_dim)
                nh, nw = int(round(h_raw * factor)), int(round(w_raw * factor))
                if nh >= t_size and nw >= t_size:
                    rq_rgb = cv2.resize(rgb_f, (nw, nh), interpolation=cv2.INTER_AREA)
                    rq_gray = cv2.resize(gray_f, (nw, nh), interpolation=cv2.INTER_AREA)
                    mt_queries.append((scale, rq_rgb, rq_gray))

        hsv_weight = 0.05 if gray_query else 0.25
        struct_weight = 1.0 - hsv_weight
        view_label = "fused_mt" if mt_queries else "inset10"

        results: list[MatchResult] = []
        for idx in top_indices:
            i = int(idx)
            matched_var = variants[int(v_best[i])]
            q_hsv = compute_hsv_hist(matched_var, mask=None)
            hsv_sim = float(np.dot(q_hsv, self._sk_hsv[i]))
            ncc_val = float(s_ncc[i])

            if mt_queries:
                tpl_r = self._sk_tpl_rgb[i]
                tpl_g = self._sk_tpl_gray[i]
                best_mt = -1.0
                for scale, rq_r, rq_g in mt_queries:
                    res_g = cv2.matchTemplate(rq_g, tpl_g, cv2.TM_CCOEFF_NORMED)
                    if gray_query:
                        mt_val = float(res_g.max())
                    else:
                        res_r = cv2.matchTemplate(rq_r, tpl_r, cv2.TM_CCOEFF_NORMED)
                        mt_val = float((0.70 * res_r + 0.30 * res_g).max())
                    # 轻度尺度先验补偿小窗口多点采样的极值偏差
                    mt_adj = mt_val + 0.04 * (scale - 0.75)
                    if mt_adj > best_mt:
                        best_mt = mt_adj
                struct_val = 0.40 * ncc_val + 0.60 * best_mt
            else:
                struct_val = ncc_val

            final_score = struct_weight * struct_val + hsv_weight * hsv_sim

            entries = self.skills[i]["skills"]
            if allowed_set:
                filtered = [e for e in entries if e.get("name") in allowed_set]
                if filtered:
                    entries = filtered

            results.append(
                MatchResult(
                    icon_file=self.skills[i]["icon_file"],
                    score=final_score,
                    ncc_score=struct_val,
                    hsv_score=hsv_sim,
                    view=view_label,
                    is_grayscale_query=gray_query,
                    entries=entries,
                )
            )

        results.sort(key=lambda r: r.score, reverse=True)
        return results[:top_k]


def main() -> int:
    parser = argparse.ArgumentParser(description="测试精灵头像或技能图标相似度匹配")
    parser.add_argument("image", type=Path, help="待识别截图路径")
    parser.add_argument("--kind", choices=("avatar", "skill"), required=True, help="识别类型")
    parser.add_argument("--top-k", type=int, default=5, help="返回 Top-K 候选（默认 5）")
    parser.add_argument("--crop-mode", choices=("auto", "full", "tight"), default="auto", help="头像裁剪视角")
    parser.add_argument("--allowed-skills", type=str, default="", help="逗号分隔的可选技能白名单")
    args = parser.parse_args()

    t0 = time.time()
    matcher = VisionMatcher()
    load_ms = (time.time() - t0) * 1000

    t1 = time.time()
    if args.kind == "avatar":
        results = matcher.identify_avatar(args.image, top_k=args.top_k, crop_mode=args.crop_mode)
    else:
        allowed = [s.strip() for s in args.allowed_skills.split(",") if s.strip()] or None
        results = matcher.identify_skill(args.image, top_k=args.top_k, allowed_skills=allowed)
    infer_ms = (time.time() - t1) * 1000

    print(f"索引加载: {load_ms:.1f} ms | 匹配耗时: {infer_ms:.1f} ms")
    for rank, r in enumerate(results, start=1):
        names = " / ".join(r.primary_names())
        print(
            f"  #{rank} {names}  [{r.icon_file}]  "
            f"score={r.score:.4f} (ncc={r.ncc_score:.4f}, hsv={r.hsv_score:.4f}, view={r.view})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
