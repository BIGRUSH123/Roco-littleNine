"""兼容转发：已迁移至 backend.ai.shared.outcome。"""

from backend.ai.shared.outcome import (
    DEFAULT_DRAW_MARGIN,
    DEFAULT_EVAL_MAX_TURNS,
    DEFAULT_GAMMA,
    DEFAULT_SELFPLAY_MAX_TURNS,
    DEFAULT_TANH_K,
    battle_outcome_a,
    eval_score_for_candidate,
    format_reason_counts,
    merge_reason_counts,
    team_battle_score,
)

__all__ = [
    "DEFAULT_DRAW_MARGIN",
    "DEFAULT_EVAL_MAX_TURNS",
    "DEFAULT_GAMMA",
    "DEFAULT_SELFPLAY_MAX_TURNS",
    "DEFAULT_TANH_K",
    "battle_outcome_a",
    "eval_score_for_candidate",
    "format_reason_counts",
    "merge_reason_counts",
    "team_battle_score",
]
