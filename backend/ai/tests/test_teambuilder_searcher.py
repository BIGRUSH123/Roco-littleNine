"""backend/ai/tests/test_teambuilder_searcher.py — 局外构筑搜索器与约束合法性测试。"""
from __future__ import annotations

import random
from pathlib import Path

import pytest
import torch

from backend.ai.datasets.meta_teams import load_meta_teams
from backend.ai.datasets.pruning_table import load_pruning_table, pruned_skills_with_bloodline
from backend.ai.teambuilder.encoding import TeamBuildVocab, build_team_objects
from backend.ai.teambuilder.searcher import (
    SearchConfig,
    _sanitize_team_constraints,
    _species_jaccard_dist,
    crossover_teams,
    search_teams_with_surrogate,
    verify_candidates_rust,
)
from backend.ai.teambuilder.surrogate import SurrogateConfig, TeamMatchupSurrogate
from backend.ai.training.ppo.rust_env import is_rust_ppo_available
from backend.sim.factory import SimFactory


def _assert_team_strictly_legal(team: dict, table: dict, factory: SimFactory) -> None:
    assert len(team["sprites"]) == 6
    nums = set()
    chiefs = 0
    for sp in team["sprites"]:
        nm = sp["name"]
        assert nm in table["sprites"]
        num = str(table["sprites"][nm]["number"])
        assert num not in nums, f"Duplicate species number {num} in team"
        nums.add(num)
        bl = sp["bloodline"]
        assert bl in table["sprites"][nm]["bloodlines"]
        if bl == "首领":
            chiefs += 1
        allowed = set(pruned_skills_with_bloodline(table, nm, bl))
        assert len(sp["skills"]) == 4
        assert len(set(sp["skills"])) == 4
        for sk in sp["skills"]:
            assert sk in allowed
    assert chiefs <= 1
    assert team["item"] == ("进化之力" if chiefs > 0 else "愿力")
    built_sprites, item = build_team_objects(team, factory)
    assert len(built_sprites) == 6
    assert item is not None


def test_crossover_and_sanitize_constraints():
    factory = SimFactory()
    table = load_pruning_table()
    teams = load_meta_teams(split="train")[:6]
    rng = random.Random(123)

    for i in range(10):
        pa, pb = rng.sample(teams, 2)
        child = crossover_teams(pa, pb, table, rng, tier1_only=True)
        _assert_team_strictly_legal(child, table, factory)

    # 刻意构造双首领违规阵容，验证强修复能自动降级至 <= 1 首领
    chief_names = [nm for nm, e in table["sprites"].items() if "首领" in e["bloodlines"]][:2]
    bad_sprites = []
    for nm in chief_names:
        iv_id = table["sprites"][nm]["iv_triple_ids"][0]
        bad_sprites.append(
            {
                "name": nm,
                "skills": pruned_skills_with_bloodline(table, nm, "首领")[:4],
                "bloodline": "首领",
                "iv_fixed": list(table["global_iv_triples"][iv_id]),
                "nature_fixed": table["sprites"][nm]["natures_by_iv"][str(iv_id)][0],
            }
        )
    bad_team = {"name": "double_chief", "item": "愿力", "sprites": bad_sprites}
    fixed = _sanitize_team_constraints(bad_team, table, rng, tier1_only=True)
    _assert_team_strictly_legal(fixed, table, factory)


def test_search_teams_with_surrogate_all_modes():
    torch.manual_seed(7)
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
            dropout=0.1,
            id_dropout=0.15,
        )
    )
    # 确认 train() 模式下 id_dropout 可正常前向
    model.train()
    from backend.ai.teambuilder.encoding import encode_team
    from backend.ai.teambuilder.surrogate import collate_encoded_teams

    ta = collate_encoded_teams([encode_team(opps[0], vocab, factory)], "cpu")
    tb = collate_encoded_teams([encode_team(opps[1], vocab, factory)], "cpu")
    _ = model.forward_logits(ta, tb)

    for mode in ("scratch", "hybrid", "polish"):
        cfg = SearchConfig(
            mode=mode,
            generations=3,
            pop_size=10,
            elite_k=4,
            top_k=2,
            polish_steps=2,
            polish_neighbors=3,
            seed=42,
        )
        res = search_teams_with_surrogate(
            model,
            vocab,
            factory,
            opps,
            cfg=cfg,
            seed_pool=opps,
            seed_team=opps[0] if mode == "polish" else None,
            table=table,
            device="cpu",
            verbose=False,
        )
        assert len(res) == 2
        assert res[0].fitness >= res[1].fitness
        for ev in res:
            _assert_team_strictly_legal(ev.team, table, factory)
            assert 0.0 <= ev.mean_wr <= 1.0
            assert 0.0 <= ev.cvar_wr <= ev.mean_wr + 1e-4
        if mode != "polish":
            assert _species_jaccard_dist(res[0].team, res[1].team) > 0.0


def test_verify_candidates_rust_smoke(tmp_path):
    ckpt = Path("checkpoints/overnight_7m_legacy_pfsp_strong_part3_rust/model_best.pt")
    surrogate_ckpt = Path("checkpoints/teambuilder/surrogate_v1.pt")
    if not is_rust_ppo_available() or not ckpt.exists() or not surrogate_ckpt.exists():
        pytest.skip("Rust engine or trained checkpoints not available")

    factory = SimFactory()
    table = load_pruning_table()
    model, vocab, _ = TeamMatchupSurrogate.load(surrogate_ckpt, device="cpu")
    opps = load_meta_teams(split="holdout")[:2]

    res = search_teams_with_surrogate(
        model,
        vocab,
        factory,
        opps,
        cfg=SearchConfig(
            mode="scratch",
            generations=2,
            pop_size=6,
            elite_k=2,
            top_k=1,
            polish_steps=1,
            polish_neighbors=2,
            seed=11,
        ),
        table=table,
        device="cpu",
        verbose=False,
    )
    out_jsonl = tmp_path / "bt.jsonl"
    bt = verify_candidates_rust(
        res,
        opps,
        model_path=ckpt,
        factory=factory,
        games_per_opponent=2,
        num_envs=4,
        device="cpu",
        seed=99,
        max_turns=60,
        save_backtest_jsonl=out_jsonl,
        split_tag="holdout",
    )
    assert len(bt) == 1
    assert 0.0 <= bt[0]["rust_mean_wr"] <= 1.0
    assert out_jsonl.exists()
    assert len(out_jsonl.read_text(encoding="utf-8").strip().splitlines()) == 2
