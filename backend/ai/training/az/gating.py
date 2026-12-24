"""backend/ai/training/az/gating.py — 配对门控评估与候选回滚逻辑。"""

from __future__ import annotations

import copy
import multiprocessing as mp
import os
import queue
import random
import time

import numpy as np
import torch

from backend.ai.models.az.model import ModularBattleNet
from backend.ai.search.evaluator import (
    BatchedModelInferenceServer,
    SyncPickleQueue,
    TorchEvaluator,
)
from backend.ai.search.mcts import NetworkPolicyAgent
from backend.ai.shared.eval_stats import PairedEvaluation, evaluation_return
from backend.ai.shared.outcome import (
    DEFAULT_DRAW_MARGIN,
    DEFAULT_EVAL_MAX_TURNS,
    battle_outcome_a,
    eval_score_for_candidate,
)
from backend.ai.training.az.selfplay import (
    DEFAULT_LEAF_VALUE_SCALE,
    DEFAULT_MCTS_LEAF_BATCH_SIZE,
    MCTSAgent,
    _random_teams,
    _timestamp_print,
)
from backend.ai.training.az.selfplay_worker import run_evaluate_worker
from backend.sim.factory import SimFactory
from backend.sim.player import Item

# ── 门控评估的可复现口径 ──
_EVAL_ROSTER_SEED = int(os.environ.get("ROCO_EVAL_ROSTER_SEED", "20260920"))
_EVAL_GAME_SEED = int(os.environ.get("ROCO_EVAL_GAME_SEED", "20260921"))

EvalMatchup = tuple[list[dict], list[dict], Item, Item]


def _random_eval_matchup(
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    rng: random.Random | None = None,
) -> EvalMatchup:
    team_a, team_b, item_a, item_b = _random_teams(factory, sprite_skills, rng=rng)
    return team_a, team_b, item_a, item_b


def _paired_eval_tasks(
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    n_games: int,
    rng: random.Random | None = None,
) -> list[tuple[int, EvalMatchup]]:
    """生成门控任务；相邻两局复用阵容和道具，仅交换候选模型所在侧。"""
    tasks: list[tuple[int, EvalMatchup]] = []
    for pair_start in range(0, n_games, 2):
        matchup = _random_eval_matchup(factory, sprite_skills, rng=rng)
        tasks.append((pair_start, matchup))
        if pair_start + 1 < n_games:
            tasks.append((pair_start + 1, matchup))
    return tasks


def _eval_roster_rng(seed: int | None = None) -> random.Random:
    """门控阵容套件：由固定基准种子生成 —— 每次评估都是同一批阵容。"""
    return random.Random(_EVAL_ROSTER_SEED if seed is None else seed)


def _seed_eval_game(game_index: int, seed: int | None = None) -> None:
    """单局门控随机数种子由局号决定，与 worker 领取顺序无关。"""
    game_seed = (_EVAL_GAME_SEED if seed is None else seed) + int(game_index)
    random.seed(game_seed)
    np.random.seed(game_seed % (2**32 - 1))
    torch.manual_seed(game_seed)


def _build_eval_battle(factory: SimFactory, matchup: EvalMatchup):
    team_a, team_b, item_a, item_b = matchup
    p1 = factory.build_player(
        "A", copy.deepcopy(team_a), item=copy.deepcopy(item_a),
    )
    p2 = factory.build_player(
        "B", copy.deepcopy(team_b), item=copy.deepcopy(item_b),
    )
    return factory.build_battle(p1, p2)


def _restore_rejected_candidate(
    model: torch.nn.Module,
    best_model: torch.nn.Module,
    optimizer: torch.optim.Optimizer,
    optimizer_state: dict,
    *,
    scheduled_lr: float,
) -> None:
    """回滚失败候选的权重和优化器动量，同时保留全局学习率进度。"""
    model.load_state_dict(best_model.state_dict())
    optimizer.load_state_dict(optimizer_state)
    for param_group in optimizer.param_groups:
        param_group["lr"] = scheduled_lr


def _gate_decision(wins: float, completed: int, total: int, gate: float) -> bool | None:
    if completed <= 0 or total <= 0 or completed > total:
        return None
    remaining = total - completed
    if (wins + remaining) / total < gate:
        return False
    if wins / total >= gate:
        return True
    return None


class _PairedGateTracker:
    """只用完整配对的结果做门控，支持并行对局乱序返回。"""

    def __init__(self, total_games: int, gate: float | None):
        self.total_games = total_games
        self.gate = gate
        self.wins = 0.0
        self.completed_games = 0
        self._pending: dict[int, dict[int, float]] = {}

    @property
    def score(self) -> float:
        if self.completed_games <= 0:
            return 0.0
        return self.wins / self.completed_games

    def add(self, game_index: int, score: float) -> bool | None:
        if not 0 <= game_index < self.total_games:
            raise ValueError(f"game_index 越界: {game_index}/{self.total_games}")
        pair_start = game_index - (game_index % 2)
        pair = self._pending.setdefault(pair_start, {})
        if game_index in pair:
            raise ValueError(f"重复的门控结果: game_index={game_index}")
        pair[game_index] = float(score)

        expected = min(2, self.total_games - pair_start)
        if len(pair) < expected:
            return None

        self.wins += sum(pair.values())
        self.completed_games += expected
        del self._pending[pair_start]
        if self.gate is None:
            return None
        return _gate_decision(
            self.wins,
            self.completed_games,
            self.total_games,
            self.gate,
        )


def evaluate(
    candidate: ModularBattleNet,
    best: ModularBattleNet,
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    n_games: int,
    num_simulations: int,
    device: str,
    max_turns: int = DEFAULT_EVAL_MAX_TURNS,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    verbose: bool = True,
    leaf_batch_size: int = DEFAULT_MCTS_LEAF_BATCH_SIZE,
    early_stop_gate: float | None = None,
    candidate_leaf_weight: float = 0.0,
    best_leaf_weight: float = 0.0,
    candidate_sims: int | None = None,
    best_sims: int | None = None,
    roster_seed: int | None = None,
    game_seed: int | None = None,
    game_timeout_s: float = 900.0,
    return_details: bool = False,
) -> float | dict:
    """Paired, noiseless comparison. Detailed results retain actual counts."""
    results = PairedEvaluation(n_games)
    gate_tracker = _PairedGateTracker(n_games, early_stop_gate)
    candidate.eval()
    best.eval()
    eval_candidate = TorchEvaluator(candidate, device)
    eval_best = TorchEvaluator(best, device)
    stopped_early = False
    had_timeout = False
    for g, matchup in _paired_eval_tasks(factory, sprite_skills, n_games,
                                         rng=_eval_roster_rng(roster_seed)):
        _seed_eval_game(g, game_seed)
        stats = {}
        score = _play_one_eval_game(
            factory, sprite_skills, eval_candidate, eval_best, g,
            num_simulations, max_turns, draw_margin=draw_margin,
            game_timeout_s=game_timeout_s, leaf_batch_size=leaf_batch_size,
            matchup=matchup, candidate_leaf_weight=candidate_leaf_weight,
            best_leaf_weight=best_leaf_weight, candidate_sims=candidate_sims,
            best_sims=best_sims, stats_out=stats,
        )
        results.add(g, score, **stats)
        had_timeout |= score is None
        decision = gate_tracker.add(g, score) if score is not None else None
        if not had_timeout and early_stop_gate is not None and decision is not None:
            stopped_early = True
            break
        if verbose and (g + 1) % 10 == 0:
            _timestamp_print(f"    评估 {g + 1}/{n_games} 局")
    result = results.summary(
        stopped_early=stopped_early,
        roster_seed=_EVAL_ROSTER_SEED if roster_seed is None else roster_seed,
        game_seed=_EVAL_GAME_SEED if game_seed is None else game_seed,
        candidate_leaf_weight=candidate_leaf_weight, best_leaf_weight=best_leaf_weight,
        candidate_sims=candidate_sims or num_simulations,
        best_sims=best_sims or num_simulations,
        max_turns=max_turns, draw_margin=draw_margin,
        game_timeout_s=game_timeout_s,
    )
    return evaluation_return(result, return_details)


def _play_one_eval_game(
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    candidate_evaluator,
    best_evaluator,
    game_index: int,
    num_simulations: int,
    max_turns: int,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    game_timeout_s: float = 450.0,
    leaf_batch_size: int = DEFAULT_MCTS_LEAF_BATCH_SIZE,
    matchup: EvalMatchup | None = None,
    candidate_leaf_weight: float = 0.0,
    best_leaf_weight: float = 0.0,
    leaf_value_scale: float = DEFAULT_LEAF_VALUE_SCALE,
    candidate_sims: int | None = None,
    best_sims: int | None = None,
    stats_out: dict | None = None,
) -> float | None:
    """单局 candidate vs best，返回 candidate 得分：胜=1，平=0.5，负=0。"""
    if matchup is None:
        matchup = _random_eval_matchup(factory, sprite_skills)
    battle = _build_eval_battle(factory, matchup)
    p1 = battle.player_a
    p2 = battle.player_b

    cand_is_a = (game_index % 2 == 0)
    eval_a = candidate_evaluator if cand_is_a else best_evaluator
    eval_b = best_evaluator if cand_is_a else candidate_evaluator
    leaf_a = candidate_leaf_weight if cand_is_a else best_leaf_weight
    leaf_b = best_leaf_weight if cand_is_a else candidate_leaf_weight
    sims_a = (candidate_sims if cand_is_a else best_sims) or num_simulations
    sims_b = (best_sims if cand_is_a else candidate_sims) or num_simulations

    opp_a = NetworkPolicyAgent(evaluator=eval_b, greedy=True)
    opp_b = NetworkPolicyAgent(evaluator=eval_a, greedy=True)
    agent_a = MCTSAgent(
        "A", p1, factory, opp_a, sims_a,
        temperature=0.0, root_noise=0.0, record=False,
        evaluator=eval_a, opp_greedy=True, max_turns=max_turns,
        draw_margin=draw_margin,
        leaf_batch_size=leaf_batch_size,
        leaf_value_weight=leaf_a, leaf_value_scale=leaf_value_scale,
    )
    agent_b = MCTSAgent(
        "B", p2, factory, opp_b, sims_b,
        temperature=0.0, root_noise=0.0, record=False,
        evaluator=eval_b, opp_greedy=True, max_turns=max_turns,
        draw_margin=draw_margin,
        leaf_batch_size=leaf_batch_size,
        leaf_value_weight=leaf_b, leaf_value_scale=leaf_value_scale,
    )

    battle_started = time.monotonic()
    turn = 0
    hit_wall = False
    while not battle.is_finished and turn < max_turns:
        battle.execute_turn(agent_a, agent_b)
        turn += 1
        if not battle.is_finished and time.monotonic() - battle_started >= game_timeout_s:
            hit_wall = True
            break

    if stats_out is not None:
        if hit_wall:
            end = "wall"
        else:
            end = "finished" if battle.is_finished else "max_turns"
        stats_out.update(turns=turn, end=end,
                         elapsed_s=time.monotonic() - battle_started)

    if hit_wall:
        return None
    outcome_a, _ = battle_outcome_a(
        battle, max_turns, draw_margin=draw_margin,
    )
    return eval_score_for_candidate(outcome_a, cand_is_a)


def evaluate_parallel(
    candidate: ModularBattleNet,
    best: ModularBattleNet,
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    n_games: int,
    num_workers: int,
    device: str,
    inference_batch_size: int = 128,
    inference_timeout_ms: float = 5.0,
    num_simulations: int = 100,
    max_turns: int = DEFAULT_EVAL_MAX_TURNS,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    verbose: bool = True,
    progress_every: int = 1,
    stall_timeout_s: float = 600.0,
    leaf_batch_size: int = DEFAULT_MCTS_LEAF_BATCH_SIZE,
    early_stop_gate: float | None = None,
    candidate_leaf_weight: float = 0.0,
    best_leaf_weight: float = 0.0,
    candidate_sims: int | None = None,
    best_sims: int | None = None,
    roster_seed: int | None = None,
    game_seed: int | None = None,
    return_details: bool = False,
) -> float | dict:
    """多进程局级门控评估 + 主进程双模型批量推理。"""
    results = PairedEvaluation(n_games)
    if n_games == 0:
        return evaluation_return(results.summary(), return_details)

    n_workers = max(1, min(num_workers, n_games))

    if verbose:
        _timestamp_print(
            f"  并行门控评估: {n_workers} workers 动态领取 {n_games} 局, "
            f"batch={inference_batch_size}, timeout={inference_timeout_ms}ms",
            flush=True,
        )

    ctx = mp.get_context("spawn")
    request_queue = SyncPickleQueue(maxsize=n_workers * 4, ctx=ctx)
    result_queue = ctx.Queue(maxsize=n_workers * 2)
    task_queue = ctx.Queue()
    for task in _paired_eval_tasks(factory, sprite_skills, n_games,
                                   rng=_eval_roster_rng(roster_seed)):
        task_queue.put(task)
    for _ in range(n_workers):
        task_queue.put(None)

    candidate.eval()
    best.eval()
    reply_queues: dict[int, dict[str, object]] = {}
    processes: list[mp.Process] = []
    game_timeout_s = stall_timeout_s * 0.75
    for wid in range(n_workers):
        candidate_q = ctx.Queue()
        best_q = ctx.Queue()
        reply_queues[wid] = {"candidate": candidate_q, "best": best_q}
        seed = random.randint(0, 2**31 - 1)
        proc = ctx.Process(
            target=run_evaluate_worker,
            args=(
                wid, seed,
                num_simulations, max_turns, draw_margin, progress_every,
                game_timeout_s, leaf_batch_size,
                candidate_leaf_weight, best_leaf_weight,
                candidate_sims, best_sims,
                task_queue, request_queue, candidate_q, best_q, result_queue,
                _EVAL_GAME_SEED if game_seed is None else game_seed,
            ),
        )
        proc.start()
        processes.append(proc)

    server = BatchedModelInferenceServer(
        {"candidate": candidate, "best": best},
        device, request_queue, reply_queues,
        batch_size=inference_batch_size,
        timeout_ms=inference_timeout_ms,
    )
    server.start()

    wins = 0.0
    completed_games = 0
    gate_tracker = _PairedGateTracker(n_games, early_stop_gate)
    finished: set[int] = set()
    done_workers = 0
    last_wait_report = time.monotonic()
    last_progress = time.monotonic()
    stalled = False
    gate_decision: bool | None = None
    had_timeout = False
    try:
        while done_workers < n_workers and gate_decision is None:
            try:
                raw_result = result_queue.get(timeout=10.0)
                tag, wid = raw_result[0], raw_result[1]
            except queue.Empty:
                for pid_idx, proc in enumerate(processes):
                    if (
                        pid_idx not in finished
                        and proc.exitcode is not None
                        and proc.exitcode != 0
                    ):
                        raise RuntimeError(
                            f"eval worker {pid_idx} 提前退出 "
                            f"(pid={proc.pid}, exitcode={proc.exitcode})"
                        ) from None
                now = time.monotonic()
                if now - last_progress >= stall_timeout_s:
                    alive = [
                        wid for wid in range(n_workers)
                        if wid not in finished
                    ]
                    _timestamp_print(
                        f"  ⚠ 卡死保护：{stall_timeout_s:.0f}s 内无任何对局完成，"
                        f"判定 eval worker {alive} 单局死循环，终止剩余 worker，"
                        f"用已完成的 {completed_games}/{n_games} 局计算胜率",
                        flush=True,
                    )
                    stalled = True
                    break
                if verbose and now - last_wait_report >= 60.0:
                    _timestamp_print(
                        f"  评估进度: {completed_games}/{n_games} 局完成",
                        flush=True,
                    )
                    last_wait_report = now
                continue

            if tag == "error":
                raise RuntimeError(f"eval worker {wid} 异常:\n{raw_result[3]}")
            last_progress = time.monotonic()
            if tag == "done":
                finished.add(wid)
                done_workers += 1
                continue
            game_score = None if raw_result[2] is None else float(raw_result[2])
            game_index = int(raw_result[3])
            stats = raw_result[4] if len(raw_result) > 4 else {}
            results.add(game_index, game_score, **stats)
            had_timeout |= game_score is None
            wins += game_score if game_score is not None else 0.0
            completed_games += 1
            decision = gate_tracker.add(game_index, game_score) if game_score is not None else None
            gate_decision = decision if not had_timeout else None
            if early_stop_gate is not None:
                if gate_decision is not None and verbose:
                    status = "pass" if gate_decision else "fail"
                    _timestamp_print(
                        f"  eval early-stop {status}: "
                        f"{gate_tracker.completed_games}/{n_games} paired games, "
                        f"paired_score={gate_tracker.score:.2%}, gate={early_stop_gate:.2%}",
                        flush=True,
                    )
            if verbose and (completed_games % max(1, progress_every) == 0):
                _timestamp_print(
                    f"  评估进度: {completed_games}/{n_games} 局, "
                    f"有效配对得分 {results.summary()['score']}",
                    flush=True,
                )

        if stalled or gate_decision is not None:
            for proc in processes:
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=10.0)
        for proc in processes:
            proc.join(timeout=3600)
            if proc.is_alive():
                proc.terminate()
                proc.join()
                raise RuntimeError(f"eval worker {proc.pid} 超时未结束")
    except Exception:
        for proc in processes:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=10.0)
        raise
    finally:
        server.stop()

    result = results.summary(
        stopped_early=gate_decision is not None,
        roster_seed=_EVAL_ROSTER_SEED if roster_seed is None else roster_seed,
        game_seed=_EVAL_GAME_SEED if game_seed is None else game_seed,
        candidate_leaf_weight=candidate_leaf_weight, best_leaf_weight=best_leaf_weight,
        candidate_sims=candidate_sims or num_simulations,
        best_sims=best_sims or num_simulations,
        max_turns=max_turns, draw_margin=draw_margin,
        game_timeout_s=game_timeout_s, stalled=stalled,
    )
    return evaluation_return(result, return_details)
