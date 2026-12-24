"""Fixed-task diagnostics must not confuse replay, sampling, and generalization."""
import copy
from dataclasses import asdict

import numpy as np
import torch

from backend.ai.training.fixed_rule import ScenarioSeed, _scenario_matchup, _update
from backend.ai.training.fixed_task import fixed_task_seeds, learning_passed, stratified_summary


def test_fixed_task_reuses_rosters_but_not_rng_seeds():
    split = fixed_task_seeds(123, updates=3, repeats=2, dev_repeats=2, test_repeats=3)
    assert split == fixed_task_seeds(123, updates=3, repeats=2, dev_repeats=2, test_repeats=3)
    rosters = set(split["rosters"])
    sections = split["train"] + [split["dev"], split["fit"], split["transfer"]]
    for section in split["train"] + [split["dev"], split["fit"]]:
        assert {s.roster_seed for s in section} == rosters
        assert all(s.mirror for s in section)
    assert not rosters & {s.roster_seed for s in split["transfer"]}
    battle_seeds = [s.battle_seed for section in sections for s in section]
    policy_seeds = [s.policy_seed for section in sections for s in section]
    assert len(set(battle_seeds + policy_seeds)) == len(battle_seeds + policy_seeds)


def test_mirror_builds_equal_specs_and_independent_players():
    from backend.ai.training.az.gating import _build_eval_battle
    from backend.ai.training.az.selfplay import _load_sprite_skills
    from backend.sim.factory import SimFactory
    f = SimFactory()
    match = _scenario_matchup(f, _load_sprite_skills(), ScenarioSeed(123, 456, 789, True))
    assert match[0] == match[1]
    assert asdict(match[2]) == asdict(match[3])
    b = _build_eval_battle(f, match)
    assert b.player_a.team[0] is not b.player_b.team[0]
    hp = b.player_b.team[0].current_hp
    b.player_a.team[0].current_hp = 1
    assert b.player_b.team[0].current_hp == hp


def _rows(roster, pair_start, scores):
    return [{"roster_seed": roster, "pair": pair_start + i // 2, "side": "AB"[i % 2],
             "battle_seed": 100 + pair_start + i // 2, "policy_seed": 200 + pair_start + i // 2,
             "score": score, "reason": "decisive", "trajectory_hash": str(i)}
            for i, score in enumerate(scores)]


def test_fixed_rosters_are_equal_weight_even_if_repetition_counts_differ():
    rows = _rows(11, 0, [1., 1.]) + _rows(22, 10, [0., 0.] * 3)
    baseline = [{**r, "score": 0.} for r in rows]
    report = stratified_summary(rows, baseline)
    assert report["score"] == .5
    assert report["delta"] == .5
    assert report["delta_ci95"] == [.5, .5]
    assert report["rosters"] == 2
    assert report["scope"] == "conditional_on_fixed_rosters"


def test_smoke_cannot_pass_fixed_task_learning_gate():
    report = {"score": 1., "delta": .5, "delta_ci95": [.5, .5], "rosters": 4,
              "by_roster": [{"pairs": 1} for _ in range(4)]}
    assert not learning_passed(report)
    for group in report["by_roster"]:
        group["pairs"] = 8
    assert learning_passed(report)


def test_anchor_can_really_be_disabled_for_overfit_diagnostic():
    class Tiny(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.logits = torch.nn.Parameter(torch.zeros(2))
            self.value = torch.nn.Parameter(torch.zeros(1))

        def forward(self, x):
            return self.value.expand(len(x["x"]), 1), self.logits.expand(len(x["x"]), 2)

        def forward_with_mask(self, x, mask):
            value, logits = self(x)
            return value, logits.softmax(-1)

    free, anchored = Tiny(), Tiny()
    reference = Tiny()
    with torch.no_grad():
        reference.logits.copy_(torch.tensor([2., -2.]))
    records = [{"state": {"x": np.ones(1, dtype=np.float32)}, "mask": np.ones(2, dtype=np.float32),
                "action": i % 2, "old_logp": np.log(.5), "value": 0., "return": 0.}
               for i in range(8)]
    for model, coefficient in ((free, 0.), (anchored, 1.)):
        _update(model, copy.deepcopy(reference), torch.optim.SGD(model.parameters(), lr=.1),
                records, device="cpu", epochs=1, batch_size=8, target_kl=.03, anchor_coef=coefficient)
    assert torch.equal(free.logits, torch.zeros(2))
    assert anchored.logits[0] > anchored.logits[1]
