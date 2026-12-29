"""backend/ai/tests/test_pruning_table.py — 局外构筑剪枝表合法性与覆盖率测试。"""
from __future__ import annotations

from backend.ai.datasets.meta_teams import load_meta_teams, resolve_entry_name
from backend.ai.datasets.pruning_table import (
    load_pruning_table,
    pruned_skills_with_bloodline,
    validate_pruning_table,
)
from backend.ai.datasets.sprite_random_pool import SPRITE_RANDOM_POOL
from backend.common.nature import NATURE_TABLE
from backend.sim.factory import SimFactory


def test_pruning_table_valid_and_sim_buildable():
    table = load_pruning_table()
    assert table["version"] == 2
    assert len(table["global_iv_triples"]) == 20
    assert validate_pruning_table(table, SPRITE_RANDOM_POOL) == []

    # 抽样校验每只精灵的前 4 剪枝技能 + 默认血脉（及首领血脉）均可由 SimFactory 构建
    factory = SimFactory()
    for name, entry in table["sprites"].items():
        assert 4 <= len(entry["skills"]) <= 28
        assert 1 <= len(entry["bloodlines"]) <= 10
        assert 1 <= len(entry["iv_triple_ids"]) <= 6
        sw = entry.get("skill_weights") or {}
        assert set(sw.keys()) == set(entry["skills"])
        assert all(float(w) > 0.0 for w in sw.values())
        bl = entry["bloodlines"][0]
        factory.build_sprite(name, entry["skills"][:4], bloodline=bl)
        if entry["can_boss"]:
            assert "首领" in entry["bloodlines"]
            factory.build_sprite(name, entry["skills"][:4], bloodline="首领")


def test_pruning_table_train_full_coverage_and_blind_holdout():
    table = load_pruning_table()
    sprites = table["sprites"]
    iv_to_id = {tuple(tri): idx for idx, tri in enumerate(table["global_iv_triples"])}

    # 1) 64 支 train 实战队 100% 覆盖
    train_teams = load_meta_teams(split="train")
    assert len(train_teams) == 64
    for t in train_teams:
        for s in t["sprites"]:
            nm = resolve_entry_name(s["name"])[0]
            assert nm in sprites, f"train sprite missing: {nm}"
            entry = sprites[nm]
            bl = s.get("bloodline", "")
            if bl:
                assert bl in entry["bloodlines"], f"[{t['name']}] {nm} bloodline {bl} missing"
            allowed_sk = set(pruned_skills_with_bloodline(table, nm, bl))
            for sk in s.get("skills", []):
                assert sk in allowed_sk, f"[{t['name']}] {nm} skill {sk} missing"
            iv = tuple(sorted(s.get("iv_fixed") or []))
            if len(iv) == 3:
                iv_id = iv_to_id[iv]
                assert iv_id in entry["iv_triple_ids"], f"[{t['name']}] {nm} iv {iv} missing"
                nat = s.get("nature_fixed", "")
                if nat:
                    p_s, m_s = NATURE_TABLE[nat]
                    if p_s in set(iv) and m_s not in set(iv):
                        assert nat in entry["natures_by_iv"][str(iv_id)], (
                            f"[{t['name']}] {nm} consistent nature {nat} missing for iv {iv}"
                        )

    # 2) 8 支盲测 holdout 队（生成时严禁读取）维持高覆盖率
    holdout_teams = load_meta_teams(split="holdout")
    assert len(holdout_teams) == 8
    sk_hit = sk_tot = 0
    bl_hit = bl_tot = 0
    iv_hit = iv_tot = 0
    for t in holdout_teams:
        for s in t["sprites"]:
            nm = resolve_entry_name(s["name"])[0]
            assert nm in sprites
            entry = sprites[nm]
            bl = s.get("bloodline", "")
            if bl:
                bl_tot += 1
                if bl in entry["bloodlines"]:
                    bl_hit += 1
            allowed_sk = set(pruned_skills_with_bloodline(table, nm, bl))
            for sk in s.get("skills", []):
                sk_tot += 1
                if sk in allowed_sk:
                    sk_hit += 1
            iv = tuple(sorted(s.get("iv_fixed") or []))
            if len(iv) == 3:
                iv_tot += 1
                if iv_to_id[iv] in entry["iv_triple_ids"]:
                    iv_hit += 1

    assert sk_hit / sk_tot >= 0.95, f"holdout skill coverage too low: {sk_hit}/{sk_tot}"
    assert bl_hit / bl_tot >= 0.90, f"holdout bloodline coverage too low: {bl_hit}/{bl_tot}"
    assert iv_hit / iv_tot >= 0.85, f"holdout iv coverage too low: {iv_hit}/{iv_tot}"
