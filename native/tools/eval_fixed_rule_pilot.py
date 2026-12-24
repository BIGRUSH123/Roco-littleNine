"""Complete a frozen pilot's interrupted evaluation without retraining/reselecting.

Example: env/python.exe native/tools/eval_fixed_rule_pilot.py --run checkpoints/fixed_rule_20261026_pilot
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend.engine.ai import train_fixed_rule as pilot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True)
    parser.add_argument("--timeout-s", type=float, help="Wall-clock limit only; does not change turn cap or scoring")
    args = parser.parse_args()
    run = Path(args.run).resolve()
    target = run / "evaluation.json"
    if target.exists():
        raise FileExistsError(f"Refusing to replace completed evaluation: {target}")
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    selection = json.loads((run / "selection.json").read_text(encoding="utf-8"))
    diagnostic = json.loads((run / "diagnostic_selection.json").read_text(encoding="utf-8"))
    cfg = manifest["config"]
    timeout_s = args.timeout_s if args.timeout_s is not None else cfg["timeout_s"]
    if timeout_s <= 0:
        raise ValueError("timeout-s must be positive")
    base, selected = run / "baseline.pt", Path(selection["checkpoint"])
    candidate = Path(diagnostic["checkpoint"])
    if pilot._sha(candidate) != diagnostic["sha256"]:
        raise ValueError("Frozen diagnostic checkpoint hash changed")
    os.environ["PYTHONHASHSEED"] = str(cfg["seed"])
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["ROCO_SELFPLAY_GAME"] = "python"
    pilot._write_json(run / "evaluation_manifest.json", {
        "test_seeds": manifest["seeds"]["test"], "config": cfg,
        "training_runner_sha256": manifest["runner_sha256"],
        "evaluation_runner_sha256": pilot._sha(pilot.__file__),
        "baseline_sha256": pilot._sha(base), "selected_sha256": pilot._sha(selected),
        "diagnostic_sha256": pilot._sha(candidate), "diagnostic_selection": diagnostic,
        "evaluation_timeout_s": timeout_s,
        "repair": "Handle engine state_skip without a fake PPO sample; all frozen weights retained",
    })
    started = time.monotonic()
    settings = dict(stochastic=False, max_turns=cfg["max_turns"], timeout_s=timeout_s,
                    workers=cfg["workers"])
    with mp.get_context("spawn").Pool(processes=cfg["workers"], initializer=pilot._worker_init) as pool:
        baseline, _ = pilot._collect(pool, base, manifest["seeds"]["test"], **settings)
        # Persist completed raw evidence before evaluating the next frozen policy.
        pilot._write_json(run / "test_baseline.json", baseline)
        selected_games = baseline if selected == base else pilot._collect(
            pool, selected, manifest["seeds"]["test"], **settings)[0]
        candidate_games, _ = pilot._collect(pool, candidate, manifest["seeds"]["test"], **settings)
    summary = pilot.paired_summary(candidate_games, baseline)
    result = {"baseline": pilot.paired_summary(baseline),
              "selected_checkpoint": str(selected),
              "selected": pilot.paired_summary(selected_games, baseline),
              "diagnostic_checkpoint": str(candidate), "diagnostic": summary,
              **pilot.qualify_result(summary), "seconds": time.monotonic() - started,
              "baseline_games": baseline, "diagnostic_games": candidate_games,
              "note": "Diagnostic comparison does not alter development-set selection or deploy a model"}
    pilot._write_json(target, result)
    print(json.dumps({k: v for k, v in result.items() if not k.endswith("_games")},
                     ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
