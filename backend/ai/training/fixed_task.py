"""Learnability diagnostic on four fixed mirror rosters, with new RNG seeds.

Sampled policy is the preregistered primary metric; greedy is reported separately.
Intervals are conditional on the named rosters, never claims about all teams.
"""
from __future__ import annotations

import argparse
import copy
import json
import multiprocessing as mp
import os
import random
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np
import torch

from backend.ai.training import fixed_rule as base
from backend.ai.training.fixed_rule import ScenarioSeed


def fixed_task_seeds(seed, *, updates, repeats, dev_repeats, test_repeats):
    rng = random.Random(seed)
    rosters = rng.sample(range(1, 2**30), 8)
    n_pairs = updates * 4 * repeats + 4 * dev_repeats + 8 * test_repeats
    seeds = iter(rng.sample(range(1, 2**30), n_pairs * 2))

    def section(task_rosters, n):
        return [ScenarioSeed(r, next(seeds), next(seeds), True) for r in task_rosters for _ in range(n)]

    return {"rosters": rosters[:4], "transfer_rosters": rosters[4:],
            "train": [section(rosters[:4], repeats) for _ in range(updates)],
            "dev": section(rosters[:4], dev_repeats),
            "fit": section(rosters[:4], test_repeats),
            "transfer": section(rosters[4:], test_repeats)}


def stratified_summary(rows, baseline=None):
    """Equal roster weights; bootstrap battle-seed pairs *within* each roster."""
    summary = base.paired_summary(rows, baseline)
    roster_ids = sorted({r["roster_seed"] for r in rows})
    rng = np.random.default_rng(49027)
    estimates, differences, resamples, delta_resamples, detail = [], [], [], [], []
    for roster in roster_ids:
        group = [r for r in rows if r["roster_seed"] == roster]
        old = [r for r in baseline if r["roster_seed"] == roster] if baseline is not None else None
        report = base.paired_summary(group, old)
        keys, values = base._pair_values(group)
        indices = rng.integers(0, len(values), size=(4096, len(values)))
        estimates.append(float(values.mean()))
        resamples.append(values[indices].mean(1))
        if old is not None:
            old_keys, old_values = base._pair_values(old)
            if keys != old_keys:
                raise ValueError("Roster pair alignment failed")
            delta = values - old_values
            differences.append(float(delta.mean()))
            delta_resamples.append(delta[indices].mean(1))
        detail.append({"roster_seed": roster, **report,
                       "side_scores": {s: float(np.mean([r["score"] for r in group if r["side"] == s]))
                                       for s in ("A", "B")},
                       "unique_trajectories": len({r.get("trajectory_hash") for r in group})})
    summary.update(score=float(np.mean(estimates)),
                   ci95=np.quantile(np.mean(resamples, axis=0), [.025, .975]).tolist(),
                   rosters=len(roster_ids), by_roster=detail, scope="conditional_on_fixed_rosters")
    if baseline is not None:
        summary.update(delta=float(np.mean(differences)),
                       delta_ci95=np.quantile(np.mean(delta_resamples, axis=0), [.025, .975]).tolist())
    return summary


def learning_passed(summary):
    by_roster = summary.get("by_roster") or ()
    return (
        summary["score"] >= .60
        and summary["delta"] >= .10
        and summary["delta_ci95"][0] > 0
        and len(by_roster) > 0
        and all(group.get("pairs", 0) >= 8 for group in by_roster)
    )


def _serialize_split(split):
    return {key: ([[asdict(s) for s in group] for group in value] if key == "train"
                  else [asdict(s) for s in value] if key in ("dev", "fit", "transfer") else value)
            for key, value in split.items()}


def run(args):
    if min(args.updates, args.repeats, args.dev_repeats, args.test_repeats, args.workers,
           args.epochs, args.batch_size, args.eval_every, args.max_turns) < 1:
        raise ValueError("Counts must be positive")
    if min(args.lr, args.timeout_s, args.train_budget_s, args.target_kl) <= 0 or args.anchor_coef < 0:
        raise ValueError("Invalid learning, timeout or anchor setting")
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    torch.set_num_threads(2)
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    model = base.ModularBattleNet.load(args.base, device=args.device)
    if model.history:
        raise ValueError("Explicit history inputs are required; this diagnostic supports history=0 only")
    anchor = copy.deepcopy(model).eval()
    for parameter in anchor.parameters():
        parameter.requires_grad_(False)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0)
    split = fixed_task_seeds(args.seed, updates=args.updates, repeats=args.repeats,
                             dev_repeats=args.dev_repeats, test_repeats=args.test_repeats)
    baseline = out / "baseline.pt"
    model.save(str(baseline))
    manifest = {"config": vars(args), "split": _serialize_split(split),
                "base_sha256": base._sha(args.base), "runner_sha256": base._sha(__file__),
                "rollout_runner_sha256": base._sha(base.__file__),
                "rule_strategy": asdict(base.TeamStrategy()),
                "primary_metric": "sampled, equal-weight fixed-roster conditional score",
                "pass_rule": "score >=.60; paired delta >=.10; stratified CI lower >0",
                "selection": "highest sampled development score among trained checkpoints; ties keep earlier",
                "deployment": "never automatically replace default model",
                "stop": "max updates / soft training budget / three updates without learning steps or >=95% draws"}
    base._write_json(out / "manifest.json", manifest)
    settings = dict(max_turns=args.max_turns, timeout_s=args.timeout_s, workers=args.workers)
    history, selected, selected_score, current = [], None, -1., baseline
    stop_reason, zero_updates, no_signal = "update_limit", 0, 0
    started = time.monotonic()

    def progress(phase, **extra):
        info = {"phase": phase, "elapsed_s": time.monotonic() - started, **extra}
        base._write_json(out / "progress.json", info)
        print(json.dumps(info, ensure_ascii=False), flush=True)

    with mp.get_context("spawn").Pool(args.workers, initializer=base._worker_init) as pool:
        def evaluate(path, seeds, label, stochastic, reference=None):
            progress(label)
            rows, records = base._collect(pool, path, seeds, stochastic=stochastic, record=False, **settings)
            if records:
                raise AssertionError("Evaluation must not create optimizer samples")
            summary = stratified_summary(rows, reference)
            base._write_json(out / f"{label}.json", {"summary": summary, "games": rows})
            return rows, summary

        # Paired zero-update replay checks independent engine/policy RNG and callback contracts.
        probe_a, _ = base._collect(pool, baseline, split["dev"][:2], stochastic=True, record=False, **settings)
        probe_b, _ = base._collect(pool, baseline, split["dev"][:2], stochastic=True, record=False, **settings)
        fields = ("pair", "side", "roster_seed", "battle_seed", "policy_seed", "lineup_hash",
                  "trajectory_hash", "score", "turns", "decisions", "forced_skips")
        replay_ok = [{k: r[k] for k in fields} for r in probe_a] == [{k: r[k] for k in fields} for r in probe_b]
        base._write_json(out / "replay_control.json", {"passed": replay_ok, "first": probe_a, "repeat": probe_b})
        if not replay_ok:
            raise RuntimeError("Zero-update replay is not reproducible; stopping before training")
        dev_base, baseline_dev = evaluate(baseline, split["dev"], "dev_baseline_sampled", True)
        evaluate(baseline, split["dev"], "dev_baseline_greedy", False)
        training_started = time.monotonic()
        for step, seeds in enumerate(split["train"], 1):
            if time.monotonic() - training_started >= args.train_budget_s:
                stop_reason = "training_time_budget"
                break
            progress("training_collection", step=step)
            rows, records = base._collect(pool, current, seeds, stochastic=True, record=True, **settings)
            progress("optimizer", step=step, samples=len(records))
            metrics = base._update(model, anchor, optimizer, records, device=args.device, epochs=args.epochs,
                                    batch_size=args.batch_size, target_kl=args.target_kl, anchor_coef=args.anchor_coef)
            metrics["nontrivial_choice_fraction"] = float(np.mean([r["mask"].sum() > 1 for r in records]))
            current = out / f"update_{step:02d}.pt"
            model.save(str(current))
            train_summary = stratified_summary(rows)
            entry = {"step": step, "checkpoint": str(current), "update": metrics, "training": train_summary,
                     "training_elapsed_s": time.monotonic() - training_started}
            zero_updates = zero_updates + 1 if metrics["optimizer_steps"] == 0 else 0
            no_signal = no_signal + 1 if train_summary["draws"] / train_summary["games"] >= .95 else 0
            if step % args.eval_every == 0 or step == args.updates or zero_updates >= 3 or no_signal >= 3:
                _, dev = evaluate(current, split["dev"], f"dev_{step:02d}_sampled", True, dev_base)
                entry["development"] = dev
                if dev["score"] > selected_score:
                    selected, selected_score = current, dev["score"]
            history.append(entry)
            base._write_json(out / f"update_{step:02d}.json", {**entry, "games": rows})
            if zero_updates >= 3 or no_signal >= 3:
                stop_reason = "zero_optimizer_steps" if zero_updates >= 3 else "uninformative_rewards"
                break
        # A budget can stop between scheduled development evaluations.
        if selected is None:
            _, dev = evaluate(current, split["dev"], "dev_last_sampled", True, dev_base)
            selected, selected_score = current, dev["score"]
        selection = {"checkpoint": str(selected), "sha256": base._sha(selected), "sampled_dev_score": selected_score,
                     "baseline_dev_score": baseline_dev["score"], "stop_reason": stop_reason,
                     "completed_updates": len(history)}
        base._write_json(out / "selection.json", selection)
        results = {}
        for mode, stochastic in (("sampled", True), ("greedy", False)):
            rows, reference = evaluate(baseline, split["fit"], f"fit_baseline_{mode}", stochastic)
            _, candidate = evaluate(selected, split["fit"], f"fit_candidate_{mode}", stochastic, rows)
            results[mode] = {"baseline": reference, "candidate": candidate}
        passed = learning_passed(results["sampled"]["candidate"]) and stop_reason not in (
            "zero_optimizer_steps", "uninformative_rewards")
        transfer = None
        if passed:
            transfer = {}
            for mode, stochastic in (("sampled", True), ("greedy", False)):
                rows, reference = evaluate(baseline, split["transfer"], f"transfer_baseline_{mode}", stochastic)
                _, candidate = evaluate(selected, split["transfer"], f"transfer_candidate_{mode}", stochastic, rows)
                transfer[mode] = {"baseline": reference, "candidate": candidate}
    report = {"selection": selection, "history": history, "fit": results, "learning_passed": passed,
              "transfer": transfer, "scope": "four fixed mirror rosters; conditional diagnostic only",
              "seconds": time.monotonic() - started}
    base._write_json(out / "result.json", report)
    progress("complete", learning_passed=passed,
             sampled_score=results["sampled"]["candidate"]["score"],
             sampled_delta=results["sampled"]["candidate"]["delta"])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--seed", type=int, default=2026102602)
    parser.add_argument("--updates", type=int, default=16)
    parser.add_argument("--repeats", type=int, default=4, help="Training battle-seed pairs per roster per update")
    parser.add_argument("--dev-repeats", type=int, default=4)
    parser.add_argument("--test-repeats", type=int, default=8)
    parser.add_argument("--eval-every", type=int, default=4)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--epochs", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--anchor-coef", type=float, default=0.)
    parser.add_argument("--target-kl", type=float, default=.03)
    parser.add_argument("--max-turns", type=int, default=150)
    parser.add_argument("--timeout-s", type=float, default=600.)
    parser.add_argument("--train-budget-s", type=float, default=900.)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    args = parser.parse_args()
    os.environ["PYTHONHASHSEED"] = str(args.seed)
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["ROCO_SELFPLAY_GAME"] = "python"
    run(args)


if __name__ == "__main__":
    main()
