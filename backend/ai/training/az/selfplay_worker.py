"""backend/ai/training/az/selfplay_worker.py — 多进程 self-play worker 入口

独立模块，避免 Windows spawn 时 re-import train 主入口造成副作用。
"""

from __future__ import annotations

import os
import pickle
import random
import traceback

import numpy as np

from backend.ai.search.evaluator import QueueModelEvaluator, QueuePolicyEvaluator
from backend.ai.search.mcts import NUM_ACTIONS


def run_selfplay_worker(
    worker_id: int,
    seed: int,
    num_simulations: int,
    max_turns: int,
    draw_margin: float,
    temperature: float,
    root_noise: float,
    progress_every: int,
    game_timeout_s: float,
    gamma: float,
    tanh_k: float,
    leaf_batch_size: int,
    mirror: bool,
    leaf_value_weight: float,
    leaf_value_scale: float,
    task_queue,
    request_queue,
    reply_queue,
    result_queue,
    temp_dir: str,
) -> None:
    """子进程：动态领取单局 self-play 任务，推理经主进程批量 CUDA 服务。"""
    # 延迟导入，避免与 selfplay 顶层循环依赖
    from backend.ai.training.az.selfplay import _load_sprite_skills, _play_one_rl_battle
    from backend.sim.factory import SimFactory

    random.seed(seed)
    np.random.seed(seed % (2**32 - 1))

    evaluator = QueuePolicyEvaluator(worker_id, request_queue, reply_queue)
    factory = SimFactory()
    sprite_skills = _load_sprite_skills()

    battle_counter = 0
    try:
        done = 0
        try:
            while True:
                task = task_queue.get()
                if task is None:
                    break
                battle_idx = int(task)
                states, probs, masks, outcomes, end_reason, battle_summary = _play_one_rl_battle(
                    factory, sprite_skills, evaluator,
                    num_simulations, max_turns, temperature, root_noise,
                    draw_margin=draw_margin,
                    game_timeout_s=game_timeout_s,
                    gamma=gamma, tanh_k=tanh_k,
                    leaf_batch_size=leaf_batch_size,
                    mirror=mirror,
                    leaf_value_weight=leaf_value_weight,
                    leaf_value_scale=leaf_value_scale,
                )
                P = np.stack(probs).astype(np.float32) if probs else np.zeros((0, NUM_ACTIONS), dtype=np.float32)
                M = np.stack(masks).astype(np.float32) if masks else np.zeros((0, NUM_ACTIONS), dtype=np.float32)
                v = np.array(outcomes, dtype=np.float32) if outcomes else np.zeros((0,), dtype=np.float32)

                filepath = os.path.join(temp_dir, f"battle_w{worker_id}_{battle_counter}.pkl")
                with open(filepath, "wb") as f:
                    pickle.dump((states, P, M, v), f, protocol=pickle.HIGHEST_PROTOCOL)
                result_queue.put(("battle", worker_id, filepath, end_reason, battle_summary, battle_idx, None, None))

                battle_counter += 1
                done += 1
        finally:
            result_queue.put(("done", worker_id, None, None, None, None, None, None))
    except Exception:  # noqa: BLE001
        result_queue.put(("error", worker_id, traceback.format_exc(), None, None, None, None, None))


def run_evaluate_worker(
    worker_id: int,
    seed: int,
    num_simulations: int,
    max_turns: int,
    draw_margin: float,
    progress_every: int,
    game_timeout_s: float,
    leaf_batch_size: int,
    candidate_leaf_weight: float,
    best_leaf_weight: float,
    candidate_sims: int | None,
    best_sims: int | None,
    task_queue,
    request_queue,
    candidate_reply_q,
    best_reply_q,
    result_queue,
    game_seed: int | None = None,
) -> None:
    """子进程：动态领取单局门控评估任务，候选/最优推理经主进程批量服务。"""
    # 延迟导入，避免与 gating/selfplay 顶层循环依赖
    from backend.ai.training.az.gating import _play_one_eval_game, _seed_eval_game
    from backend.ai.training.az.selfplay import _load_sprite_skills
    from backend.sim.factory import SimFactory

    random.seed(seed)
    np.random.seed(seed % (2**32 - 1))

    candidate_eval = QueueModelEvaluator(worker_id, "candidate", request_queue, candidate_reply_q, reply_timeout_s=60.0)
    best_eval = QueueModelEvaluator(worker_id, "best", request_queue, best_reply_q, reply_timeout_s=60.0)
    factory = SimFactory()
    sprite_skills = _load_sprite_skills()

    try:
        done = 0
        try:
            while True:
                task = task_queue.get()
                if task is None:
                    break
                game_index, matchup = task
                game_index = int(game_index)
                _seed_eval_game(game_index, game_seed)
                stats = {}
                score = _play_one_eval_game(
                    factory, sprite_skills, candidate_eval, best_eval,
                    game_index, num_simulations, max_turns,
                    draw_margin=draw_margin,
                    game_timeout_s=game_timeout_s,
                    leaf_batch_size=leaf_batch_size,
                    matchup=matchup,
                    candidate_leaf_weight=candidate_leaf_weight,
                    best_leaf_weight=best_leaf_weight,
                    candidate_sims=candidate_sims,
                    best_sims=best_sims,
                    stats_out=stats,
                )
                result_queue.put(("game", worker_id, score, game_index, stats))

                done += 1
        finally:
            result_queue.put(("done", worker_id, None, None))
    except Exception:  # noqa: BLE001
        result_queue.put(("error", worker_id, None, traceback.format_exc()))
