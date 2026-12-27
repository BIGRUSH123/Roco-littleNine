"""backend/ai/teambuilder/sampler.py — 基于 Rust 引擎与冻结 PPO 策略的多环境批量对战胜率采样器。

核心设计：
  - 使用 `roco_engine.RustBattleEnv` + `TorchEvaluator(SpireBattleNet)` 执行真实 6v6 对局；
  - 多环境同步锁步批推理（`num_envs` 个对局并发推进，A/B 双方合批为一次 `evaluate_batch` GPU 前向），
    将 RTX GPU 吞吐相比单局串行提升数倍，且无需 Windows 多进程 spawn/pickle 开销；
  - 同组对局复用预构建的 `BattleSpec` 字典（仅替换 `seed`），消除重复磁盘读取技能 JSON 开销；
  - 每对 `(TeamA, TeamB)` 默认打偶数局（前半 A 在先手位、后半交换主客场），消除先后手偏置；
  - 支持三类对局分布：`meta_vs_meta`（53 支 train 队互打）、`pert_vs_meta`（单点/双点扰动学习边际敏感度）、
    `random_vs_meta`（全剪枝池广泛覆盖）；严格支持隔离 `holdout` 盲测采样。
"""
from __future__ import annotations

import json
import random
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from backend.ai.datasets.meta_teams import load_meta_teams, resolve_entry_name
from backend.ai.datasets.pruning_table import load_pruning_table
from backend.ai.teambuilder.encoding import (
    _iv_dict_from_entry,
    perturb_cultivation_only,
    perturb_team_from_pruning_table,
    sample_team_from_pruning_table,
)
from backend.ai.training.ppo.rust_env import (
    _build_ppo_spec_from_matchup,
    _RustSpirePolicyDriver,
    ensure_rust_spire_vocabs,
)
from backend.ai.training.ppo.rust_selfplay_hook import _build_spec_from_teams
from backend.sim.factory import SimFactory
from backend.sim.player import Item


def load_frozen_spire_evaluator(model_path: str | Path, device: str = "cuda"):
    """加载冻结的局内 SpireBattleNet 作为对局评估器。"""
    import torch

    from backend.ai.models.spire.spire_model import SpireBattleNet
    from backend.ai.search.evaluator import TorchEvaluator

    dev = device
    if dev == "cuda" and not torch.cuda.is_available():
        dev = "cpu"
    model = SpireBattleNet.load(str(model_path), device=dev)
    model.eval()
    return TorchEvaluator(model, dev)


def _team_to_rust_specs(team: dict[str, Any]) -> tuple[list[dict[str, Any]], Item]:
    """将队伍 dict 转为 `_build_spec_from_teams` 所需的精灵配置字典列表与道具对象。"""
    specs: list[dict[str, Any]] = []
    has_chief = False
    for entry in team["sprites"]:
        raw_name = str(entry["name"])
        pool_name, _, rewritten = resolve_entry_name(raw_name)
        bl = str(entry.get("bloodline") or ("首领" if rewritten else ""))
        if bl == "首领":
            has_chief = True
        nat = str(entry.get("nature_fixed") or "") or None
        iv = _iv_dict_from_entry(entry)
        specs.append(
            {
                "name": pool_name,
                "form": "",
                "skills": list(entry["skills"]),
                "bloodline": bl,
                "nature": nat,
                "iv": iv,
            }
        )
    item_str = str(team.get("item") or ("进化之力" if has_chief else "愿力"))
    item = Item.leader() if (item_str == "进化之力" or has_chief) else Item.wish()
    return specs, item


def _build_base_spec_dict(
    factory: SimFactory,
    sp_a: list[dict[str, Any]],
    sp_b: list[dict[str, Any]],
    item_a: Item,
    item_b: Item,
) -> dict[str, Any]:
    """构建一次 `BattleSpec` 基础字典，同组多局仅需更新 `seed` 字段即可复用。"""
    spec_dict = _build_spec_from_teams(0, factory, sp_a, sp_b, item_a, item_b)
    n_a = len(sp_a)
    n_b = len(sp_b)
    spec_dict["lives_a"] = min(4, n_a) if n_a < 6 else 4
    spec_dict["lives_b"] = min(4, n_b) if n_b < 6 else 4
    return spec_dict


def _make_matchup_game_tasks(
    matchup_id: int,
    team_a: dict[str, Any],
    team_b: dict[str, Any],
    *,
    factory: SimFactory,
    num_games: int,
    seed: int,
) -> list[_GameTask]:
    """为一对阵容生成 `num_games` 个对局任务（前后半场交换主客场）。"""
    sp_a, item_a = _team_to_rust_specs(team_a)
    sp_b, item_b = _team_to_rust_specs(team_b)
    base_ab = _build_base_spec_dict(factory, sp_a, sp_b, item_a, item_b)
    half = num_games // 2
    base_ba = _build_base_spec_dict(factory, sp_b, sp_a, item_b, item_a) if half > 0 else None

    tasks: list[_GameTask] = []
    for g in range(num_games):
        bseed = seed * 997 + g * 31 + 17
        pseed = seed * 1009 + g * 47 + 29
        swapped = g >= half and half > 0
        spec_ref = base_ba if (swapped and base_ba is not None) else base_ab
        spec_ref["seed"] = bseed
        spec_json = json.dumps(spec_ref, ensure_ascii=False)
        tasks.append(
            _GameTask(
                matchup_id=matchup_id,
                spec_json=spec_json,
                battle_seed=bseed,
                policy_seed=pseed,
                swapped=swapped,
            )
        )
    return tasks


@dataclass
class _GameTask:
    matchup_id: int
    spec_json: str
    battle_seed: int
    policy_seed: int
    swapped: bool


@dataclass
class _ActiveGame:
    task: _GameTask
    env: Any
    driver_a: _RustSpirePolicyDriver
    driver_b: _RustSpirePolicyDriver


def _evaluate_batch_probs(
    evaluator: Any,
    states: list[dict[str, np.ndarray]],
    masks: list[np.ndarray],
) -> np.ndarray:
    """统一批量前向接口：优先调用 `evaluate_batch`，无批量接口时自动回退单条评估。"""
    if hasattr(evaluator, "evaluate_batch"):
        values, probs = evaluator.evaluate_batch(states, masks)
        if not np.isfinite(values).all():
            raise ValueError("Invalid SpireBattleNet batch value output")
        return np.asarray(probs, dtype=np.float64)
    probs_rows = []
    for st, mk in zip(states, masks, strict=False):
        val, pr = evaluator.evaluate(st, mk)
        if not np.isfinite(val):
            raise ValueError("Invalid SpireBattleNet value output")
        probs_rows.append(np.asarray(pr, dtype=np.float64))
    return np.stack(probs_rows, axis=0)


def _sample_action_from_probs(
    probs_row: np.ndarray,
    mask: np.ndarray,
    rng: np.random.Generator,
    stochastic: bool,
) -> int:
    p = np.asarray(probs_row, dtype=np.float64) * (mask > 0)
    total = float(p.sum())
    if not np.isfinite(p).all() or total <= 0.0:
        raise ValueError("Invalid SpireBattleNet policy output")
    p /= total
    if stochastic:
        return int(rng.choice(len(p), p=p))
    return int(p.argmax())


def _spawn_active_game(
    task: _GameTask,
    evaluator: Any,
    stochastic: bool,
) -> _ActiveGame:
    import roco_engine  # type: ignore

    env = roco_engine.RustBattleEnv(task.spec_json, task.battle_seed)
    driver_a = _RustSpirePolicyDriver(
        "A",
        evaluator,
        stochastic=stochastic,
        record=False,
        rng=np.random.default_rng(task.policy_seed),
    )
    driver_b = _RustSpirePolicyDriver(
        "B",
        evaluator,
        stochastic=stochastic,
        record=False,
        rng=np.random.default_rng(task.policy_seed + 100003),
    )
    return _ActiveGame(task=task, env=env, driver_a=driver_a, driver_b=driver_b)


def _run_games_batched(
    tasks: Iterable[_GameTask],
    *,
    evaluator: Any,
    num_envs: int = 32,
    max_turns: int = 80,
    stochastic: bool = True,
    on_game_done: Callable[[int, float, int], None],
) -> None:
    """多环境锁步批量执行 `RustBattleEnv` 对局，所有活跃环境的 A/B 决策合批送入 GPU。"""
    ensure_rust_spire_vocabs()
    cap = max(1, int(num_envs))
    task_iter: Iterator[_GameTask] = iter(tasks)
    active: list[_ActiveGame] = []

    def _refill() -> None:
        while len(active) < cap:
            try:
                t = next(task_iter)
            except StopIteration:
                break
            active.append(_spawn_active_game(t, evaluator, stochastic))

    _refill()
    while active:
        n_act = len(active)
        for g in active:
            g.env.begin_turn()

        chosen: list[list[int | None]] = [[None, None] for _ in range(n_act)]

        # 每回合最多允许 4 次自由动作（道具 16..21），绝大多数环境第 1 轮批推理即全部完成
        for _ in range(4):
            pending_meta: list[tuple[int, int, str, np.ndarray]] = []
            pending_states: list[dict[str, np.ndarray]] = []
            pending_masks: list[np.ndarray] = []

            for idx, g in enumerate(active):
                for side_idx, side_str in ((0, "A"), (1, "B")):
                    if chosen[idx][side_idx] is not None:
                        continue
                    mask = g.env.valid_actions_mask(side_str)
                    if not np.any(mask > 0):
                        chosen[idx][side_idx] = 15
                        continue
                    state = g.env.encode_spire(side_str, False, False, None)
                    pending_meta.append((idx, side_idx, side_str, mask))
                    pending_states.append(state)
                    pending_masks.append(mask)

            if not pending_states:
                break

            probs_batch = _evaluate_batch_probs(evaluator, pending_states, pending_masks)
            for k, (idx, side_idx, side_str, mask) in enumerate(pending_meta):
                g = active[idx]
                rng = g.driver_a.rng if side_idx == 0 else g.driver_b.rng
                act = _sample_action_from_probs(probs_batch[k], mask, rng, stochastic)
                if act >= 16:
                    variant = None if act == 16 else (act - 17)
                    g.env.apply_item(side_str, variant)
                else:
                    chosen[idx][side_idx] = act

        next_active: list[_ActiveGame] = []
        for idx, g in enumerate(active):
            act_a = chosen[idx][0] if chosen[idx][0] is not None else 15
            act_b = chosen[idx][1] if chosen[idx][1] is not None else 15
            g.env.resolve_turn(
                act_a,
                act_b,
                repl_a=g.driver_a.replacement_callback,
                repl_b=g.driver_b.replacement_callback,
                fog_of_war=False,
                mask_opp_bench=False,
                record_full_state_a=False,
                record_full_state_b=False,
                lives_weight=0.4,
                hp_weight=0.2,
                seen_a_of_b=None,
                seen_b_of_a=None,
            )
            if g.env.is_finished or int(g.env.turn) >= max_turns:
                winner = g.env.winner
                if winner == "A":
                    sc_raw = 1.0
                elif winner == "B":
                    sc_raw = 0.0
                else:
                    sc_raw = 0.5
                score_a = (1.0 - sc_raw) if g.task.swapped else sc_raw
                on_game_done(g.task.matchup_id, score_a, int(g.env.turn))
            else:
                next_active.append(g)

        active = next_active
        _refill()


def _play_one_rust_game(
    sprites_a: list,
    sprites_b: list,
    item_a: Any,
    item_b: Any,
    *,
    evaluator: Any,
    factory: SimFactory,
    battle_seed: int,
    policy_seed: int,
    max_turns: int = 80,
    stochastic: bool = True,
) -> tuple[float, int]:
    """用 RustBattleEnv 执行单局 model-vs-model 对局，返回 (score_a ∈ {0.0, 0.5, 1.0}, turns)。"""
    ensure_rust_spire_vocabs()
    spec_json = _build_ppo_spec_from_matchup(
        battle_seed,
        factory,
        (sprites_a, sprites_b, item_a, item_b),
        lead_a=0,
        lead_b=0,
    )
    task = _GameTask(
        matchup_id=0,
        spec_json=spec_json,
        battle_seed=battle_seed,
        policy_seed=policy_seed,
        swapped=False,
    )
    out: list[tuple[float, int]] = []
    _run_games_batched(
        [task],
        evaluator=evaluator,
        num_envs=1,
        max_turns=max_turns,
        stochastic=stochastic,
        on_game_done=lambda _mid, sc, turns: out.append((sc, turns)),
    )
    return out[0]


def _summarize_matchup(scores: list[float], turns_list: list[int]) -> dict[str, Any]:
    num_games = len(scores)
    wins_a = sum(1 for sc in scores if sc > 0.75)
    losses_a = sum(1 for sc in scores if sc < 0.25)
    draws = num_games - wins_a - losses_a
    win_rate_a = (wins_a + 0.5 * draws) / max(1, num_games)
    return {
        "win_rate_a": round(win_rate_a, 4),
        "wins_a": wins_a,
        "draws": draws,
        "losses_a": losses_a,
        "num_games": num_games,
        "avg_turns": round(sum(turns_list) / max(1, num_games), 2),
    }


def evaluate_matchup_rust(
    team_a: dict[str, Any],
    team_b: dict[str, Any],
    *,
    evaluator: Any,
    factory: SimFactory,
    num_games: int = 8,
    seed: int = 0,
    max_turns: int = 80,
    stochastic: bool = True,
    num_envs: int | None = None,
) -> dict[str, Any]:
    """评估一对阵容的胜率（前后半场自动交换主客场，多局自动合批推理）。"""
    tasks = _make_matchup_game_tasks(
        0,
        team_a,
        team_b,
        factory=factory,
        num_games=num_games,
        seed=seed,
    )
    scores: list[float] = []
    turns_list: list[int] = []
    eff_envs = num_games if num_envs is None else max(1, min(num_games, int(num_envs)))
    _run_games_batched(
        tasks,
        evaluator=evaluator,
        num_envs=eff_envs,
        max_turns=max_turns,
        stochastic=stochastic,
        on_game_done=lambda _mid, sc, turns: (scores.append(sc), turns_list.append(turns)),
    )
    return _summarize_matchup(scores, turns_list)


def _strip_team_for_jsonl(team: dict[str, Any]) -> dict[str, Any]:
    """保留编码与重放所需的最小字段，避免 jsonl 冗余膨胀。"""
    return {
        "name": str(team.get("name", "")),
        "item": str(team.get("item", "愿力")),
        "sprites": [
            {
                "name": str(s["name"]),
                "skills": list(s["skills"]),
                "bloodline": str(s.get("bloodline", "")),
                "iv_fixed": list(s.get("iv_fixed") or []),
                "nature_fixed": str(s.get("nature_fixed", "")),
            }
            for s in team["sprites"]
        ],
    }


def _sample_one_matchup_pair(
    split: str,
    meta_pool: list[dict[str, Any]],
    table: dict[str, Any],
    rng: random.Random,
    *,
    tier1_only: bool,
    seed: int,
    idx: int,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    if split == "holdout":
        r = rng.random()
        if r < 0.6 and len(meta_pool) >= 2:
            ta, tb = rng.sample(meta_pool, 2)
            return ta, tb, "holdout_vs_holdout"
        base_a, tb = rng.sample(meta_pool, 2)
        ta = perturb_team_from_pruning_table(base_a, table, rng, n_edits=rng.choice([1, 2]))
        return ta, tb, "holdout_pert_vs_holdout"

    r = rng.random()
    if r < 0.25:
        ta, tb = rng.sample(meta_pool, 2)
        return ta, tb, "meta_vs_meta"
    if r < 0.60:
        base_a, tb = rng.sample(meta_pool, 2)
        ta = perturb_team_from_pruning_table(base_a, table, rng, n_edits=rng.choice([1, 2, 3]))
        return ta, tb, "pert_vs_meta"
    if r < 0.80:
        base_a, base_b = rng.sample(meta_pool, 2)
        ta = perturb_team_from_pruning_table(base_a, table, rng, n_edits=rng.choice([1, 2]))
        tb = perturb_team_from_pruning_table(base_b, table, rng, n_edits=rng.choice([1, 2]))
        return ta, tb, "pert_vs_pert"
    ta = sample_team_from_pruning_table(table, rng, tier1_only=tier1_only, name=f"rnd_{seed}_{idx}")
    tb = rng.choice(meta_pool)
    return ta, tb, "random_vs_meta"


def sample_matchup_dataset(
    out_path: str | Path,
    *,
    model_path: str | Path,
    num_matchups: int = 200,
    games_per_matchup: int = 8,
    split: str = "train",
    device: str = "cuda",
    seed: int = 42,
    max_turns: int = 80,
    tier1_only: bool = True,
    log_every: int = 10,
    num_envs: int = 32,
    meta_teams_path: str | Path | None = None,
) -> dict[str, Any]:
    """多环境批量采样对战胜率并流式追加写入 `.jsonl`（支持断点续采）。"""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    existing_rows = 0
    if out.exists():
        with out.open("r", encoding="utf-8") as f:
            existing_rows = sum(1 for line in f if line.strip())

    factory = SimFactory()
    table = load_pruning_table()
    meta_pool = load_meta_teams(path=meta_teams_path, split=split)
    evaluator = load_frozen_spire_evaluator(model_path, device=device)
    rng = random.Random(seed + existing_rows * 13)

    t0 = time.perf_counter()
    written = 0
    total_games = 0
    pending_matchups: dict[int, dict[str, Any]] = {}

    def _task_generator() -> Iterator[_GameTask]:
        for i in range(num_matchups):
            ta, tb, regime = _sample_one_matchup_pair(
                split,
                meta_pool,
                table,
                rng,
                tier1_only=tier1_only,
                seed=seed,
                idx=i,
            )
            pending_matchups[i] = {
                "team_a": _strip_team_for_jsonl(ta),
                "team_b": _strip_team_for_jsonl(tb),
                "regime": regime,
                "scores": [],
                "turns": [],
            }
            tasks = _make_matchup_game_tasks(
                i,
                ta,
                tb,
                factory=factory,
                num_games=games_per_matchup,
                seed=seed * 10000 + existing_rows + i,
            )
            yield from tasks

    with out.open("a", encoding="utf-8") as f:
        def _on_game_done(mid: int, score_a: float, turns: int) -> None:
            nonlocal written, total_games
            state = pending_matchups[mid]
            state["scores"].append(score_a)
            state["turns"].append(turns)
            total_games += 1
            if len(state["scores"]) >= games_per_matchup:
                res = _summarize_matchup(state["scores"], state["turns"])
                record = {
                    "team_a": state["team_a"],
                    "team_b": state["team_b"],
                    "regime": state["regime"],
                    "split": split,
                    "model_path": str(model_path),
                    **res,
                }
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
                del pending_matchups[mid]
                written += 1

                if log_every > 0 and (written % log_every == 0 or written == num_matchups):
                    dt = max(1e-6, time.perf_counter() - t0)
                    print(
                        f"[sample:{split}] {written}/{num_matchups} matchups "
                        f"({total_games} games, {total_games / dt:.2f} games/s, envs={num_envs}) | "
                        f"last={record['regime']} wr={res['win_rate_a']:.3f} turns={res['avg_turns']}",
                        flush=True,
                    )

        _run_games_batched(
            _task_generator(),
            evaluator=evaluator,
            num_envs=num_envs,
            max_turns=max_turns,
            stochastic=True,
            on_game_done=_on_game_done,
        )

    elapsed = time.perf_counter() - t0
    return {
        "out_path": str(out),
        "written": written,
        "total_games": total_games,
        "num_envs": num_envs,
        "elapsed_s": round(elapsed, 2),
        "games_per_sec": round(total_games / max(1e-6, elapsed), 2),
    }


def sample_cultivation_pairs_dataset(
    out_path: str | Path,
    *,
    model_path: str | Path,
    num_pairs: int = 200,
    games_per_side: int = 16,
    split: str = "train",
    device: str = "cuda",
    seed: int = 42,
    max_turns: int = 80,
    log_every: int = 20,
    num_envs: int = 64,
    meta_teams_path: str | Path | None = None,
) -> dict[str, Any]:
    """CRN（共用随机种子）控制变量精细培养配对采样器。

    锁死 6 只精灵物种不变，仅对单宠做 1 处培养改动（技能 / 血脉 / 个体与性格），
    让原版 `team_base` 与微调版 `team_mut` 使用完全相同的 battle_seed & policy_seed 序列
    对阵同一对手 `team_opp`，大幅压低方差以提取 2%–5% 级别的真实培养胜率差。
    """
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    existing_rows = 0
    if out.exists():
        with out.open("r", encoding="utf-8") as f:
            existing_rows = sum(1 for line in f if line.strip())

    factory = SimFactory()
    table = load_pruning_table()
    meta_pool = load_meta_teams(path=meta_teams_path, split=split)
    evaluator = load_frozen_spire_evaluator(model_path, device=device)
    rng = random.Random(seed + existing_rows * 17 + 777)

    t0 = time.perf_counter()
    written = 0
    total_games = 0
    pending_pairs: dict[int, dict[str, Any]] = {}

    def _task_generator() -> Iterator[_GameTask]:
        for i in range(num_pairs):
            base_a, opp_b = rng.sample(meta_pool, 2)
            if split == "train" and rng.random() < 0.30:
                base_a, _ = perturb_cultivation_only(base_a, table, rng, n_edits=1)
            mut_a, edit_kind = perturb_cultivation_only(base_a, table, rng, n_edits=1)

            pair_seed = seed * 10000 + existing_rows + i
            pending_pairs[i] = {
                "edit_kind": edit_kind,
                "team_base": _strip_team_for_jsonl(base_a),
                "team_mut": _strip_team_for_jsonl(mut_a),
                "team_opp": _strip_team_for_jsonl(opp_b),
                "base_scores": [],
                "base_turns": [],
                "mut_scores": [],
                "mut_turns": [],
            }
            for t in _make_matchup_game_tasks(
                2 * i,
                base_a,
                opp_b,
                factory=factory,
                num_games=games_per_side,
                seed=pair_seed,
            ):
                yield t
            for t in _make_matchup_game_tasks(
                2 * i + 1,
                mut_a,
                opp_b,
                factory=factory,
                num_games=games_per_side,
                seed=pair_seed,
            ):
                yield t

    with out.open("a", encoding="utf-8") as f:
        def _on_game_done(mid: int, score_a: float, turns: int) -> None:
            nonlocal written, total_games
            pair_id = mid // 2
            is_mut = (mid % 2) == 1
            st = pending_pairs[pair_id]
            if is_mut:
                st["mut_scores"].append(score_a)
                st["mut_turns"].append(turns)
            else:
                st["base_scores"].append(score_a)
                st["base_turns"].append(turns)
            total_games += 1

            if len(st["base_scores"]) >= games_per_side and len(st["mut_scores"]) >= games_per_side:
                res_base = _summarize_matchup(st["base_scores"], st["base_turns"])
                res_mut = _summarize_matchup(st["mut_scores"], st["mut_turns"])
                delta_wr = round(res_mut["win_rate_a"] - res_base["win_rate_a"], 4)
                record = {
                    "kind": "cultivation_pair",
                    "edit_kind": st["edit_kind"],
                    "team_base": st["team_base"],
                    "team_mut": st["team_mut"],
                    "team_opp": st["team_opp"],
                    "wr_base": res_base["win_rate_a"],
                    "wr_mut": res_mut["win_rate_a"],
                    "delta_wr": delta_wr,
                    "num_games": games_per_side,
                    "avg_turns": round(0.5 * (res_base["avg_turns"] + res_mut["avg_turns"]), 2),
                    "split": split,
                    "model_path": str(model_path),
                }
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
                del pending_pairs[pair_id]
                written += 1

                if log_every > 0 and (written % log_every == 0 or written == num_pairs):
                    dt = max(1e-6, time.perf_counter() - t0)
                    print(
                        f"[cultivation:{split}] {written}/{num_pairs} pairs "
                        f"({total_games} games, {total_games / dt:.2f} games/s, envs={num_envs}) | "
                        f"last={record['edit_kind']} base={record['wr_base']:.3f} mut={record['wr_mut']:.3f} "
                        f"delta={delta_wr:+.3f}",
                        flush=True,
                    )

        _run_games_batched(
            _task_generator(),
            evaluator=evaluator,
            num_envs=num_envs,
            max_turns=max_turns,
            stochastic=True,
            on_game_done=_on_game_done,
        )

    elapsed = time.perf_counter() - t0
    return {
        "out_path": str(out),
        "written": written,
        "total_games": total_games,
        "games_per_side": games_per_side,
        "num_envs": num_envs,
        "elapsed_s": round(elapsed, 2),
        "games_per_sec": round(total_games / max(1e-6, elapsed), 2),
    }
