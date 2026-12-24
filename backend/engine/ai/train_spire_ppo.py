"""backend/engine/ai/train_spire_ppo.py — SpireNet/AlphaDefect 风格无搜索 PPO 训练入口

关键特性：
  1. 无搜索直接策略推理（Zero-Search PPO）：训练期不跑 MCTS，全速多进程采样。
  2. GAE(gamma, lambda) + 策略不变的势能奖励塑形（PBRS，基于魔力差与全队血量比差）。
  3. 辅助胜率头 P(Win) 监督（SpireNet）+ Huber 价值损失 + 熵系数线性退火 + EMA 权重。
  4. 失败驱动确定性动作前缀重启（SpireNet Failure-Driven Restarts）：从败局的关键
     劣势转折点直接重启练习，减少垃圾时间。
  5. 多对手模式：
     - rule_fast: RuleAgentV2 (plan_depth=0)，高吞吐快速建立基本功
     - rule:      RuleAgentV2 (plan_depth=1, plan_responses=3)，强规划规则对手
     - pfsp:      规则 + 历史检查点快照，按当前败率加权采样（PvP 版失败驱动课程）
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import multiprocessing as mp
import os
import random
import threading
import time
from collections import Counter, deque
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch.nn import functional as fn

from backend.engine.ai.core.evaluator import TorchEvaluator
from backend.engine.ai.core.mcts import (
    _replacement_mask,
    action_index_to_action,
    get_valid_actions,
)
from backend.engine.ai.core.spire_encoder import encode_spire_state, state_potential
from backend.engine.ai.core.spire_model import SpireBattleNet
from backend.engine.ai.core.spire_vec_server import (
    CooperativeVecBatcher,
    SpireGPUInferenceServer,
    SpireSharedBuffer,
    VecRemoteEvaluator,
)
from backend.engine.ai.data.meta_teams import item_from_team, load_meta_teams, spec_from_team
from backend.engine.ai.train import _build_eval_battle, _load_sprite_skills, _random_teams
from backend.sim.action import Action
from backend.sim.agent_v2 import RuleAgentV2, SpriteStrategy, TeamStrategy
from backend.sim.factory import SimFactory

# ═══════════════════════════════════════════════════════════════════
# 自包含对战裁决、安全规则代理与配对统计（不依赖未入库实验脚本）
# ═══════════════════════════════════════════════════════════════════

def terminal_result(battle, side: str) -> tuple[float, str]:
    if battle.winner in ("A", "B"):
        return (1.0 if battle.winner == side else -1.0), "decisive"
    return 0.0, "draw_or_cap"


class FrozenRuleAgent(RuleAgentV2):
    """保持 RuleAgentV2 决策不变，规划层 rollout 后恢复 battle 真实回调引用。"""

    def choose_action(self, battle):
        agents = battle._agent_a, battle._agent_b
        try:
            return super().choose_action(battle)
        finally:
            battle._agent_a, battle._agent_b = agents


def _pair_values(rows: list[dict]) -> tuple[list[int], np.ndarray]:
    groups: dict[int, dict[str, float]] = {}
    for row in rows:
        pair, side = row["pair"], row["side"]
        if side not in ("A", "B") or side in groups.setdefault(pair, {}):
            raise ValueError("Duplicate or invalid pair side")
        groups[pair][side] = float(row["score"])
    if not groups or any(set(sides) != {"A", "B"} for sides in groups.values()):
        raise ValueError("Incomplete pair evaluation")
    keys = sorted(groups)
    return keys, np.array([(groups[k]["A"] + groups[k]["B"]) / 2.0 for k in keys])


def paired_summary(rows: list[dict], baseline: list[dict] | None = None) -> dict:
    keys, scores = _pair_values(rows)
    rng = np.random.default_rng(49027)
    samples = rng.integers(0, len(scores), size=(4096, len(scores)))
    ci = np.quantile(scores[samples].mean(1), [0.025, 0.975]).tolist()
    result = {
        "games": len(rows),
        "pairs": len(scores),
        "score": float(scores.mean()),
        "ci95": ci,
        "wins": sum(r["score"] == 1 for r in rows),
        "draws": sum(r["score"] == 0.5 for r in rows),
        "losses": sum(r["score"] == 0 for r in rows),
        "reasons": dict(Counter(r["reason"] for r in rows)),
    }
    if baseline is not None:
        base_keys, base_scores = _pair_values(baseline)
        if keys != base_keys:
            raise ValueError("Baseline pair IDs do not match")
        lookup = {(r["pair"], r["side"]): r for r in baseline}
        for row in rows:
            old = lookup[row["pair"], row["side"]]
            if any(row.get(k) != old.get(k) for k in ("roster_seed", "battle_seed", "policy_seed", "lineup_hash")):
                raise ValueError("Baseline pair conditions do not match")
        differences = scores - base_scores
        result["delta"] = float(differences.mean())
        result["delta_ci95"] = np.quantile(differences[samples].mean(1), [0.025, 0.975]).tolist()
    return result


# ═══════════════════════════════════════════════════════════════════
# 数据结构：重启描述与 GAE/PBRS 计算
# ═══════════════════════════════════════════════════════════════════

@dataclass
class RestartSpec:
    """败局重启记录（只保存确定性动作前缀与种子，不含可变对象）。"""

    roster_idx: int
    battle_seed: int
    side: str
    restart_turn: int
    actions_a: list[Action]
    repl_a: list[int]
    actions_b: list[Action]
    repl_b: list[int]


def compute_episode_gae(
    records: list[dict],
    terminal_reward: float,
    *,
    gamma: float = 0.99,
    gae_lambda: float = 0.95,
    pbrs_scale: float = 1.0,
) -> None:
    """就地为单局决策序列写入 reward / advantage / return / win_target。

    PBRS 势能塑形：
      t < T-1: r_t = pbrs_scale * (gamma * Phi(s_{t+1}) - Phi(s_t))
      t = T-1: r_{T-1} = terminal_reward - pbrs_scale * Phi(s_{T-1})
    折现总和严格等于 gamma^{T-1} * terminal_reward - pbrs_scale * Phi(s_0)，
    数学上保持最优策略不变，同时给击杀与换血提供即时信用分配。
    """
    n = len(records)
    if n == 0:
        return
    win_target = 0.5 * (float(terminal_reward) + 1.0)
    gae = 0.0
    for t in range(n - 1, -1, -1):
        phi_t = float(records[t].get("potential", 0.0))
        v_t = float(records[t]["value"])
        if t == n - 1:
            r_t = float(terminal_reward) - pbrs_scale * phi_t
            next_v = 0.0
            non_terminal = 0.0
        else:
            phi_next = float(records[t + 1].get("potential", 0.0))
            r_t = pbrs_scale * (gamma * phi_next - phi_t)
            next_v = float(records[t + 1]["value"])
            non_terminal = 1.0
        delta = r_t + gamma * next_v * non_terminal - v_t
        gae = delta + gamma * gae_lambda * non_terminal * gae
        records[t]["reward"] = r_t
        records[t]["advantage"] = gae
        records[t]["return"] = gae + v_t
        records[t]["win_target"] = win_target


def pick_failure_restart_turn(records: list[dict], total_turns: int, rng: random.Random) -> int:
    """从败局势能轨迹中挑选劣势转折点前 2 回合作为重启点。"""
    if total_turns < 4:
        return 1
    if len(records) >= 3:
        worst_drop = 0.0
        worst_turn = -1
        for i in range(1, len(records)):
            drop = float(records[i].get("potential", 0.0)) - float(records[i - 1].get("potential", 0.0))
            if drop < worst_drop:
                worst_drop = drop
                worst_turn = int(records[i].get("turn", 1))
        if worst_turn >= 3 and worst_drop <= -0.05:
            return max(1, min(total_turns - 2, worst_turn - 2))
    back = rng.randint(3, min(8, total_turns - 1))
    return max(1, total_turns - back)


# ═══════════════════════════════════════════════════════════════════
# Agent 封装：Spire 策略代理、动作录制器与确定性回放器
# ═══════════════════════════════════════════════════════════════════

class SpirePolicyAgent:
    """无搜索直接策略代理（基于 SpireBattleNet + encode_spire_state）。"""

    def __init__(
        self,
        team: str,
        player,
        evaluator: TorchEvaluator,
        *,
        stochastic: bool,
        record: bool,
        rng: np.random.Generator | None = None,
        lives_weight: float = 0.4,
        hp_weight: float = 0.2,
        mask_opp_bench: bool = False,
    ):
        self.team = team
        self.player = player
        self.evaluator = evaluator
        self.stochastic = stochastic
        self.record = record
        self.rng = rng if rng is not None else np.random.default_rng()
        self.lives_weight = lives_weight
        self.hp_weight = hp_weight
        self.mask_opp_bench = mask_opp_bench
        self.records: list[dict] = []
        self.decisions = 0
        self.forced_skips = 0

    def _choose(self, battle, mask: np.ndarray) -> int:
        self.decisions += 1
        state = encode_spire_state(battle, perspective=self.team, mask_opp_bench=self.mask_opp_bench)
        value, probs = self.evaluator.evaluate(state, mask)
        probs = np.asarray(probs, dtype=np.float64) * (mask > 0)
        if not np.isfinite(probs).all() or not np.isfinite(value) or probs.sum() <= 0:
            raise ValueError("Invalid SpireBattleNet policy/value output")
        probs /= probs.sum()
        action = int(self.rng.choice(len(probs), p=probs) if self.stochastic else probs.argmax())
        if self.record:
            phi = state_potential(
                battle, self.team, lives_weight=self.lives_weight, hp_weight=self.hp_weight
            )
            self.records.append(
                {
                    "state": state,
                    "mask": mask.astype(np.float32),
                    "action": action,
                    "old_logp": float(np.log(max(probs[action], 1e-12))),
                    "value": float(value),
                    "potential": float(phi),
                    "turn": int(battle.turn),
                }
            )
        return action

    def choose_action(self, battle) -> Action:
        valid, mask = get_valid_actions(self.player, battle)
        if not valid:
            wait = Action(kind="gather")
            check = battle.action_legality(self.team, wait)
            if check.status == "state_skip":
                self.forced_skips += 1
                return wait
            raise ValueError(f"No legal action: side={self.team} turn={battle.turn} code={check.code}")
        action = action_index_to_action(self.player, self._choose(battle, mask))
        if action is None:
            raise ValueError("Legal action did not map to an engine action")
        return action

    def choose_lead(self, battle) -> int:
        return 0

    def choose_replacement(self, battle) -> int:
        alive, mask = _replacement_mask(self.player)
        if not alive:
            return -1
        action = action_index_to_action(self.player, self._choose(battle, mask))
        if action is None or action.kind != "switch" or action.switch_index not in alive:
            raise ValueError("Invalid replacement selected")
        return action.switch_index


class _ActionRecorder:
    """透明代理包装：按调用顺序记录每一手 Action 与替补索引，供失败重启确定性回放。"""

    def __init__(self, inner):
        self._inner = inner
        self.actions: list[Action] = []
        self.replacements: list[int] = []

    @property
    def team(self):
        return self._inner.team

    @property
    def player(self):
        return self._inner.player

    def choose_action(self, battle):
        act = self._inner.choose_action(battle)
        self.actions.append(act)
        return act

    def choose_lead(self, battle):
        return self._inner.choose_lead(battle)

    def choose_replacement(self, battle):
        idx = self._inner.choose_replacement(battle)
        self.replacements.append(int(idx))
        return idx


class _ReplayAgent:
    """回放已录制的动作前缀，快速直达中局状态。"""

    def __init__(self, team: str, player, actions: list[Action], replacements: list[int]):
        self.team = team
        self.player = player
        self._actions = deque(actions)
        self._repls = deque(replacements)
        self.exhausted = False

    def choose_action(self, battle) -> Action:
        if self._actions:
            return self._actions.popleft()
        self.exhausted = True
        return Action(kind="gather")

    def choose_lead(self, battle) -> int:
        return 0

    def choose_replacement(self, battle) -> int:
        if self._repls:
            idx = self._repls.popleft()
            if 0 <= idx < len(self.player.team) and not self.player.team[idx].is_fainted:
                return idx
        self.exhausted = True
        alive = [i for i, s in enumerate(self.player.team) if not s.is_fainted]
        return alive[0] if alive else -1


# ═══════════════════════════════════════════════════════════════════
# 阵容构建（支持固定 Meta 队镜像/交叉、随机 6v6、小队规模课程）
# ═══════════════════════════════════════════════════════════════════

def build_roster_pool(
    roster_mode: str,
    num_rosters: int,
    seed: int,
    team_size: int = 6,
) -> tuple[list[tuple], list[tuple]]:
    """返回 (train_rosters, transfer_rosters)，每项为 (team_a, team_b, item_a, item_b)。"""
    factory = SimFactory()
    rng = random.Random(seed)
    team_size = max(1, min(6, int(team_size)))

    if roster_mode in ("meta_mirror", "meta_cross"):
        meta = load_meta_teams()
        if len(meta) < num_rosters + 2:
            raise ValueError(f"meta_teams 只有 {len(meta)} 支队，不足以切分 {num_rosters} 支训练队")
        order = list(range(len(meta)))
        rng.shuffle(order)
        train_indices = order[:num_rosters]
        transfer_indices = order[num_rosters : num_rosters + min(num_rosters, len(meta) - num_rosters)]

        from backend.sim.player import Item

        def _make_team(team_def):
            spec, _ = spec_from_team(team_def, rng=rng)
            spec = spec[:team_size]
            item = item_from_team(team_def, specs=spec) or Item.wish()
            return spec, item

        train_list: list[tuple] = []
        if roster_mode == "meta_mirror":
            for idx in train_indices:
                spec, item = _make_team(meta[idx])
                train_list.append((spec, copy.deepcopy(spec), item, copy.deepcopy(item)))
        else:
            built = [_make_team(meta[idx]) for idx in train_indices]
            for i in range(len(built)):
                for j in range(len(built)):
                    sa, ia = built[i]
                    sb, ib = built[j]
                    train_list.append((copy.deepcopy(sa), copy.deepcopy(sb), copy.deepcopy(ia), copy.deepcopy(ib)))

        transfer_list: list[tuple] = []
        for idx in transfer_indices:
            spec, item = _make_team(meta[idx])
            transfer_list.append((spec, copy.deepcopy(spec), item, copy.deepcopy(item)))
        return train_list, transfer_list

    # random_mirror / random_6v6
    skills = _load_sprite_skills()
    train_list = []
    transfer_list = []
    for i in range(num_rosters * 2):
        ta, tb, ia, ib = _random_teams(factory, skills, rng=random.Random(rng.randrange(1, 2**30)))
        ta, tb = ta[:team_size], tb[:team_size]
        if roster_mode == "random_mirror":
            pair = (ta, copy.deepcopy(ta), ia, copy.deepcopy(ia))
        else:
            pair = (ta, tb, ia, ib)
        if i < num_rosters:
            train_list.append(pair)
        else:
            transfer_list.append(pair)
    return train_list, transfer_list


def _build_battle_with_lives(factory: SimFactory, matchup: tuple):
    battle = _build_eval_battle(factory, matchup)
    n_a = len(battle.player_a.team)
    n_b = len(battle.player_b.team)
    # 6v6 维持官方 4 命；小队课程（如 3v3）按队伍人数设命数，保证打完分胜负
    if n_a < 6:
        battle.player_a.lives = min(4, n_a)
    if n_b < 6:
        battle.player_b.lives = min(4, n_b)
    return battle


# ═══════════════════════════════════════════════════════════════════
# Worker 采样与评估
# ═══════════════════════════════════════════════════════════════════

_WORKER: dict = {}


def _worker_init():
    torch.set_num_threads(1)
    _WORKER["factory"] = SimFactory()
    _WORKER["models"] = {}


def _get_evaluator(path: str) -> TorchEvaluator:
    cache = _WORKER["models"]
    ev = cache.get(path)
    if ev is None:
        if len(cache) >= 8:
            cache.clear()
        model = SpireBattleNet.load(path, device="cpu")
        ev = TorchEvaluator(model, "cpu")
        cache[path] = ev
    return ev


def _make_opponent(opp_spec: tuple[str, str], side: str, player, policy_seed: int, eval_factory):
    kind, ref = opp_spec
    if kind == "rule_fast":
        strat = TeamStrategy(default=SpriteStrategy(plan_depth=0))
        return FrozenRuleAgent(side, player, strategy=strat)
    if kind == "rule":
        return FrozenRuleAgent(side, player)
    if kind == "model":
        ev = eval_factory(ref)
        return SpirePolicyAgent(
            side, player, ev, stochastic=True, record=False, rng=np.random.default_rng(policy_seed)
        )
    raise ValueError(f"Unknown opponent spec: {opp_spec}")


def _run_one_game_core(
    task: dict,
    factory: SimFactory,
    eval_factory,
) -> tuple[dict, list[dict], RestartSpec | None]:
    evaluator = eval_factory(task["model_path"])

    matchup = task["matchup"]
    side: str = task["side"]
    opp_side = "B" if side == "A" else "A"
    battle_seed: int = task["battle_seed"]
    policy_seed: int = task["policy_seed"]
    max_turns: int = task["max_turns"]
    stochastic: bool = task["stochastic"]
    record: bool = task["record"]
    opp_spec: tuple[str, str] = task["opp_spec"]
    gamma: float = task["gamma"]
    gae_lambda: float = task["gae_lambda"]
    pbrs_scale: float = task["pbrs_scale"]
    lives_w: float = task["lives_weight"]
    hp_w: float = task["hp_weight"]
    restart: RestartSpec | None = task.get("restart")
    collect_restart: bool = bool(task.get("collect_restart", False))

    random.seed(battle_seed)
    battle = _build_battle_with_lives(factory, matchup)
    used_restart = False

    if restart is not None and restart.restart_turn > 0:
        replay_a = _ReplayAgent("A", battle.player_a, restart.actions_a, restart.repl_a)
        replay_b = _ReplayAgent("B", battle.player_b, restart.actions_b, restart.repl_b)
        ok = True
        for _ in range(restart.restart_turn):
            if battle.is_finished:
                ok = False
                break
            battle.execute_turn_headless(replay_a, replay_b)
            if replay_a.exhausted or replay_b.exhausted:
                ok = False
                break
        if ok and not battle.is_finished:
            used_restart = True
        else:
            # 回放提前结束 → 回退为全新对局
            random.seed(battle_seed)
            battle = _build_battle_with_lives(factory, matchup)

    player = battle.player_a if side == "A" else battle.player_b
    opp_player = battle.player_b if side == "A" else battle.player_a

    learner = SpirePolicyAgent(
        side,
        player,
        evaluator,
        stochastic=stochastic,
        record=record,
        rng=np.random.default_rng(policy_seed),
        lives_weight=lives_w,
        hp_weight=hp_w,
    )
    opponent = _make_opponent(opp_spec, opp_side, opp_player, policy_seed ^ 0x5A5A5A, eval_factory)

    rec_a = rec_b = None
    if collect_restart and not used_restart:
        if side == "A":
            rec_a = _ActionRecorder(learner)
            rec_b = _ActionRecorder(opponent)
        else:
            rec_a = _ActionRecorder(opponent)
            rec_b = _ActionRecorder(learner)
        agent_a, agent_b = rec_a, rec_b
    else:
        agent_a, agent_b = (learner, opponent) if side == "A" else (opponent, learner)

    started = time.monotonic()
    while not battle.is_finished and battle.turn < max_turns:
        battle.execute_turn_headless(agent_a, agent_b)

    reward, reason = terminal_result(battle, side)
    if reason == "draw_or_cap":
        reason = "turn_cap" if battle.turn >= max_turns else "stalemate"

    if record and learner.records:
        compute_episode_gae(
            learner.records,
            reward,
            gamma=gamma,
            gae_lambda=gae_lambda,
            pbrs_scale=pbrs_scale,
        )

    new_restart: RestartSpec | None = None
    if collect_restart and not used_restart and reward < 0 and battle.turn >= 4 and rec_a and rec_b:
        r_turn = pick_failure_restart_turn(learner.records, battle.turn, random.Random(policy_seed))
        new_restart = RestartSpec(
            roster_idx=int(task["roster_idx"]),
            battle_seed=battle_seed,
            side=side,
            restart_turn=r_turn,
            actions_a=list(rec_a.actions),
            repl_a=list(rec_a.replacements),
            actions_b=list(rec_b.actions),
            repl_b=list(rec_b.replacements),
        )

    row = {
        "pair": int(task["pair"]),
        "side": side,
        "roster_idx": int(task["roster_idx"]),
        "roster_seed": int(task["roster_idx"]),
        "battle_seed": battle_seed,
        "policy_seed": policy_seed,
        "lineup_hash": task["lineup_hash"],
        "opp_key": f"{opp_spec[0]}:{opp_spec[1]}",
        "score": 0.5 * (reward + 1.0),
        "reason": reason,
        "turns": int(battle.turn),
        "decisions": int(learner.decisions),
        "used_restart": used_restart,
        "seconds": time.monotonic() - started,
    }
    return row, (learner.records if record else []), new_restart


def _run_one_game(task: dict) -> tuple[dict, list[dict], RestartSpec | None]:
    if not _WORKER:
        _worker_init()
    return _run_one_game_core(task, _WORKER["factory"], _get_evaluator)


def _vec_worker_loop(connect_info: dict, cmd_q, res_q) -> None:
    """常驻 VecEnv worker 进程：附着 SharedMemory，按批并发推进 E 局对局。"""
    torch.set_num_threads(1)
    factory = SimFactory()
    worker_id = int(connect_info["worker_id"])
    envs_per_worker = int(connect_info["envs_per_worker"])
    shm_buf = SpireSharedBuffer(
        connect_info["num_workers"],
        envs_per_worker,
        name=connect_info["shm_name"],
        create=False,
    )
    req_q = connect_info["request_queue"]
    reply_conn = connect_info["reply_conn"]

    try:
        while True:
            chunk = cmd_q.get()
            if chunk is None:
                break
            if not chunk:
                res_q.put((True, []))
                continue

            n_slots = min(envs_per_worker, len(chunk))
            batcher = CooperativeVecBatcher(worker_id, shm_buf, req_q, reply_conn, active_count=n_slots)
            outputs: list[Any] = [None] * len(chunk)
            cursor = [0]

            def _slot_runner(
                slot: int,
                _chunk=chunk,
                _batcher=batcher,
                _outputs=outputs,
                _cursor=cursor,
            ) -> None:
                _batcher.acquire_exec()
                exc: BaseException | None = None
                try:
                    while True:
                        if _batcher.error is not None or _cursor[0] >= len(_chunk):
                            break
                        idx = _cursor[0]
                        _cursor[0] += 1
                        _outputs[idx] = _run_one_game_core(
                            _chunk[idx],
                            factory,
                            lambda ref, _s=slot, _b=_batcher: VecRemoteEvaluator(_b, _s, ref),
                        )
                except BaseException as err:
                    exc = err
                finally:
                    _batcher.release_exec()
                    _batcher.mark_thread_done(exc)

            threads = [
                threading.Thread(target=_slot_runner, args=(s,), daemon=True)
                for s in range(n_slots)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            if batcher.error is not None:
                res_q.put((False, repr(batcher.error)))
                break
            res_q.put((True, outputs))
    finally:
        with suppress(Exception):
            reply_conn.close()
        shm_buf.close(unlink=False)


class SpireVecWorkerPool:
    """方案 C：主进程 GPU 批量推理服务器 + W 个常驻 VecEnv worker 进程池。"""

    def __init__(
        self,
        num_workers: int,
        envs_per_worker: int,
        device: str,
        *,
        max_batch_size: int = 256,
        wait_ms: float = 0.8,
    ):
        self.num_workers = max(1, int(num_workers))
        self.envs_per_worker = max(1, int(envs_per_worker))
        self.device = device
        self._ctx = mp.get_context("spawn")
        self.server = SpireGPUInferenceServer(
            self.num_workers,
            self.envs_per_worker,
            self.device,
            ctx=self._ctx,
            max_batch_size=max_batch_size,
            wait_ms=wait_ms,
        )
        self._cmd_qs: list = []
        self._res_qs: list = []
        self._procs: list = []

    def __enter__(self) -> SpireVecWorkerPool:
        self.server.start()
        for wid in range(self.num_workers):
            cmd_q = self._ctx.Queue()
            res_q = self._ctx.Queue()
            proc = self._ctx.Process(
                target=_vec_worker_loop,
                args=(self.server.worker_connect_info(wid), cmd_q, res_q),
                daemon=True,
            )
            proc.start()
            self._cmd_qs.append(cmd_q)
            self._res_qs.append(res_q)
            self._procs.append(proc)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for cmd_q in self._cmd_qs:
            with suppress(Exception):
                cmd_q.put(None, timeout=1.0)
        for proc in self._procs:
            proc.join(timeout=5.0)
            if proc.is_alive():
                with suppress(Exception):
                    proc.terminate()
                proc.join(timeout=2.0)
        for q in (*self._cmd_qs, *self._res_qs):
            with suppress(Exception):
                q.close()
        self.server.stop()

    def register_model(self, model_id: str, model: SpireBattleNet) -> None:
        self.server.register_model(model_id, model)

    def unregister_model(self, model_id: str) -> None:
        self.server.unregister_model(model_id)

    def collect(self, tasks: list[dict]) -> list[tuple[dict, list[dict], RestartSpec | None]]:
        if not tasks:
            return []
        # 小批次（如 48 局评估）自动收缩活跃 worker 数，保证每个活跃 worker 至少分到 8 局以维持大 batch
        min_per_worker = min(8, self.envs_per_worker)
        n_active = min(self.num_workers, max(1, (len(tasks) + min_per_worker - 1) // min_per_worker))
        # 连续分块分配（而非交错取模），使规则局与自博弈快照局尽量落在不同 worker，最大化 GPU 同模型合批
        base_size, rem = divmod(len(tasks), n_active)
        chunks: list[list[tuple[int, dict]]] = []
        cursor = 0
        for wid in range(n_active):
            sz = base_size + (1 if wid < rem else 0)
            chunks.append([(i, tasks[i]) for i in range(cursor, cursor + sz)])
            cursor += sz

        self.server.set_expected_workers(n_active)
        for wid, pairs in enumerate(chunks):
            self._cmd_qs[wid].put([t for _, t in pairs])

        ordered: list[Any] = [None] * len(tasks)
        for wid in range(n_active):
            ok, payload = self._res_qs[wid].get()
            if not ok:
                raise RuntimeError(f"VecEnv worker {wid} failed: {payload}")
            for (orig_idx, _), res in zip(chunks[wid], payload, strict=True):
                ordered[orig_idx] = res
        return ordered


# ═══════════════════════════════════════════════════════════════════
# PPO 更新与 EMA 权重维护
# ═══════════════════════════════════════════════════════════════════

def spire_ppo_loss(
    logits: torch.Tensor,
    values: torch.Tensor,
    win_logits: torch.Tensor,
    mask: torch.Tensor,
    actions: torch.Tensor,
    old_logp: torch.Tensor,
    advantages: torch.Tensor,
    returns: torch.Tensor,
    win_targets: torch.Tensor,
    *,
    clip: float = 0.2,
    value_coef: float = 0.5,
    entropy_coef: float = 0.015,
    win_aux_coef: float = 0.25,
) -> tuple[torch.Tensor, dict[str, float]]:
    if torch.any(mask.sum(-1) <= 0) or torch.any(mask.gather(1, actions[:, None]) <= 0):
        raise ValueError("PPO batch contains illegal actions or empty legal masks")
    logp = fn.log_softmax(logits.masked_fill(mask < 0.5, -1e9), dim=-1)
    probs = logp.exp() * mask
    selected = logp.gather(1, actions[:, None]).squeeze(1)
    log_ratio = selected - old_logp
    ratio = log_ratio.exp()

    surr1 = ratio * advantages
    surr2 = ratio.clamp(1.0 - clip, 1.0 + clip) * advantages
    actor_loss = -torch.minimum(surr1, surr2).mean()

    value_loss = fn.smooth_l1_loss(values.reshape(-1), returns, beta=0.5)
    win_loss = fn.binary_cross_entropy_with_logits(win_logits.reshape(-1), win_targets)
    entropy = -(probs * logp.clamp(min=-1e4)).sum(-1).mean()

    loss = actor_loss + value_coef * value_loss + win_aux_coef * win_loss - entropy_coef * entropy
    if not torch.isfinite(loss):
        raise ValueError("Nonfinite SpirePPO loss")

    with torch.no_grad():
        approx_kl = ((ratio - 1.0) - log_ratio).mean().item()
        clip_frac = ((ratio - 1.0).abs() > clip).float().mean().item()
        win_acc = ((win_logits.reshape(-1) > 0) == (win_targets > 0.5)).float().mean().item()
    metrics = {
        "actor_loss": float(actor_loss.detach()),
        "value_loss": float(value_loss.detach()),
        "win_loss": float(win_loss.detach()),
        "win_acc": float(win_acc),
        "entropy": float(entropy.detach()),
        "approx_kl": float(approx_kl),
        "clip_fraction": float(clip_frac),
    }
    return loss, metrics


def ppo_update(
    model: SpireBattleNet,
    optimizer: torch.optim.Optimizer,
    records: list[dict],
    *,
    device: str,
    epochs: int,
    batch_size: int,
    clip: float = 0.2,
    value_coef: float = 0.5,
    entropy_coef: float = 0.015,
    win_aux_coef: float = 0.25,
    target_kl: float = 0.05,
    max_grad_norm: float = 0.5,
) -> dict[str, float]:
    if not records:
        raise ValueError("Empty rollout records")

    keys = list(records[0]["state"].keys())
    states = {k: torch.from_numpy(np.stack([r["state"][k] for r in records])) for k in keys}
    masks = torch.from_numpy(np.stack([r["mask"] for r in records]))
    actions = torch.tensor([r["action"] for r in records], dtype=torch.long)
    old_logp = torch.tensor([r["old_logp"] for r in records], dtype=torch.float32)
    returns = torch.tensor([r["return"] for r in records], dtype=torch.float32)
    win_targets = torch.tensor([r["win_target"] for r in records], dtype=torch.float32)
    advantages = torch.tensor([r["advantage"] for r in records], dtype=torch.float32)
    advantages = (advantages - advantages.mean()) / advantages.std(unbiased=False).clamp_min(1e-6)

    # 保持 dropout 关闭，确保新旧策略分布口径一致
    model.eval()
    metrics_list: list[dict[str, float]] = []
    stopped = False
    n = len(records)

    for _ in range(epochs):
        perm = torch.randperm(n)
        for ids in perm.split(batch_size):
            if len(ids) < 2 and n >= 2:
                continue
            x = {k: v[ids].to(device, non_blocking=True) for k, v in states.items()}
            m = masks[ids].to(device, non_blocking=True)
            value, logits, win_logit = model.forward_full(x)
            loss, metric = spire_ppo_loss(
                logits,
                value,
                win_logit,
                m,
                actions[ids].to(device, non_blocking=True),
                old_logp[ids].to(device, non_blocking=True),
                advantages[ids].to(device, non_blocking=True),
                returns[ids].to(device, non_blocking=True),
                win_targets[ids].to(device, non_blocking=True),
                clip=clip,
                value_coef=value_coef,
                entropy_coef=entropy_coef,
                win_aux_coef=win_aux_coef,
            )
            if target_kl > 0 and metric["approx_kl"] > target_kl:
                stopped = True
                break
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            grad_norm = torch.nn.utils.clip_grad_norm_(model.parameters(), max_grad_norm)
            optimizer.step()
            metric["grad_norm"] = float(grad_norm)
            metrics_list.append(metric)
        if stopped:
            break

    summary: dict[str, float] = (
        {k: float(np.mean([m[k] for m in metrics_list])) for k in metrics_list[0]}
        if metrics_list
        else {}
    )
    summary["samples"] = float(n)
    summary["optimizer_steps"] = float(len(metrics_list))
    summary["kl_stopped"] = float(1.0 if stopped else 0.0)
    return summary


@torch.no_grad()
def update_ema(ema_model: SpireBattleNet, live_model: SpireBattleNet, decay: float) -> None:
    for p_ema, p_live in zip(ema_model.parameters(), live_model.parameters(), strict=True):
        p_ema.mul_(decay).add_(p_live, alpha=1.0 - decay)


# ═══════════════════════════════════════════════════════════════════
# PFSP 对手池与评估助手
# ═══════════════════════════════════════════════════════════════════

class PFSPPool:
    """Prioritized Fictitious Self-Play：按 (1 - win_rate)^2 + 0.1 加权采样对手。"""

    def __init__(self, base_rule_kind: str = "rule_fast"):
        self.opponents: list[tuple[str, str]] = [(base_rule_kind, "default")]
        self.win_ema: dict[str, float] = {f"{base_rule_kind}:default": 0.5}

    def add_checkpoint(self, path: str, max_snapshots: int = 6) -> str | None:
        key = f"model:{path}"
        if key in self.win_ema:
            return None
        self.opponents.append(("model", path))
        self.win_ema[key] = 0.5
        # 保留规则基座 + 最近 N 个快照
        if len(self.opponents) > 1 + max_snapshots:
            removed = self.opponents.pop(1)
            self.win_ema.pop(f"{removed[0]}:{removed[1]}", None)
            return removed[1]
        return None

    def update_results(self, rows: list[dict], alpha: float = 0.25) -> None:
        by_opp: dict[str, list[float]] = {}
        for r in rows:
            by_opp.setdefault(r["opp_key"], []).append(float(r["score"]))
        for key, scores in by_opp.items():
            if key in self.win_ema and scores:
                mean_s = float(np.mean(scores))
                self.win_ema[key] = (1.0 - alpha) * self.win_ema[key] + alpha * mean_s

    def sample(self, rng: random.Random) -> tuple[str, str]:
        weights = []
        for kind, ref in self.opponents:
            wr = self.win_ema.get(f"{kind}:{ref}", 0.5)
            # 败率越高权重越大，规则基座至少保底 0.25 权重防忘本
            w = (1.0 - wr) ** 2 + (0.25 if kind != "model" else 0.1)
            weights.append(w)
        return rng.choices(self.opponents, weights=weights, k=1)[0]

    def sample_update_plan(self, n_pairs: int, rng: random.Random) -> list[tuple[tuple[str, str], int]]:
        """为整轮更新生成不分裂 GPU batch 的对手配额计划。

        将单轮对局划分为「规则基座配额」+「按 PFSP 权重抽中的 1 个历史快照配额」，
        跨轮次保持与逐局采样一致的历史快照分布，同时将单轮 GPU 活跃模型数压到 ≤2，
        彻底消除多快照并发时的 GPU 小批分裂。
        """
        rule_opp = self.opponents[0]
        snaps = self.opponents[1:]
        if not snaps or n_pairs <= 0:
            return [(rule_opp, n_pairs)]

        rule_wr = self.win_ema.get(f"{rule_opp[0]}:{rule_opp[1]}", 0.5)
        w_rule = (1.0 - rule_wr) ** 2 + 0.25
        snap_weights = [
            (1.0 - self.win_ema.get(f"{k}:{r}", 0.5)) ** 2 + 0.1
            for k, r in snaps
        ]
        w_snap_sum = sum(snap_weights)
        chosen_snap = rng.choices(snaps, weights=snap_weights, k=1)[0]

        if n_pairs == 1:
            opp = rule_opp if rng.random() < (w_rule / (w_rule + w_snap_sum)) else chosen_snap
            return [(opp, 1)]

        n_rule = round(n_pairs * (w_rule / (w_rule + w_snap_sum)))
        n_rule = max(1, min(n_pairs - 1, n_rule))
        return [(rule_opp, n_rule), (chosen_snap, n_pairs - n_rule)]


def _lineup_hash(matchup: tuple) -> str:
    payload = json.dumps(
        [matchup[0], matchup[1], asdict(matchup[2]), asdict(matchup[3])],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _collect_batch(pool, tasks: list[dict]) -> tuple[list[dict], list[dict], list[RestartSpec]]:
    results = pool.collect(tasks) if isinstance(pool, SpireVecWorkerPool) else pool.map(_run_one_game, tasks)
    rows: list[dict] = []
    records: list[dict] = []
    restarts: list[RestartSpec] = []
    for row, recs, rst in results:
        rows.append(row)
        if recs:
            records.extend(recs)
        if rst is not None:
            restarts.append(rst)
    return rows, records, restarts


def evaluate_suite(
    pool,
    model_path: str,
    rosters: list[tuple],
    roster_hashes: list[str],
    eval_seeds: list[tuple[int, int, int]],
    *,
    opp_spec: tuple[str, str],
    stochastic: bool,
    max_turns: int,
    gamma: float,
    gae_lambda: float,
    pbrs_scale: float,
    lives_weight: float,
    hp_weight: float,
    baseline_rows: list[dict] | None = None,
) -> tuple[list[dict], dict]:
    tasks: list[dict] = []
    for pair_id, (r_idx, b_seed, p_seed) in enumerate(eval_seeds):
        for side in ("A", "B"):
            tasks.append(
                {
                    "model_path": model_path,
                    "pair": pair_id,
                    "side": side,
                    "roster_idx": r_idx,
                    "matchup": rosters[r_idx],
                    "lineup_hash": roster_hashes[r_idx],
                    "battle_seed": b_seed,
                    "policy_seed": p_seed,
                    "max_turns": max_turns,
                    "stochastic": stochastic,
                    "record": False,
                    "opp_spec": opp_spec,
                    "gamma": gamma,
                    "gae_lambda": gae_lambda,
                    "pbrs_scale": pbrs_scale,
                    "lives_weight": lives_weight,
                    "hp_weight": hp_weight,
                    "restart": None,
                    "collect_restart": False,
                }
            )
    rows, _, _ = _collect_batch(pool, tasks)
    summary = paired_summary(rows, baseline_rows)
    summary["mean_turns"] = float(np.mean([r["turns"] for r in rows])) if rows else 0.0
    summary["mean_decisions"] = float(np.mean([r["decisions"] for r in rows])) if rows else 0.0
    return rows, summary


# ═══════════════════════════════════════════════════════════════════
# 主训练流程
# ═══════════════════════════════════════════════════════════════════

def run(args) -> dict:
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(2)
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)

    # 1. 模型初始化或续训
    if args.resume:
        model = SpireBattleNet.load(args.resume, device=args.device)
    else:
        model = SpireBattleNet(
            d_model=args.d_model,
            num_layers=args.num_layers,
            nhead=args.nhead,
            dropout=0.0,
        ).to(args.device)
    ema_model = copy.deepcopy(model).eval()
    for p in ema_model.parameters():
        p.requires_grad_(False)

    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)

    # 2. 构建训练阵容 & 留出迁移阵容
    train_rosters, transfer_rosters = build_roster_pool(
        args.roster_mode, args.num_rosters, args.seed, team_size=args.team_size
    )
    train_hashes = [_lineup_hash(m) for m in train_rosters]
    transfer_hashes = [_lineup_hash(m) for m in transfer_rosters]

    # 固定评估种子：每个训练阵容 args.eval_pairs_per_roster 对（A/B 各一局），可选上限分层抽样
    eval_seeds = [
        (r_idx, rng.randrange(1, 2**30), rng.randrange(1, 2**30))
        for r_idx in range(len(train_rosters))
        for _ in range(args.eval_pairs_per_roster)
    ]
    max_eval_pairs = int(getattr(args, "max_eval_pairs", 0))
    if max_eval_pairs > 0 and len(eval_seeds) > max_eval_pairs:
        eval_seeds = rng.sample(eval_seeds, max_eval_pairs)
    transfer_seeds = [
        (r_idx, rng.randrange(1, 2**30), rng.randrange(1, 2**30))
        for r_idx in range(len(transfer_rosters))
        for _ in range(max(1, args.eval_pairs_per_roster // 2))
    ]
    if max_eval_pairs > 0 and len(transfer_seeds) > max_eval_pairs:
        transfer_seeds = rng.sample(transfer_seeds, max_eval_pairs)

    base_path = str(out / "baseline.pt")
    model.save(base_path)

    eval_opp_kind = "rule" if args.eval_opponent == "rule" else "rule_fast"
    eval_opp_spec = (eval_opp_kind, "default")
    pfsp = PFSPPool("rule" if args.opponent == "rule" else "rule_fast")
    failure_pool: deque[RestartSpec] = deque(maxlen=256)

    manifest = {
        "config": vars(args),
        "num_params": model.num_params,
        "train_rosters": len(train_rosters),
        "transfer_rosters": len(transfer_rosters),
        "eval_pairs": len(eval_seeds),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    started = time.monotonic()
    history: list[dict] = []
    best_path = base_path
    best_score = -1.0
    total_decisions = 0

    batched_gpu_opt = getattr(args, "batched_gpu", None)
    use_vec_gpu = args.device.startswith("cuda") if batched_gpu_opt is None else bool(batched_gpu_opt)
    envs_per_worker = max(1, int(getattr(args, "envs_per_worker", 24)))
    wait_ms = float(getattr(args, "gpu_wait_ms", 1.0))

    print(
        f"[SpirePPO] params={model.num_params:,} device={args.device} workers={args.workers} "
        f"vec_gpu={use_vec_gpu} envs/w={envs_per_worker if use_vec_gpu else 1} "
        f"rosters={len(train_rosters)} opp={args.opponent} eval_opp={eval_opp_kind} "
        f"restart_frac={args.restart_frac}",
        flush=True,
    )

    pool_cm = (
        SpireVecWorkerPool(
            args.workers,
            envs_per_worker,
            args.device,
            max_batch_size=max(64, args.workers * envs_per_worker),
            wait_ms=wait_ms,
        )
        if use_vec_gpu
        else mp.get_context("spawn").Pool(processes=args.workers, initializer=_worker_init)
    )

    with pool_cm as pool:
        if use_vec_gpu:
            pool.register_model("baseline", model)
            pool.register_model("live", model)
            pool.register_model("ema", ema_model)
            pool.register_model("best", model)

        base_ref = "baseline" if use_vec_gpu else base_path
        live_ref = "live" if use_vec_gpu else base_path
        ema_ref = "ema" if use_vec_gpu else str(out / "model_ema.pt")
        best_ref = "best" if use_vec_gpu else base_path

        # 基准评估（随机初始化 / 起点权重）
        base_greedy_rows, base_greedy = evaluate_suite(
            pool,
            base_ref,
            train_rosters,
            train_hashes,
            eval_seeds,
            opp_spec=eval_opp_spec,
            stochastic=False,
            max_turns=args.max_turns,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            pbrs_scale=args.pbrs_scale,
            lives_weight=args.pbrs_lives,
            hp_weight=args.pbrs_hp,
        )
        base_sampled_rows, base_sampled = evaluate_suite(
            pool,
            base_ref,
            train_rosters,
            train_hashes,
            eval_seeds,
            opp_spec=eval_opp_spec,
            stochastic=True,
            max_turns=args.max_turns,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            pbrs_scale=args.pbrs_scale,
            lives_weight=args.pbrs_lives,
            hp_weight=args.pbrs_hp,
        )
        best_score = base_greedy["score"]
        print(
            f"[Baseline] greedy={base_greedy['score']:.3f} {base_greedy['ci95']} "
            f"(W/D/L={base_greedy['wins']}/{base_greedy['draws']}/{base_greedy['losses']}) | "
            f"sampled={base_sampled['score']:.3f} | turns={base_greedy['mean_turns']:.1f}",
            flush=True,
        )

        current_path = base_path
        for step in range(1, args.updates + 1):
            frac = (step - 1) / max(1, args.updates - 1) if args.updates > 1 else 0.0
            cur_lr = args.lr * (1.0 - 0.8 * frac)
            for pg in optimizer.param_groups:
                pg["lr"] = cur_lr
            cur_ent = args.entropy_coef + (args.entropy_min - args.entropy_coef) * frac

            # 组装本轮采样任务（完整局 + 失败驱动重启局）
            n_pairs = max(1, args.games_per_update // 2)
            if args.opponent == "pfsp":
                opp_schedule = [
                    opp
                    for opp, cnt in pfsp.sample_update_plan(n_pairs, rng)
                    for _ in range(cnt)
                ]
            elif args.opponent == "rule":
                opp_schedule = [("rule", "default")] * n_pairs
            else:
                opp_schedule = [("rule_fast", "default")] * n_pairs

            tasks: list[dict] = []
            for p_idx in range(n_pairs):
                r_idx = (step * n_pairs + p_idx) % len(train_rosters)
                b_seed = rng.randrange(1, 2**30)
                p_seed = rng.randrange(1, 2**30)
                opp_spec = opp_schedule[p_idx]

                for side in ("A", "B"):
                    use_rst = (
                        args.restart_frac > 0
                        and len(failure_pool) > 0
                        and rng.random() < args.restart_frac
                        and opp_spec[0] != "model"
                    )
                    rst_obj = rng.choice(failure_pool) if use_rst else None
                    if rst_obj is not None:
                        use_r_idx = rst_obj.roster_idx
                        use_b_seed = rst_obj.battle_seed
                        use_side = rst_obj.side
                    else:
                        use_r_idx = r_idx
                        use_b_seed = b_seed
                        use_side = side

                    tasks.append(
                        {
                            "model_path": live_ref,
                            "pair": p_idx,
                            "side": use_side,
                            "roster_idx": use_r_idx,
                            "matchup": train_rosters[use_r_idx],
                            "lineup_hash": train_hashes[use_r_idx],
                            "battle_seed": use_b_seed,
                            "policy_seed": p_seed ^ (0 if side == "A" else 0x13579),
                            "max_turns": args.max_turns,
                            "stochastic": True,
                            "record": True,
                            "opp_spec": opp_spec,
                            "gamma": args.gamma,
                            "gae_lambda": args.gae_lambda,
                            "pbrs_scale": args.pbrs_scale,
                            "lives_weight": args.pbrs_lives,
                            "hp_weight": args.pbrs_hp,
                            "restart": rst_obj,
                            "collect_restart": (rst_obj is None and args.restart_frac > 0 and opp_spec[0] != "model"),
                        }
                    )

            t0 = time.monotonic()
            rows, records, new_restarts = _collect_batch(pool, tasks)
            rollout_s = time.monotonic() - t0
            total_decisions += len(records)
            sps = len(records) / max(rollout_s, 1e-6)

            for rst in new_restarts:
                failure_pool.append(rst)
            if args.opponent == "pfsp":
                pfsp.update_results(rows)

            t1 = time.monotonic()
            upd = ppo_update(
                model,
                optimizer,
                records,
                device=args.device,
                epochs=args.epochs,
                batch_size=args.batch_size,
                clip=args.clip,
                value_coef=args.value_coef,
                entropy_coef=cur_ent,
                win_aux_coef=args.win_aux_coef,
                target_kl=args.target_kl,
            )
            update_s = time.monotonic() - t1

            if step == 1:
                ema_model.load_state_dict(model.state_dict())
            else:
                update_ema(ema_model, model, args.ema_decay)

            current_path = str(out / f"update_{step:02d}.pt")
            model.save(current_path)
            ema_path = str(out / "model_ema.pt")
            ema_model.save(ema_path)

            if use_vec_gpu:
                pool.register_model("live", model)
                pool.register_model("ema", ema_model)
            else:
                live_ref = current_path
                ema_ref = ema_path

            if args.opponent == "pfsp" and step % max(2, args.eval_every) == 0:
                snap_ref = f"snap_{step:03d}" if use_vec_gpu else current_path
                if use_vec_gpu:
                    pool.register_model(snap_ref, model)
                evicted = pfsp.add_checkpoint(snap_ref)
                if use_vec_gpu and evicted is not None:
                    pool.unregister_model(evicted)

            train_wr = float(np.mean([r["score"] for r in rows])) if rows else 0.0
            rst_count = sum(1 for r in rows if r["used_restart"])
            entry = {
                "step": step,
                "train_score": train_wr,
                "decisions": len(records),
                "total_decisions": total_decisions,
                "sps": sps,
                "rollout_s": rollout_s,
                "update_s": update_s,
                "restarts_used": rst_count,
                "failure_pool": len(failure_pool),
                "lr": cur_lr,
                "entropy_coef": cur_ent,
                "update": upd,
            }

            if step % args.eval_every == 0 or step == args.updates:
                _, ev_live = evaluate_suite(
                    pool,
                    live_ref,
                    train_rosters,
                    train_hashes,
                    eval_seeds,
                    opp_spec=eval_opp_spec,
                    stochastic=False,
                    max_turns=args.max_turns,
                    gamma=args.gamma,
                    gae_lambda=args.gae_lambda,
                    pbrs_scale=args.pbrs_scale,
                    lives_weight=args.pbrs_lives,
                    hp_weight=args.pbrs_hp,
                    baseline_rows=base_greedy_rows,
                )
                _, ev_ema = evaluate_suite(
                    pool,
                    ema_ref,
                    train_rosters,
                    train_hashes,
                    eval_seeds,
                    opp_spec=eval_opp_spec,
                    stochastic=False,
                    max_turns=args.max_turns,
                    gamma=args.gamma,
                    gae_lambda=args.gae_lambda,
                    pbrs_scale=args.pbrs_scale,
                    lives_weight=args.pbrs_lives,
                    hp_weight=args.pbrs_hp,
                    baseline_rows=base_greedy_rows,
                )
                entry["eval_live_greedy"] = ev_live
                entry["eval_ema_greedy"] = ev_ema

                if ev_live["score"] > best_score:
                    best_score = ev_live["score"]
                    best_path = str(out / "model_best.pt")
                    model.save(best_path)
                    if use_vec_gpu:
                        pool.register_model("best", model)
                    else:
                        best_ref = best_path
                if ev_ema["score"] > best_score:
                    best_score = ev_ema["score"]
                    best_path = str(out / "model_best.pt")
                    ema_model.save(best_path)
                    if use_vec_gpu:
                        pool.register_model("best", ema_model)
                    else:
                        best_ref = best_path

                print(
                    f"[Step {step:02d}/{args.updates}] train={train_wr:.3f} sps={sps:.0f} "
                    f"rst={rst_count}/{len(rows)} pool={len(failure_pool)} | "
                    f"H={upd.get('entropy', 0):.2f} vL={upd.get('value_loss', 0):.3f} "
                    f"wAcc={upd.get('win_acc', 0):.2f} | "
                    f"EVAL live={ev_live['score']:.3f} (Δ={ev_live['delta']:+.3f}) "
                    f"ema={ev_ema['score']:.3f} (Δ={ev_ema['delta']:+.3f})",
                    flush=True,
                )
            else:
                print(
                    f"[Step {step:02d}/{args.updates}] train={train_wr:.3f} sps={sps:.0f} "
                    f"rst={rst_count}/{len(rows)} pool={len(failure_pool)} | "
                    f"H={upd.get('entropy', 0):.2f} vL={upd.get('value_loss', 0):.3f} "
                    f"wAcc={upd.get('win_acc', 0):.2f} steps={int(upd.get('optimizer_steps', 0))}",
                    flush=True,
                )
            history.append(entry)

        # 最终全面评估（best checkpoint：greedy + sampled + transfer + 可选强规划对手）
        _, final_greedy = evaluate_suite(
            pool,
            best_ref,
            train_rosters,
            train_hashes,
            eval_seeds,
            opp_spec=eval_opp_spec,
            stochastic=False,
            max_turns=args.max_turns,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            pbrs_scale=args.pbrs_scale,
            lives_weight=args.pbrs_lives,
            hp_weight=args.pbrs_hp,
            baseline_rows=base_greedy_rows,
        )
        _, final_sampled = evaluate_suite(
            pool,
            best_ref,
            train_rosters,
            train_hashes,
            eval_seeds,
            opp_spec=eval_opp_spec,
            stochastic=True,
            max_turns=args.max_turns,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            pbrs_scale=args.pbrs_scale,
            lives_weight=args.pbrs_lives,
            hp_weight=args.pbrs_hp,
            baseline_rows=base_sampled_rows,
        )

        transfer_report = None
        if transfer_rosters and transfer_seeds:
            t_base_rows, t_base = evaluate_suite(
                pool,
                base_ref,
                transfer_rosters,
                transfer_hashes,
                transfer_seeds,
                opp_spec=eval_opp_spec,
                stochastic=False,
                max_turns=args.max_turns,
                gamma=args.gamma,
                gae_lambda=args.gae_lambda,
                pbrs_scale=args.pbrs_scale,
                lives_weight=args.pbrs_lives,
                hp_weight=args.pbrs_hp,
            )
            _, t_best = evaluate_suite(
                pool,
                best_ref,
                transfer_rosters,
                transfer_hashes,
                transfer_seeds,
                opp_spec=eval_opp_spec,
                stochastic=False,
                max_turns=args.max_turns,
                gamma=args.gamma,
                gae_lambda=args.gae_lambda,
                pbrs_scale=args.pbrs_scale,
                lives_weight=args.pbrs_lives,
                hp_weight=args.pbrs_hp,
                baseline_rows=t_base_rows,
            )
            transfer_report = {"baseline": t_base, "best": t_best}

        gpu_stats = None
        if use_vec_gpu:
            batches = pool.server.total_batches
            items = pool.server.total_items
            gpu_stats = {
                "batches": batches,
                "items": items,
                "avg_batch": (items / batches) if batches > 0 else 0.0,
                "gpu_infer_s": pool.server.total_gpu_s,
            }

    report = {
        "best_checkpoint": best_path,
        "elapsed_s": time.monotonic() - started,
        "total_decisions": total_decisions,
        "vec_gpu": use_vec_gpu,
        "gpu_infer_stats": gpu_stats,
        "baseline_greedy": base_greedy,
        "baseline_sampled": base_sampled,
        "final_greedy": final_greedy,
        "final_sampled": final_sampled,
        "transfer_greedy": transfer_report,
        "history": history,
    }
    (out / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    gpu_note = (
        f" | gpu_bs={gpu_stats['avg_batch']:.1f} ({gpu_stats['gpu_infer_s']:.1f}s)"
        if gpu_stats
        else ""
    )
    print(
        f"[Done] {report['elapsed_s']:.1f}s | decisions={total_decisions}{gpu_note} | "
        f"best greedy={final_greedy['score']:.3f} (Δ={final_greedy['delta']:+.3f}, CI={final_greedy['delta_ci95']}) | "
        f"sampled={final_sampled['score']:.3f} (Δ={final_sampled['delta']:+.3f})"
        + (
            f" | transfer={transfer_report['best']['score']:.3f} (Δ={transfer_report['best']['delta']:+.3f})"
            if transfer_report
            else ""
        ),
        flush=True,
    )
    return report


def main():
    parser = argparse.ArgumentParser(description="SpireNet/AlphaDefect 风格无搜索 PPO 训练")
    parser.add_argument("--out", required=True, help="输出实验目录")
    parser.add_argument("--resume", default="", help="可选：从已有 SpireBattleNet 检查点续训")
    parser.add_argument("--roster-mode", choices=["meta_mirror", "meta_cross", "random_mirror", "random_6v6"], default="meta_mirror")
    parser.add_argument("--num-rosters", type=int, default=4)
    parser.add_argument("--team-size", type=int, default=6)
    parser.add_argument("--opponent", choices=["rule_fast", "rule", "pfsp"], default="rule_fast")
    parser.add_argument("--eval-opponent", choices=["rule_fast", "rule"], default="rule_fast")
    parser.add_argument("--updates", type=int, default=20)
    parser.add_argument("--games-per-update", type=int, default=48)
    parser.add_argument("--eval-pairs-per-roster", type=int, default=6)
    parser.add_argument("--max-eval-pairs", type=int, default=0, help="评估配对总数上限（0=不限，meta_cross 大阵容推荐设 48-64）")
    parser.add_argument("--eval-every", type=int, default=4)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--envs-per-worker", type=int, default=24, help="每个 worker 内协作并发对局数（方案 C VecEnv）")
    parser.add_argument("--gpu-wait-ms", type=float, default=1.0, help="GPU 推理服务器合并多 worker 请求的等待窗口（毫秒）")
    parser.add_argument("--batched-gpu", dest="batched_gpu", action="store_true", default=None, help="强制开启 SharedMemory 批量推理服务")
    parser.add_argument("--no-batched-gpu", dest="batched_gpu", action="store_false", help="关闭批量推理，退回逐 worker CPU 推理")
    parser.add_argument("--d-model", type=int, default=128)
    parser.add_argument("--num-layers", type=int, default=3)
    parser.add_argument("--nhead", type=int, default=4)
    parser.add_argument("--epochs", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--clip", type=float, default=0.2)
    parser.add_argument("--value-coef", type=float, default=0.5)
    parser.add_argument("--entropy-coef", type=float, default=0.02)
    parser.add_argument("--entropy-min", type=float, default=0.005)
    parser.add_argument("--win-aux-coef", type=float, default=0.25)
    parser.add_argument("--target-kl", type=float, default=0.05)
    parser.add_argument("--gamma", type=float, default=0.99)
    parser.add_argument("--gae-lambda", type=float, default=0.95)
    parser.add_argument("--pbrs-scale", type=float, default=1.0)
    parser.add_argument("--pbrs-lives", type=float, default=0.4)
    parser.add_argument("--pbrs-hp", type=float, default=0.2)
    parser.add_argument("--ema-decay", type=float, default=0.92)
    parser.add_argument("--restart-frac", type=float, default=0.35)
    parser.add_argument("--max-turns", type=int, default=80)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    args = parser.parse_args()

    os.environ["PYTHONHASHSEED"] = str(args.seed)
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["ROCO_SELFPLAY_GAME"] = "python"
    run(args)


if __name__ == "__main__":
    main()
