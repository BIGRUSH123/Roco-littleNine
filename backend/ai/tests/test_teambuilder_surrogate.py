"""backend/ai/tests/test_teambuilder_surrogate.py — 局外编码、胜率代理模型与 Rust 采样冒烟测试。"""
from __future__ import annotations

import random
from pathlib import Path

import numpy as np
import pytest
import torch

from backend.ai.datasets.meta_teams import load_meta_teams
from backend.ai.datasets.pruning_table import load_pruning_table
from backend.ai.teambuilder.encoding import (
    SKILL_CONT_DIM,
    SPRITE_CONT_DIM,
    TeamBuildVocab,
    build_team_objects,
    encode_team,
    perturb_team_from_pruning_table,
    sample_team_from_pruning_table,
)
from backend.ai.teambuilder.sampler import evaluate_matchup_rust, load_frozen_spire_evaluator
from backend.ai.teambuilder.surrogate import (
    SurrogateConfig,
    TeamMatchupSurrogate,
    collate_encoded_teams,
    compute_surrogate_metrics,
)
from backend.ai.training.ppo.rust_env import is_rust_ppo_available
from backend.sim.factory import SimFactory


def test_encoding_and_pruning_sampler_legality():
    factory = SimFactory()
    table = load_pruning_table()
    vocab = TeamBuildVocab.build_default(factory)
    rng = random.Random(123)

    # 1) 剪枝表随机采样队可编码且 100% 通过 SimFactory 构建
    t_rand = sample_team_from_pruning_table(table, rng, tier1_only=True)
    assert len(t_rand["sprites"]) == 6
    sp_objs, item = build_team_objects(t_rand, factory)
    assert len(sp_objs) == 6
    assert item is not None

    enc = encode_team(t_rand, vocab, factory)
    assert enc["species_ids"].shape == (6,)
    assert enc["skill_ids"].shape == (6, 4)
    assert enc["bloodline_ids"].shape == (6,)
    assert enc["sprite_cont"].shape == (6, SPRITE_CONT_DIM)
    assert enc["skill_cont"].shape == (6, 4, SKILL_CONT_DIM)
    assert np.isfinite(enc["sprite_cont"]).all()
    assert np.isfinite(enc["skill_cont"]).all()

    # 2) meta 队局部扰动同样 100% 合法可构建
    train_teams = load_meta_teams(split="train")
    t_pert = perturb_team_from_pruning_table(train_teams[0], table, rng, n_edits=2)
    sp_objs2, _ = build_team_objects(t_pert, factory)
    assert len(sp_objs2) == 6


def test_surrogate_exact_antisymmetry_and_permutation_invariance(tmp_path: Path):
    factory = SimFactory()
    vocab = TeamBuildVocab.build_default(factory)
    teams = load_meta_teams(split="train")[:4]

    torch.manual_seed(7)
    cfg = SurrogateConfig(
        num_species=vocab.num_species,
        num_skills=vocab.num_skills,
        num_bloodlines=vocab.num_bloodlines,
        d_model=64,
        n_heads=4,
        intra_layers=2,
        cross_layers=2,
        dropout=0.0,
    )
    model = TeamMatchupSurrogate(cfg)
    model.eval()

    enc_a = encode_team(teams[0], vocab, factory)
    enc_b = encode_team(teams[1], vocab, factory)

    # 打乱 Team A 的 6 只精灵顺序
    team_a_shuf = dict(teams[0])
    team_a_shuf["sprites"] = list(reversed(teams[0]["sprites"]))
    enc_a_shuf = encode_team(team_a_shuf, vocab, factory)

    ta = collate_encoded_teams([enc_a], "cpu")
    tb = collate_encoded_teams([enc_b], "cpu")
    ta_s = collate_encoded_teams([enc_a_shuf], "cpu")

    with torch.no_grad():
        p_ab = float(model(ta, tb).item())
        p_ba = float(model(tb, ta).item())
        p_ab_shuf = float(model(ta_s, tb).item())

    # 1) 严格反对称: V(A, B) + V(B, A) == 1.0
    assert abs((p_ab + p_ba) - 1.0) < 1e-5, f"Antisymmetry violated: {p_ab} + {p_ba}"
    # 2) 严格槽位排列不变性
    assert abs(p_ab - p_ab_shuf) < 1e-5, f"Permutation invariance violated: {p_ab} vs {p_ab_shuf}"

    # 3) Save / Load roundtrip
    ckpt_path = tmp_path / "surrogate_test.pt"
    model.save(ckpt_path, vocab, extra={"tag": "unit"})
    loaded, vocab2, extra = TeamMatchupSurrogate.load(ckpt_path, device="cpu")
    assert vocab2.num_species == vocab.num_species
    assert extra["tag"] == "unit"
    with torch.no_grad():
        p_loaded = float(loaded(ta, tb).item())
    assert abs(p_ab - p_loaded) < 1e-6

    # 4) 指标计算健全性
    m = compute_surrogate_metrics(np.array([0.8, 0.2, 0.6]), np.array([1.0, 0.0, 0.5]))
    assert m["dir_acc"] == 1.0
    assert m["mae"] < 0.25


def test_rust_matchup_sampler_smoke():
    ckpt = Path("checkpoints/overnight_7m_legacy_pfsp_strong_part3_rust/model_best.pt")
    if not is_rust_ppo_available() or not ckpt.exists():
        pytest.skip("Rust engine or trained PPO checkpoint not available")

    factory = SimFactory()
    teams = load_meta_teams(split="train")[:2]
    evaluator = load_frozen_spire_evaluator(ckpt, device="cpu")
    res_batch = evaluate_matchup_rust(
        teams[0],
        teams[1],
        evaluator=evaluator,
        factory=factory,
        num_games=2,
        seed=101,
        max_turns=60,
        stochastic=False,
        num_envs=2,
    )
    res_serial = evaluate_matchup_rust(
        teams[0],
        teams[1],
        evaluator=evaluator,
        factory=factory,
        num_games=2,
        seed=101,
        max_turns=60,
        stochastic=False,
        num_envs=1,
    )
    assert res_batch["num_games"] == 2
    assert res_batch["wins_a"] + res_batch["draws"] + res_batch["losses_a"] == 2
    assert 0.0 <= res_batch["win_rate_a"] <= 1.0
    assert res_batch["avg_turns"] > 0
    assert res_batch["win_rate_a"] == res_serial["win_rate_a"]
    assert res_batch["avg_turns"] == res_serial["avg_turns"]
