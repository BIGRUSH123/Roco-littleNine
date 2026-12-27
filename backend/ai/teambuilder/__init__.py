"""backend/ai/teambuilder — 局外构筑编码、Rust 对战胜率采样与胜率代理模型 V(TeamA, TeamB)。"""
from __future__ import annotations

from backend.ai.teambuilder.encoding import (
    TeamBuildVocab,
    build_team_objects,
    encode_team,
    perturb_team_from_pruning_table,
    sample_team_from_pruning_table,
)
from backend.ai.teambuilder.surrogate import (
    SurrogateConfig,
    TeamMatchupSurrogate,
)

__all__ = [
    "SurrogateConfig",
    "TeamBuildVocab",
    "TeamMatchupSurrogate",
    "build_team_objects",
    "encode_team",
    "perturb_team_from_pruning_table",
    "sample_team_from_pruning_table",
]
