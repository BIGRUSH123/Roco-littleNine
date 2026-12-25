"""backend/ai/benchmark/runner.py — PVP Benchmark V1 确定性对局执行器与诊断遥测包装器。

关键工程保障：
  1. **回调恢复**：`TelemetryAgentWrapper` 包装全部参评 Agent，在 `choose_action` 后
     始终恢复 `(battle._agent_a, battle._agent_b)`，消除 `plan.choose` 覆盖回调的历史坑。
  2. **严格因果观测**：每回合结束后再通知支持 `on_turn_observed` 的自适应对手，不偷看当前手。
  3. **纯胜负记账**：默认仅认真实终局胜负（`battle.winner in ("A", "B")` 为 ±1，回合上限/僵局
     一律计 0.5 平局）；可通过 `adjudicate_cap=True` 显式切换为局面分裁决。超时绝不折算胜负。
  4. **纯诊断遥测**：动作分布统计只读观测、不改写任何动作、不介入打分。
  5. **跨进程复现**：spawn worker 预先限制 BLAS 线程，逐局固定种子，队伍/道具严格 deepcopy。
"""
from __future__ import annotations

import hashlib
import json
import multiprocessing as mp
import os
import random
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

from backend.ai.benchmark.cache import (
    BenchmarkCache,
    agent_spec_fingerprint,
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
from backend.ai.benchmark.specs import AgentSpec, ModelCache, build_agent
from backend.ai.benchmark.suites import MatchupPair, build_battle_from_pair
from backend.ai.shared.outcome import (
    DEFAULT_DRAW_MARGIN,
    DEFAULT_EVAL_MAX_TURNS,
    battle_outcome_a,
    eval_score_for_candidate,
)
from backend.sim.action import Action
from backend.sim.agent import _GATHER_ACTION, gather_is_noop
from backend.sim.factory import SimFactory

BENCHMARK_VERSION = "pvp_bench_v1"

_BLAS_THREAD_ENV_KEYS = (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)


# ═══════════════════════════════════════════════════════════════════
# 1. 透明遥测 + 回调保护包装器
# ═══════════════════════════════════════════════════════════════════

class TelemetryAgentWrapper:
    """透明包装任意 Agent：保护 battle 回调引用 + 采集纯诊断动作分布。"""

    def __init__(self, inner, side: str, player):
        self.inner = inner
        self.team = side
        self.player = player
        self.stats: Counter[str] = Counter()
        self.last_turn_scenario: str = "attack"
        self.action_trace: list[str] = []
        self._eval_proxy = getattr(inner, "_bench_evaluator_proxy", None)
        self._decision_ms_sum: float = 0.0
        self._decision_ms_max: float = 0.0
        self._decision_ms_count: int = 0

    def _classify_action(self, battle, action: Action) -> tuple[str, bool, bool]:
        """返回 (诊断类别, 是否应对技能, 是否满能空过聚能)。"""
        s = self.player.active
        kind = getattr(action, "kind", "")
        if kind == "item":
            return "item", False, False
        if kind == "switch":
            return "switch", False, False
        if kind == "gather":
            is_noop = bool(s is not None and gather_is_noop(s))
            return "gather", False, is_noop
        if kind == "skill":
            idx = getattr(action, "skill_index", -1)
            skills = getattr(s, "skills", None) or ()
            if isinstance(idx, int) and 0 <= idx < len(skills):
                sk = skills[idx]
                has_counter = getattr(sk, "counter", "") not in ("", "无", None)
                if getattr(sk, "is_attack", False):
                    return "attack", has_counter, False
                if getattr(sk, "is_defense", False):
                    return "defense", has_counter, False
                return "status", has_counter, False
            return "attack", False, False
        return "gather", False, False

    def choose_lead(self, battle) -> int:
        agents = (battle._agent_a, battle._agent_b)
        try:
            return int(self.inner.choose_lead(battle))
        finally:
            battle._agent_a, battle._agent_b = agents

    def choose_action(self, battle) -> Action:
        prev_agents = (battle._agent_a, battle._agent_b)
        t0 = time.perf_counter()
        if self._eval_proxy is not None:
            self._eval_proxy.begin_decision(int(getattr(battle, "turn", 0) or 0))
        try:
            # 眩晕 / 蓄力锁定检查：避免纯规则或未知 agent 在全空合法动作集上异常
            check_skip = battle.action_legality(self.team, _GATHER_ACTION)
            is_forced_skip = (
                check_skip.status == "state_skip" or check_skip.code == "charging_locked"
            )
            action = self.inner.choose_action(battle)
        finally:
            if self._eval_proxy is not None:
                self._eval_proxy.end_decision()
            battle._agent_a, battle._agent_b = prev_agents
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._decision_ms_sum += elapsed_ms
            if elapsed_ms > self._decision_ms_max:
                self._decision_ms_max = elapsed_ms
            self._decision_ms_count += 1

        self.stats["decisions"] += 1
        if is_forced_skip:
            self.stats["forced_skips"] += 1
            self.last_turn_scenario = "gather"
            self.action_trace.append("skip")
            return action

        cat, has_counter, is_noop = self._classify_action(battle, action)
        self.stats[cat] += 1
        if has_counter:
            self.stats["counter_skill"] += 1
        if is_noop:
            self.stats["noop_gather"] += 1
        if cat != "item":
            self.last_turn_scenario = cat

        # 记录简要动作签名供跨运行确定性哈希核验
        if action.kind == "skill":
            self.action_trace.append(f"sk:{action.skill_index}")
        elif action.kind == "switch":
            self.action_trace.append(f"sw:{action.switch_index}")
        elif action.kind == "item":
            self.action_trace.append(f"it:{getattr(action, 'variant', 0)}")
        else:
            self.action_trace.append("ga")
        return action

    def choose_replacement(self, battle) -> int:
        prev_agents = (battle._agent_a, battle._agent_b)
        try:
            idx = int(self.inner.choose_replacement(battle))
        finally:
            battle._agent_a, battle._agent_b = prev_agents
        self.stats["replacements"] += 1
        self.action_trace.append(f"rp:{idx}")
        return idx

    def on_game_end(self, winner: str) -> None:
        hook = getattr(self.inner, "on_game_end", None)
        if callable(hook):
            hook(winner)

    def notify_observed_turn(self, turn: int, opp_scenario: str) -> None:
        hook = getattr(self.inner, "on_turn_observed", None)
        if callable(hook):
            hook(turn, opp_scenario)

    def export_diagnostics(self, *, outcome_score: float | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {k: int(v) for k, v in self.stats.items()}
        out["decision_ms_sum"] = float(self._decision_ms_sum)
        out["decision_ms_max"] = float(self._decision_ms_max)
        out["decision_ms_count"] = int(self._decision_ms_count)

        records = self._eval_proxy.records if self._eval_proxy is not None else []
        if records:
            out["neural_steps"] = len(records)
            out["neural_p_win_sum"] = float(sum(r[1] for r in records))
            out["neural_entropy_sum"] = float(sum(r[2] for r in records))
            out["neural_norm_entropy_sum"] = float(sum(r[3] for r in records))
            out["neural_top1_sum"] = float(sum(r[4] for r in records))
            if outcome_score is not None:
                y = float(outcome_score)
                cal_bins: list[list[float]] = [[0, 0.0, 0.0] for _ in range(5)]
                brier_sum = 0.0
                decisive_steps = 0
                sign_correct = 0.0
                early_steps = 0
                early_correct = 0.0
                late_steps = 0
                late_correct = 0.0
                win_p_sum = 0.0
                win_steps = 0
                loss_p_sum = 0.0
                loss_steps = 0
                for turn, p_win, _ent, _nent, _top1 in records:
                    brier_sum += (p_win - y) ** 2
                    b_idx = min(4, max(0, int(p_win * 5.0)))
                    cal_bins[b_idx][0] += 1
                    cal_bins[b_idx][1] += p_win
                    cal_bins[b_idx][2] += y
                    if y in (0.0, 1.0):
                        decisive_steps += 1
                        if p_win == 0.5:
                            hit = 0.5
                        elif (p_win > 0.5 and y == 1.0) or (p_win < 0.5 and y == 0.0):
                            hit = 1.0
                        else:
                            hit = 0.0
                        sign_correct += hit
                        if turn <= 5:
                            early_steps += 1
                            early_correct += hit
                        else:
                            late_steps += 1
                            late_correct += hit
                        if y == 1.0:
                            win_p_sum += p_win
                            win_steps += 1
                        else:
                            loss_p_sum += p_win
                            loss_steps += 1
                out["neural_brier_sum"] = float(brier_sum)
                out["neural_brier_count"] = len(records)
                out["neural_cal_bins"] = cal_bins
                out["neural_decisive_steps"] = decisive_steps
                out["neural_sign_correct"] = float(sign_correct)
                out["neural_early_steps"] = early_steps
                out["neural_early_correct"] = float(early_correct)
                out["neural_late_steps"] = late_steps
                out["neural_late_correct"] = float(late_correct)
                out["neural_win_p_sum"] = float(win_p_sum)
                out["neural_win_steps"] = win_steps
                out["neural_loss_p_sum"] = float(loss_p_sum)
                out["neural_loss_steps"] = loss_steps
        return out


# ═══════════════════════════════════════════════════════════════════
# 2. 单局与配对对局执行（支持串行与 spawn 多进程）
# ═══════════════════════════════════════════════════════════════════

_WORKER_STATE: dict[str, Any] = {}


def _init_worker(device: str) -> None:
    for key in _BLAS_THREAD_ENV_KEYS:
        os.environ.setdefault(key, "1")
    import torch

    torch.set_num_threads(1)
    _WORKER_STATE["factory"] = SimFactory()
    _WORKER_STATE["model_cache"] = ModelCache(device=device)


def _get_worker_runtime(device: str) -> tuple[SimFactory, ModelCache]:
    if not _WORKER_STATE or _WORKER_STATE.get("device") != device:
        _init_worker(device)
        _WORKER_STATE["device"] = device
    return _WORKER_STATE["factory"], _WORKER_STATE["model_cache"]


def _resolve_game_score(
    battle,
    *,
    max_turns: int,
    adjudicate_cap: bool,
    draw_margin: float,
    timed_out: bool,
) -> tuple[float | None, float | None, str]:
    """返回 (score_a, score_b, reason)。严格纯胜负口径；超时返回 (None, None, 'timeout')。"""
    if timed_out:
        return None, None, "timeout"
    if battle.winner == "A":
        return 1.0, 0.0, "decisive_a"
    if battle.winner == "B":
        return 0.0, 1.0, "decisive_b"
    if adjudicate_cap:
        outcome_a, reason = battle_outcome_a(battle, max_turns, draw_margin=draw_margin)
        score_a = eval_score_for_candidate(outcome_a, True)
        score_b = eval_score_for_candidate(outcome_a, False)
        return score_a, score_b, reason
    reason = "turn_cap_draw" if battle.turn >= max_turns else "stalemate_draw"
    return 0.5, 0.5, reason


def play_single_game(
    spec_a: AgentSpec,
    spec_b: AgentSpec,
    pair: MatchupPair,
    *,
    factory: SimFactory,
    model_cache: ModelCache,
    max_turns: int = DEFAULT_EVAL_MAX_TURNS,
    adjudicate_cap: bool = False,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    timeout_s: float = 180.0,
) -> dict[str, Any]:
    """在确定性种子下执行单局 A vs B，返回两侧结果与纯诊断画像。"""
    import torch

    seed = int(pair.battle_seed)
    random.seed(seed)
    np.random.seed(seed % (2**32 - 1))
    torch.manual_seed(seed)

    battle = build_battle_from_pair(factory, pair)
    inner_a = build_agent(
        spec_a,
        "A",
        battle.player_a,
        factory=factory,
        model_cache=model_cache,
        policy_seed=seed ^ 0x13579B,
        team_name=pair.team_name_a,
        max_turns=max_turns,
        draw_margin=draw_margin,
    )
    inner_b = build_agent(
        spec_b,
        "B",
        battle.player_b,
        factory=factory,
        model_cache=model_cache,
        policy_seed=seed ^ 0x2468AC,
        team_name=pair.team_name_b,
        max_turns=max_turns,
        draw_margin=draw_margin,
    )
    wrap_a = TelemetryAgentWrapper(inner_a, "A", battle.player_a)
    wrap_b = TelemetryAgentWrapper(inner_b, "B", battle.player_b)

    started = time.monotonic()
    timed_out = False
    trace = hashlib.sha256()

    while not battle.is_finished and battle.turn < max_turns:
        battle.execute_turn_headless(wrap_a, wrap_b)
        # 严格因果：回合完全结算后再通知双方各自观测到的对手上一手类别
        wrap_a.notify_observed_turn(battle.turn, wrap_b.last_turn_scenario)
        wrap_b.notify_observed_turn(battle.turn, wrap_a.last_turn_scenario)

        snapshot = [
            battle.turn,
            battle.player_a.active_index,
            battle.player_b.active_index,
            battle.player_a.lives,
            battle.player_b.lives,
            [(s.current_hp, s.energy) for p in (battle.player_a, battle.player_b) for s in p.team],
        ]
        trace.update(json.dumps(snapshot, separators=(",", ":")).encode("utf-8"))
        if time.monotonic() - started > timeout_s:
            timed_out = True
            break

    elapsed = time.monotonic() - started
    score_a, score_b, reason = _resolve_game_score(
        battle,
        max_turns=max_turns,
        adjudicate_cap=adjudicate_cap,
        draw_margin=draw_margin,
        timed_out=timed_out,
    )
    winner_str = battle.winner or ""
    wrap_a.on_game_end(winner_str)
    wrap_b.on_game_end(winner_str)

    trace.update(json.dumps([wrap_a.action_trace, wrap_b.action_trace]).encode("utf-8"))
    return {
        "pair_id": pair.pair_id,
        "suite": pair.suite,
        "roster_seed": pair.roster_seed,
        "battle_seed": pair.battle_seed,
        "lineup_hash": pair.lineup_hash,
        "team_name_a": pair.team_name_a,
        "team_name_b": pair.team_name_b,
        "agent_a": spec_a.name,
        "agent_b": spec_b.name,
        "score_a": score_a,
        "score_b": score_b,
        "timed_out": timed_out,
        "reason": reason,
        "turns": int(battle.turn),
        "seconds": float(elapsed),
        "trajectory_hash": trace.hexdigest(),
        "diag_a": wrap_a.export_diagnostics(outcome_score=score_a),
        "diag_b": wrap_b.export_diagnostics(outcome_score=score_b),
        "action_trace_a": list(wrap_a.action_trace),
        "action_trace_b": list(wrap_b.action_trace),
    }


def _score_to_outcome(score: float | None, timed_out: bool) -> str:
    if timed_out or score is None:
        return "timeout"
    if score == 1.0:
        return "win"
    if score == 0.0:
        return "loss"
    return "draw"


def _make_loss_record(
    cand_name: str,
    opp_name: str,
    side: str,
    game: dict[str, Any],
) -> dict[str, Any]:
    is_a = side == "A"
    return {
        "candidate": cand_name,
        "opponent": opp_name,
        "side": side,
        "pair_id": game["pair_id"],
        "suite": game["suite"],
        "roster_seed": game["roster_seed"],
        "battle_seed": game["battle_seed"],
        "lineup_hash": game["lineup_hash"],
        "team_name_a": game["team_name_a"],
        "team_name_b": game["team_name_b"],
        "turns": game["turns"],
        "reason": game["reason"],
        "trajectory_hash": game["trajectory_hash"],
        "candidate_diag": game["diag_a" if is_a else "diag_b"],
        "opponent_diag": game["diag_b" if is_a else "diag_a"],
        "action_trace_a": game["action_trace_a"],
        "action_trace_b": game["action_trace_b"],
    }


def _play_pair_worker(task: dict[str, Any]) -> dict[str, Any]:
    factory, model_cache = _get_worker_runtime(task["device"])
    spec_p1: AgentSpec = task["spec_p1"]
    spec_p2: AgentSpec = task["spec_p2"]
    pair: MatchupPair = task["pair"]
    collect_losses = bool(task.get("collect_loss_traces", False))

    # Game 1: p1 执 A，p2 执 B
    g1 = play_single_game(
        spec_p1,
        spec_p2,
        pair,
        factory=factory,
        model_cache=model_cache,
        max_turns=task["max_turns"],
        adjudicate_cap=task["adjudicate_cap"],
        draw_margin=task["draw_margin"],
        timeout_s=task["timeout_s"],
    )
    # Game 2: p2 执 A，p1 执 B（复用完全相同的阵容对、道具和单局随机数）
    g2 = play_single_game(
        spec_p2,
        spec_p1,
        pair,
        factory=factory,
        model_cache=model_cache,
        max_turns=task["max_turns"],
        adjudicate_cap=task["adjudicate_cap"],
        draw_margin=task["draw_margin"],
        timeout_s=task["timeout_s"],
    )

    # 整理成双向视角行：p1 vs p2 与 p2 vs p1
    rows_p1 = [
        {
            "pair_id": pair.pair_id,
            "side": "A",
            "suite": pair.suite,
            "roster_seed": pair.roster_seed,
            "battle_seed": pair.battle_seed,
            "lineup_hash": pair.lineup_hash,
            "score": g1["score_a"],
            "timed_out": g1["timed_out"],
            "reason": g1["reason"],
            "turns": g1["turns"],
            "seconds": g1["seconds"],
            "trajectory_hash": g1["trajectory_hash"],
        },
        {
            "pair_id": pair.pair_id,
            "side": "B",
            "suite": pair.suite,
            "roster_seed": pair.roster_seed,
            "battle_seed": pair.battle_seed,
            "lineup_hash": pair.lineup_hash,
            "score": g2["score_b"],
            "timed_out": g2["timed_out"],
            "reason": g2["reason"],
            "turns": g2["turns"],
            "seconds": g2["seconds"],
            "trajectory_hash": g2["trajectory_hash"],
        },
    ]
    rows_p2 = [
        {
            "pair_id": pair.pair_id,
            "side": "B",
            "suite": pair.suite,
            "roster_seed": pair.roster_seed,
            "battle_seed": pair.battle_seed,
            "lineup_hash": pair.lineup_hash,
            "score": g1["score_b"],
            "timed_out": g1["timed_out"],
            "reason": g1["reason"],
            "turns": g1["turns"],
            "seconds": g1["seconds"],
            "trajectory_hash": g1["trajectory_hash"],
        },
        {
            "pair_id": pair.pair_id,
            "side": "A",
            "suite": pair.suite,
            "roster_seed": pair.roster_seed,
            "battle_seed": pair.battle_seed,
            "lineup_hash": pair.lineup_hash,
            "score": g2["score_a"],
            "timed_out": g2["timed_out"],
            "reason": g2["reason"],
            "turns": g2["turns"],
            "seconds": g2["seconds"],
            "trajectory_hash": g2["trajectory_hash"],
        },
    ]
    diag_p1 = [
        {**g1["diag_a"], "outcome": _score_to_outcome(g1["score_a"], g1["timed_out"])},
        {**g2["diag_b"], "outcome": _score_to_outcome(g2["score_b"], g2["timed_out"])},
    ]
    diag_p2 = [
        {**g1["diag_b"], "outcome": _score_to_outcome(g1["score_b"], g1["timed_out"])},
        {**g2["diag_a"], "outcome": _score_to_outcome(g2["score_a"], g2["timed_out"])},
    ]

    losses_p1: list[dict[str, Any]] = []
    losses_p2: list[dict[str, Any]] = []
    if collect_losses:
        if not g1["timed_out"] and g1["score_a"] == 0.0:
            losses_p1.append(_make_loss_record(spec_p1.name, spec_p2.name, "A", g1))
        if not g2["timed_out"] and g2["score_b"] == 0.0:
            losses_p1.append(_make_loss_record(spec_p1.name, spec_p2.name, "B", g2))
        if not g1["timed_out"] and g1["score_b"] == 0.0:
            losses_p2.append(_make_loss_record(spec_p2.name, spec_p1.name, "B", g1))
        if not g2["timed_out"] and g2["score_a"] == 0.0:
            losses_p2.append(_make_loss_record(spec_p2.name, spec_p1.name, "A", g2))

    both_valid = (
        not g1["timed_out"]
        and not g2["timed_out"]
        and g1["score_a"] is not None
        and g2["score_a"] is not None
    )
    engine_side_pair = [
        {
            "pair_id": pair.pair_id,
            "side": "A",
            "suite": pair.suite,
            "score": (float(g1["score_a"]) + float(g2["score_a"])) / 2.0 if both_valid else None,
            "timed_out": not both_valid,
        },
        {
            "pair_id": pair.pair_id,
            "side": "B",
            "suite": pair.suite,
            "score": (float(g1["score_b"]) + float(g2["score_b"])) / 2.0 if both_valid else None,
            "timed_out": not both_valid,
        },
    ]

    return {
        "p1_name": spec_p1.name,
        "p2_name": spec_p2.name,
        "pair_id": pair.pair_id,
        "rows_p1": rows_p1,
        "rows_p2": rows_p2,
        "diag_p1": diag_p1,
        "diag_p2": diag_p2,
        "losses_p1": losses_p1,
        "losses_p2": losses_p2,
        "engine_side_pair": engine_side_pair,
    }


def _git_head() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def _file_sha256(path: str | Path) -> str:
    p = Path(path)
    if not p.exists():
        return ""
    h = hashlib.sha256()
    with p.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _estimate_spec_cost(spec: AgentSpec) -> float:
    """估算单个 AgentSpec 的单步计算代价，用于 LPT（慢任务优先）调度。"""
    if spec.kind == "az_mcts" or str(spec.budget_tier).startswith("mcts-"):
        return 100.0 + float(spec.params.get("sims", 32))
    if spec.budget_tier == "1-ply" or spec.kind in (
        "rule_v2_plan",
        "rule_v3_tactic",
        "style_turtle_counter",
        "team_expert",
    ):
        return 10.0
    if spec.kind in ("spire", "az") or spec.budget_tier == "0-sim-neural":
        return 3.0
    return 1.0


# ═══════════════════════════════════════════════════════════════════
# 3. 高层 Benchmark 编排（Gauntlet 与 Round-Robin）
# ═══════════════════════════════════════════════════════════════════

def run_benchmark(
    *,
    candidates: list[AgentSpec],
    opponents: list[AgentSpec],
    pairs: list[MatchupPair],
    suite_manifest: dict[str, Any],
    mode: str = "gauntlet",
    include_pool_matrix: bool = False,
    include_cand_h2h: bool = False,
    pool_matrix_data: dict[str, Any] | None = None,
    baseline_name: str | None = None,
    workers: int = 1,
    device: str = "cpu",
    max_turns: int = DEFAULT_EVAL_MAX_TURNS,
    adjudicate_cap: bool = False,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    timeout_s: float = 180.0,
    dump_losses: int = 0,
    cache_path: str | Path | None = None,
    progress: bool = True,
) -> dict[str, Any]:
    """执行完整 V1 PVP Benchmark 并返回结构化结果字典。

    模式说明：
      - `gauntlet`: 每个 candidate 对每个 opponent 跑完整配对套件；
        若 `include_pool_matrix=True` 或传入校验通过的 `pool_matrix_data`，
        额外计算完整的 Nash Average / Max Exploitability / Elo。
      - `round_robin`: 所有参评选手（candidates ∪ opponents，按名去重）两两全循环，
        直接产出完整对称胜率矩阵、Nash Equilibrium、Nash Average 与 Elo。
    """
    if mode not in ("gauntlet", "round_robin"):
        raise ValueError(f"Unsupported mode '{mode}'; expected 'gauntlet' or 'round_robin'")
    if not pairs:
        raise ValueError("Matchup pairs list is empty")
    if workers < 1:
        raise ValueError("workers must be >= 1")

    # 校验唯一名称，避免静默覆盖
    all_specs_by_name: dict[str, AgentSpec] = {}
    ordered_names: list[str] = []
    for sp in list(candidates) + list(opponents):
        if sp.name in all_specs_by_name:
            if all_specs_by_name[sp.name] != sp:
                raise ValueError(
                    f"Duplicate participant name '{sp.name}' with different specs; "
                    "assign explicit alias via 'alias=spec'"
                )
        else:
            all_specs_by_name[sp.name] = sp
            ordered_names.append(sp.name)

    if not ordered_names:
        raise ValueError("At least one participant is required")
    if mode == "gauntlet" and (not candidates or not opponents):
        raise ValueError("gauntlet mode requires both candidates and opponents")
    if baseline_name is not None and baseline_name not in {c.name for c in candidates}:
        raise ValueError(f"baseline '{baseline_name}' must be one of the candidates")

    # 校验外部复用的池内矩阵（严防跨套件/跨裁决口径混算）
    cached_matrix_scores: dict[tuple[str, str], float] = {}
    if pool_matrix_data is not None:
        pm_suite = pool_matrix_data.get("suite_fingerprint_sha256")
        if pm_suite != suite_manifest["suite_fingerprint_sha256"]:
            raise ValueError(
                "pool_matrix suite_fingerprint_sha256 does not match current benchmark suite"
            )
        if bool(pool_matrix_data.get("adjudicate_cap", False)) != bool(adjudicate_cap):
            raise ValueError("pool_matrix adjudicate_cap does not match current run")
        if int(pool_matrix_data.get("max_turns", -1)) != int(max_turns):
            raise ValueError("pool_matrix max_turns does not match current run")
        pm_names = list(pool_matrix_data.get("names", []))
        pm_mat = pool_matrix_data.get("matrix", [])
        for i, ni in enumerate(pm_names):
            for j, nj in enumerate(pm_names):
                cached_matrix_scores[(ni, nj)] = float(pm_mat[i][j])

    # 规划去重后的无序对决清单 `matchup_edges`: list[(name1, name2)]
    matchup_edges: list[tuple[str, str]] = []
    edge_seen: set[tuple[str, str]] = set()

    def _add_edge(n1: str, n2: str) -> None:
        key = (n1, n2) if n1 <= n2 else (n2, n1)
        if key not in edge_seen:
            edge_seen.add(key)
            matchup_edges.append((n1, n2))

    if mode == "round_robin":
        for i in range(len(ordered_names)):
            for j in range(i + 1, len(ordered_names)):
                n1, n2 = ordered_names[i], ordered_names[j]
                if (n1, n2) in cached_matrix_scores:
                    continue
                _add_edge(n1, n2)
    else:
        for cand in candidates:
            for opp in opponents:
                if cand.name == opp.name:
                    continue
                _add_edge(cand.name, opp.name)
        if include_pool_matrix:
            opp_names_unique = list(dict.fromkeys(o.name for o in opponents))
            for i in range(len(opp_names_unique)):
                for j in range(i + 1, len(opp_names_unique)):
                    n1, n2 = opp_names_unique[i], opp_names_unique[j]
                    if (n1, n2) in cached_matrix_scores:
                        continue
                    _add_edge(n1, n2)
        if include_cand_h2h:
            cand_names_unique = list(dict.fromkeys(c.name for c in candidates))
            for i in range(len(cand_names_unique)):
                for j in range(i + 1, len(cand_names_unique)):
                    n1, n2 = cand_names_unique[i], cand_names_unique[j]
                    if (n1, n2) in cached_matrix_scores:
                        continue
                    _add_edge(n1, n2)

    dump_losses_n = max(0, int(dump_losses))
    engine_sha = _file_sha256("backend/sim/battle.py")
    pair_by_id = {pair.pair_id: pair for pair in pairs}

    started = time.monotonic()
    # 存储双向视角结果：directed_rows[(a, b)] = list[row]
    directed_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
    diag_by_agent: dict[str, list[dict[str, Any]]] = {nm: [] for nm in ordered_names}
    losses_by_agent: dict[str, list[dict[str, Any]]] = {nm: [] for nm in ordered_names}
    engine_side_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}

    cache: BenchmarkCache | None = BenchmarkCache(cache_path) if cache_path is not None else None
    cache_rules_key = (
        rules_fingerprint(
            benchmark_version=BENCHMARK_VERSION,
            max_turns=int(max_turns),
            adjudicate_cap=bool(adjudicate_cap),
            draw_margin=float(draw_margin),
            engine_sha256=engine_sha,
        )
        if cache is not None
        else ""
    )
    spec_fps = (
        {nm: agent_spec_fingerprint(sp) for nm, sp in all_specs_by_name.items()}
        if cache is not None
        else {}
    )
    cache_hits_pairs = 0

    def _consume(res: dict[str, Any], *, from_cache: bool = False) -> None:
        n1, n2 = res["p1_name"], res["p2_name"]
        directed_rows.setdefault((n1, n2), []).extend(res["rows_p1"])
        directed_rows.setdefault((n2, n1), []).extend(res["rows_p2"])
        diag_by_agent[n1].extend(res["diag_p1"])
        diag_by_agent[n2].extend(res["diag_p2"])
        if res.get("losses_p1"):
            losses_by_agent[n1].extend(res["losses_p1"])
        if res.get("losses_p2"):
            losses_by_agent[n2].extend(res["losses_p2"])
        if res.get("engine_side_pair"):
            engine_side_groups.setdefault((n1, n2), []).extend(res["engine_side_pair"])
        if not from_cache and cache is not None:
            cache.put_pair(
                rules_key=cache_rules_key,
                fp_p1=spec_fps[n1],
                fp_p2=spec_fps[n2],
                pair=pair_by_id[int(res["pair_id"])],
                result=res,
                has_loss_traces=dump_losses_n > 0,
            )

    try:
        tasks: list[dict[str, Any]] = []
        for n1, n2 in matchup_edges:
            sp1, sp2 = all_specs_by_name[n1], all_specs_by_name[n2]
            for pair in pairs:
                if cache is not None:
                    cached = cache.get_pair(
                        rules_key=cache_rules_key,
                        fp_p1=spec_fps[n1],
                        fp_p2=spec_fps[n2],
                        pair=pair,
                        p1_name=n1,
                        p2_name=n2,
                        require_loss_traces=dump_losses_n > 0,
                    )
                    if cached is not None:
                        _consume(cached, from_cache=True)
                        cache_hits_pairs += 1
                        continue
                tasks.append(
                    {
                        "spec_p1": sp1,
                        "spec_p2": sp2,
                        "pair": pair,
                        "device": device,
                        "max_turns": int(max_turns),
                        "adjudicate_cap": bool(adjudicate_cap),
                        "draw_margin": float(draw_margin),
                        "timeout_s": float(timeout_s),
                        "collect_loss_traces": dump_losses_n > 0,
                    }
                )

        total_tasks = len(tasks)
        if progress and cache_hits_pairs > 0:
            print(
                json.dumps(
                    {
                        "phase": "cache",
                        "cache_hits_pairs": cache_hits_pairs,
                        "pending_pairs": total_tasks,
                        "seconds": round(time.monotonic() - started, 2),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

        if total_tasks > 0:
            if workers == 1:
                for idx, task in enumerate(tasks, 1):
                    _consume(_play_pair_worker(task))
                    if progress and (idx % max(1, min(16, total_tasks)) == 0 or idx == total_tasks):
                        print(
                            json.dumps(
                                {
                                    "phase": "benchmark",
                                    "completed_pairs": idx,
                                    "total_pairs": total_tasks,
                                    "cached_pairs": cache_hits_pairs,
                                    "games": idx * 2,
                                    "seconds": round(time.monotonic() - started, 2),
                                },
                                ensure_ascii=False,
                            ),
                            flush=True,
                        )
            else:
                # LPT（最长耗时优先）排序：慢对位（MCTS / 1-ply）先派发，0-sim 填补尾部，减少 straggler 尾延迟
                scheduled_tasks = sorted(
                    tasks,
                    key=lambda t: -(_estimate_spec_cost(t["spec_p1"]) + _estimate_spec_cost(t["spec_p2"])),
                )
                ctx = mp.get_context("spawn")
                with ctx.Pool(processes=workers, initializer=_init_worker, initargs=(device,)) as pool:
                    it = pool.imap_unordered(_play_pair_worker, scheduled_tasks, chunksize=1)
                    waves = (total_tasks + workers - 1) // workers
                    deadline = time.monotonic() + 60.0 + waves * 2.0 * float(timeout_s)
                    for idx in range(1, total_tasks + 1):
                        res = it.next(timeout=max(0.1, deadline - time.monotonic()))
                        _consume(res)
                        if progress and (idx % max(1, min(16, total_tasks)) == 0 or idx == total_tasks):
                            print(
                                json.dumps(
                                    {
                                        "phase": "benchmark",
                                        "completed_pairs": idx,
                                        "total_pairs": total_tasks,
                                        "cached_pairs": cache_hits_pairs,
                                        "games": idx * 2,
                                        "seconds": round(time.monotonic() - started, 2),
                                    },
                                    ensure_ascii=False,
                                ),
                                flush=True,
                            )
    finally:
        if cache is not None:
            cache.close()

    elapsed_total = time.monotonic() - started

    # ── 汇总所有已跑对局的配对统计 ──
    pair_summaries: dict[str, dict[str, Any]] = {}
    for (n1, n2), rows in sorted(directed_rows.items()):
        base_rows = None
        if baseline_name is not None and n1 != baseline_name and (baseline_name, n2) in directed_rows:
            base_rows = directed_rows[(baseline_name, n2)]
        pair_summaries.setdefault(n1, {})[n2] = summarize_matchup_rows(
            rows, baseline_rows=base_rows
        )

    # ── 候选榜单汇总（纯胜负口径）──
    eval_target_names = ordered_names if mode == "round_robin" else [c.name for c in candidates]
    opp_pool_names = [o.name for o in opponents]

    candidate_reports: dict[str, Any] = {}
    for cname in eval_target_names:
        target_opps = (
            [nm for nm in ordered_names if nm != cname]
            if mode == "round_robin"
            else [nm for nm in opp_pool_names if nm != cname]
        )
        per_opp: dict[str, Any] = {}
        valid_scores: list[tuple[str, float]] = []
        suite_pooled: dict[str, list[float]] = {}
        delta_vals: list[float] = []

        for oname in target_opps:
            summ = pair_summaries.get(cname, {}).get(oname)
            if summ is None:
                continue
            per_opp[oname] = summ
            if summ["score"] is not None:
                valid_scores.append((oname, float(summ["score"])))
            if summ.get("delta") is not None:
                delta_vals.append(float(summ["delta"]))
            for sname, sinfo in summ.get("by_suite", {}).items():
                if sinfo["score"] is not None:
                    suite_pooled.setdefault(sname, []).append(float(sinfo["score"]))

        mean_score = (
            float(np.mean([sc for _, sc in valid_scores])) if valid_scores else None
        )
        if valid_scores:
            worst_opp, worst_sc = min(valid_scores, key=lambda kv: (kv[1], kv[0]))
        else:
            worst_opp, worst_sc = None, None

        cand_opp_rows = {
            oname: directed_rows[(cname, oname)]
            for oname in target_opps
            if (cname, oname) in directed_rows
        }
        base_opp_rows = None
        if baseline_name is not None and cname != baseline_name:
            base_opp_rows = {
                oname: directed_rows[(baseline_name, oname)]
                for oname in target_opps
                if (baseline_name, oname) in directed_rows
            }
        agg_ci = summarize_aggregate_bootstrap_ci(
            cand_opp_rows, baseline_per_opp_rows=base_opp_rows
        )
        cand_side_bias = summarize_side_bias(list(cand_opp_rows.values()))

        per_suite_mean = {
            sname: float(np.mean(vals)) for sname, vals in sorted(suite_pooled.items())
        }
        candidate_reports[cname] = {
            "spec": all_specs_by_name[cname].to_manifest_dict(),
            "mean_score": mean_score,
            "mean_score_ci95": agg_ci["ci95"],
            "worst_case_score": worst_sc,
            "worst_opponent": worst_opp,
            "mean_delta_vs_baseline": (
                float(np.mean(delta_vals)) if delta_vals else None
            ),
            "mean_delta_ci95": agg_ci["delta_ci95"],
            "side_bias": cand_side_bias,
            "per_suite_mean": per_suite_mean,
            "per_opponent": per_opp,
            "diagnostics": aggregate_diagnostics(diag_by_agent.get(cname, [])),
        }

    # ── 构造胜率矩阵并求 Nash Average & Elo ──
    def _lookup_score(ni: str, nj: str) -> float:
        if ni == nj:
            return 0.5
        summ = pair_summaries.get(ni, {}).get(nj)
        if summ is not None and summ["score"] is not None:
            return float(summ["score"])
        if (ni, nj) in cached_matrix_scores:
            return float(cached_matrix_scores[(ni, nj)])
        return float("nan")

    def _build_matrix(names_list: list[str]) -> np.ndarray:
        m = np.full((len(names_list), len(names_list)), np.nan, dtype=np.float64)
        for i, ni in enumerate(names_list):
            for j, nj in enumerate(names_list):
                m[i, j] = _lookup_score(ni, nj)
        return m

    nash_report: dict[str, Any] | None = None
    elo_ratings: dict[str, float] | None = None
    pool_matrix_export: dict[str, Any] | None = None

    if mode == "round_robin":
        matrix_names = list(ordered_names)
        mat = _build_matrix(matrix_names)
        if len(matrix_names) >= 2 and np.isfinite(mat).all():
            nash_report = solve_symmetric_nash(matrix_names, mat)
            elo_ratings = compute_elo_ratings(
                matrix_names, mat, games_per_pair=float(len(pairs) * 2)
            )
            for nm in eval_target_names:
                if nm in candidate_reports:
                    candidate_reports[nm]["nash_score"] = nash_report["nash_scores"][nm]
                    candidate_reports[nm]["nash_weight"] = nash_report["nash_weights"][nm]
                    candidate_reports[nm]["max_exploitability"] = nash_report["max_exploitability"][nm]
                    candidate_reports[nm]["elo"] = elo_ratings[nm]
            pool_matrix_export = {
                "benchmark_version": BENCHMARK_VERSION,
                "suite_fingerprint_sha256": suite_manifest["suite_fingerprint_sha256"],
                "adjudicate_cap": bool(adjudicate_cap),
                "max_turns": int(max_turns),
                "names": matrix_names,
                "matrix": nash_report["matrix"],
            }
    else:
        # Gauntlet 模式：先对固定对手池求锚定 Nash 均衡，再逐候选在 (池 ∪ {候选}) 上独立评分
        # （保证候选 A 的分数完全不随同批次是否加入候选 B 而漂移）
        pool_unique = list(dict.fromkeys(opp_pool_names))
        pool_mat = _build_matrix(pool_unique)
        if len(pool_unique) >= 2 and np.isfinite(pool_mat).all():
            nash_report = solve_symmetric_nash(pool_unique, pool_mat)
            elo_ratings = compute_elo_ratings(
                pool_unique, pool_mat, games_per_pair=float(len(pairs) * 2)
            )
            pool_matrix_export = {
                "benchmark_version": BENCHMARK_VERSION,
                "suite_fingerprint_sha256": suite_manifest["suite_fingerprint_sha256"],
                "adjudicate_cap": bool(adjudicate_cap),
                "max_turns": int(max_turns),
                "names": pool_unique,
                "matrix": nash_report["matrix"],
            }
            pool_weights = nash_report["nash_weights"]
            for cname in eval_target_names:
                sub_names = list(pool_unique)
                if cname not in sub_names:
                    sub_names.append(cname)
                sub_mat = _build_matrix(sub_names)
                if not np.isfinite(sub_mat).all():
                    continue
                # 1) 对冻结池纳什均衡的期望胜率（跨运行严格可比）
                p_nash_score = sum(
                    pool_weights[oname] * _lookup_score(cname, oname)
                    for oname in pool_unique
                )
                # 2) 候选加入生态后的 (池 ∪ {候选}) 均衡分与 Elo
                sub_nash = solve_symmetric_nash(sub_names, sub_mat)
                sub_elo = compute_elo_ratings(
                    sub_names, sub_mat, games_per_pair=float(len(pairs) * 2)
                )
                pool_cand_rows = {
                    oname: directed_rows[(cname, oname)]
                    for oname in pool_unique
                    if (cname, oname) in directed_rows
                }
                pool_nash_ci = summarize_aggregate_bootstrap_ci(
                    pool_cand_rows, weights=pool_weights
                )
                candidate_reports[cname]["pool_nash_score"] = float(p_nash_score)
                candidate_reports[cname]["pool_nash_score_ci95"] = pool_nash_ci["ci95"]
                candidate_reports[cname]["nash_score"] = sub_nash["nash_scores"][cname]
                candidate_reports[cname]["nash_weight"] = sub_nash["nash_weights"][cname]
                candidate_reports[cname]["max_exploitability"] = sub_nash["max_exploitability"][cname]
                candidate_reports[cname]["elo"] = sub_elo[cname]

    # ── 最终排序（严格纯胜负口径：绝不参考风格诊断）──
    # Gauntlet 有池矩阵时以 pool_nash_score 为锚定主分；Round-Robin 以 nash_score 为主分；否则按池均分
    has_pool_nash = any(rep.get("pool_nash_score") is not None for rep in candidate_reports.values())
    has_nash = any(rep.get("nash_score") is not None for rep in candidate_reports.values())
    if mode == "gauntlet" and has_pool_nash:
        primary_metric = "pool_nash_score"
    elif has_nash:
        primary_metric = "nash_score"
    else:
        primary_metric = "mean_score"

    def _rank_key(nm: str) -> tuple[float, float, float, str]:
        rep = candidate_reports[nm]
        primary = rep.get(primary_metric)
        if primary is None:
            primary = rep.get("mean_score")
        secondary = rep.get("mean_score")
        tertiary = rep.get("worst_case_score")
        return (
            -float(primary if primary is not None else -1.0),
            -float(secondary if secondary is not None else -1.0),
            -float(tertiary if tertiary is not None else -1.0),
            nm,
        )

    ranking = sorted(eval_target_names, key=_rank_key)

    manifest = {
        "benchmark_version": BENCHMARK_VERSION,
        "scoring_policy": (
            "outcome_only: ranking uses strictly match outcomes (win=1.0, draw=0.5, loss=0.0; "
            "timeouts excluded from paired score). Action style diagnostics carry 0.0 scoring weight."
        ),
        "mode": mode,
        "include_pool_matrix": bool(include_pool_matrix),
        "include_cand_h2h": bool(include_cand_h2h),
        "adjudicate_cap": bool(adjudicate_cap),
        "draw_margin": float(draw_margin),
        "max_turns": int(max_turns),
        "timeout_s": float(timeout_s),
        "workers": int(workers),
        "device": device,
        "baseline": baseline_name,
        "pythonhashseed": os.environ.get("PYTHONHASHSEED", ""),
        "git_head": _git_head(),
        "engine_sha256": engine_sha,
        "runner_sha256": _file_sha256(__file__),
        "suite": suite_manifest,
        "participants": {
            nm: all_specs_by_name[nm].to_manifest_dict() for nm in ordered_names
        },
        "elapsed_seconds": float(elapsed_total),
        "executed_pairs": total_tasks,
        "executed_games": total_tasks * 2,
        "cache_hits_pairs": cache_hits_pairs,
        "cache_hits_games": cache_hits_pairs * 2,
        "cache_path": str(cache.db_path) if cache is not None else None,
        "dump_losses": dump_losses_n,
    }

    cand_h2h_report: dict[str, Any] | None = None
    if mode == "gauntlet" and include_cand_h2h:
        cand_unique = list(dict.fromkeys(c.name for c in candidates))
        if len(cand_unique) >= 2:
            h2h_mat = _build_matrix(cand_unique)
            h2h_per_pair: dict[str, dict[str, Any]] = {}
            for c1 in cand_unique:
                for c2 in cand_unique:
                    if c1 == c2:
                        continue
                    summ = pair_summaries.get(c1, {}).get(c2)
                    if summ is not None:
                        h2h_per_pair.setdefault(c1, {})[c2] = summ
            h2h_nash = None
            h2h_elo = None
            if np.isfinite(h2h_mat).all():
                h2h_nash = solve_symmetric_nash(cand_unique, h2h_mat)
                h2h_elo = compute_elo_ratings(
                    cand_unique, h2h_mat, games_per_pair=float(len(pairs) * 2)
                )
            cand_h2h_report = {
                "names": cand_unique,
                "matrix": h2h_nash["matrix"] if h2h_nash is not None else None,
                "nash": h2h_nash,
                "elo": h2h_elo,
                "per_pair": h2h_per_pair,
            }

    global_side_bias = summarize_side_bias(list(engine_side_groups.values()))
    typical_losses: dict[str, list[dict[str, Any]]] = {}
    if dump_losses_n > 0:
        for cname in ranking:
            opp_wr = {
                oname: float(info["score"])
                for oname, info in candidate_reports[cname].get("per_opponent", {}).items()
                if info.get("score") is not None
            }
            picked = select_typical_losses(
                losses_by_agent.get(cname, []),
                limit=dump_losses_n,
                opp_winrate_by_name=opp_wr,
            )
            if picked:
                typical_losses[cname] = picked

    return {
        "manifest": manifest,
        "ranking": ranking,
        "primary_metric": primary_metric,
        "candidates": candidate_reports,
        "cand_h2h": cand_h2h_report,
        "side_bias": global_side_bias,
        "nash": nash_report,
        "elo": elo_ratings,
        "pool_matrix_export": pool_matrix_export,
        "typical_losses": typical_losses,
    }


__all__ = [
    "BENCHMARK_VERSION",
    "TelemetryAgentWrapper",
    "play_single_game",
    "run_benchmark",
]
