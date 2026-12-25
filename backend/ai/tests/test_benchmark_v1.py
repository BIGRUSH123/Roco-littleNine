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


def test_meta_mirror_shuffle_responds_to_roster_seed(sim_factory: SimFactory):
    """验证 meta_mirror 真正按 roster_seed 洗牌留出队，而不是在切片副本上空操作。"""
    p1, m1 = build_benchmark_suites(
        sim_factory, suites=("meta_mirror",), pairs_per_suite=6, roster_seed=101, game_seed=202
    )
    p2, m2 = build_benchmark_suites(
        sim_factory, suites=("meta_mirror",), pairs_per_suite=6, roster_seed=999, game_seed=202
    )
    names1 = [p.team_name_a for p in p1]
    names2 = [p.team_name_a for p in p2]
    holdout_names = set(m1["holdout_meta_names"])
    assert set(names1).issubset(holdout_names)
    assert set(names2).issubset(holdout_names)
    assert names1 != names2


def test_baseline_asymmetric_timeout_degrades_to_common_pairs():
    """候选或 baseline 单侧超时时，应按共同完整配对求交集计算 delta，而不是崩溃。"""
    cand_rows = [
        {"pair_id": 0, "side": "A", "suite": "meta_holdout", "roster_seed": 1, "battle_seed": 10, "lineup_hash": "h0", "score": 1.0, "timed_out": False, "reason": "decisive_a", "turns": 20, "seconds": 0.1},
        {"pair_id": 0, "side": "B", "suite": "meta_holdout", "roster_seed": 1, "battle_seed": 10, "lineup_hash": "h0", "score": 1.0, "timed_out": False, "reason": "decisive_b", "turns": 22, "seconds": 0.1},
        {"pair_id": 1, "side": "A", "suite": "ood_random", "roster_seed": 2, "battle_seed": 20, "lineup_hash": "h1", "score": 0.0, "timed_out": False, "reason": "decisive_b", "turns": 15, "seconds": 0.1},
        {"pair_id": 1, "side": "B", "suite": "ood_random", "roster_seed": 2, "battle_seed": 20, "lineup_hash": "h1", "score": 0.0, "timed_out": False, "reason": "decisive_a", "turns": 15, "seconds": 0.1},
    ]
    # baseline 在 pair_id=1 上单侧超时，仅 pair_id=0 完整
    base_rows = [
        {**cand_rows[0], "score": 0.5},
        {**cand_rows[1], "score": 0.5},
        {**cand_rows[2], "score": 1.0},
        {**cand_rows[3], "score": None, "timed_out": True, "reason": "timeout"},
    ]
    summ = summarize_matchup_rows(cand_rows, baseline_rows=base_rows)
    assert summ["delta"] == pytest.approx(0.5)
    assert summ["delta_common_pairs"] == 1
    assert summ["delta_dropped_pairs"] == 1

    # 即使 pair_id=1 有超时，若 lineup_hash 错配仍必须报错
    bad_base = [base_rows[0], base_rows[1], {**base_rows[2], "lineup_hash": "BAD"}, base_rows[3]]
    with pytest.raises(ValueError, match="mismatch"):
        summarize_matchup_rows(cand_rows, baseline_rows=bad_base)


def test_model_cache_lru_eviction(tmp_path: Path):
    """验证 ModelCache 满容量时仅淘汰最久未用项，而不是清空整个缓存。"""
    p1 = tmp_path / "s1.pt"
    p2 = tmp_path / "s2.pt"
    p3 = tmp_path / "s3.pt"
    for p in (p1, p2, p3):
        SpireBattleNet(d_model=16, num_layers=1, nhead=2).save(str(p))

    cache = ModelCache(device="cpu", max_entries=2)
    e1 = cache.get_evaluator("spire", str(p1))
    e2 = cache.get_evaluator("spire", str(p2))
    # 再次访问 p1，使 p2 变为最久未用
    assert cache.get_evaluator("spire", str(p1)) is e1
    e3 = cache.get_evaluator("spire", str(p3))
    assert e3 is not e1 and e3 is not e2
    assert len(cache._evaluators) == 2
    assert ("spire", str(p1)) in cache._evaluators
    assert ("spire", str(p3)) in cache._evaluators
    assert ("spire", str(p2)) not in cache._evaluators


def test_lpt_cost_ordering():
    """验证 LPT 估算代价按计算预算降序排列：az_mcts > 1-ply > 0-sim-neural > 0-sim。"""
    from backend.ai.benchmark.runner import _estimate_spec_cost

    c_mcts = _estimate_spec_cost(AgentSpec(name="m", kind="az_mcts", params={"sims": 64}, budget_tier="mcts-64"))
    c_1ply = _estimate_spec_cost(BUILTIN_OPPONENTS["rule_v2_plan"])
    c_neural = _estimate_spec_cost(AgentSpec(name="s", kind="spire", budget_tier="0-sim-neural"))
    c_0sim = _estimate_spec_cost(BUILTIN_OPPONENTS["max_damage"])
    assert c_mcts > c_1ply > c_neural > c_0sim


def test_aggregate_bootstrap_ci_side_bias_and_outcome_diagnostics():
    """验证总分配对 Bootstrap CI、先后手偏差、胜/负局对比诊断与典型败局筛选。"""
    from backend.ai.benchmark.ratings import (
        select_typical_losses,
        summarize_aggregate_bootstrap_ci,
        summarize_side_bias,
    )

    # 1) 总分配对 Bootstrap CI（均值 + 加权 + baseline 差值）
    def _mk_rows(scores_ab: list[tuple[float, float]], suite: str = "meta_mirror"):
        out = []
        for pid, (sa, sb) in enumerate(scores_ab):
            out.append({"pair_id": pid, "side": "A", "suite": suite, "score": sa, "timed_out": False})
            out.append({"pair_id": pid, "side": "B", "suite": suite, "score": sb, "timed_out": False})
        return out

    cand_opp = {
        "opp1": _mk_rows([(1.0, 1.0), (1.0, 0.5), (0.5, 0.5), (1.0, 0.0)]),
        "opp2": _mk_rows([(1.0, 0.5), (1.0, 1.0), (0.5, 0.5), (0.5, 0.0)]),
    }
    base_opp = {
        "opp1": _mk_rows([(0.5, 0.5), (0.5, 0.0), (0.0, 0.5), (0.5, 0.0)]),
        "opp2": _mk_rows([(0.5, 0.0), (0.5, 0.5), (0.0, 0.5), (0.0, 0.0)]),
    }
    agg = summarize_aggregate_bootstrap_ci(cand_opp, baseline_per_opp_rows=base_opp)
    assert agg["common_pairs"] == 4
    assert agg["ci95"] is not None and agg["ci95"][0] <= agg["ci95"][1]
    assert agg["delta_ci95"] is not None and agg["delta_ci95"][0] > 0.0

    weighted = summarize_aggregate_bootstrap_ci(cand_opp, weights={"opp1": 0.75, "opp2": 0.25})
    assert weighted["ci95"] is not None

    # 2) 先后手偏差：镜像套件归入 pure_engine_bias，非镜像套件归入 side_plus_roster_bias
    mixed_rows = (
        _mk_rows([(1.0, 0.0), (1.0, 0.0)], suite="meta_mirror")
        + [
            {"pair_id": 10, "side": "A", "suite": "meta_asymmetric", "score": 0.0, "timed_out": False},
            {"pair_id": 10, "side": "B", "suite": "meta_asymmetric", "score": 1.0, "timed_out": False},
        ]
    )
    sb = summarize_side_bias([mixed_rows])
    assert sb["complete_pairs"] == 3
    assert sb["side_a_score"] == pytest.approx(2.0 / 3.0)
    assert sb["side_b_score"] == pytest.approx(1.0 / 3.0)
    assert sb["side_bias"] == pytest.approx(1.0 / 3.0)
    assert sb["pure_engine_bias"]["complete_pairs"] == 2
    assert sb["pure_engine_bias"]["side_bias"] == pytest.approx(1.0)
    assert sb["pure_engine_bias"]["suites"] == ["meta_mirror"]
    assert sb["side_plus_roster_bias"]["complete_pairs"] == 1
    assert sb["side_plus_roster_bias"]["side_bias"] == pytest.approx(-1.0)
    assert sb["side_plus_roster_bias"]["suites"] == ["meta_asymmetric"]
    assert sb["by_suite"]["meta_mirror"]["is_mirror"] is True
    assert sb["by_suite"]["meta_mirror"]["kind"] == "pure_engine"
    assert sb["by_suite"]["meta_asymmetric"]["is_mirror"] is False
    assert sb["by_suite"]["meta_asymmetric"]["kind"] == "side_plus_roster"

    # 3) 胜/负局对比诊断（零打分权重）
    diag = aggregate_diagnostics([
        {"outcome": "win", "decisions": 10, "attack": 8, "defense": 1, "status": 0, "switch": 1, "gather": 0, "item": 0},
        {"outcome": "loss", "decisions": 10, "attack": 2, "defense": 0, "status": 0, "switch": 0, "gather": 8, "item": 0},
    ])
    assert diag["scoring_weight"] == 0.0
    assert diag["by_outcome"]["win"]["games"] == 1
    assert diag["by_outcome"]["loss"]["games"] == 1
    assert diag["by_outcome"]["win"]["rates"]["attack_rate"] == pytest.approx(0.8)
    assert diag["by_outcome"]["loss"]["rates"]["gather_rate"] == pytest.approx(0.8)

    # 4) 典型败局筛选：爆冷优先 + 跨对手/套件轮询覆盖 + 最短崩盘优先
    losses = [
        {"opponent": "weak", "suite": "meta_mirror", "pair_id": 1, "side": "A", "turns": 40},
        {"opponent": "weak", "suite": "meta_mirror", "pair_id": 2, "side": "B", "turns": 12},
        {"opponent": "strong", "suite": "ood_random", "pair_id": 3, "side": "A", "turns": 18},
    ]
    picked = select_typical_losses(losses, limit=2, opp_winrate_by_name={"weak": 0.9, "strong": 0.4})
    assert len(picked) == 2
    assert picked[0]["opponent"] == "weak" and picked[0]["turns"] == 12
    assert picked[1]["opponent"] == "strong"


def test_end_to_end_report_with_ci_side_bias_contrast_and_losses(sim_factory: SimFactory):
    """端到端验证总分 CI、先后手偏差、胜/负局对比诊断、典型败局导出与报告渲染。"""
    pairs, suite_manifest = build_benchmark_suites(
        sim_factory,
        suites=("meta_mirror", "ood_random"),
        pairs_per_suite=1,
        roster_seed=303,
        game_seed=404,
        team_size=3,
    )
    cands = [BUILTIN_OPPONENTS["max_damage"], BUILTIN_OPPONENTS["rule_v2_greedy"]]
    opps = [BUILTIN_OPPONENTS["style_ev_switch"], BUILTIN_OPPONENTS["style_adaptive_counter"]]

    res = run_benchmark(
        candidates=cands,
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        baseline_name="max_damage",
        workers=1,
        max_turns=25,
        dump_losses=2,
        progress=False,
    )
    assert res["side_bias"]["complete_pairs"] > 0
    rep = res["candidates"]["rule_v2_greedy"]
    assert rep["mean_score_ci95"] is not None
    assert rep["pool_nash_score_ci95"] is not None
    assert rep["mean_delta_ci95"] is not None
    assert rep["side_bias"]["complete_pairs"] > 0
    assert "by_outcome" in rep["diagnostics"]

    md = render_markdown_report(res)
    assert "Mean WR (95% CI)" in md
    assert "Side-A vs Side-B Bias" in md
    assert "Pure Engine First-Mover Bias (`meta_mirror`)" in md
    assert "Side+Roster Mixed Diff (Non-Mirror Suites)" in md
    assert "Win vs Loss Diagnostics Contrast" in md
    if res["typical_losses"]:
        assert "Typical Losses" in md
        sample_loss = next(iter(res["typical_losses"].values()))[0]
        assert "action_trace_a" in sample_loss and "battle_seed" in sample_loss
    assert json.dumps(res, allow_nan=False)


def test_edge_cache_resume_and_incremental_candidate_addition(
    sim_factory: SimFactory, tmp_path: Path
):
    """验证 SQLite 边级缓存：全量命中零重跑、增量追加新候选仅跑新增边、对称方向与别名复用、规则变更自动失效。"""
    pairs, suite_manifest = build_benchmark_suites(
        sim_factory,
        suites=("meta_mirror",),
        pairs_per_suite=1,
        roster_seed=515,
        game_seed=616,
        team_size=3,
    )
    cache_dir = tmp_path / "bench_cache"
    cand_a = BUILTIN_OPPONENTS["max_damage"]
    cand_b = BUILTIN_OPPONENTS["rule_v2_greedy"]
    opps = [BUILTIN_OPPONENTS["style_ev_switch"], BUILTIN_OPPONENTS["style_adaptive_counter"]]

    # 1) 首次运行：cand_a vs opps + include_pool_matrix（共 2 + 1 = 3 条边 × 1 pair = 3 pairs）
    r1 = run_benchmark(
        candidates=[cand_a],
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        workers=1,
        max_turns=20,
        cache_path=cache_dir,
        progress=False,
    )
    assert r1["manifest"]["executed_pairs"] == 3
    assert r1["manifest"]["cache_hits_pairs"] == 0

    # 2) 原样重跑：3 pairs 全部命中缓存，零对局重跑，且分数与诊断完全一致
    r2 = run_benchmark(
        candidates=[cand_a],
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        workers=1,
        max_turns=20,
        cache_path=cache_dir,
        progress=False,
    )
    assert r2["manifest"]["executed_pairs"] == 0
    assert r2["manifest"]["cache_hits_pairs"] == 3
    assert r2["candidates"]["max_damage"]["mean_score"] == pytest.approx(
        r1["candidates"]["max_damage"]["mean_score"]
    )
    assert r2["candidates"]["max_damage"]["pool_nash_score"] == pytest.approx(
        r1["candidates"]["max_damage"]["pool_nash_score"]
    )
    md_cached = render_markdown_report(r2)
    assert "3 cached pairs" in md_cached

    # 3) 增量追加新候选 cand_b（并以 cand_a 为 baseline）：历史 3 pairs 命中，仅跑新增 2 pairs，且配对 delta CI 完整可用
    r3 = run_benchmark(
        candidates=[cand_a, cand_b],
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        baseline_name="max_damage",
        workers=1,
        max_turns=20,
        cache_path=cache_dir,
        progress=False,
    )
    assert r3["manifest"]["cache_hits_pairs"] == 3
    assert r3["manifest"]["executed_pairs"] == 2
    assert r3["candidates"]["rule_v2_greedy"]["mean_delta_vs_baseline"] is not None
    assert r3["candidates"]["rule_v2_greedy"]["mean_delta_ci95"] is not None

    # 4) 规则口径变化（max_turns=25）必须自动失效重跑，严防跨口径混用缓存
    r4 = run_benchmark(
        candidates=[cand_a],
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        workers=1,
        max_turns=25,
        cache_path=cache_dir,
        progress=False,
    )
    assert r4["manifest"]["cache_hits_pairs"] == 0
    assert r4["manifest"]["executed_pairs"] == 3


def test_load_pool_file_and_candidate_h2h_isolation(sim_factory: SimFactory, tmp_path: Path):
    """验证可配置神经锚点池 JSON 加载，以及 --include-cand-h2h 不漂移主榜池锚定分。"""
    from backend.ai.benchmark.specs import load_pool_file

    spire_path = tmp_path / "anchor_spire.pt"
    az_path = tmp_path / "anchor_az.pt"
    SpireBattleNet(d_model=16, num_layers=1, nhead=2).save(str(spire_path))
    ModularBattleNet(trunk_dim=32, num_blocks=1).save(str(az_path))

    pool_json = tmp_path / "v2_ladder.json"
    pool_json.write_text(
        json.dumps(
            {
                "pool_name": "v2_ladder_test",
                "base_pool": "v1_fast",
                "opponents": [
                    f"anchor_spire={spire_path.name}",
                    {
                        "name": "anchor_az_mcts",
                        "kind": "az_mcts",
                        "ref": az_path.name,
                        "params": {"sims": 4, "leaf_value_weight": 0.0},
                    },
                    {
                        "name": "missing_optional",
                        "kind": "spire",
                        "ref": "nonexistent_checkpoint.pt",
                        "optional": True,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    specs, meta = load_pool_file(pool_json)
    names = [s.name for s in specs]
    assert "max_damage" in names  # 继承自 base_pool=v1_fast
    assert "anchor_spire" in names
    assert "anchor_az_mcts" in names
    assert "missing_optional" not in names
    assert meta["skipped_optional"] == ["missing_optional"]
    az_entry = next(s for s in specs if s.name == "anchor_az_mcts")
    assert az_entry.params["sims"] == 4
    assert az_entry.budget_tier == "mcts-4"

    # 必需锚点缺失必须报错，禁止静默降级
    strict_json = tmp_path / "strict_missing.json"
    strict_json.write_text(
        json.dumps({"opponents": [{"name": "req", "kind": "spire", "ref": "missing.pt"}]}),
        encoding="utf-8",
    )
    with pytest.raises(FileNotFoundError):
        load_pool_file(strict_json)

    # 验证 --include-cand-h2h：产出候选间 H2H 矩阵/Nash/Elo，同时主榜池锚定分完全不漂移
    pairs, suite_manifest = build_benchmark_suites(
        sim_factory,
        suites=("meta_mirror",),
        pairs_per_suite=1,
        roster_seed=717,
        game_seed=818,
        team_size=3,
    )
    cand_a = BUILTIN_OPPONENTS["max_damage"]
    cand_b = BUILTIN_OPPONENTS["rule_v2_greedy"]
    opps = [BUILTIN_OPPONENTS["style_ev_switch"], BUILTIN_OPPONENTS["style_adaptive_counter"]]
    cache_dir = tmp_path / "h2h_cache"

    r_no_h2h = run_benchmark(
        candidates=[cand_a],
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        workers=1,
        max_turns=20,
        cache_path=cache_dir,
        progress=False,
    )
    r_h2h = run_benchmark(
        candidates=[cand_a, cand_b],
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=True,
        include_cand_h2h=True,
        workers=1,
        max_turns=20,
        cache_path=cache_dir,
        progress=False,
    )
    assert r_h2h["cand_h2h"] is not None
    assert r_h2h["cand_h2h"]["names"] == ["max_damage", "rule_v2_greedy"]
    assert r_h2h["cand_h2h"]["nash"] is not None
    assert r_h2h["cand_h2h"]["elo"] is not None
    assert "rule_v2_greedy" in r_h2h["cand_h2h"]["per_pair"]["max_damage"]
    # 主榜对固定池的 Mean WR 与 Pool Nash WR 严禁因加入 cand_b / 开启 H2H 而漂移
    assert r_h2h["candidates"]["max_damage"]["mean_score"] == pytest.approx(
        r_no_h2h["candidates"]["max_damage"]["mean_score"]
    )
    assert r_h2h["candidates"]["max_damage"]["pool_nash_score"] == pytest.approx(
        r_no_h2h["candidates"]["max_damage"]["pool_nash_score"]
    )
    md = render_markdown_report(r_h2h)
    assert "Candidate Head-to-Head" in md
    assert json.dumps(r_h2h, allow_nan=False)


def test_meta_teams_strict_holdout_isolation_and_perturbed_suite(sim_factory: SimFactory):
    """验证 meta_teams.json 训练/留出严格隔离，以及 meta_perturbed 合法配招扰动可真实建局对弈。"""
    import random

    from backend.ai.benchmark.runner import play_single_game
    from backend.ai.datasets.meta_teams import (
        load_meta_teams,
        perturb_team_specs,
        resolve_entry_name,
        spec_from_team,
        validate_meta_teams,
    )
    from backend.ai.training.az.selfplay import _load_sprite_skills

    # 1) meta_teams.json 显式 split 严格互斥且全覆盖，且跨 split 无重名或 >=5/6 近似同队泄漏
    all_teams = load_meta_teams()
    train_teams = load_meta_teams(split="train")
    holdout_teams = load_meta_teams(split="holdout")
    assert len(all_teams) == 41
    assert len(train_teams) == 33
    assert len(holdout_teams) == 8
    assert len(train_teams) + len(holdout_teams) == len(all_teams)
    train_names = {t["name"] for t in train_teams}
    holdout_names = {t["name"] for t in holdout_teams}
    assert train_names.isdisjoint(holdout_names)
    for t_tr in train_teams:
        sp_tr = {resolve_entry_name(s["name"])[1] for s in t_tr["sprites"]}
        for t_ho in holdout_teams:
            sp_ho = {resolve_entry_name(s["name"])[1] for s in t_ho["sprites"]}
            assert len(sp_tr & sp_ho) <= 4, f"Near-duplicate leak: {t_tr['name']} vs {t_ho['name']}"

    sprite_skills = _load_sprite_skills()
    assert validate_meta_teams(all_teams, sprite_skills) == []

    # 2) benchmark 套件严格按 explicit_tag 切分，且 meta_asymmetric 与 meta_holdout 零重叠
    pairs, manifest = build_benchmark_suites(
        sim_factory,
        suites=("meta_asymmetric", "meta_holdout", "meta_perturbed"),
        pairs_per_suite=2,
        roster_seed=909,
        game_seed=1010,
        team_size=4,
    )
    assert manifest["holdout_split_mode"] == "explicit_tag"
    assert set(manifest["holdout_meta_names"]) == holdout_names

    asym_pairs = [p for p in pairs if p.suite == "meta_asymmetric"]
    hold_pairs = [p for p in pairs if p.suite == "meta_holdout"]
    pert_pairs = [p for p in pairs if p.suite == "meta_perturbed"]
    assert len(asym_pairs) == 2 and len(hold_pairs) == 2 and len(pert_pairs) == 2

    for p in asym_pairs:
        assert p.team_name_a in train_names and p.team_name_b in train_names
    for p in hold_pairs:
        assert p.team_name_a in holdout_names and p.team_name_b in holdout_names

    # 3) perturb_team_specs 真实改变配招/性格/努力值，同时保持物种与血脉合法，并可跑通完整对局
    raw_specs, _ = spec_from_team(all_teams[0], rng=random.Random(42))
    pert_specs = perturb_team_specs(
        raw_specs,
        sprite_skills,
        random.Random(42),
        skill_swaps_per_sprite=1,
        nature_perturb_prob=1.0,
        iv_perturb_prob=1.0,
    )
    assert [s["name"] for s in pert_specs] == [s["name"] for s in raw_specs]
    assert [s.get("bloodline") for s in pert_specs] == [s.get("bloodline") for s in raw_specs]
    assert any(p["skills"] != r["skills"] for p, r in zip(pert_specs, raw_specs, strict=True))
    assert any(p["nature"] != r["nature"] for p, r in zip(pert_specs, raw_specs, strict=True))
    assert any(p["iv"] != r["iv"] for p, r in zip(pert_specs, raw_specs, strict=True))

    # 4) meta_perturbed 套件产出的对位可无报错构建并完成真实对弈
    from backend.ai.benchmark.runner import ModelCache

    sample_pair = pert_pairs[0]
    assert sample_pair.team_name_a.endswith("[perturbed]")
    assert sample_pair.team_name_b.endswith("[perturbed]")
    row = play_single_game(
        BUILTIN_OPPONENTS["max_damage"],
        BUILTIN_OPPONENTS["rule_v2_greedy"],
        sample_pair,
        factory=sim_factory,
        model_cache=ModelCache(),
        max_turns=15,
    )
    assert row["suite"] == "meta_perturbed"
    assert row["score_a"] in (0.0, 0.5, 1.0)
    assert row["score_b"] in (0.0, 0.5, 1.0)


def test_neural_calibration_entropy_and_latency_diagnostics(sim_factory: SimFactory, tmp_path: Path):
    """验证单步延迟统计，以及神经模型（Spire/AZ/AZ-MCTS）价值校准（Brier/ECE/Acc）与策略熵诊断（零打分权重）。"""
    # 1) 合成样本精确核验 Brier Score、ECE、Win-Loss ΔP 与 Early/Late 准确率
    syn_win = {
        "outcome": "win",
        "decisions": 2,
        "attack": 2,
        "decision_ms_sum": 10.0,
        "decision_ms_max": 6.0,
        "decision_ms_count": 2,
        "neural_steps": 2,
        "neural_p_win_sum": 1.6,  # 两步均预测 p=0.8，真实 y=1.0 → brier = 0.04
        "neural_entropy_sum": 1.0,
        "neural_norm_entropy_sum": 0.5,
        "neural_top1_sum": 1.4,
        "neural_brier_sum": 0.08,
        "neural_brier_count": 2,
        "neural_cal_bins": [[0, 0.0, 0.0], [0, 0.0, 0.0], [0, 0.0, 0.0], [0, 0.0, 0.0], [2, 1.6, 2.0]],
        "neural_decisive_steps": 2,
        "neural_sign_correct": 2.0,
        "neural_early_steps": 1,
        "neural_early_correct": 1.0,
        "neural_late_steps": 1,
        "neural_late_correct": 1.0,
        "neural_win_p_sum": 1.6,
        "neural_win_steps": 2,
        "neural_loss_p_sum": 0.0,
        "neural_loss_steps": 0,
    }
    syn_loss = {
        "outcome": "loss",
        "decisions": 2,
        "attack": 2,
        "decision_ms_sum": 6.0,
        "decision_ms_max": 4.0,
        "decision_ms_count": 2,
        "neural_steps": 2,
        "neural_p_win_sum": 0.4,  # 两步均预测 p=0.2，真实 y=0.0 → brier = 0.04
        "neural_entropy_sum": 1.4,
        "neural_norm_entropy_sum": 0.7,
        "neural_top1_sum": 1.0,
        "neural_brier_sum": 0.08,
        "neural_brier_count": 2,
        "neural_cal_bins": [[2, 0.4, 0.0], [0, 0.0, 0.0], [0, 0.0, 0.0], [0, 0.0, 0.0], [0, 0.0, 0.0]],
        "neural_decisive_steps": 2,
        "neural_sign_correct": 2.0,
        "neural_early_steps": 1,
        "neural_early_correct": 1.0,
        "neural_late_steps": 1,
        "neural_late_correct": 1.0,
        "neural_win_p_sum": 0.0,
        "neural_win_steps": 0,
        "neural_loss_p_sum": 0.4,
        "neural_loss_steps": 2,
    }
    agg = aggregate_diagnostics([syn_win, syn_loss])
    assert agg["scoring_weight"] == 0.0
    assert agg["latency"]["mean_ms"] == pytest.approx(4.0)
    assert agg["latency"]["max_ms"] == pytest.approx(6.0)
    neu = agg["neural"]
    assert neu is not None
    assert neu["brier_score"] == pytest.approx(0.04)
    assert neu["ece"] == pytest.approx(0.2)
    assert neu["value_acc"] == pytest.approx(1.0)
    assert neu["value_acc_early"] == pytest.approx(1.0)
    assert neu["value_acc_late"] == pytest.approx(1.0)
    assert neu["value_discrimination"] == pytest.approx(0.6)
    assert neu["mean_entropy"] == pytest.approx(0.6)
    assert neu["mean_norm_entropy"] == pytest.approx(0.3)
    assert neu["mean_top1_prob"] == pytest.approx(0.6)

    # 2) 真实端到端：Spire / AZ-MCTS 产出生效的 neural 校准与延迟诊断；规则选手仅产出延迟、neural 为 None
    spire_path = tmp_path / "cal_spire.pt"
    az_path = tmp_path / "cal_az.pt"
    SpireBattleNet(d_model=16, num_layers=1, nhead=2).save(str(spire_path))
    ModularBattleNet(trunk_dim=32, num_blocks=1).save(str(az_path))

    pairs, suite_manifest = build_benchmark_suites(
        sim_factory,
        suites=("meta_mirror",),
        pairs_per_suite=1,
        roster_seed=1111,
        game_seed=2222,
        team_size=3,
    )
    cands = [
        parse_agent_spec(f"spire_cand={spire_path}"),
        parse_agent_spec(f"az_mcts_cand=az_mcts:{az_path};sims=2;leaf_value_weight=0.0"),
        BUILTIN_OPPONENTS["max_damage"],
    ]
    opps = [BUILTIN_OPPONENTS["rule_v2_greedy"]]
    res = run_benchmark(
        candidates=cands,
        opponents=opps,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode="gauntlet",
        include_pool_matrix=False,
        workers=1,
        max_turns=12,
        progress=False,
    )

    for nm in ("spire_cand", "az_mcts_cand"):
        diag = res["candidates"][nm]["diagnostics"]
        assert diag["scoring_weight"] == 0.0
        assert diag["latency"] is not None and diag["latency"]["decisions"] > 0
        n_diag = diag["neural"]
        assert n_diag is not None and n_diag["steps"] > 0
        assert 0.0 <= n_diag["brier_score"] <= 1.0
        assert 0.0 <= n_diag["ece"] <= 1.0
        assert 0.0 <= n_diag["mean_norm_entropy"] <= 1.0 + 1e-6
        assert 0.0 < n_diag["mean_top1_prob"] <= 1.0 + 1e-6

    rule_diag = res["candidates"]["max_damage"]["diagnostics"]
    assert rule_diag["latency"] is not None and rule_diag["latency"]["decisions"] > 0
    assert rule_diag["neural"] is None

    md = render_markdown_report(res)
    assert "Decision Latency & Neural Calibration Diagnostics" in md
    assert json.dumps(res, allow_nan=False)


def test_tactical_endgame_puzzle_suite(sim_factory: SimFactory, tmp_path: Path):
    """验证战术残局/关键局面考题套件：6 大维度全覆盖、真实引擎 1 回合裁决、零主分权重及报告渲染。"""
    from backend.ai.benchmark.tactics import (
        TACTIC_CATEGORIES,
        build_tactical_puzzles,
        run_tactical_suite,
    )

    puzzles = build_tactical_puzzles(sim_factory, per_category=2)
    assert len(puzzles) == len(TACTIC_CATEGORIES) * 2
    by_cat_counts = {}
    for pz in puzzles:
        by_cat_counts[pz.category] = by_cat_counts.get(pz.category, 0) + 1
    for cat in TACTIC_CATEGORIES:
        assert by_cat_counts.get(cat) == 2

    spire_path = tmp_path / "tactics_spire.pt"
    az_path = tmp_path / "tactics_az.pt"
    SpireBattleNet(d_model=16, num_layers=1, nhead=2).save(str(spire_path))
    ModularBattleNet(trunk_dim=32, num_blocks=1).save(str(az_path))

    cands = [
        BUILTIN_OPPONENTS["max_damage"],
        BUILTIN_OPPONENTS["rule_v2_greedy"],
        parse_agent_spec(f"spire_t={spire_path}"),
        parse_agent_spec(f"az_t={az_path}"),
    ]
    report = run_tactical_suite(cands, factory=sim_factory, puzzles=puzzles)
    assert report["scoring_weight"] == 0.0
    assert report["total_puzzles"] == len(puzzles)
    assert set(report["categories"]) == set(TACTIC_CATEGORIES)

    # 基础常识 sanity check：max_damage 必过“一击斩杀”与“拒绝满能空过”
    md_rep = report["candidates"]["max_damage"]
    assert md_rep["by_category"]["lethal_finish"]["pass_rate"] == pytest.approx(1.0)
    assert md_rep["by_category"]["no_noop_gather"]["pass_rate"] == pytest.approx(1.0)

    for nm in ("max_damage", "rule_v2_greedy", "spire_t", "az_t"):
        cr = report["candidates"][nm]
        assert cr["total"] == len(puzzles)
        assert 0.0 <= cr["pass_rate"] <= 1.0
        assert len(cr["details"]) == len(puzzles)

    assert json.dumps(report, allow_nan=False)


def test_spire_fog_of_war_spec_and_cache_compat(sim_factory: SimFactory, tmp_path: Path):
    """验证 Benchmark V1 支持 spire;fog_of_war=true 且不破坏未开启 fog 时的旧缓存键兼容性。"""
    spire_path = tmp_path / "fog_spire.pt"
    SpireBattleNet(d_model=16, num_layers=1, nhead=2).save(str(spire_path))

    spec_full = parse_agent_spec(f"s_full={spire_path}")
    spec_fog = parse_agent_spec(f"s_fog=spire:{spire_path};fog_of_war=true")
    assert "fog_of_war" not in spec_full.params
    assert spec_fog.params.get("fog_of_war") is True

    pairs, _ = build_benchmark_suites(
        sim_factory,
        suites=("meta_mirror",),
        pairs_per_suite=1,
        roster_seed=2026,
        game_seed=2027,
        team_size=3,
    )
    cache = ModelCache(device="cpu")
    import copy

    from backend.ai.benchmark.specs import build_agent

    p1 = sim_factory.build_player("A", copy.deepcopy(pairs[0].team_a), item=copy.deepcopy(pairs[0].item_a))
    built_full = build_agent(spec_full, "A", p1, factory=sim_factory, model_cache=cache, policy_seed=1)
    built_fog = build_agent(spec_fog, "A", p1, factory=sim_factory, model_cache=cache, policy_seed=1)
    assert built_full.fog_of_war is False
    assert built_fog.fog_of_war is True

    g = play_single_game(
        spec_fog,
        BUILTIN_OPPONENTS["max_damage"],
        pairs[0],
        factory=sim_factory,
        model_cache=cache,
        max_turns=25,
    )
    assert g["diag_a"]["decisions"] > 0
    assert g["score_a"] in (0.0, 0.5, 1.0)








