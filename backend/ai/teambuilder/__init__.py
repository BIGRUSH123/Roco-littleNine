"""backend/ai/teambuilder — 局外构筑编码、Rust 对战胜率采样、代理模型与构筑搜索器。"""
from __future__ import annotations

from backend.ai.teambuilder.encoding import (
    TeamBuildVocab,
    build_team_objects,
    encode_team,
    perturb_team_from_pruning_table,
    sample_team_from_pruning_table,
)
from backend.ai.teambuilder.searcher import (
    CandidateEvaluation,
    SearchConfig,
    SurrogateMetaEvaluator,
    crossover_teams,
    search_teams_with_surrogate,
    verify_candidates_rust,
)
from backend.ai.teambuilder.surrogate import (
    SurrogateConfig,
    TeamMatchupSurrogate,
)

__all__ = [
    "CandidateEvaluation",
    "SearchConfig",
    "SurrogateConfig",
    "SurrogateMetaEvaluator",
    "TeamBuildVocab",
    "TeamMatchupSurrogate",
    "build_team_objects",
    "crossover_teams",
    "encode_team",
    "perturb_team_from_pruning_table",
    "sample_team_from_pruning_table",
    "search_teams_with_surrogate",
    "verify_candidates_rust",
]
