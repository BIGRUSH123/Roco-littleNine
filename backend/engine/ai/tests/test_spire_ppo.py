"""backend/engine/ai/tests/test_spire_ppo.py — SpireNet/AlphaDefect 风格组件契约测试"""

from __future__ import annotations

import copy
import random
from types import SimpleNamespace

import numpy as np
import pytest
import torch

from backend.engine.ai.core.evaluator import TorchEvaluator
from backend.engine.ai.core.mcts import NUM_ACTIONS, get_valid_actions
from backend.engine.ai.core.spire_encoder import (
    SPIRE_OBS_KEYS,
    encode_spire_state,
    get_entity_vocab_sizes,
    state_potential,
)
from backend.engine.ai.core.spire_model import SpireBattleNet
from backend.engine.ai.train import _build_eval_battle, _load_sprite_skills, _random_teams
from backend.engine.ai.train_spire_ppo import (
    PFSPPool,
    RestartSpec,
    SpirePolicyAgent,
    _ActionRecorder,
    _ReplayAgent,
    build_roster_pool,
    compute_episode_gae,
    pick_failure_restart_turn,
    ppo_update,
    run,
    update_ema,
)
from backend.sim.factory import SimFactory


def _make_sample_battle(seed: int = 20261224):
    factory = SimFactory()
    skills = _load_sprite_skills()
    matchup = _random_teams(factory, skills, rng=random.Random(seed))
    return factory, _build_eval_battle(factory, matchup)


def test_spire_encoder_produces_finite_ids_consequences_and_is_readonly():
    _, battle = _make_sample_battle()
    hp_before = [
        (s.current_hp, s.energy)
        for p in (battle.player_a, battle.player_b)
        for s in p.team
    ]

    state_a = encode_spire_state(battle, perspective="A")
    state_b = encode_spire_state(battle, perspective="B")
    masked_a = encode_spire_state(battle, perspective="A", mask_opp_bench=True)

    hp_after = [
        (s.current_hp, s.energy)
        for p in (battle.player_a, battle.player_b)
        for s in p.team
    ]
    assert hp_before == hp_after
    assert set(state_a.keys()) == SPIRE_OBS_KEYS
    for k, arr in state_a.items():
        assert np.isfinite(arr).all(), f"nonfinite in {k}"

    # 显式 ID 非零（己方/对方场上精灵与技能均映射到词表）
    assert state_a["sprite_ids"][0] > 0
    assert state_a["sprite_ids"][6] > 0
    assert (state_a["skill_ids"] > 0).any()
    assert (state_a["opp_skill_ids"] > 0).any()

    # 视角镜像一致性：A 视角对方场上 ID == B 视角己方场上 ID
    assert state_a["sprite_ids"][6] == state_b["sprite_ids"][0]
    assert state_a["sprite_ids"][0] == state_b["sprite_ids"][6]

    # mask_opp_bench 严格清空对方板凳（索引 7..11）
    assert np.all(masked_a["sprite_ids"][7:] == 0)
    assert np.all(masked_a["sprite_stats"][7:] == 0)


def test_spire_model_pointer_slot_permutation_equivariance():
    """SpireNet Pointer 策略头契约：交换技能槽或板凳槽，对应 logit 同步交换，价值不变。"""
    _, battle = _make_sample_battle()
    raw = encode_spire_state(battle, perspective="A")
    batch = {k: torch.from_numpy(v).unsqueeze(0) for k, v in raw.items()}

    model = SpireBattleNet(d_model=64, num_layers=2, nhead=4).eval()
    with torch.no_grad():
        val1, logits1, win1 = model.forward_full(batch)

    assert val1.shape == (1, 1)
    assert logits1.shape == (1, NUM_ACTIONS)
    assert win1.shape == (1, 1)
    assert torch.isfinite(val1).all() and torch.isfinite(logits1).all()

    # 交换己方技能槽 0 与 1
    swapped_sk = {k: v.clone() for k, v in batch.items()}
    for key in ("skill_ids", "skill_elements", "skill_features"):
        swapped_sk[key][:, [0, 1]] = swapped_sk[key][:, [1, 0]]
    with torch.no_grad():
        val2, logits2, win2 = model.forward_full(swapped_sk)

    assert torch.allclose(val1, val2, atol=1e-5)
    assert torch.allclose(win1, win2, atol=1e-5)
    assert torch.allclose(logits1[0, 0], logits2[0, 1], atol=1e-5)
    assert torch.allclose(logits1[0, 1], logits2[0, 0], atol=1e-5)
    assert torch.allclose(logits1[0, 2:], logits2[0, 2:], atol=1e-5)

    # 交换己方板凳槽 0 与 2（对应 sprite 槽 1 与 3，动作 10 与 12）
    swapped_bn = {k: v.clone() for k, v in batch.items()}
    for key in ("sprite_ids", "trait_ids", "sprite_elements", "sprite_stats", "sprite_states"):
        swapped_bn[key][:, [1, 3]] = swapped_bn[key][:, [3, 1]]
    swapped_bn["bench_conseq"][:, [0, 2]] = swapped_bn["bench_conseq"][:, [2, 0]]
    with torch.no_grad():
        val3, logits3, _ = model.forward_full(swapped_bn)

    assert torch.allclose(val1, val3, atol=1e-5)
    assert torch.allclose(logits1[0, 10], logits3[0, 12], atol=1e-5)
    assert torch.allclose(logits1[0, 12], logits3[0, 10], atol=1e-5)


def test_spire_model_save_load_and_torch_evaluator(tmp_path):
    _, battle = _make_sample_battle()
    state = encode_spire_state(battle, perspective="A")
    _, mask = get_valid_actions(battle.player_a, battle)

    sp_v, sk_v, tr_v = get_entity_vocab_sizes()
    model = SpireBattleNet(
        d_model=64, num_layers=2, nhead=4,
        species_vocab_size=sp_v, skill_vocab_size=sk_v, trait_vocab_size=tr_v,
    ).eval()
    ckpt = tmp_path / "spire.pt"
    model.save(str(ckpt))
    loaded = SpireBattleNet.load(str(ckpt), device="cpu")

    ev_a = TorchEvaluator(model, "cpu")
    ev_b = TorchEvaluator(loaded, "cpu")
    va, pa = ev_a.evaluate(state, mask)
    vb, pb = ev_b.evaluate(state, mask)
    assert va == pytest.approx(vb, abs=1e-5)
    assert np.allclose(pa, pb, atol=1e-5)
    assert np.all(pb[mask < 0.5] == 0.0)
    assert pb.sum() == pytest.approx(1.0, abs=1e-5)


def test_pbrs_telescoping_invariance_and_gae_exactness():
    """PBRS 折现总回报严格等于 gamma^(T-1)*R_term - Phi(s_0)，不改变最优策略。"""
    gamma = 0.99
    lam = 0.95
    phis = [0.1, 0.25, -0.05, 0.4]
    vals = [0.05, 0.1, -0.1, 0.2]
    recs = [{"potential": p, "value": v} for p, v in zip(phis, vals, strict=True)]
    compute_episode_gae(recs, terminal_reward=1.0, gamma=gamma, gae_lambda=lam, pbrs_scale=1.0)

    discounted_sum = sum((gamma ** t) * r["reward"] for t, r in enumerate(recs))
    expected = (gamma ** (len(recs) - 1)) * 1.0 - phis[0]
    assert discounted_sum == pytest.approx(expected, abs=1e-6)
    assert all(r["win_target"] == 1.0 for r in recs)

    # 验证单步 lam=1.0 时 return_0 == discounted_sum
    recs_mc = [{"potential": p, "value": v} for p, v in zip(phis, vals, strict=True)]
    compute_episode_gae(recs_mc, terminal_reward=1.0, gamma=gamma, gae_lambda=1.0, pbrs_scale=1.0)
    assert recs_mc[0]["return"] == pytest.approx(expected, abs=1e-6)


def test_failure_restart_replay_matches_recorded_midgame_state():
    """确定性动作前缀回放必须把战局精准还原到中局同一状态。"""
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=2, seed=42, team_size=3)
    factory = SimFactory()
    model = SpireBattleNet(d_model=64, num_layers=1, nhead=4).eval()
    ev = TorchEvaluator(model, "cpu")

    random.seed(999)
    np.random.seed(999)
    battle1 = _build_eval_battle(factory, rosters[0])
    a1 = _ActionRecorder(SpirePolicyAgent("A", battle1.player_a, ev, stochastic=True, record=True, rng=np.random.default_rng(1)))
    b1 = _ActionRecorder(SpirePolicyAgent("B", battle1.player_b, ev, stochastic=True, record=False, rng=np.random.default_rng(2)))
    snap_turn = 3
    snap_hp = None
    for _ in range(5):
        if battle1.is_finished:
            break
        battle1.execute_turn_headless(a1, b1)
        if battle1.turn == snap_turn:
            snap_hp = [(s.current_hp, s.energy) for p in (battle1.player_a, battle1.player_b) for s in p.team]

    assert snap_hp is not None
    rst = RestartSpec(
        roster_idx=0, battle_seed=999, side="A", restart_turn=snap_turn,
        actions_a=list(a1.actions), repl_a=list(a1.replacements),
        actions_b=list(b1.actions), repl_b=list(b1.replacements),
    )

    random.seed(999)
    np.random.seed(999)
    battle2 = _build_eval_battle(factory, rosters[0])
    ra = _ReplayAgent("A", battle2.player_a, rst.actions_a, rst.repl_a)
    rb = _ReplayAgent("B", battle2.player_b, rst.actions_b, rst.repl_b)
    for _ in range(rst.restart_turn):
        battle2.execute_turn_headless(ra, rb)
    replay_hp = [(s.current_hp, s.energy) for p in (battle2.player_a, battle2.player_b) for s in p.team]
    assert replay_hp == snap_hp
    assert not ra.exhausted and not rb.exhausted

    # pick_failure_restart_turn 合法范围
    t_pick = pick_failure_restart_turn(a1._inner.records, battle1.turn, random.Random(7))
    assert 1 <= t_pick <= max(1, battle1.turn - 1)


def test_pfsp_prioritizes_harder_opponents_and_ema_updates():
    pool = PFSPPool("rule_fast")
    pool.add_checkpoint("ckpt_1.pt")
    pool.update_results([{"opp_key": "rule_fast:default", "score": 0.0}] * 10)
    pool.update_results([{"opp_key": "model:ckpt_1.pt", "score": 1.0}] * 10)
    rng = random.Random(0)
    picks = [pool.sample(rng)[0] for _ in range(200)]
    assert picks.count("rule_fast") > picks.count("model")

    m1 = SpireBattleNet(d_model=32, num_layers=1, nhead=4)
    m2 = copy.deepcopy(m1)
    with torch.no_grad():
        for p in m1.parameters():
            p.add_(1.0)
    update_ema(m2, m1, decay=0.5)
    for p1, p2 in zip(m1.parameters(), m2.parameters(), strict=True):
        assert torch.allclose(p2, p1 - 0.5, atol=1e-5)


def test_spire_ppo_end_to_end_smoke(tmp_path):
    """端到端冒烟：2 队 3v3、2 轮更新、2 worker、启用重启与 EMA，完整跑通并落盘。"""
    out = tmp_path / "smoke_run"
    args = SimpleNamespace(
        out=str(out),
        resume="",
        roster_mode="meta_mirror",
        num_rosters=2,
        team_size=3,
        opponent="rule_fast",
        eval_opponent="rule_fast",
        updates=2,
        games_per_update=4,
        eval_pairs_per_roster=1,
        eval_every=1,
        workers=2,
        d_model=64,
        num_layers=1,
        nhead=4,
        epochs=2,
        batch_size=32,
        lr=3e-4,
        clip=0.2,
        value_coef=0.5,
        entropy_coef=0.02,
        entropy_min=0.01,
        win_aux_coef=0.25,
        target_kl=0.1,
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=1.0,
        pbrs_lives=0.4,
        pbrs_hp=0.2,
        ema_decay=0.9,
        restart_frac=0.5,
        max_turns=30,
        seed=20261224,
        device="cpu",
    )
    report = run(args)
    assert report["total_decisions"] > 0
    assert (out / "result.json").exists()
    assert (out / "model_ema.pt").exists()
    assert 0.0 <= report["final_greedy"]["score"] <= 1.0
