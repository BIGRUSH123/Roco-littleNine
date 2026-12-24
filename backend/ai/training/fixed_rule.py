"""Bounded, direct-policy PPO pilot against the frozen default RuleAgentV2.

No MCTS, no heuristic win adjudication, and no automatic deployment. Rollouts
use complete episodes (undiscounted terminal returns), fresh rule agents and
the current engine's 22-action mask. Evaluation resamples A/B pairs, not turns.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import multiprocessing as mp
import os
import random
import subprocess
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import torch
from torch.nn import functional as fn

from backend.ai.heuristic.agent_v2 import RuleAgentV2, TeamStrategy
from backend.ai.models.az.encoder import encode_battle_state
from backend.ai.models.az.model import ModularBattleNet
from backend.ai.search.evaluator import TorchEvaluator
from backend.ai.search.mcts import (
    NUM_ACTIONS,
    _replacement_mask,
    action_index_to_action,
    get_valid_actions,
)
from backend.ai.training.az.gating import _build_eval_battle
from backend.ai.training.az.selfplay import _load_sprite_skills, _random_teams
from backend.sim.action import Action
from backend.sim.factory import SimFactory


def terminal_result(battle, side: str) -> tuple[float, str]:
    if battle.winner in ("A", "B"):
        return (1.0 if battle.winner == side else -1.0), "decisive"
    return 0.0, "draw_or_cap"


def split_seeds(seed: int, updates: int, games: int, dev_pairs: int, test_pairs: int) -> dict:
    """Disjoint roster seeds; each roster supplies exactly two side-swapped games."""
    rng = random.Random(seed)
    count = updates * (games // 2) + dev_pairs + test_pairs
    seeds = iter(rng.sample(range(1, 2**30), count))
    return {"train": [[next(seeds) for _ in range(games // 2)] for _ in range(updates)],
            "dev": [next(seeds) for _ in range(dev_pairs)],
            "test": [next(seeds) for _ in range(test_pairs)]}


@dataclass(frozen=True)
class ScenarioSeed:
    """Separate task identity, engine randomness and policy sampling randomness."""
    roster_seed: int
    battle_seed: int
    policy_seed: int
    mirror: bool = False


def _scenario_matchup(factory, skills, seed):
    roster_seed = seed.roster_seed if isinstance(seed, ScenarioSeed) else seed
    matchup = _random_teams(factory, skills, rng=random.Random(roster_seed))
    if isinstance(seed, ScenarioSeed) and seed.mirror:
        a, _, item_a, _ = matchup
        return a, copy.deepcopy(a), item_a, copy.deepcopy(item_a)
    return matchup


class DirectPolicyAgent:
    def __init__(self, team, player, evaluator, *, stochastic, record, rng=None):
        self.team, self.player, self.evaluator = team, player, evaluator
        self.stochastic, self.record = stochastic, record
        self.records: list[dict] = []
        self.decisions = 0
        self.forced_skips = 0
        self.rng = rng if rng is not None else np.random
        self.actions: list[int] = []

    def _choose(self, battle, mask):
        self.decisions += 1
        state = encode_battle_state(battle, perspective=self.team)
        if not all(np.isfinite(v).all() for v in state.values()):
            raise ValueError("Nonfinite observation; refusing to train on corrupt data")
        value, probs = self.evaluator.evaluate(state, mask)
        probs = np.asarray(probs, dtype=np.float64) * (mask > 0)
        if not np.isfinite(probs).all() or not np.isfinite(value) or probs.sum() <= 0:
            raise ValueError("Invalid policy/value output")
        probs /= probs.sum()
        action = int(self.rng.choice(len(probs), p=probs) if self.stochastic else probs.argmax())
        self.actions.append(action)
        if self.record:
            self.records.append({"state": state, "mask": mask.astype(np.float32),
                                 "action": action, "old_logp": float(np.log(probs[action])),
                                 "value": value})
        return action

    def choose_action(self, battle):
        valid, mask = get_valid_actions(self.player, battle)
        if not valid:
            wait = Action(kind="gather")
            check = battle.action_legality(self.team, wait)
            if check.status == "state_skip":
                # Stun is a forced, engine-consumed turn, not a policy choice.
                # Do not invent an all-zero-mask PPO sample or reward a fake action.
                self.forced_skips += 1
                return wait
            raise ValueError(f"No legal action: side={self.team} turn={battle.turn} code={check.code}")
        action = action_index_to_action(self.player, self._choose(battle, mask))
        if action is None:
            raise ValueError("Legal action did not map to an engine action")
        return action

    def choose_lead(self, battle):
        return 0  # Fixed roster lead, identical to the existing training setup.

    def choose_replacement(self, battle):
        alive, mask = _replacement_mask(self.player)
        if not alive:
            return -1
        action = action_index_to_action(self.player, self._choose(battle, mask))
        if action is None or action.kind != "switch" or action.switch_index not in alive:
            raise ValueError("Invalid replacement selected")
        return action.switch_index


class FrozenRuleAgent(RuleAgentV2):
    """Keep V2's policy intact while restoring real callbacks after its rollout.

    plan.choose restores battle state but currently leaves the battle's agent
    references pointing at its FixedAgent simulations. Scope this adapter to
    the experiment so real replacements still reach the learner and rule.
    """
    def choose_action(self, battle):
        agents = battle._agent_a, battle._agent_b
        try:
            return super().choose_action(battle)
        finally:
            battle._agent_a, battle._agent_b = agents


def ppo_loss(logits, values, mask, actions, old_logp, advantages, returns, anchor_probs,
             *, clip=0.2, value_coef=0.5, entropy_coef=0.01, anchor_coef=0.02):
    if torch.any(mask.sum(-1) <= 0) or torch.any(mask.gather(1, actions[:, None]) <= 0):
        raise ValueError("PPO batch must contain legal actions and nonempty legal masks")
    logp = fn.log_softmax(logits.masked_fill(mask < 0.5, -1e9), dim=-1)
    probs = logp.exp()
    selected = logp.gather(1, actions[:, None]).squeeze(1)
    log_ratio = selected - old_logp
    ratio = log_ratio.exp()
    actor = -torch.minimum(ratio * advantages,
                           ratio.clamp(1 - clip, 1 + clip) * advantages).mean()
    critic = fn.mse_loss(values.reshape(-1), returns)
    entropy = -(probs * logp).sum(-1).mean()
    anchor_kl = (anchor_probs * (anchor_probs.clamp_min(1e-12).log() - logp)).sum(-1).mean()
    loss = actor + value_coef * critic - entropy_coef * entropy + anchor_coef * anchor_kl
    if not torch.isfinite(loss):
        raise ValueError("Nonfinite PPO loss")
    metrics = {"actor_loss": float(actor.detach()), "value_loss": float(critic.detach()),
               "entropy": float(entropy.detach()), "anchor_kl": float(anchor_kl.detach()),
               "approx_kl": float(((ratio - 1) - log_ratio).mean().detach()),
               "clip_fraction": float(((ratio - 1).abs() > clip).float().mean().detach())}
    return loss, metrics


def _pair_values(rows):
    groups = {}
    for row in rows:
        pair, side = row["pair"], row["side"]
        if side not in ("A", "B") or side in groups.setdefault(pair, {}):
            raise ValueError("Duplicate or invalid pair side")
        groups[pair][side] = float(row["score"])
    if not groups or any(set(sides) != {"A", "B"} for sides in groups.values()):
        raise ValueError("Incomplete pair evaluation")
    keys = sorted(groups)
    return keys, np.array([(groups[k]["A"] + groups[k]["B"]) / 2 for k in keys])


def paired_summary(rows, baseline=None):
    keys, scores = _pair_values(rows)
    rng = np.random.default_rng(49027)
    samples = rng.integers(0, len(scores), size=(4096, len(scores)))
    ci = np.quantile(scores[samples].mean(1), [0.025, 0.975]).tolist()
    result = {"games": len(rows), "pairs": len(scores), "score": float(scores.mean()), "ci95": ci,
              "wins": sum(r["score"] == 1 for r in rows),
              "draws": sum(r["score"] == 0.5 for r in rows),
              "losses": sum(r["score"] == 0 for r in rows),
              "reasons": dict(Counter(r["reason"] for r in rows))}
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
        result.update(delta=float(differences.mean()),
                      delta_ci95=np.quantile(differences[samples].mean(1), [0.025, 0.975]).tolist())
    return result


def qualify_result(summary):
    # Pilot-size resampling intervals are descriptive, not a strength gate.
    sufficient = summary["pairs"] >= 128
    return {"evidence_level": "heldout_comparison" if sufficient else "diagnostic_small_sample",
            "passed_rule_target": sufficient and summary["score"] >= .60 and summary["ci95"][0] > .50,
            "improved_over_base": sufficient and summary.get("delta_ci95", [0])[0] > 0}


_WORKER = {}


def _worker_init():
    torch.set_num_threads(1)
    _WORKER["factory"] = SimFactory()
    _WORKER["skills"] = _load_sprite_skills()


def _play_pair(task):
    path, pair, seed, stochastic, max_turns, timeout_s = task[:6]
    record = task[6] if len(task) > 6 else stochastic
    roster_seed = seed.roster_seed if isinstance(seed, ScenarioSeed) else seed
    game_seed = seed.battle_seed if isinstance(seed, ScenarioSeed) else roster_seed + 2**30
    policy_seed = seed.policy_seed if isinstance(seed, ScenarioSeed) else game_seed
    if not _WORKER:
        _worker_init()
    if _WORKER.get("path") != path:
        model = ModularBattleNet.load(path, device="cpu")
        if model.history:
            raise ValueError("This pilot requires history=0; history must not be silently dropped")
        _WORKER.update(path=path, evaluator=TorchEvaluator(model, "cpu"))
    factory, skills = _WORKER["factory"], _WORKER["skills"]
    matchup = _scenario_matchup(factory, skills, seed)
    roster_json = json.dumps([matchup[0], matchup[1], asdict(matchup[2]), asdict(matchup[3])],
                             ensure_ascii=False, sort_keys=True)
    lineup_hash = hashlib.sha256(roster_json.encode("utf-8")).hexdigest()
    rows, records = [], []
    for side in ("A", "B"):
        random.seed(game_seed)
        np.random.seed(game_seed)
        torch.manual_seed(game_seed)
        battle = _build_eval_battle(factory, matchup)
        player = battle.player_a if side == "A" else battle.player_b
        opponent = battle.player_b if side == "A" else battle.player_a
        agent = DirectPolicyAgent(side, player, _WORKER["evaluator"],
                                  stochastic=stochastic, record=record,
                                  rng=np.random.default_rng(policy_seed) if isinstance(seed, ScenarioSeed) else None)
        rule = FrozenRuleAgent("B" if side == "A" else "A", opponent)
        agents = (agent, rule) if side == "A" else (rule, agent)
        started = time.monotonic()
        trace = hashlib.sha256()
        while not battle.is_finished and battle.turn < max_turns:
            battle.execute_turn_headless(*agents)
            state_summary = [battle.turn, battle.player_a.active_index, battle.player_b.active_index,
                             battle.player_a.lives, battle.player_b.lives,
                             [(s.current_hp, s.energy) for p in (battle.player_a, battle.player_b) for s in p.team]]
            trace.update(json.dumps(state_summary, separators=(",", ":")).encode("utf-8"))
            if time.monotonic() - started > timeout_s:
                raise TimeoutError(f"pair={pair} seed={roster_seed} side={side}: game exceeded {timeout_s}s")
        reward, reason = terminal_result(battle, side)
        if reason == "draw_or_cap":
            reason = "turn_cap" if battle.turn >= max_turns else "stalemate"
        for record in agent.records:
            record["return"] = reward
        records.extend(agent.records)
        trace.update(json.dumps(agent.actions).encode("utf-8"))
        rows.append({"pair": pair, "side": side, "roster_seed": roster_seed,
                     "battle_seed": game_seed, "policy_seed": policy_seed, "lineup_hash": lineup_hash,
                     "trajectory_hash": trace.hexdigest(),
                     "score": (reward + 1) / 2, "reason": reason, "turns": battle.turn,
                     "seconds": time.monotonic() - started, "decisions": agent.decisions,
                     "forced_skips": agent.forced_skips})
    return rows, records


def _collect(pool, path, seeds, *, stochastic, max_turns, timeout_s, workers, record=None):
    tasks = [(str(Path(path).resolve()), i, seed, stochastic, max_turns, timeout_s,
              stochastic if record is None else record)
             for i, seed in enumerate(seeds)]
    jobs = [pool.apply_async(_play_pair, (task,)) for task in tasks]
    # A parent deadline also catches a single engine turn that never returns.
    # Pool.__exit__ terminates pending workers on error instead of waiting forever.
    waves = (len(tasks) + workers - 1) // workers
    deadline = time.monotonic() + 30 + waves * 2 * timeout_s
    rows, records = [], []
    started = time.monotonic()
    for job in jobs:
        pair_rows, pair_records = job.get(timeout=max(.01, deadline - time.monotonic()))
        rows.extend(pair_rows)
        records.extend(pair_records)
        if len(rows) % 16 == 0 or len(rows) == len(tasks) * 2:
            print(json.dumps({"phase": "collect", "training": stochastic, "games": len(rows),
                              "total": len(tasks) * 2, "seconds": time.monotonic() - started}), flush=True)
    return rows, records


def _update(model, anchor, optimizer, records, *, device, epochs, batch_size, target_kl, anchor_coef=.02):
    if not records:
        raise ValueError("No policy decisions collected")
    states = {k: torch.from_numpy(np.stack([r["state"][k] for r in records]))
              for k in records[0]["state"]}
    masks = torch.from_numpy(np.stack([r["mask"] for r in records]))
    actions = torch.tensor([r["action"] for r in records], dtype=torch.long)
    old_logp = torch.tensor([r["old_logp"] for r in records], dtype=torch.float32)
    returns = torch.tensor([r["return"] for r in records], dtype=torch.float32)
    advantages = returns - torch.tensor([r["value"] for r in records], dtype=torch.float32)
    advantages = (advantages - advantages.mean()) / advantages.std(unbiased=False).clamp_min(1e-6)
    # Keep dropout disabled in both rollout and gradient updates: PPO ratios must
    # compare the same policy, not unrelated dropout masks. eval() permits gradients.
    model.eval()
    metrics, stopped = [], False
    for _ in range(epochs):
        for ids in torch.randperm(len(records)).split(batch_size):
            x = {k: v[ids].to(device) for k, v in states.items()}
            mask = masks[ids].to(device)
            with torch.no_grad():
                _, anchor_p = anchor.forward_with_mask(x, mask)
            value, logits = model(x)
            loss, metric = ppo_loss(logits, value, mask, actions[ids].to(device),
                                    old_logp[ids].to(device), advantages[ids].to(device),
                                    returns[ids].to(device), anchor_p, anchor_coef=anchor_coef)
            if metric["approx_kl"] > target_kl:
                stopped = True
                break
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
            metric["gradient_norm"] = float(norm)
            metrics.append(metric)
        if stopped:
            break
    summary = {key: float(np.mean([m[key] for m in metrics])) for key in metrics[0]} if metrics else {}
    summary.update(samples=len(records), optimizer_steps=len(metrics), kl_stopped=stopped)
    return summary


def _write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(args):
    if args.games < 2 or args.games % 2 or min(args.dev_pairs, args.test_pairs, args.workers,
                                             args.epochs, args.batch_size, args.max_turns) < 1:
        raise ValueError("Even games >=2 and positive evaluation/worker/training counts required")
    if args.updates < 0 or min(args.lr, args.target_kl, args.timeout_s, args.train_budget_s) <= 0:
        raise ValueError("Updates must be nonnegative; optimizer and timeout parameters positive")
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    torch.set_num_threads(2)
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    model = ModularBattleNet.load(args.base, device=args.device)
    if model.history:
        raise ValueError("history>0 checkpoints are unsupported in this bounded pilot")
    anchor = copy.deepcopy(model).eval()
    for param in anchor.parameters():
        param.requires_grad_(False)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.)
    seeds = split_seeds(args.seed, args.updates, args.games, args.dev_pairs, args.test_pairs)
    base = out / "baseline.pt"
    model.save(str(base))
    manifest = {"config": vars(args), "seeds": seeds, "base_sha256": _sha(args.base),
                "runner_sha256": _sha(__file__), "rule_strategy": asdict(TeamStrategy()),
                "rule_sha256": _sha("backend/sim/agent_v2.py"),
                "engine_sha256": _sha("backend/sim/battle.py"),
                "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                "torch": torch.__version__, "num_actions": NUM_ACTIONS,
                "reward": "actual winner +/-1; draws and turn cap 0; timeout aborts",
                "rule_adapter": "restore battle agent callbacks after V2 planning; otherwise default V2",
                "selection": "highest development pair mean; ties retain earlier checkpoint",
                "success": "at least 128 test pairs; score >=0.60 and pair-bootstrap CI lower >0.50",
                "budget": "soft training budget checked between updates; parent collection deadlines terminate stuck workers",
                "evaluation_policy": "greedy direct policy; same 150-turn cap as training by default"}
    _write_json(out / "manifest.json", manifest)
    history, current, selected = [], base, base
    started = time.monotonic()
    kwargs = dict(max_turns=args.max_turns, timeout_s=args.timeout_s, workers=args.workers)
    with mp.get_context("spawn").Pool(processes=args.workers, initializer=_worker_init) as pool:
        dev_base, _ = _collect(pool, base, seeds["dev"], stochastic=False, **kwargs)
        best_score = paired_summary(dev_base)["score"]
        _write_json(out / "dev_baseline.json", {"summary": paired_summary(dev_base), "games": dev_base})
        print(json.dumps({"phase": "baseline", "dev_score": best_score,
                          "seconds": time.monotonic() - started}), flush=True)
        for step, train_seeds in enumerate(seeds["train"], 1):
            if time.monotonic() - started > args.train_budget_s:
                print(json.dumps({"phase": "training_budget_reached", "completed_updates": step - 1}), flush=True)
                break
            phase_start = time.monotonic()
            rows, records = _collect(pool, current, train_seeds, stochastic=True, **kwargs)
            rollout_seconds = time.monotonic() - phase_start
            phase_start = time.monotonic()
            update = _update(model, anchor, optimizer, records, device=args.device, epochs=args.epochs,
                             batch_size=args.batch_size, target_kl=args.target_kl)
            update["rollout_seconds"] = rollout_seconds
            update["update_seconds"] = time.monotonic() - phase_start
            current = out / f"update_{step:02d}.pt"
            model.save(str(current))
            dev, _ = _collect(pool, current, seeds["dev"], stochastic=False, **kwargs)
            stats = paired_summary(dev, dev_base)
            if stats["score"] > best_score:
                selected, best_score = current, stats["score"]
            record = {"step": step, "checkpoint": str(current), "training": paired_summary(rows),
                      "update": update, "development": stats, "elapsed_s": time.monotonic() - started}
            history.append(record)
            _write_json(out / f"update_{step:02d}.json", {**record, "train_games": rows, "dev_games": dev})
            print(json.dumps(record, ensure_ascii=False), flush=True)
        # Selection is frozen before either final-test result is opened.
        _write_json(out / "selection.json", {"checkpoint": str(selected), "dev_score": best_score,
                                             "completed_updates": len(history)})
        final_base, _ = _collect(pool, base, seeds["test"], stochastic=False, **kwargs)
        final, _ = (_collect(pool, selected, seeds["test"], stochastic=False, **kwargs)
                    if selected != base else (final_base, []))
    summary = paired_summary(final, final_base)
    report = {"selected_checkpoint": str(selected), "baseline": paired_summary(final_base),
              "selected": summary, "history": history, "seconds": time.monotonic() - started,
              **qualify_result(summary),
              "baseline_games": final_base, "selected_games": final}
    _write_json(out / "result.json", report)
    print(json.dumps({k: v for k, v in report.items() if k not in ("baseline_games", "selected_games", "history")},
                     ensure_ascii=False), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--out", required=True, help="New, non-existing experiment directory")
    parser.add_argument("--updates", type=int, default=8)
    parser.add_argument("--games", type=int, default=64)
    parser.add_argument("--dev-pairs", type=int, default=32)
    parser.add_argument("--test-pairs", type=int, default=128)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--lr", type=float, default=2e-5)
    parser.add_argument("--target-kl", type=float, default=.03)
    parser.add_argument("--max-turns", type=int, default=150)
    parser.add_argument("--timeout-s", type=float, default=60.)
    parser.add_argument("--train-budget-s", type=float, default=1200.)
    parser.add_argument("--seed", type=int, default=20261026)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    args = parser.parse_args()
    # Spawned processes must inherit the hash seed before Python starts.
    os.environ["PYTHONHASHSEED"] = str(args.seed)
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    run(args)


if __name__ == "__main__":
    main()
