"""backend/ai/tests/test_benchmark_v1.py — PVP Benchmark V1 核心契约与集成测试。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from backend.ai.benchmark.cli import render_markdown_report
from backend.ai.benchmark.ratings import (
    aggregate_diagnostics,
    compute_elo_ratings,
    solve_symmetric_nash,
    summarize_matchup_rows,
)
from backend.ai.benchmark.runner import TelemetryAgentWrapper, play_single_game, run_benchmark
from backend.ai.benchmark.specs import (
    BUILTIN_OPPONENTS,
    AdaptiveCounterAgent,
    AgentSpec,
    ModelCache,
    detect_checkpoint_kind,
    get_pool_specs,
    parse_agent_spec,
)
from backend.ai.benchmark.suites import (
    ALL_SUITES,
    build_battle_from_pair,
    build_benchmark_suites,
)
from backend.ai.models.az.model import ModularBattleNet
from backend.ai.models.spire.spire_model import SpireBattleNet
from backend.sim.factory import SimFactory


@pytest.fixture(scope="module")
def sim_factory() -> SimFactory:
    return SimFactory()


# ═══════════════════════════════════════════════════════════════════
# 1. 纳什均衡、抗克隆不变性与 Elo 数学契约
# ═══════════════════════════════════════════════════════════════════

def test_nash_rock_paper_scissors_exact():
    names = ["rock", "paper", "scissors"]
    mat = np.array(
        [
            [0.5, 0.0, 1.0],
            [1.0, 0.5, 0.0],
            [0.0, 1.0, 0.5],
        ],
        dtype=np.float64,
    )
    res = solve_symmetric_nash(names, mat)
    assert res["nash_residual"] < 1e-4
    for nm in names:
        assert res["nash_weights"][nm] == pytest.approx(1.0 / 3.0, abs=1e-3)
        assert res["nash_scores"][nm] == pytest.approx(0.5, abs=1e-3)
        assert res["max_exploitability"][nm] == pytest.approx(0.5, abs=1e-6)


def test_nash_clone_invariance_and_pure_damage_dominant_strategy():
    """验证两个核心性质：
    1) 如果 'max_damage' 击败所有其他对手，Nash 权重完全归它、Nash WR 排第一；
    2) 向池中复制 4 个重复弱对手不会扭曲 Nash 排名，而算术平均会被扭曲。
    """
    # 场景 A：max_damage 严格支配其余所有对手
    names_dom = ["max_damage", "turtle", "tactic"]
    mat_dom = np.array(
        [
            [0.5, 0.70, 0.65],
            [0.30, 0.5, 0.60],
            [0.35, 0.40, 0.5],
        ],
        dtype=np.float64,
    )
    res_dom = solve_symmetric_nash(names_dom, mat_dom)
    assert res_dom["nash_residual"] < 1e-3
    assert res_dom["nash_weights"]["max_damage"] > 0.99
    assert res_dom["nash_scores"]["max_damage"] == pytest.approx(0.5, abs=1e-3)
    assert res_dom["nash_scores"]["max_damage"] > res_dom["nash_scores"]["turtle"]
    assert res_dom["nash_scores"]["max_damage"] > res_dom["nash_scores"]["tactic"]

    # 场景 B：farmer 专打 4 个弱克隆体（胜率 0.95），但输给 true_king（0.35）；
    # true_king 赢 farmer（0.65），也赢弱克隆体（0.60）。
    # 算术平均会被 4 个弱克隆体拉偏给 farmer，而 Nash 正确把弱克隆体权重压为 0、选出 true_king！
    names_clone = ["true_king", "farmer", "weak1", "weak2", "weak3", "weak4"]
    mat_clone = np.full((6, 6), 0.5, dtype=np.float64)
    mat_clone[0, 1], mat_clone[1, 0] = 0.65, 0.35
    for j in range(2, 6):
        mat_clone[0, j], mat_clone[j, 0] = 0.60, 0.40
        mat_clone[1, j], mat_clone[j, 1] = 0.95, 0.05

    res_clone = solve_symmetric_nash(names_clone, mat_clone)
    assert res_clone["mean_vs_others"]["farmer"] > res_clone["mean_vs_others"]["true_king"]
    assert res_clone["nash_weights"]["true_king"] > 0.98
    assert res_clone["nash_scores"]["true_king"] > res_clone["nash_scores"]["farmer"]
    for w in ("weak1", "weak2", "weak3", "weak4"):
        assert res_clone["nash_weights"][w] < 1e-2


def test_elo_ordering_matches_strength():
    names = ["strong", "mid", "weak"]
    mat = np.array(
        [
            [0.5, 0.7, 0.9],
            [0.3, 0.5, 0.7],
            [0.1, 0.3, 0.5],
        ],
        dtype=np.float64,
    )
    elos = compute_elo_ratings(names, mat, games_per_pair=100.0)
    assert elos["strong"] > elos["mid"] > elos["weak"]
    assert np.mean(list(elos.values())) == pytest.approx(1500.0, abs=1e-6)


# ═══════════════════════════════════════════════════════════════════
# 2. 配对统计、超时排除、Baseline Delta 校验与零权重诊断
# ═══════════════════════════════════════════════════════════════════

def test_paired_summary_excludes_timeout_half_pair_and_validates_baseline():
    rows = [
        {"pair_id": 0, "side": "A", "suite": "meta_holdout", "roster_seed": 1, "battle_seed": 10, "lineup_hash": "h0", "score": 1.0, "timed_out": False, "reason": "decisive_a", "turns": 20, "seconds": 0.1},
        {"pair_id": 0, "side": "B", "suite": "meta_holdout", "roster_seed": 1, "battle_seed": 10, "lineup_hash": "h0", "score": 0.5, "timed_out": False, "reason": "turn_cap_draw", "turns": 150, "seconds": 0.2},
        # pair_id=1 有一侧超时 → 整对必须从主配对分中剔除，绝不按半对计分
        {"pair_id": 1, "side": "A", "suite": "ood_random", "roster_seed": 2, "battle_seed": 20, "lineup_hash": "h1", "score": 1.0, "timed_out": False, "reason": "decisive_a", "turns": 12, "seconds": 0.1},
        {"pair_id": 1, "side": "B", "suite": "ood_random", "roster_seed": 2, "battle_seed": 20, "lineup_hash": "h1", "score": None, "timed_out": True, "reason": "timeout", "turns": 30, "seconds": 180.0},
    ]
    summ = summarize_matchup_rows(rows)
    assert summ["complete_pairs"] == 1
    assert summ["incomplete_pairs"] == 1
    assert summ["timeout_games"] == 1
    assert summ["scored_games"] == 2
    assert summ["excluded_games"] == 2
    assert summ["score"] == pytest.approx(0.75)

    base_rows = [
        {**rows[0], "score": 0.5},
        {**rows[1], "score": 0.0},
        rows[2],
        rows[3],
    ]
    with_delta = summarize_matchup_rows(rows, baseline_rows=base_rows)
    assert with_delta["delta"] == pytest.approx(0.5)

    # lineup_hash 不一致必须立刻报错，禁止错配比较
    bad_base = [{**base_rows[0], "lineup_hash": "WRONG"}, base_rows[1], base_rows[2], base_rows[3]]
    with pytest.raises(ValueError, match="mismatch"):
        summarize_matchup_rows(rows, baseline_rows=bad_base)


def test_diagnostics_explicitly_zero_scoring_weight():
    diag = aggregate_diagnostics([
        {"decisions": 10, "attack": 10, "defense": 0, "status": 0, "switch": 0, "gather": 0, "item": 0},
    ])
    assert diag["scoring_weight"] == 0.0
    assert diag["rates"]["attack_rate"] == pytest.approx(1.0)
    assert diag["rates"]["defense_rate"] == pytest.approx(0.0)


# ═══════════════════════════════════════════════════════════════════
# 3. 检查点自动识别（Spire + AZ）与规格解析
# ═══════════════════════════════════════════════════════════════════

def test_auto_detect_spire_and_az_checkpoints(tmp_path: Path):
    spire_path = tmp_path / "tiny_spire.pt"
    spire = SpireBattleNet(d_model=32, num_layers=1, nhead=2)
    spire.save(str(spire_path))
    assert detect_checkpoint_kind(spire_path) == "spire"
    sp_spec = parse_agent_spec(f"my_spire={spire_path}")
    assert sp_spec.name == "my_spire"
    assert sp_spec.kind == "spire"

    az_path = tmp_path / "tiny_az.pt"
    az = ModularBattleNet(trunk_dim=64, num_blocks=1)
    az.save(str(az_path))
    assert detect_checkpoint_kind(az_path) == "az"
    az_spec = parse_agent_spec(str(az_path))
    assert az_spec.kind == "az"
    az_mcts = parse_agent_spec(f"mcts_cand=az_mcts:{az_path};sims=4;leaf_value_weight=0.0")
    assert az_mcts.kind == "az_mcts"
    assert az_mcts.params["sims"] == 4
    assert az_mcts.budget_tier == "mcts-4"


# ═══════════════════════════════════════════════════════════════════
# 4. 套件确定性、回调恢复、因果自适应与真实引擎端到端集成测试
# ═══════════════════════════════════════════════════════════════════

def test_suites_deterministic_and_disjoint_holdout(sim_factory: SimFactory):
    pairs1, m1 = build_benchmark_suites(
        sim_factory, suites=ALL_SUITES, pairs_per_suite=2, roster_seed=1234, game_seed=5678
    )
    pairs2, m2 = build_benchmark_suites(
        sim_factory, suites=ALL_SUITES, pairs_per_suite=2, roster_seed=1234, game_seed=5678
    )
    assert m1["suite_fingerprint_sha256"] == m2["suite_fingerprint_sha256"]
    assert [p.lineup_hash for p in pairs1] == [p.lineup_hash for p in pairs2]

    holdout_names = set(m1["holdout_meta_names"])
    for p in pairs1:
        if p.suite == "meta_holdout":
            assert p.team_name_a in holdout_names
            assert p.team_name_b in holdout_names
            assert p.team_name_a != p.team_name_b
        elif p.suite == "meta_mirror":
            assert p.mirror is True
            assert p.team_a == p.team_b


def test_adaptive_counter_is_causal_and_respects_feasibility(sim_factory: SimFactory):
    pairs, _ = build_benchmark_suites(
        sim_factory, suites=("meta_holdout",), pairs_per_suite=1, roster_seed=99, game_seed=100
    )
    battle = build_battle_from_pair(sim_factory, pairs[0])
    agent = AdaptiveCounterAgent("A", battle.player_a, prior_strength=2.0)

    p_before = agent._causal_belief(battle)
    assert sum(p_before.values()) == pytest.approx(1.0, abs=1e-6)

    # 模拟连续观测到对手出攻击 → 后验 attack 概率应上升，且重复同回合号不重复计数
    for t in range(1, 7):
        agent.on_turn_observed(t, "attack")
    agent.on_turn_observed(6, "attack")  # 同回合重复调用应被忽略
    assert agent._total_obs == 6

    p_after = agent._causal_belief(battle)
    assert sum(p_after.values()) == pytest.approx(1.0, abs=1e-6)
    assert p_after["attack"] > p_before["attack"]


def test_real_engine_determinism_callback_safety_and_round_robin(sim_factory: SimFactory, tmp_path: Path):
    pairs, suite_manifest = build_benchmark_suites(
        sim_factory,
        suites=("meta_holdout", "ood_random"),
        pairs_per_suite=1,
        roster_seed=2026,
        game_seed=2027,
        team_size=3,
    )
    cache = ModelCache(device="cpu")

    # 1) 逐位确定性 + 规划层回调安全（rule_v2_plan vs max_damage 跑两次轨迹哈希完全一致）
    g1 = play_single_game(
        BUILTIN_OPPONENTS["rule_v2_plan"],
        BUILTIN_OPPONENTS["max_damage"],
        pairs[0],
        factory=sim_factory,
        model_cache=cache,
        max_turns=40,
    )
    g2 = play_single_game(
        BUILTIN_OPPONENTS["rule_v2_plan"],
        BUILTIN_OPPONENTS["max_damage"],
        pairs[0],
        factory=sim_factory,
        model_cache=cache,
        max_turns=40,
    )
    assert g1["trajectory_hash"] == g2["trajectory_hash"]
    assert g1["score_a"] == g2["score_a"]
    assert g1["diag_b"]["decisions"] > 0

    # 2) Round-Robin 端到端（含纯最高伤 + 贪心 + 在线反制 + 微型 Spire 模型）
    spire_path = tmp_path / "smoke_spire.pt"
    SpireBattleNet(d_model=32, num_layers=1, nhead=2).save(str(spire_path))
    spire_spec = parse_agent_spec(f"smoke_spire={spire_path}")

    pool = [
        BUILTIN_OPPONENTS["max_damage"],
        BUILTIN_OPPONENTS["rule_v2_greedy"],
        BUILTIN_OPPONENTS["style_adaptive_counter"],
    ]
    rr = run_benchmark(
        candidates=[spire_spec],
        opponents=pool,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="round_robin",
        workers=1,
        max_turns=30,
        progress=False,
    )
    assert rr["nash"] is not None
    assert rr["elo"] is not None
    assert rr["primary_metric"] == "nash_score"
    assert set(rr["ranking"]) == {"smoke_spire", "max_damage", "rule_v2_greedy", "style_adaptive_counter"}
    assert rr["nash"]["nash_residual"] < 1e-3

    # 3) 导出 pool_matrix 并在 Gauntlet 模式复用（独立计算 pool_nash_score）
    pool_only_rr = run_benchmark(
        candidates=[],
        opponents=pool,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="round_robin",
        workers=1,
        max_turns=30,
        progress=False,
    )
    pool_export = pool_only_rr["pool_matrix_export"]
    assert pool_export is not None

    gauntlet = run_benchmark(
        candidates=[spire_spec],
        opponents=pool,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        pool_matrix_data=pool_export,
        workers=1,
        max_turns=30,
        progress=False,
    )
    assert gauntlet["primary_metric"] == "pool_nash_score"
    cand_rep = gauntlet["candidates"]["smoke_spire"]
    assert cand_rep["pool_nash_score"] is not None
    assert cand_rep["diagnostics"]["scoring_weight"] == 0.0

    # 4) Markdown 报告渲染与 JSON 序列化无 NaN
    md = render_markdown_report(gauntlet)
    assert "Outcome-Only" in md
    assert "Zero Scoring Weight" in md
    assert json.dumps(gauntlet, allow_nan=False)


def test_all_builtin_opponents_az_and_spawn_parity(sim_factory: SimFactory, tmp_path: Path):
    """覆盖剩余内置对手（V3/防御反制/EV轮转/专精专家）、AZ直出模型，以及 workers=2 与 workers=1 逐位一致。"""
    pairs, suite_manifest = build_benchmark_suites(
        sim_factory,
        suites=("meta_asymmetric", "meta_mirror"),
        pairs_per_suite=1,
        roster_seed=777,
        game_seed=888,
        team_size=3,
    )
    cache = ModelCache(device="cpu")

    # 覆盖全部剩余内置风格与专精专家
    for opp_name in ("rule_v3_tactic", "style_turtle_counter", "style_ev_switch", "team_expert"):
        g = play_single_game(
            BUILTIN_OPPONENTS[opp_name],
            BUILTIN_OPPONENTS["max_damage"],
            pairs[0],
            factory=sim_factory,
            model_cache=cache,
            max_turns=25,
        )
        assert g["score_a"] in (0.0, 0.5, 1.0)
        assert g["diag_a"]["decisions"] > 0

    # 覆盖 AZ 直接策略模型
    az_path = tmp_path / "smoke_az.pt"
    ModularBattleNet(trunk_dim=64, num_blocks=1).save(str(az_path))
    az_spec = parse_agent_spec(f"smoke_az={az_path}")
    g_az = play_single_game(
        az_spec,
        BUILTIN_OPPONENTS["max_damage"],
        pairs[0],
        factory=sim_factory,
        model_cache=cache,
        max_turns=25,
    )
    assert g_az["score_a"] in (0.0, 0.5, 1.0)

    # 验证 workers=2 spawn 并行与 workers=1 串行给出完全一致的得分与矩阵
    cands = [BUILTIN_OPPONENTS["max_damage"]]
    opps = [BUILTIN_OPPONENTS["rule_v2_greedy"], BUILTIN_OPPONENTS["style_adaptive_counter"]]
    r1 = run_benchmark(
        candidates=cands,
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        workers=1,
        max_turns=25,
        progress=False,
    )
    r2 = run_benchmark(
        candidates=cands,
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        workers=2,
        max_turns=25,
        progress=False,
    )
    assert r1["candidates"]["max_damage"]["mean_score"] == pytest.approx(
        r2["candidates"]["max_damage"]["mean_score"]
    )
    assert r1["candidates"]["max_damage"]["pool_nash_score"] == pytest.approx(
        r2["candidates"]["max_damage"]["pool_nash_score"]
    )

    # 校验不匹配的 pool_matrix 必须报错拒绝，防止跨口径静默混算
    bad_pm = dict(r1["pool_matrix_export"])
    bad_pm["suite_fingerprint_sha256"] = "tampered"
    with pytest.raises(ValueError, match="suite_fingerprint_sha256"):
        run_benchmark(
            candidates=cands,
            opponents=opps,
            pairs=pairs,
            suite_manifest=suite_manifest,
            mode="gauntlet",
            pool_matrix_data=bad_pm,
            workers=1,
            max_turns=25,
            progress=False,
        )

