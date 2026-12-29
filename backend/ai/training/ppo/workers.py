"""backend/ai/training/ppo/workers.py — Spire PPO 采样 Worker 与常驻 VecEnv 进程池。"""

from __future__ import annotations

import gc
import multiprocessing as mp
import os
import queue
import random
import sys
import threading
import time
import traceback
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import numpy as np

from backend.ai.heuristic.agent_v2 import SpriteStrategy, TeamStrategy
from backend.ai.models.spire.spire_vec_server import (
    CooperativeVecBatcher,
    SpireGPUInferenceServer,
    SpireSharedBuffer,
    VecRemoteEvaluator,
)
from backend.ai.training.ppo.agents import (
    FrozenRuleAgent,
    FrozenRuleAgentV3,
    RestartSpec,
    SpirePolicyAgent,
    _ActionRecorder,
    _build_battle_with_lives,
    _OppActionTracker,
    _ReplayAgent,
    battle_hp_alive_snapshot,
    compute_episode_gae,
    label_opponent_actions,
    label_short_horizon_targets,
    pick_failure_restart_turn,
    terminal_result,
)
from backend.sim.factory import SimFactory

if TYPE_CHECKING:
    from backend.ai.models.spire.spire_model import SpireBattleNet
    from backend.ai.search.evaluator import TorchEvaluator

_WORKER: dict = {}

_BLAS_THREAD_ENV_KEYS = (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)


def _worker_init():
    import torch

    torch.set_num_threads(1)
    _WORKER["factory"] = SimFactory()
    _WORKER["models"] = {}


def _get_evaluator(path: str) -> TorchEvaluator:
    cache = _WORKER["models"]
    ev = cache.get(path)
    if ev is None:
        from backend.ai.models.spire.spire_model import SpireBattleNet
        from backend.ai.search.evaluator import TorchEvaluator

        if len(cache) >= 8:
            cache.clear()
        model = SpireBattleNet.load(path, device="cpu")
        ev = TorchEvaluator(model, "cpu")
        cache[path] = ev
    return ev


def _make_opponent(
    opp_spec: tuple[str, str],
    side: str,
    player,
    policy_seed: int,
    eval_factory,
    *,
    fog_of_war: bool = False,
    seen_opp_sprites: set[int] | None = None,
):
    kind, ref = opp_spec
    if kind == "rule_fast":
        strat = TeamStrategy(default=SpriteStrategy(plan_depth=0))
        return FrozenRuleAgent(side, player, strategy=strat)
    if kind == "rule":
        return FrozenRuleAgent(side, player)
    if kind == "rule_v2_plan":
        strat = TeamStrategy(default=SpriteStrategy(plan_depth=1, plan_responses=3))
        return FrozenRuleAgent(side, player, strategy=strat)
    if kind in ("turtle_counter", "style_turtle_counter"):
        strat = TeamStrategy(
            default=SpriteStrategy(
                defend_threshold=0.30,
                status_counter=True,
                plan_depth=1,
                plan_responses=3,
            )
        )
        return FrozenRuleAgent(side, player, strategy=strat)
    if kind in ("adaptive_counter", "style_adaptive_counter"):
        from backend.ai.benchmark.specs import AdaptiveCounterAgent

        return AdaptiveCounterAgent(side, player, prior_strength=3.0, defend_threshold=0.25)
    if kind == "rule_v3":
        return FrozenRuleAgentV3(side, player)
    if kind == "model":
        ev = eval_factory(ref)
        return SpirePolicyAgent(
            side,
            player,
            ev,
            stochastic=True,
            record=False,
            rng=np.random.default_rng(policy_seed),
            fog_of_war=fog_of_war,
            seen_opp_sprites=seen_opp_sprites,
        )
    raise ValueError(f"Unknown opponent spec: {opp_spec}")


class _ScenarioObserver:
    """轻量因果观察包装器：记录己方最近一次行动类别，供回合结算后通知自适应对手。"""

    def __init__(self, inner, player):
        self.inner = inner
        self.player = player
        self.team = inner.team
        self.last_turn_scenario: str = ""

    def choose_lead(self, battle) -> int:
        return self.inner.choose_lead(battle)

    def choose_replacement(self, battle) -> int:
        return self.inner.choose_replacement(battle)

    def choose_action(self, battle):
        act = self.inner.choose_action(battle)
        kind = getattr(act, "kind", "")
        if kind == "switch":
            self.last_turn_scenario = "switch"
        elif kind == "gather":
            self.last_turn_scenario = "gather"
        elif kind == "skill":
            active = self.player.active
            idx = getattr(act, "skill_index", -1)
            sc = "attack"
            if active is not None and 0 <= idx < len(active.skills):
                bs = active.skills[idx]
                if getattr(bs, "is_defense", False):
                    sc = "defense"
                elif not getattr(bs, "is_attack", True):
                    sc = "status"
            self.last_turn_scenario = sc
        else:
            self.last_turn_scenario = ""
        return act

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


def _run_one_game_core(
    task: dict,
    factory: SimFactory,
    eval_factory,
) -> tuple[dict, list[dict], RestartSpec | None]:
    from backend.ai.training.ppo.rust_env import _run_one_game_rust, should_use_rust_env

    if should_use_rust_env(task):
        return _run_one_game_rust(task, factory, eval_factory)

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
    switch_ping_pong_penalty: float = float(task.get("switch_ping_pong_penalty", 0.0))
    raw_streak_pen = task.get("switch_streak_penalty")
    switch_streak_penalty: float | None = None if raw_streak_pen is None else float(raw_streak_pen)
    switch_penalty_cap: float = float(task.get("switch_penalty_cap", 0.5))
    lives_w: float = task["lives_weight"]
    hp_w: float = task["hp_weight"]
    restart: RestartSpec | None = task.get("restart")
    collect_restart: bool = bool(task.get("collect_restart", False))
    fog_of_war: bool = bool(task.get("fog_of_war", False))
    record_full_state: bool = bool(task.get("record_full_state", False))
    lead_a: int = int(restart.lead_a if restart is not None else task.get("lead_a", 0))
    lead_b: int = int(restart.lead_b if restart is not None else task.get("lead_b", 0))

    random.seed(battle_seed)
    battle = _build_battle_with_lives(factory, matchup, lead_a=lead_a, lead_b=lead_b)
    used_restart = False
    seen_a_of_b: set[int] = set()
    seen_b_of_a: set[int] = set()

    def _record_active_seen(b) -> None:
        if b.player_b.active is not None:
            seen_a_of_b.add(id(b.player_b.active))
        if b.player_a.active is not None:
            seen_b_of_a.add(id(b.player_a.active))

    if fog_of_war:
        _record_active_seen(battle)

    if restart is not None and restart.restart_turn > 0:
        replay_a = _ReplayAgent("A", battle.player_a, restart.actions_a, restart.repl_a)
        replay_b = _ReplayAgent("B", battle.player_b, restart.actions_b, restart.repl_b)
        ok = True
        for _ in range(restart.restart_turn):
            if battle.is_finished:
                ok = False
                break
            battle.execute_turn_headless(replay_a, replay_b)
            if fog_of_war:
                _record_active_seen(battle)
            if replay_a.exhausted or replay_b.exhausted:
                ok = False
                break
        if ok and not battle.is_finished:
            used_restart = True
        else:
            random.seed(battle_seed)
            battle = _build_battle_with_lives(factory, matchup, lead_a=lead_a, lead_b=lead_b)
            seen_a_of_b.clear()
            seen_b_of_a.clear()
            if fog_of_war:
                _record_active_seen(battle)

    player = battle.player_a if side == "A" else battle.player_b
    opp_player = battle.player_b if side == "A" else battle.player_a
    learner_seen = seen_a_of_b if side == "A" else seen_b_of_a
    opp_seen = seen_b_of_a if side == "A" else seen_a_of_b

    learner = SpirePolicyAgent(
        side,
        player,
        evaluator,
        stochastic=stochastic,
        record=record,
        rng=np.random.default_rng(policy_seed),
        lives_weight=lives_w,
        hp_weight=hp_w,
        fog_of_war=fog_of_war,
        record_full_state=(record and record_full_state),
        seen_opp_sprites=learner_seen if fog_of_war else None,
    )
    opponent = _make_opponent(
        opp_spec,
        opp_side,
        opp_player,
        policy_seed ^ 0x5A5A5A,
        eval_factory,
        fog_of_war=fog_of_war,
        seen_opp_sprites=opp_seen if fog_of_war else None,
    )

    opp_tracker = _OppActionTracker(opponent) if record else None
    opp_agent = opp_tracker if opp_tracker is not None else opponent
    opp_obs_hook = getattr(opponent, "on_turn_observed", None)
    learner_obs = _ScenarioObserver(learner, player) if callable(opp_obs_hook) else None
    learner_agent = learner_obs if learner_obs is not None else learner

    rec_a = rec_b = None
    if collect_restart and not used_restart:
        if side == "A":
            rec_a = _ActionRecorder(learner_agent)
            rec_b = _ActionRecorder(opp_agent)
        else:
            rec_a = _ActionRecorder(opp_agent)
            rec_b = _ActionRecorder(learner_agent)
        agent_a, agent_b = rec_a, rec_b
    else:
        agent_a, agent_b = (learner_agent, opp_agent) if side == "A" else (opp_agent, learner_agent)

    started = time.monotonic()
    turn_snaps: dict[int, tuple[float, float, float, float]] = {}
    while not battle.is_finished and battle.turn < max_turns:
        battle.execute_turn_headless(agent_a, agent_b)
        if learner_obs is not None and learner_obs.last_turn_scenario:
            opp_obs_hook(int(battle.turn), learner_obs.last_turn_scenario)
        if record:
            turn_snaps[int(battle.turn)] = battle_hp_alive_snapshot(battle, side)

    reward, reason = terminal_result(battle, side)
    if reason == "draw_or_cap":
        reason = "turn_cap" if battle.turn >= max_turns else "stalemate"

    if record and learner.records:
        if opp_tracker is not None:
            label_opponent_actions(
                learner.records, opp_tracker.turn_actions, fog_of_war=fog_of_war
            )
        label_short_horizon_targets(
            learner.records,
            turn_snaps,
            final_turn=int(battle.turn),
            final_snap=battle_hp_alive_snapshot(battle, side),
            is_decisive=(reason == "decisive"),
        )
        is_truncated = (reason == "turn_cap") and (not battle.is_finished)
        boot_val = 0.0
        phi_final: float | None = None
        if is_truncated:
            boot_val, phi_final, final_full_state = learner.evaluate_terminal_bootstrap(battle)
            if final_full_state is not None:
                learner.records[-1]["final_full_state"] = final_full_state
        compute_episode_gae(
            learner.records,
            reward,
            gamma=gamma,
            gae_lambda=gae_lambda,
            pbrs_scale=pbrs_scale,
            switch_ping_pong_penalty=switch_ping_pong_penalty,
            switch_streak_penalty=switch_streak_penalty,
            switch_penalty_cap=switch_penalty_cap,
            truncated=is_truncated,
            bootstrap_value=boot_val,
            final_potential=phi_final,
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
            lead_a=lead_a,
            lead_b=lead_b,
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
    """常驻 VecEnv worker 进程：附着 SharedMemory，按批并发推进 E 局对局。

    注意：本 worker 仅执行纯 Python/NumPy 引擎仿真与编码，推理全部经 SharedMemory
    交给主进程 GPU 服务器；严禁在此处 import torch，避免 Windows spawn 子进程额外占用
    ~750 MB/worker 的私有虚拟提交内存。
    """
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
    reply_timeout_s = float(connect_info.get("reply_timeout_s", 300.0))
    stuck_timeout_s = float(connect_info.get("stuck_timeout_s", 90.0))
    chunk_count = 0

    try:
        while True:
            chunk = cmd_q.get()
            if chunk is None:
                break
            if not chunk:
                res_q.put((True, []))
                continue

            n_slots = min(envs_per_worker, len(chunk))
            batcher = CooperativeVecBatcher(
                worker_id,
                shm_buf,
                req_q,
                reply_conn,
                active_count=n_slots,
                reply_timeout_s=reply_timeout_s,
            )
            outputs: list[Any] = [None] * len(chunk)
            cursor = [0]
            err_tb: list[str] = []
            slot_tids: dict[int, int] = {}
            slot_meta: dict[int, str] = {}
            last_beat = [time.monotonic()]
            stop_mon = threading.Event()

            orig_eval = batcher.evaluate

            def _beat_eval(slot, model_id, state, mask, _orig=orig_eval, _beat=last_beat):
                _beat[0] = time.monotonic()
                res = _orig(slot, model_id, state, mask)
                _beat[0] = time.monotonic()
                return res

            batcher.evaluate = _beat_eval  # type: ignore[method-assign]

            def _stuck_monitor(
                _stop=stop_mon,
                _beat=last_beat,
                _tids=slot_tids,
                _meta=slot_meta,
                _wid=worker_id,
                _limit=stuck_timeout_s,
                _res_q=res_q,
            ) -> None:
                if _limit <= 0:
                    return
                poll_s = min(5.0, max(0.2, _limit / 4.0))
                while not _stop.wait(poll_s):
                    idle = time.monotonic() - _beat[0]
                    if idle >= _limit:
                        frames = sys._current_frames()
                        lines = [
                            f"VecEnv worker {_wid} stuck for {idle:.1f}s without eval/game progress",
                            f"active_slots={_meta}",
                        ]
                        spinning = []
                        for s_idx, tid in sorted(_tids.items()):
                            fr = frames.get(tid)
                            if fr is None:
                                continue
                            st = "".join(traceback.format_stack(fr))
                            if (
                                "cond.wait" not in st
                                and "acquire_exec" not in st
                                and "_exec_lock.acquire" not in st
                            ):
                                spinning.append(
                                    f"--- SPINNING slot={s_idx} tid={tid} meta={_meta.get(s_idx)} ---\n{st}"
                                )
                        if spinning:
                            lines.extend(spinning)
                        else:
                            for s_idx, tid in sorted(_tids.items()):
                                fr = frames.get(tid)
                                if fr is not None:
                                    lines.append(
                                        f"--- slot={s_idx} tid={tid} meta={_meta.get(s_idx)} ---\n"
                                        + "".join(traceback.format_stack(fr))
                                    )
                        dump = "\n".join(lines)
                        with suppress(Exception):
                            sys.stderr.write(dump + "\n")
                            sys.stderr.flush()
                        with suppress(Exception):
                            _res_q.put((False, dump))
                            time.sleep(0.5)
                        os._exit(99)

            mon_thread = threading.Thread(target=_stuck_monitor, daemon=True)
            mon_thread.start()

            def _slot_runner(
                slot: int,
                _chunk=chunk,
                _batcher=batcher,
                _outputs=outputs,
                _cursor=cursor,
                _err_tb=err_tb,
                _tids=slot_tids,
                _meta=slot_meta,
                _beat=last_beat,
            ) -> None:
                _tids[slot] = threading.get_ident()
                _batcher.acquire_exec()
                exc: BaseException | None = None
                try:
                    while True:
                        if _batcher.error is not None or _cursor[0] >= len(_chunk):
                            break
                        idx = _cursor[0]
                        _cursor[0] += 1
                        t_info = _chunk[idx]
                        _meta[slot] = (
                            f"r={t_info.get('roster_idx')} bseed={t_info.get('battle_seed')} "
                            f"pseed={t_info.get('policy_seed')} side={t_info.get('side')} "
                            f"opp={t_info.get('opp_spec')} la={t_info.get('lead_a', 0)} lb={t_info.get('lead_b', 0)}"
                        )
                        _beat[0] = time.monotonic()
                        _outputs[idx] = _run_one_game_core(
                            t_info,
                            factory,
                            lambda ref, _s=slot, _b=_batcher: VecRemoteEvaluator(_b, _s, ref),
                        )
                        _beat[0] = time.monotonic()
                except BaseException as err:
                    exc = err
                    if not _err_tb:
                        _err_tb.append(traceback.format_exc())
                finally:
                    _meta.pop(slot, None)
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
            stop_mon.set()

            err = batcher.error
            if err is not None:
                res_q.put((False, err_tb[0] if err_tb else repr(err)))
                break
            res_q.put((True, outputs))
            del outputs, chunk, batcher, threads
            chunk_count += 1
            if chunk_count % 16 == 0:
                gc.collect()
    finally:
        with suppress(Exception):
            reply_conn.close()
        shm_buf.close(unlink=False)


class SpireVecWorkerPool:
    """主进程 GPU 批量推理服务器 + W 个常驻 VecEnv worker 进程池。"""

    def __init__(
        self,
        num_workers: int,
        envs_per_worker: int,
        device: str,
        *,
        max_batch_size: int = 256,
        wait_ms: float = 0.8,
        reply_timeout_s: float = 300.0,
        collect_timeout_s: float = 600.0,
    ):
        self.num_workers = max(1, int(num_workers))
        self.envs_per_worker = max(1, int(envs_per_worker))
        self.device = device
        self._collect_timeout_s = max(1.0, float(collect_timeout_s))
        self._ctx = mp.get_context("spawn")
        self.server = SpireGPUInferenceServer(
            self.num_workers,
            self.envs_per_worker,
            self.device,
            ctx=self._ctx,
            max_batch_size=max_batch_size,
            wait_ms=wait_ms,
            reply_timeout_s=reply_timeout_s,
        )
        self._cmd_qs: list = []
        self._res_qs: list = []
        self._procs: list = []

    def __enter__(self) -> SpireVecWorkerPool:
        # 限制子进程 BLAS 线程池为 1，防止 OpenBLAS 在每个 Windows spawn worker 内预留 ~620 MB 私有提交内存
        saved_env: dict[str, str | None] = {}
        for k in _BLAS_THREAD_ENV_KEYS:
            saved_env[k] = os.environ.get(k)
            os.environ[k] = "1"
        try:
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
        finally:
            for k, prev in saved_env.items():
                if prev is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prev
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

    @staticmethod
    def _partition_weighted_chunks(tasks: list[dict], n_active: int) -> list[list[tuple[int, dict]]]:
        """按估算单局工时切分连续块：慢规划规则与快自博弈工时均衡，且同模型保持连续不分裂批。"""
        weights = [
            6.0
            if t.get("opp_spec", ("rule_fast", ""))[0]
            in ("rule", "rule_v3", "rule_v2_plan", "turtle_counter", "style_turtle_counter")
            else 1.0
            for t in tasks
        ]
        if n_active <= 1 or len(set(weights)) <= 1:
            base_size, rem = divmod(len(tasks), n_active)
            chunks: list[list[tuple[int, dict]]] = []
            cursor = 0
            for wid in range(n_active):
                sz = base_size + (1 if wid < rem else 0)
                chunks.append([(i, tasks[i]) for i in range(cursor, cursor + sz)])
                cursor += sz
            return chunks

        total_w = sum(weights)
        chunks = []
        cursor = 0
        rem_w = total_w
        n = len(tasks)
        for wid in range(n_active):
            slots_left = n_active - wid
            if slots_left == 1:
                chunks.append([(i, tasks[i]) for i in range(cursor, n)])
                break
            target = rem_w / slots_left
            cur: list[tuple[int, dict]] = []
            acc = 0.0
            max_end = n - (slots_left - 1)
            while cursor < max_end:
                w = weights[cursor]
                if cur and acc + w > target and (acc + w - target) > (target - acc):
                    break
                cur.append((cursor, tasks[cursor]))
                acc += w
                cursor += 1
                if acc >= target:
                    break
            chunks.append(cur)
            rem_w -= acc
        return chunks

    def collect(self, tasks: list[dict]) -> list[tuple[dict, list[dict], RestartSpec | None]]:
        if not tasks:
            return []
        min_per_worker = min(8, self.envs_per_worker)
        n_active = min(self.num_workers, max(1, (len(tasks) + min_per_worker - 1) // min_per_worker))
        chunks = self._partition_weighted_chunks(tasks, n_active)

        self.server.set_expected_workers(n_active)
        for wid, pairs in enumerate(chunks):
            self._cmd_qs[wid].put([t for _, t in pairs])

        ordered: list[Any] = [None] * len(tasks)
        pending: set[int] = set(range(n_active))
        deadline = time.monotonic() + self._collect_timeout_s
        while pending:
            if self.server.error is not None:
                raise RuntimeError(
                    f"SpireGPUInferenceServer crashed during collect: {self.server.error!r}"
                ) from self.server.error
            progressed = False
            for wid in list(pending):
                try:
                    ok, payload = self._res_qs[wid].get_nowait()
                except queue.Empty:
                    proc = self._procs[wid]
                    if not proc.is_alive():
                        try:
                            ok, payload = self._res_qs[wid].get(timeout=0.5)
                        except queue.Empty:
                            raise RuntimeError(
                                f"VecEnv worker {wid} died unexpectedly (exitcode={proc.exitcode})"
                            ) from None
                    else:
                        continue
                pending.remove(wid)
                progressed = True
                if not ok:
                    raise RuntimeError(f"VecEnv worker {wid} failed: {payload}")
                for (orig_idx, _), res in zip(chunks[wid], payload, strict=True):
                    ordered[orig_idx] = res
            if not pending:
                break
            if time.monotonic() >= deadline:
                alive_map = {wid: self._procs[wid].is_alive() for wid in sorted(pending)}
                raise TimeoutError(
                    f"SpireVecWorkerPool.collect timed out after {self._collect_timeout_s:.1f}s "
                    f"(pending workers={alive_map}, server_err={self.server.error!r})"
                )
            if not progressed:
                first_wid = min(pending)
                try:
                    ok, payload = self._res_qs[first_wid].get(timeout=0.5)
                except queue.Empty:
                    continue
                pending.remove(first_wid)
                if not ok:
                    raise RuntimeError(f"VecEnv worker {first_wid} failed: {payload}")
                for (orig_idx, _), res in zip(chunks[first_wid], payload, strict=True):
                    ordered[orig_idx] = res
        return ordered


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
