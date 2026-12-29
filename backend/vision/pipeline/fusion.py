"""backend/vision/pipeline/fusion.py — 统一候选打分与 OCR/视觉双路融合仲裁器。

用单一、可校准的候选打分模型替代原本 5 层硬编码 if/elif 阈值树：
- 将 OCR 候选与视觉候选汇总为统一候选池；
- 为每个候选计算 OCR 证据分、视觉证据分（含多候选歧义折损与 margin 置信度）、形态精化加权与双路一致加权；
- 某一路缺失时对应特征自然归零，不再需要手写特判兜底分支；
- 仍输出兼容旧调用方的 (status, final_name, final_score, conflict_note) 语义。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


@dataclass(frozen=True)
class FusionConfig:
    """双路候选打分与冲突判定参数（集中管理，便于后续替换为回归标定权重）。"""

    # 证据权重
    ocr_weight: float = 0.58
    vision_weight: float = 0.42
    agreement_bonus: float = 0.18
    same_base_ocr_discount: float = 0.92
    form_upgrade_bonus: float = 0.08
    raw_disambig_bonus: float = 0.12

    # 置信度门限
    form_upgrade_min_vis: float = 0.55
    override_max_ocr: float = 0.90
    override_min_vis: float = 0.72
    override_min_gap: float = 0.10
    conflict_min_ocr: float = 0.90
    conflict_min_vis: float = 0.65
    conflict_min_gap: float = 0.08
    ambiguous_vision_discount: float = 0.55


@dataclass(frozen=True)
class ScoredCandidate:
    name: str
    total_score: float
    ocr_evidence: float
    vision_evidence: float
    source: str


@dataclass(frozen=True)
class FusionResult:
    status: str
    final_name: str
    final_score: float
    conflict_note: str | None = None
    ranked: tuple[ScoredCandidate, ...] = field(default_factory=tuple)

    def as_tuple(self) -> tuple[str, str, float, str | None]:
        return self.status, self.final_name, self.final_score, self.conflict_note


def _format_preview(names: list[str], limit: int = 3) -> str:
    preview = "|".join(names[:limit])
    return f"{preview}…" if len(names) > limit else preview


class CandidateFusionScorer:
    """统一候选打分融合器。"""

    def __init__(self, config: FusionConfig | None = None) -> None:
        self.cfg = config or FusionConfig()

    def fuse(
        self,
        *,
        ocr_name: str,
        ocr_score: float,
        vis_names: list[str],
        vis_score: float,
        vis_gap: float,
        is_sprite: bool,
        base_name_fn: Callable[[str], str],
        disambiguate_fn: Callable[[list[str], str], tuple[str | None, float]] | None = None,
        ocr_raw_text: str = "",
    ) -> FusionResult:
        if not vis_names:
            cand = ScoredCandidate(ocr_name, ocr_score, ocr_score, 0.0, "ocr_only")
            return FusionResult("vision_empty", ocr_name, ocr_score, None, (cand,))

        cfg = self.cfg
        ocr_base = base_name_fn(ocr_name) if is_sprite else ocr_name
        same_base_vis = [v for v in vis_names if base_name_fn(v) == ocr_base] if is_sprite else []

        # 确定视觉侧是否能够唯一锁定某个候选（单候选，或借助 OCR 原文在共享图标多候选中消歧）
        resolved_vis: str | None = vis_names[0] if len(vis_names) == 1 else None
        disambig_sim = 0.0
        if resolved_vis is None and ocr_raw_text and disambiguate_fn is not None:
            resolved_vis, disambig_sim = disambiguate_fn(vis_names, ocr_raw_text)

        # margin 系数：gap 越大说明视觉 Top-1 辨识度越强
        margin_factor = min(1.15, max(0.75, 0.80 + 2.0 * max(0.0, vis_gap)))
        vis_unique = resolved_vis is not None
        vis_uniqueness_scale = 1.0 if vis_unique else cfg.ambiguous_vision_discount

        # 1. 构建统一候选池并逐一打分
        pool: list[str] = []
        for name in (ocr_name, *vis_names):
            if name and name not in pool:
                pool.append(name)

        scored: list[ScoredCandidate] = []
        for name in pool:
            in_ocr = name == ocr_name
            in_vis = name in vis_names
            same_base = is_sprite and (base_name_fn(name) == ocr_base)

            ocr_ev = ocr_score if in_ocr else (ocr_score * cfg.same_base_ocr_discount if same_base else 0.0)
            if in_vis:
                per_cand_scale = 1.0 if (resolved_vis == name) else vis_uniqueness_scale
                vis_ev = vis_score * margin_factor * per_cand_scale
            else:
                vis_ev = 0.0

            bonus = 0.0
            if in_ocr and in_vis:
                bonus += cfg.agreement_bonus
            if same_base and not in_ocr and in_vis and len(same_base_vis) == 1 and vis_score >= cfg.form_upgrade_min_vis:
                bonus += cfg.form_upgrade_bonus
            if resolved_vis == name and len(vis_names) > 1 and disambig_sim > 0.0:
                bonus += cfg.raw_disambig_bonus * disambig_sim

            total = cfg.ocr_weight * ocr_ev + cfg.vision_weight * vis_ev + bonus
            source = "both" if (in_ocr and in_vis) else ("ocr" if in_ocr else "vision")
            scored.append(ScoredCandidate(name, round(total, 5), round(ocr_ev, 4), round(vis_ev, 4), source))

        scored.sort(key=lambda c: c.total_score, reverse=True)
        ranked = tuple(scored)

        # 2. 依据统一融合结果映射业务状态（保留零误报冲突语义）
        if ocr_name in vis_names:
            return FusionResult("vision_agree", ocr_name, max(ocr_score, vis_score), None, ranked)

        if is_sprite and same_base_vis:
            if len(same_base_vis) == 1 and vis_score >= cfg.form_upgrade_min_vis:
                return FusionResult("vision_form_upgrade", same_base_vis[0], vis_score, None, ranked)
            return FusionResult("vision_agree", ocr_name, ocr_score, None, ranked)

        strong_vis_override = (
            ocr_score < cfg.override_max_ocr
            and vis_score >= cfg.override_min_vis
            and vis_gap >= cfg.override_min_gap
        )
        if strong_vis_override:
            if resolved_vis is not None:
                return FusionResult("vision_override_low_ocr", resolved_vis, vis_score, None, ranked)
            note = f"OCR:{ocr_name} / 视觉候选:{_format_preview(vis_names)}({vis_score:.2f})"
            return FusionResult("vision_conflict", ocr_name, ocr_score, note, ranked)

        dual_high_conflict = (
            ocr_score >= cfg.conflict_min_ocr
            and vis_score >= cfg.conflict_min_vis
            and vis_gap >= cfg.conflict_min_gap
        )
        if dual_high_conflict:
            if resolved_vis is not None:
                note = f"OCR:{ocr_name} / 视觉:{resolved_vis}({vis_score:.2f})"
            else:
                note = f"OCR:{ocr_name} / 视觉候选:{_format_preview(vis_names)}({vis_score:.2f})"
            return FusionResult("vision_conflict", ocr_name, ocr_score, note, ranked)

        return FusionResult("vision_ignored_conflict", ocr_name, ocr_score, None, ranked)


_DEFAULT_SCORER = CandidateFusionScorer()


def arbitrate_ocr_vision(
    ocr_name: str,
    ocr_score: float,
    vis_names: list[str],
    vis_score: float,
    vis_gap: float,
    *,
    is_sprite: bool,
    base_name_fn: Callable[[str], str],
    disambiguate_fn: Callable[[list[str], str], tuple[str | None, float]] | None = None,
    ocr_raw_text: str = "",
) -> tuple[str, str, float, str | None]:
    """兼容 scripts/hud_ocr._arbitrate_ocr_vision 的统一入口。"""
    return _DEFAULT_SCORER.fuse(
        ocr_name=ocr_name,
        ocr_score=ocr_score,
        vis_names=vis_names,
        vis_score=vis_score,
        vis_gap=vis_gap,
        is_sprite=is_sprite,
        base_name_fn=base_name_fn,
        disambiguate_fn=disambiguate_fn,
        ocr_raw_text=ocr_raw_text,
    ).as_tuple()
