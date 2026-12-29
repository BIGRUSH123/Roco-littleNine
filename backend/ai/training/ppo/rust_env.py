"""backend/ai/training/ppo/rust_env.py — Spire PPO 的 Rust 对局环境与编码器集成。

当 `opp_spec[0] == "model"` 且启用 `use_rust_env`（或环境变量 `ROCO_PPO_ENGINE=rust`）时，
由 `roco_engine.RustBattleEnv` 在释放 GIL 的原生代码中执行回合模拟、合法动作掩码、
16 键 Spire 状态编码与势能计算，神经网络推理仍沿用原有 `eval_factory`
（支持单进程 `TorchEvaluator` 与常驻 VecEnv SharedMemory `VecRemoteEvaluator`）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

import numpy as np

from backend.ai.models.spire.spire_encoder import (
    _build_entity_vocabs,
    _get_species_stab_priors,
)
from backend.ai.training.ppo.agents import (
    RestartSpec,
    _rotate_lead,
    compute_episode_gae,
    label_opponent_actions,
    label_short_horizon_targets,
)
from backend.ai.training.ppo.rust_selfplay_hook import _build_spec_from_teams
from backend.sim.factory import SimFactory

_VOCABS_LOCK = threading.Lock()
_VOCABS_READY = False

_STAB_CAT_MAP = {"phys": 0, "mag": 1, "dyn": 2}


def is_rust_ppo_available() -> bool:
    """检查当前环境是否已编译并加载带 Spire 接口的 `roco_engine`。"""
    try:
        import roco_engine  # type: ignore

        return hasattr(roco_engine, "RustBattleEnv") and hasattr(
            roco_engine, "py_init_spire_vocabs"
        )
    except Exception:
        return False


def should_use_rust_env(task: dict) -> bool:
    """判断当前对局任务是否应路由至 Rust Spire 环境。

    仅在 `opp_spec[0] == "model"` 且无重启前缀回放时启用；支持通过任务字段
    `task["use_rust_env"]` 或环境变量 `ROCO_PPO_ENGINE=rust` 显式开关。
    """
    opp_spec = task.get("opp_spec")
    if not opp_spec or opp_spec[0] != "model":
        return False
    restart = task.get("restart")
    if restart is not None and getattr(restart, "restart_turn", 0) > 0:
        return False
    if bool(task.get("collect_restart", False)):
        return False
    flag = task.get("use_rust_env")
    if flag is None:
        env_val = os.environ.get("ROCO_PPO_ENGINE", "").strip().lower()
        enabled = env_val in ("rust", "1", "true", "yes")
    else:
        enabled = bool(flag)
    if not enabled:
        return False
    return is_rust_ppo_available()


def ensure_rust_spire_vocabs() -> None:
    """线程安全、进程内单次初始化 Rust 侧 Spire 词表与物种本系先验。"""
    global _VOCABS_READY
    if _VOCABS_READY:
        return
    with _VOCABS_LOCK:
        if _VOCABS_READY:
            return
        import roco_engine  # type: ignore

        vocabs = _build_entity_vocabs()
        priors = _get_species_stab_priors()
        stab_json: dict[str, list[dict[str, Any]]] = {}
        for sp_name, items in priors.items():
            stab_json[sp_name] = [
                {
                    "cost": int(cost),
                    "power": int(power),
                    "cat": _STAB_CAT_MAP.get(cat, 2),
                    "element": str(el),
                }
                for (cost, power, cat, el) in items
            ]
        payload = {
            "species": vocabs["species"],
            "skill": vocabs["skill"],
            "trait_map": vocabs["trait"],
            "stab_priors": stab_json,
        }
        roco_engine.py_init_spire_vocabs(json.dumps(payload, ensure_ascii=False))
        _VOCABS_READY = True


def _build_ppo_spec_from_matchup(
    battle_seed: int,
    factory: SimFactory,
    matchup: tuple,
    *,
    lead_a: int = 0,
    lead_b: int = 0,
) -> str:
    """将 PPO matchup 元组转为 Rust `BattleSpec` JSON（与 `_build_battle_with_lives` 一致）。"""
    team_a, team_b, item_a, item_b = matchup
    ta = _rotate_lead(team_a, lead_a) if lead_a else team_a
    tb = _rotate_lead(team_b, lead_b) if lead_b else team_b
    spec_dict = _build_spec_from_teams(battle_seed, factory, ta, tb, item_a, item_b)
    n_a = len(ta)
    n_b = len(tb)
    spec_dict["lives_a"] = min(4, n_a) if n_a < 6 else 4
    spec_dict["lives_b"] = min(4, n_b) if n_b < 6 else 4
    return json.dumps(spec_dict, ensure_ascii=False)


class _RustSpirePolicyDriver:
    """基于 `RustBattleEnv` 的策略采样器，字段语义与 `SpirePolicyAgent` 严格一致。"""

    def __init__(
        self,
        side: str,
        evaluator: Any,
        *,
        stochastic: bool,
        record: bool,
        rng: np.random.Generator,
        lives_weight: float = 0.4,
        hp_weight: float = 0.2,
        mask_opp_bench: bool = False,
        fog_of_war: bool = False,
        record_full_state: bool = False,
        seen_opp: set[int] | None = None,
    ):
        self.side = side
        self.opp_side = "B" if side == "A" else "A"
        self.evaluator = evaluator
        self.stochastic = stochastic
        self.record = record
        self.rng = rng
        self.lives_weight = float(lives_weight)
        self.hp_weight = float(hp_weight)
        self.mask_opp_bench = bool(mask_opp_bench)
        self.fog_of_war = bool(fog_of_war)
        self.record_full_state = bool(record_full_state)
        self.seen_opp: set[int] = seen_opp if seen_opp is not None else set()
        self.records: list[dict] = []
        self.decisions = 0
        self.forced_skips = 0

    def _sample_from_eval(
        self,
        state: dict,
        mask: np.ndarray,
        *,
        turn: int,
        phi: float,
        snap: tuple[float, float, float, float],
        full_state: dict | None,
        is_replacement: bool,
    ) -> int:
        self.decisions += 1
        value, probs = self.evaluator.evaluate(state, mask)
        probs = np.asarray(probs, dtype=np.float64) * (mask > 0)
        if not np.isfinite(probs).all() or not np.isfinite(value) or probs.sum() <= 0:
            raise ValueError("Invalid SpireBattleNet policy/value output")
        probs /= probs.sum()
        action = int(self.rng.choice(len(probs), p=probs) if self.stochastic else probs.argmax())
        if self.record:
            rec: dict[str, Any] = {
                "state": state,
                "mask": mask.astype(np.float32),
                "action": action,
                "old_logp": float(np.log(max(probs[action], 1e-12))),
                "value": float(value),
                "potential": float(phi),
                "turn": int(turn),
                "is_replacement": bool(is_replacement),
                "opp_action": -1,
                "_hp_alive_snap": snap,
            }
            if full_state is not None:
                rec["full_state"] = full_state
            self.records.append(rec)
        return action

    def choose_turn_action(self, env: Any) -> int:
        """选出本回合最终主动作（0..15），若先选道具（16..21）则就地结算后继续决策。"""
        for _ in range(4):
            mask = env.valid_actions_mask(self.side)
            if not np.any(mask > 0):
                # 眩晕 / 蓄力锁定等无合法动作场景：与 SpirePolicyAgent forced_skips 一致，直接聚能跳过
                self.forced_skips += 1
                return 15

            if self.fog_of_war:
                self.seen_opp.add(int(env.active_index(self.opp_side)))
            seen_list = sorted(self.seen_opp) if self.fog_of_war else None

            prev_idx = int(env.active_index(self.side))
            last_sw_out = int(env.last_switched_out_index(self.side))
            consec_sw_before = int(env.consec_voluntary_switches(self.side))

            state = env.encode_spire(
                self.side,
                self.mask_opp_bench,
                self.fog_of_war,
                seen_list,
            )
            full_state = (
                env.encode_spire(self.side, False, False, None)
                if (self.record and self.record_full_state)
                else None
            )
            phi = (
                float(env.state_potential(self.side, self.lives_weight, self.hp_weight))
                if self.record
                else 0.0
            )
            snap = env.hp_alive_snapshot(self.side) if self.record else (0.0, 0.0, 0.0, 0.0)
            turn = int(env.turn)

            action_idx = self._sample_from_eval(
                state,
                mask,
                turn=turn,
                phi=phi,
                snap=snap,
                full_state=full_state,
                is_replacement=False,
            )

            if self.record and self.records:
                if 10 <= action_idx < 15:
                    sw_idx = env.bench_to_team_index(self.side, action_idx - 10)
                    is_vol_sw = sw_idx is not None and int(sw_idx) != prev_idx
                    is_pp = bool(is_vol_sw and last_sw_out >= 0 and int(sw_idx) == last_sw_out)
                    is_streak = bool(is_vol_sw and consec_sw_before >= 2)
                else:
                    is_vol_sw = False
                    is_pp = False
                    is_streak = False
                is_free_item = 16 <= action_idx < 22
                self.records[-1]["is_voluntary_switch"] = is_vol_sw
                self.records[-1]["is_switch_ping_pong"] = is_pp
                self.records[-1]["is_switch_streak"] = is_streak
                self.records[-1]["is_free_step"] = is_free_item

            if 16 <= action_idx < 22:
                variant = None if action_idx == 16 else (action_idx - 17)
                env.apply_item(self.side, variant)
                continue
            return action_idx
        return 15

    def replacement_callback(
        self,
        mask: np.ndarray,
        state: dict,
        full_state: dict | None,
        phi: float,
        snap: tuple[float, float, float, float],
        turn: int,
    ) -> int:
        """供 `RustBattleEnv.resolve_turn` 在阵亡替补时回调，返回动作索引（10..14）。"""
        return self._sample_from_eval(
            state,
            mask,
            turn=int(turn),
            phi=float(phi),
            snap=snap,
            full_state=full_state,
            is_replacement=True,
        )

    def evaluate_terminal_bootstrap(self, env: Any) -> tuple[float, float, dict | None]:
        """对 turn_cap 截断局面估值，与 `SpirePolicyAgent.evaluate_terminal_bootstrap` 一致。"""
        if self.fog_of_war:
            self.seen_opp.add(int(env.active_index(self.opp_side)))
        seen_list = sorted(self.seen_opp) if self.fog_of_war else None
        state = env.encode_spire(
            self.side,
            self.mask_opp_bench,
            self.fog_of_war,
            seen_list,
        )
        mask = env.valid_actions_mask(self.side)
        if not np.any(mask > 0):
            mask = np.ones_like(mask, dtype=np.float32)
        value, _ = self.evaluator.evaluate(state, mask)
        phi = float(env.state_potential(self.side, self.lives_weight, self.hp_weight))
        full_state = (
            env.encode_spire(self.side, False, False, None)
            if self.record_full_state
            else None
        )
        return float(value), phi, full_state


def _run_one_game_rust(
    task: dict,
    factory: SimFactory,
    eval_factory,
) -> tuple[dict, list[dict], RestartSpec | None]:
    """用 Rust 对局引擎执行单局 model-vs-model Spire PPO 对局采样。"""
    import roco_engine  # type: ignore

    ensure_rust_spire_vocabs()

    evaluator = eval_factory(task["model_path"])
    opp_spec: tuple[str, str] = task["opp_spec"]
    opp_evaluator = eval_factory(opp_spec[1])

    matchup = task["matchup"]
    side: str = task["side"]
    opp_side = "B" if side == "A" else "A"
    battle_seed: int = int(task["battle_seed"])
    policy_seed: int = int(task["policy_seed"])
    max_turns: int = int(task["max_turns"])
    stochastic: bool = bool(task["stochastic"])
    record: bool = bool(task["record"])
    gamma: float = float(task["gamma"])
    gae_lambda: float = float(task["gae_lambda"])
    pbrs_scale: float = float(task["pbrs_scale"])
    switch_ping_pong_penalty: float = float(task.get("switch_ping_pong_penalty", 0.0))
    raw_streak_pen = task.get("switch_streak_penalty")
    switch_streak_penalty: float | None = None if raw_streak_pen is None else float(raw_streak_pen)
    switch_penalty_cap: float = float(task.get("switch_penalty_cap", 0.5))
    lives_w: float = float(task["lives_weight"])
    hp_w: float = float(task["hp_weight"])
    fog_of_war: bool = bool(task.get("fog_of_war", False))
    record_full_state: bool = bool(task.get("record_full_state", False))
    lead_a: int = int(task.get("lead_a", 0))
    lead_b: int = int(task.get("lead_b", 0))

    spec_json = _build_ppo_spec_from_matchup(
        battle_seed, factory, matchup, lead_a=lead_a, lead_b=lead_b
    )
    env = roco_engine.RustBattleEnv(spec_json, battle_seed)

    seen_a_of_b: set[int] = set()
    seen_b_of_a: set[int] = set()
    if fog_of_war:
        seen_a_of_b.add(int(env.active_index("B")))
        seen_b_of_a.add(int(env.active_index("A")))

    learner_seen = seen_a_of_b if side == "A" else seen_b_of_a
    opp_seen = seen_b_of_a if side == "A" else seen_a_of_b

    learner = _RustSpirePolicyDriver(
        side,
        evaluator,
        stochastic=stochastic,
        record=record,
        rng=np.random.default_rng(policy_seed),
        lives_weight=lives_w,
        hp_weight=hp_w,
        fog_of_war=fog_of_war,
        record_full_state=(record and record_full_state),
        seen_opp=learner_seen,
    )
    opponent = _RustSpirePolicyDriver(
        opp_side,
        opp_evaluator,
        stochastic=True,
        record=False,
        rng=np.random.default_rng(policy_seed ^ 0x5A5A5A),
        lives_weight=lives_w,
        hp_weight=hp_w,
        fog_of_war=fog_of_war,
        record_full_state=False,
        seen_opp=opp_seen,
    )

    driver_a, driver_b = (learner, opponent) if side == "A" else (opponent, learner)
    rec_full_a = (side == "A") and record and record_full_state
    rec_full_b = (side == "B") and record and record_full_state

    started = time.monotonic()
    turn_snaps: dict[int, tuple[float, float, float, float]] = {}
    opp_turn_actions: dict[int, tuple[str, int, int, int, int]] = {}

    while not env.is_finished and env.turn < max_turns:
        env.begin_turn()
        if fog_of_war:
            seen_a_of_b.add(int(env.active_index("B")))
            seen_b_of_a.add(int(env.active_index("A")))

        act_a = driver_a.choose_turn_action(env)
        act_b = driver_b.choose_turn_action(env)

        if record:
            opp_act = act_b if side == "A" else act_a
            opp_turn_actions[int(env.turn)] = env.action_meta(opp_side, opp_act)

        new_sa, new_sb = env.resolve_turn(
            act_a,
            act_b,
            repl_a=driver_a.replacement_callback,
            repl_b=driver_b.replacement_callback,
            fog_of_war=fog_of_war,
            mask_opp_bench=False,
            record_full_state_a=rec_full_a,
            record_full_state_b=rec_full_b,
            lives_weight=lives_w,
            hp_weight=hp_w,
            seen_a_of_b=sorted(seen_a_of_b) if fog_of_war else None,
            seen_b_of_a=sorted(seen_b_of_a) if fog_of_war else None,
        )
        if fog_of_war:
            seen_a_of_b.update(new_sa)
            seen_b_of_a.update(new_sb)
            seen_a_of_b.add(int(env.active_index("B")))
            seen_b_of_a.add(int(env.active_index("A")))

        if record:
            turn_snaps[int(env.turn)] = env.hp_alive_snapshot(side)

    winner = env.winner
    if winner in ("A", "B"):
        reward = 1.0 if winner == side else -1.0
        reason = "decisive"
    else:
        reward = 0.0
        reason = "turn_cap" if env.turn >= max_turns else "stalemate"

    if record and learner.records:
        label_opponent_actions(learner.records, opp_turn_actions, fog_of_war=fog_of_war)
        label_short_horizon_targets(
            learner.records,
            turn_snaps,
            final_turn=int(env.turn),
            final_snap=env.hp_alive_snapshot(side),
            is_decisive=(reason == "decisive"),
        )
        is_truncated = (reason == "turn_cap") and (not env.is_finished)
        boot_val = 0.0
        phi_final: float | None = None
        if is_truncated:
            boot_val, phi_final, final_full_state = learner.evaluate_terminal_bootstrap(env)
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
        "turns": int(env.turn),
        "decisions": int(learner.decisions),
        "used_restart": False,
        "seconds": time.monotonic() - started,
    }
    return row, (learner.records if record else []), None
