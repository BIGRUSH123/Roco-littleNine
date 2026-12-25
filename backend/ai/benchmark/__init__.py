"""backend/ai/benchmark — 格斗小九 PVP Benchmark V1（异构对手池 + 分层套件 + 纳什评分）。"""
from __future__ import annotations

from backend.ai.benchmark.cache import (
    BenchmarkCache,
    agent_spec_fingerprint,
    pair_fingerprint,
    rules_fingerprint,
)
from backend.ai.benchmark.ratings import (
    aggregate_diagnostics,
    compute_elo_ratings,
    select_typical_losses,
    solve_symmetric_nash,
    summarize_aggregate_bootstrap_ci,
    summarize_matchup_rows,
    summarize_side_bias,
)
from backend.ai.benchmark.runner import (
    BENCHMARK_VERSION,
    TelemetryAgentWrapper,
    play_single_game,
    run_benchmark,
)
from backend.ai.benchmark.specs import (
    BUILTIN_OPPONENTS,
    OPPONENT_POOLS,
    AdaptiveCounterAgent,
    AgentSpec,
    AZDirectPolicyAgent,
    MaxDamageAgent,
    ModelCache,
    build_agent,
    detect_checkpoint_kind,
    get_pool_specs,
    parse_agent_spec,
)
from backend.ai.benchmark.suites import (
    ALL_SUITES,
    DEFAULT_BENCH_GAME_SEED,
    DEFAULT_BENCH_ROSTER_SEED,
    DEFAULT_HOLDOUT_META_COUNT,
    SUITE_PRESETS,
    MatchupPair,
    build_battle_from_pair,
    build_benchmark_suites,
)

__all__ = [
    "ALL_SUITES",
    "AZDirectPolicyAgent",
    "AdaptiveCounterAgent",
    "AgentSpec",
    "BENCHMARK_VERSION",
    "BUILTIN_OPPONENTS",
    "BenchmarkCache",
    "DEFAULT_BENCH_GAME_SEED",
    "DEFAULT_BENCH_ROSTER_SEED",
    "DEFAULT_HOLDOUT_META_COUNT",
    "MaxDamageAgent",
    "MatchupPair",
    "ModelCache",
    "OPPONENT_POOLS",
    "SUITE_PRESETS",
    "TelemetryAgentWrapper",
    "agent_spec_fingerprint",
    "aggregate_diagnostics",
    "build_agent",
    "build_battle_from_pair",
    "build_benchmark_suites",
    "compute_elo_ratings",
    "detect_checkpoint_kind",
    "get_pool_specs",
    "pair_fingerprint",
    "parse_agent_spec",
    "play_single_game",
    "rules_fingerprint",
    "run_benchmark",
    "select_typical_losses",
    "solve_symmetric_nash",
    "summarize_aggregate_bootstrap_ci",
    "summarize_matchup_rows",
    "summarize_side_bias",
]
