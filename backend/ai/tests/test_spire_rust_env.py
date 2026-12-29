"""backend/ai/tests/test_spire_rust_env.py — Spire PPO Rust 引擎与编码器对齐测试。"""

from __future__ import annotations

import json
import random

import numpy as np
import pytest

from backend.ai.models.spire.spire_encoder import (
    encode_spire_state,
    state_potential,
)
from backend.ai.models.spire.spire_model import SpireBattleNet
from backend.ai.search.evaluator import TorchEvaluator
from backend.ai.search.mcts_actions import (
    _bench_to_team_index as bench_to_team_index,
    get_valid_actions,
)
from backend.ai.training.az.selfplay import _load_sprite_skills, _random_teams
from backend.ai.training.ppo.agents import (
    _build_battle_with_lives,
    _rotate_lead,
    battle_hp_alive_snapshot,
)
from backend.ai.training.ppo.rust_env import (
    _build_ppo_spec_from_matchup,
    _run_one_game_rust,
    ensure_rust_spire_vocabs,
    is_rust_ppo_available,
    should_use_rust_env,
)
from backend.ai.training.ppo.workers import _run_one_game_core
from backend.sim.agent import Action, Agent
from backend.sim.factory import SimFactory

pytestmark = pytest.mark.skipif(
    not is_rust_ppo_available(),
    reason="roco_engine with Spire RustBattleEnv is not built/installed",
)


def _assert_state_dicts_close(py_d: dict, rs_d: dict, *, tag: str, atol: float = 1e-4) -> None:
    assert set(py_d.keys()) == set(rs_d.keys()), f"{tag}: key mismatch"
    for k in sorted(py_d.keys()):
        a = np.asarray(py_d[k])
        b = np.asarray(rs_d[k])
        assert a.shape == b.shape, f"{tag}.{k}: shape {a.shape} != {b.shape}"
        if np.issubdtype(a.dtype, np.integer):
            assert np.array_equal(a, b), f"{tag}.{k}: int mismatch"
        else:
            mx = float(np.max(np.abs(a.astype(np.float64) - b.astype(np.float64))))
            assert mx <= atol, f"{tag}.{k}: max_diff={mx:.6f} > {atol}"


def test_should_use_rust_env_routing(monkeypatch):
    base = {"opp_spec": ("model", "ckpt.pt")}
    monkeypatch.delenv("ROCO_PPO_ENGINE", raising=False)
    assert not should_use_rust_env(base)
    assert should_use_rust_env({**base, "use_rust_env": True})
    assert not should_use_rust_env({**base, "use_rust_env": False})
    assert not should_use_rust_env({"opp_spec": ("rule_fast", ""), "use_rust_env": True})

    monkeypatch.setenv("ROCO_PPO_ENGINE", "rust")
    assert should_use_rust_env(base)
    assert not should_use_rust_env({**base, "use_rust_env": False})
    assert not should_use_rust_env({**base, "collect_restart": True})


@pytest.mark.parametrize("seed", [201, 202, 203, 204, 205])
def test_spire_encoder_and_masks_parity(seed: int):
    import roco_engine

    ensure_rust_spire_vocabs()
    factory = SimFactory()
    skills = _load_sprite_skills()

    rng_m = random.Random(seed)
    matchup = _random_teams(factory, skills, rng=rng_m)
    team_a, team_b, _, _ = matchup
    lead_a = rng_m.randrange(len(team_a))
    lead_b = rng_m.randrange(len(team_b))

    random.seed(seed)
    battle = _build_battle_with_lives(factory, matchup, lead_a=lead_a, lead_b=lead_b)
    spec_json = _build_ppo_spec_from_matchup(
        seed, factory, matchup, lead_a=lead_a, lead_b=lead_b
    )
    env = roco_engine.RustBattleEnv(spec_json, seed)

    seen_a = {battle.player_b.active_index}
    seen_b = {battle.player_a.active_index}
    action_rng = random.Random(seed * 17 + 3)
    chosen_main: dict[str, int] = {}
    turn_started = {"val": False}

    class ParityAgent(Agent):
        def __init__(self, side: str):
            self.side = side

        def choose_action(self, b):
            team = self.side
            if not turn_started["val"]:
                env.begin_turn()
                turn_started["val"] = True
                seen_a.add(b.player_b.active_index)
                seen_b.add(b.player_a.active_index)

            seen = seen_a if team == "A" else seen_b
            _, py_mask = get_valid_actions(b.get_player(team), b)
            rs_mask = env.valid_actions_mask(team)
            assert np.array_equal(py_mask, rs_mask), f"seed={seed} t={b.turn} side={team}: mask mismatch"

            py_phi = state_potential(b, perspective=team)
            rs_phi = env.state_potential(team)
            assert abs(py_phi - rs_phi) <= 1e-5

            py_snap = battle_hp_alive_snapshot(b, team)
            rs_snap = env.hp_alive_snapshot(team)
            assert np.allclose(py_snap, rs_snap, atol=1e-5)

            opp_p = b.player_b if team == "A" else b.player_a
            py_seen = {id(opp_p.team[i]) for i in seen if i < len(opp_p.team)}
            for fog in (False, True):
                py_enc = encode_spire_state(
                    b,
                    perspective=team,
                    mask_opp_bench=fog,
                    fog_of_war=fog,
                    seen_opp_sprites=py_seen if fog else None,
                )
                rs_enc = env.encode_spire(team, fog, fog, sorted(seen) if fog else None)
                _assert_state_dicts_close(
                    py_enc, rs_enc, tag=f"seed={seed} t={b.turn} side={team} fog={fog}"
                )

            valid_idx = np.where(py_mask)[0].tolist()
            if 16 in valid_idx and action_rng.random() < 0.25:
                env.apply_item(team, None)
                return Action(kind="item")
            main_valid = [i for i in valid_idx if i < 16]
            if not main_valid:
                chosen_main[team] = 15
                return Action(kind="gather")
            idx = action_rng.choice(main_valid)
            chosen_main[team] = idx
            if idx < 10:
                return Action(kind="skill", skill_index=idx)
            if idx < 15:
                ti = bench_to_team_index(b.get_player(team), idx - 10)
                return Action(kind="switch", switch_index=ti)
            return Action(kind="gather")

        def choose_replacement(self, b):
            p = b.get_player(self.side)
            for i, s in enumerate(p.team):
                if i != p.active_index and not s.is_fainted:
                    return i
            return 0

    ag_a, ag_b = ParityAgent("A"), ParityAgent("B")
    for _ in range(25):
        if battle.is_finished or env.is_finished:
            assert battle.is_finished == env.is_finished
            assert battle.winner == env.winner
            break
        turn_started["val"] = False
        chosen_main.clear()
        battle.execute_turn_headless(ag_a, ag_b)
        env.resolve_turn(chosen_main["A"], chosen_main["B"])


@pytest.mark.parametrize(
    "seed,side,fog_of_war,record_full_state",
    [
        (301, "A", False, False),
        (302, "B", True, True),
        (303, "A", True, False),
    ],
)
def test_ppo_rollout_rust_vs_python_exact_parity(
    seed: int, side: str, fog_of_war: bool, record_full_state: bool
):
    import torch

    torch.manual_seed(42)
    model = SpireBattleNet(d_model=64, num_layers=1, nhead=4)
    model.eval()
    evaluator = TorchEvaluator(model, "cpu")
    eval_factory = lambda _ref: evaluator  # noqa: E731

    factory = SimFactory()
    skills = _load_sprite_skills()
    rng_m = random.Random(seed)
    matchup = _random_teams(factory, skills, rng=rng_m)
    lead_a = rng_m.randrange(len(matchup[0]))
    lead_b = rng_m.randrange(len(matchup[1]))

    task_base = {
        "model_path": "live",
        "pair": 0,
        "side": side,
        "roster_idx": 0,
        "matchup": matchup,
        "lineup_hash": "test_hash",
        "battle_seed": seed,
        "policy_seed": seed * 13 + 7,
        "max_turns": 25,
        "stochastic": True,
        "record": True,
        "opp_spec": ("model", "live"),
        "gamma": 0.99,
        "gae_lambda": 0.95,
        "pbrs_scale": 1.0,
        "switch_ping_pong_penalty": 0.02,
        "switch_streak_penalty": 0.015,
        "switch_penalty_cap": 0.5,
        "lives_weight": 0.4,
        "hp_weight": 0.2,
        "fog_of_war": fog_of_war,
        "record_full_state": record_full_state,
        "lead_a": lead_a,
        "lead_b": lead_b,
        "restart": None,
        "collect_restart": False,
    }

    py_row, py_recs, _ = _run_one_game_core(
        {**task_base, "use_rust_env": False}, factory, eval_factory
    )
    rs_row, rs_recs, _ = _run_one_game_core(
        {**task_base, "use_rust_env": True}, factory, eval_factory
    )

    assert rs_row["score"] == py_row["score"]
    assert rs_row["reason"] == py_row["reason"]
    assert rs_row["turns"] == py_row["turns"]
    assert rs_row["decisions"] == py_row["decisions"]
    assert len(rs_recs) == len(py_recs) and len(rs_recs) > 0

    for i, (pr, rr) in enumerate(zip(py_recs, rs_recs)):
        assert rr["action"] == pr["action"], f"step {i} action"
        assert rr["turn"] == pr["turn"], f"step {i} turn"
        assert rr["is_replacement"] == pr["is_replacement"], f"step {i} is_replacement"
        assert rr["opp_action"] == pr["opp_action"], f"step {i} opp_action"
        assert rr["turns_left_bucket"] == pr["turns_left_bucket"], f"step {i} turns_left_bucket"
        assert rr["short_horizon_valid"] == pr["short_horizon_valid"], f"step {i} sh_valid"
        assert rr.get("is_voluntary_switch") == pr.get("is_voluntary_switch")
        assert rr.get("is_switch_ping_pong") == pr.get("is_switch_ping_pong")
        assert rr.get("is_switch_streak") == pr.get("is_switch_streak")
        assert rr.get("is_free_step") == pr.get("is_free_step")
        assert np.array_equal(rr["mask"], pr["mask"]), f"step {i} mask"
        for fk in ("potential", "old_logp", "value", "reward", "advantage", "return"):
            assert abs(float(rr[fk]) - float(pr[fk])) <= 1e-3, f"step {i} {fk}: {rr[fk]} vs {pr[fk]}"
        assert np.allclose(rr["short_horizon_target"], pr["short_horizon_target"], atol=1e-4)
        _assert_state_dicts_close(pr["state"], rr["state"], tag=f"step {i} state")
        if record_full_state:
            _assert_state_dicts_close(pr["full_state"], rr["full_state"], tag=f"step {i} full_state")
