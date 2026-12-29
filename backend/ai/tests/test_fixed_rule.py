"""Fixed-rule pilot contracts: no proxy wins, legal PPO, paired evaluation."""
from types import SimpleNamespace

import numpy as np
import pytest
import torch

from backend.ai.training.fixed_rule import (
    DirectPolicyAgent,
    FrozenRuleAgent,
    _update,
    paired_summary,
    ppo_loss,
    qualify_result,
    split_seeds,
    terminal_result,
)


def test_terminal_reward_uses_only_actual_winner():
    assert terminal_result(SimpleNamespace(winner="A"), "A") == (1.0, "decisive")
    assert terminal_result(SimpleNamespace(winner="A"), "B") == (-1.0, "decisive")
    assert terminal_result(SimpleNamespace(winner=None), "A") == (0.0, "draw_or_cap")


def test_ppo_clips_positive_and_negative_advantages_and_masks_illegal_actions():
    logits = torch.tensor([[np.log(0.8), np.log(0.2), 100.0],
                           [np.log(0.2), np.log(0.8), 100.0]], requires_grad=True)
    mask = torch.tensor([[1., 1., 0.], [1., 1., 0.]])
    old_logp = torch.log(torch.tensor([0.5, 0.5]))
    loss, metrics = ppo_loss(logits, torch.zeros(2), mask, torch.zeros(2, dtype=torch.long),
                             old_logp, torch.tensor([1., -1.]), torch.zeros(2),
                             torch.tensor([[.5, .5, 0.], [.5, .5, 0.]]),
                             entropy_coef=0., value_coef=0., anchor_coef=0.)
    assert float(loss.detach()) == pytest.approx(-0.2, abs=1e-6)
    loss.backward()
    assert torch.isfinite(logits.grad).all()
    assert torch.equal(logits.grad[:, 2], torch.zeros(2))
    assert metrics["clip_fraction"] == pytest.approx(1.)


def test_ppo_rejects_empty_mask_or_illegal_recorded_action():
    for mask in (torch.zeros(1, 2), torch.tensor([[0., 1.]])):
        with pytest.raises(ValueError, match="legal"):
            ppo_loss(torch.zeros(1, 2), torch.zeros(1), mask, torch.tensor([0]),
                     torch.zeros(1), torch.ones(1), torch.ones(1), torch.ones(1, 2) / 2)


def _rows(scores):
    return [{"pair": i // 2, "side": "AB"[i % 2], "score": s, "reason": "decisive"}
            for i, s in enumerate(scores)]


def test_summary_resamples_pairs_and_compares_matching_baseline():
    rows = _rows([1., 0., 0., 1., 1., 0.])
    summary = paired_summary(rows, _rows([0., 0., 0., 0., 0., 0.]))
    assert summary["score"] == 0.5
    assert summary["ci95"] == [0.5, 0.5]
    assert summary["delta"] == 0.5
    assert summary["delta_ci95"] == [0.5, 0.5]
    assert summary["pairs"] == 3


def test_summary_refuses_incomplete_duplicate_or_mismatched_pairs():
    with pytest.raises(ValueError, match="pair"):
        paired_summary(_rows([1.]))
    rows = _rows([1., 0.])
    with pytest.raises(ValueError, match="pair"):
        paired_summary(rows + rows)
    other = _rows([1., 0.])
    other[0]["pair"] = other[1]["pair"] = 8
    with pytest.raises(ValueError, match="pair"):
        paired_summary(rows, other)


def test_seed_splits_are_disjoint_and_reproducible():
    a = split_seeds(20261026, 4, 8, 6, 10)
    assert a == split_seeds(20261026, 4, 8, 6, 10)
    flat = [x for group in a["train"] for x in group] + a["dev"] + a["test"]
    assert len(flat) == len(set(flat))


@pytest.mark.parametrize("side", ["A", "B"])
def test_direct_agent_encodes_own_side_and_records_only_legal_actions(monkeypatch, side):
    import backend.ai.training.fixed_rule as module
    seen = []
    def encode(battle, perspective):
        seen.append(perspective)
        return {"x": np.array([1.], dtype=np.float32)}
    monkeypatch.setattr(module, "encode_battle_state", encode)
    from backend.ai.search.mcts_actions import NUM_ACTIONS
    monkeypatch.setattr(module, "get_valid_actions", lambda player, battle: ([15], np.eye(NUM_ACTIONS)[15]))
    player = SimpleNamespace()
    battle = SimpleNamespace(player_a=player if side == "A" else object(),
                             player_b=player if side == "B" else object())
    evaluator = SimpleNamespace(evaluate=lambda state, mask: (0.2, mask.copy()))
    agent = DirectPolicyAgent(side, player, evaluator, stochastic=True, record=True)
    assert agent.choose_action(battle).kind == "gather"
    assert seen == [side]
    assert agent.records[0]["action"] == 15
    assert agent.records[0]["old_logp"] == pytest.approx(0.)
    assert agent.records[0]["value"] == pytest.approx(0.2)


def test_policy_update_moves_probability_towards_rewarded_action():
    import copy
    class TinyPolicy(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.logits = torch.nn.Parameter(torch.zeros(2))
            self.value = torch.nn.Parameter(torch.zeros(1))

        def forward(self, state):
            n = len(state["x"])
            return self.value.expand(n, 1), self.logits.expand(n, 2)

        def forward_with_mask(self, state, mask):
            value, logits = self(state)
            return value, torch.softmax(logits.masked_fill(mask == 0, -1e9), dim=-1)

    model = TinyPolicy()
    records = [{"state": {"x": np.array([1.], dtype=np.float32)},
                "mask": np.ones(2, dtype=np.float32), "action": i,
                "old_logp": np.log(0.5), "return": 2 * i - 1, "value": 0.}
               for i in [0, 1] * 4]
    metric = _update(model, copy.deepcopy(model), torch.optim.SGD(model.parameters(), lr=.1),
                     records, device="cpu", epochs=1, batch_size=8, target_kl=.03)
    assert metric["optimizer_steps"] == 1
    assert model.logits[1] > model.logits[0]


def test_rule_planning_restores_real_agent_replacement_routing(monkeypatch):
    import random

    from backend.ai.heuristic import plan
    from backend.ai.heuristic.agent_v2 import RuleAgentV2
    from backend.ai.training.az.gating import _build_eval_battle
    from backend.ai.training.az.selfplay import _load_sprite_skills, _random_teams
    from backend.sim.agent import Action
    from backend.sim.factory import SimFactory
    factory = SimFactory()
    battle = _build_eval_battle(factory, _random_teams(factory, _load_sprite_skills(),
                                                     rng=random.Random(20261026)))
    student = SimpleNamespace(choose_replacement=lambda b: 3)
    rule = FrozenRuleAgent("B", battle.player_b)
    battle._agent_a, battle._agent_b = student, rule
    def real_rollout(self, b):
        plan.choose(b, self.team, [Action(kind="gather")], plies=1, k_responses=1)
        return Action(kind="gather")
    monkeypatch.setattr(RuleAgentV2, "choose_action", real_rollout)
    rule.choose_action(battle)
    assert battle._agent_a is student
    assert battle._agent_b is rule
    assert battle._get_agent("A").choose_replacement(battle) == 3


def test_rule_restores_callbacks_even_when_planning_fails(monkeypatch):
    from backend.ai.heuristic.agent_v2 import RuleAgentV2
    a, b = object(), object()
    battle = SimpleNamespace(_agent_a=a, _agent_b=b)
    def broken(self, battle):
        battle._agent_a = None
        raise RuntimeError("broken plan")
    monkeypatch.setattr(RuleAgentV2, "choose_action", broken)
    with pytest.raises(RuntimeError, match="broken plan"):
        FrozenRuleAgent("B", object()).choose_action(battle)
    assert battle._agent_a is a
    assert battle._agent_b is b


def test_small_smoke_cannot_pass_strength_target():
    small = paired_summary(_rows([1., 1.]), _rows([0., 0.]))
    assert not qualify_result(small)["passed_rule_target"]
    assert qualify_result(small)["evidence_level"] == "diagnostic_small_sample"


@pytest.mark.parametrize("side", ["A", "B"])
def test_stun_consumes_engine_turn_without_fake_policy_sample(side):
    from backend.sim.factory import SimFactory
    from backend.vm.effect import AbnormalEffect
    factory = SimFactory()
    spec = [{"name": "水灵", "skills": ["猛烈撞击"]}]
    battle = factory.build_battle(factory.build_player("A", spec), factory.build_player("B", spec))
    player = battle.player_a if side == "A" else battle.player_b
    player.item = None
    player.active.add_effect(AbnormalEffect(name="眩晕", source="test", stacks=1))
    agent = DirectPolicyAgent(side, player, None, stochastic=True, record=True)
    action, _ = battle._select_action(agent, side)
    assert battle.action_legality(side, action).status == "state_skip"
    assert action.kind == "gather"
    assert agent.records == []
    assert agent.forced_skips == 1
