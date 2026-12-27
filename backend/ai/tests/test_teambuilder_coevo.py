"""backend/ai/tests/test_teambuilder_coevo.py — 精细培养扰动、锁宠精修、CRN 配对指标与协同进化准入测试。"""
from __future__ import annotations

import json
import random
from pathlib import Path

import numpy as np
import pytest
import torch

from backend.ai.datasets.meta_teams import DEFAULT_META_TEAMS_PATH, load_meta_teams, resolve_entry_name
from backend.ai.datasets.pruning_table import load_pruning_table, pruned_skills_with_bloodline
from backend.ai.teambuilder.encoding import TeamBuildVocab, build_team_objects, perturb_cultivation_only
from backend.ai.teambuilder.sampler import sample_cultivation_pairs_dataset
from backend.ai.teambuilder.searcher import SearchConfig, search_teams_with_surrogate, verify_cultivation_delta_rust
from backend.ai.teambuilder.surrogate import (
    SurrogateConfig,
    TeamMatchupSurrogate,
    compute_cultivation_pair_metrics,
)
from backend.ai.training.ppo.rust_env import is_rust_ppo_available
from backend.sim.factory import SimFactory
from native.tools.coevolve import admit_verified_teams_to_pool, select_counter_targets


def test_perturb_cultivation_only_preserves_species_and_legality():
    factory = SimFactory()
    table = load_pruning_table()
    teams = load_meta_teams(split="train")[:5]
    rng = random.Random(2026)

    for base in teams:
        base_species = [resolve_entry_name(s["name"])[0] for s in base["sprites"]]
        for kind in ("skill", "iv_nat", "bloodline", None):
            mut, applied = perturb_cultivation_only(base, table, rng, n_edits=1, edit_kind=kind)
            assert applied in ("skill", "iv_nat", "bloodline")
            mut_species = [s["name"] for s in mut["sprites"]]
            assert mut_species == base_species, "锁宠培养扰动不得改变任何精灵物种"

            chiefs = sum(1 for s in mut["sprites"] if s["bloodline"] == "首领")
            assert chiefs <= 1
            assert mut["item"] == ("进化之力" if chiefs > 0 else "愿力")
            for s in mut["sprites"]:
                nm = s["name"]
                if nm in table["sprites"]:
                    allowed = set(pruned_skills_with_bloodline(table, nm, s["bloodline"]))
                    for sk in s["skills"]:
                        assert sk in allowed
            built, item = build_team_objects(mut, factory)
            assert len(built) == 6 and item is not None


def test_lock_species_polish_and_cultivation_metrics():
    torch.manual_seed(13)
    factory = SimFactory()
    table = load_pruning_table()
    vocab = TeamBuildVocab.build_default(factory)
    opps = load_meta_teams(split="train")[:6]
    seed_team = opps[0]
    seed_species = {resolve_entry_name(s["name"])[0] for s in seed_team["sprites"]}

    model = TeamMatchupSurrogate(
        SurrogateConfig(
            num_species=vocab.num_species,
            num_skills=vocab.num_skills,
            num_bloodlines=vocab.num_bloodlines,
            d_model=64,
            n_heads=4,
            intra_layers=1,
            cross_layers=1,
        )
    )
    res = search_teams_with_surrogate(
        model,
        vocab,
        factory,
        opps,
        cfg=SearchConfig(
            mode="polish",
            lock_species=True,
            generations=3,
            pop_size=8,
            elite_k=3,
            top_k=1,
            polish_steps=2,
            polish_neighbors=3,
            seed=9,
        ),
        seed_team=seed_team,
        table=table,
        device="cpu",
        verbose=False,
    )
    assert len(res) == 1
    out_species = {s["name"] for s in res[0].team["sprites"]}
    assert out_species == seed_species, "lock_species=True 必须严格保持 6 宠物种集合不变"

    cm = compute_cultivation_pair_metrics(
        np.array([0.12, -0.08, 0.01, -0.15]),
        np.array([0.10, -0.12, 0.02, -0.20]),
        min_abs_delta=0.05,
    )
    assert cm["n_decisive"] == 3
    assert cm["pair_dir_acc"] == 1.0
    assert cm["delta_mae"] < 0.05


def test_admit_verified_teams_preserves_holdout_and_enforces_gate(tmp_path):
    base_pool = tmp_path / "base_pool.json"
    out_pool = tmp_path / "next_pool.json"
    base_pool.write_text(DEFAULT_META_TEAMS_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    base_data = json.loads(base_pool.read_text(encoding="utf-8"))
    orig_holdout = [t["name"] for t in base_data["teams"] if t.get("split") == "holdout"]

    table = load_pruning_table()
    from backend.ai.teambuilder.encoding import sample_team_from_pruning_table

    rng = random.Random(77)
    strong_team = sample_team_from_pruning_table(table, rng, name="cand_strong")
    weak_team = sample_team_from_pruning_table(table, rng, name="cand_weak")
    search_json = tmp_path / "search.json"
    search_json.write_text(
        json.dumps(
            {
                "mode": "scratch",
                "candidates": [{"team": strong_team}, {"team": weak_team}],
                "backtests": [
                    {"name": "cand_strong", "rust_mean_wr": 0.75},
                    {"name": "cand_weak", "rust_mean_wr": 0.40},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    admitted = admit_verified_teams_to_pool(
        base_pool,
        out_pool,
        [search_json],
        gen=1,
        min_admit_wr=0.58,
        min_jaccard_dist=0.34,
        max_admit=3,
    )
    assert len(admitted) == 1
    assert admitted[0]["split"] == "train"
    assert admitted[0]["admit_rust_wr"] == 0.75

    next_data = json.loads(out_pool.read_text(encoding="utf-8"))
    next_holdout = [t["name"] for t in next_data["teams"] if t.get("split") == "holdout"]
    assert next_holdout == orig_holdout, "协同进化池合并严禁修改 holdout 队伍"
    assert len(next_data["teams"]) == len(base_data["teams"]) + 1


def test_crn_cultivation_sampler_and_delta_verify_smoke(tmp_path):
    ckpt = Path("checkpoints/overnight_7m_legacy_pfsp_strong_part3_rust/model_best.pt")
    if not is_rust_ppo_available() or not ckpt.exists():
        pytest.skip("Rust engine or trained PPO checkpoint not available")

    out_jsonl = tmp_path / "cult_pairs.jsonl"
    stats = sample_cultivation_pairs_dataset(
        out_jsonl,
        model_path=ckpt,
        num_pairs=2,
        games_per_side=2,
        split="train",
        device="cpu",
        seed=55,
        max_turns=50,
        log_every=0,
        num_envs=4,
    )
    assert stats["written"] == 2
    rows = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    assert rows[0]["kind"] == "cultivation_pair"
    assert abs((rows[0]["wr_mut"] - rows[0]["wr_base"]) - rows[0]["delta_wr"]) < 1e-4

    factory = SimFactory()
    opps = load_meta_teams(split="holdout")[:2]
    delta = verify_cultivation_delta_rust(
        rows[0]["team_base"],
        rows[0]["team_mut"],
        opps,
        model_path=ckpt,
        factory=factory,
        games_per_opponent=2,
        num_envs=4,
        device="cpu",
        seed=77,
        max_turns=50,
    )
    assert delta["num_opponents"] == 2
    assert -1.0 <= delta["delta_wr"] <= 1.0


def test_anti_collapse_dirichlet_counter_targets_and_reserved_slot(tmp_path):
    torch.manual_seed(21)
    factory = SimFactory()
    table = load_pruning_table()
    vocab = TeamBuildVocab.build_default(factory)
    opps = load_meta_teams(split="train")[:8]
    model = TeamMatchupSurrogate(
        SurrogateConfig(
            num_species=vocab.num_species,
            num_skills=vocab.num_skills,
            num_bloodlines=vocab.num_bloodlines,
            d_model=64,
            n_heads=4,
            intra_layers=1,
            cross_layers=1,
        )
    )
    res = search_teams_with_surrogate(
        model,
        vocab,
        factory,
        opps,
        cfg=SearchConfig(
            mode="scratch",
            generations=3,
            pop_size=10,
            elite_k=3,
            top_k=2,
            opponent_weight_mode="dirichlet",
            dirichlet_alpha=0.7,
            immigrant_ratio=0.2,
            polish_steps=1,
            cultivation_polish_steps=1,
            polish_neighbors=2,
            seed=33,
        ),
        table=table,
        device="cpu",
        verbose=False,
    )
    assert len(res) == 2

    base_pool = tmp_path / "base_pool.json"
    out_pool = tmp_path / "next_pool.json"
    base_pool.write_text(DEFAULT_META_TEAMS_PATH.read_text(encoding="utf-8"), encoding="utf-8")

    from backend.ai.teambuilder.encoding import sample_team_from_pruning_table

    rng = random.Random(101)
    t_h1 = sample_team_from_pruning_table(table, rng, name="h1")
    t_h2 = sample_team_from_pruning_table(table, rng, name="h2")
    t_c1 = sample_team_from_pruning_table(table, rng, name="c1")

    hybrid_json = tmp_path / "search_hybrid.json"
    hybrid_json.write_text(
        json.dumps(
            {
                "mode": "hybrid",
                "candidates": [{"team": t_h1}, {"team": t_h2}],
                "backtests": [
                    {"name": "h1", "rust_mean_wr": 0.90},
                    {"name": "h2", "rust_mean_wr": 0.85},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    counter_json = tmp_path / "search_counter.json"
    counter_json.write_text(
        json.dumps(
            {
                "mode": "scratch",
                "candidates": [{"team": t_c1}],
                "backtests": [{"name": "c1", "rust_mean_wr": 0.65}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    admitted = admit_verified_teams_to_pool(
        base_pool,
        out_pool,
        [hybrid_json, counter_json],
        gen=1,
        min_admit_wr=0.58,
        min_jaccard_dist=0.34,
        max_admit=2,
        reserve_counter_slot=True,
    )
    assert len(admitted) == 2
    names = [t["name"] for t in admitted]
    assert any("_counter" in nm for nm in names), f"应保留 1 个 counter 天敌保底席位, 实际: {names}"

    targets = select_counter_targets(out_pool, gen=2, max_targets=4, seed=42)
    assert len(targets) == 4
    assert set(names).issubset(set(targets)), "下一代反制目标应优先包含上一代新准入强队"
