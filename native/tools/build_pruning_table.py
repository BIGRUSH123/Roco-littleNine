"""native/tools/build_pruning_table.py — 生成局外构筑剪枝表 build_pruning_table.json。

数据源（严格隔离 holdout，零泄漏）：
  1. `SPRITE_RANDOM_POOL`（274 终阶精灵条目及其合法技能池）
  2. `training_reference.json`（wiki PVP 培养权重：技能/血脉/天赋/性格）
  3. `meta_teams.json` 中 `split="train"` 的实战队伍（作为白名单并集，绝不读取 holdout）
  4. 通用高价值 PVP 功能技白名单（清印记/天气/联防/反制技，仅在精灵合法可学时并入）

用法：
  .\\env\\python.exe native/tools/build_pruning_table.py
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from backend.ai.datasets.build_from_reference import (  # noqa: E402
    BLOODLINE_CHIEF,
    TALENT_LABEL_TO_KEY,
    _ranked,
    legal_bloodlines,
)
from backend.ai.datasets.meta_teams import (  # noqa: E402
    _bloodline_skill_names,
    load_meta_teams,
    resolve_entry_name,
)
from backend.ai.datasets.pruning_table import (  # noqa: E402
    DEFAULT_PRUNING_TABLE_PATH,
    pruned_skills_with_bloodline,
    validate_pruning_table,
)
from backend.ai.datasets.role_from_reference import load_reference, pick_entry  # noqa: E402
from backend.ai.datasets.sprite_random_pool import SPRITE_RANDOM_POOL  # noqa: E402
from backend.common.constants import STAT_KEYS  # noqa: E402
from backend.common.nature import NATURE_TABLE  # noqa: E402
from backend.sim.factory import SimFactory  # noqa: E402

# 通用高价值 PVP 功能/联防/天气/清印记技能（仅在该精灵合法可学时优先保留）
PVP_UTILITY_WHITELIST: tuple[str, ...] = (
    "防御",
    "有效预防",
    "风墙",
    "冰墙",
    "火焰护盾",
    "水环",
    "泡沫幻影",
    "晒太阳",
    "焚烧烙印",
    "听桥",
    "吓退",
    "借用",
    "阻断",
    "加大功率",
    "先发制人",
    "冬至",
    "落雨",
    "风起",
    "地刺",
    "流沙",
    "风隐",
)

# 优先排列在前的 6 套经典实战个体模板（其余 14 套按字典序紧随其后）
PRIORITY_IV_TRIPLES: tuple[tuple[str, str, str], ...] = (
    ("atk", "hp", "speed"),
    ("hp", "sp_atk", "speed"),
    ("def", "hp", "sp_def"),
    ("atk", "def", "hp"),
    ("def", "hp", "sp_atk"),
    ("atk", "hp", "sp_def"),
)


def build_global_iv_triples() -> list[list[str]]:
    all_triples = [tuple(sorted(c)) for c in itertools.combinations(sorted(STAT_KEYS), 3)]
    ordered: list[tuple[str, str, str]] = list(PRIORITY_IV_TRIPLES)
    for tri in all_triples:
        if tri not in ordered:
            ordered.append(tri)
    assert len(ordered) == 20
    return [list(t) for t in ordered]


def _consistent_natures_for_iv(iv_set: set[str]) -> list[str]:
    """满足 `加项 ∈ iv_set` 且 `减项 ∉ iv_set` 的全部合法性格（恒为 9 种）。"""
    out = []
    for nat, (plus_s, minus_s) in NATURE_TABLE.items():
        if plus_s in iv_set and minus_s not in iv_set:
            out.append(nat)
    return out


def _score_iv_triple(tri: tuple[str, str, str], talent_weights: dict[str, float], sp) -> float:
    """用 wiki 天赋权重 + 种族值方向为 20 种个体三元组打分。"""
    if talent_weights:
        return sum(talent_weights.get(st, 0.0) for st in tri)
    # 无 wiki 参考时按种族值回退
    stat_map = {
        "hp": float(sp.hp),
        "atk": float(sp.atk),
        "sp_atk": float(sp.sp_atk),
        "def": float(sp.def_),
        "sp_def": float(sp.sp_def),
        "speed": float(sp.speed),
    }
    return sum(stat_map[st] for st in tri)


def generate_pruning_table(
    *,
    top_k_skills: int = 12,
    max_skills: int = 16,
    top_k_bloodlines: int = 6,
    max_bloodlines: int = 8,
    top_k_ivs: int = 4,
    max_ivs: int = 6,
    min_natures_per_iv: int = 2,
    max_natures_per_iv: int = 5,
    tier1_ref_top_n: int = 150,
) -> dict:
    factory = SimFactory()
    db = factory.sprite_db
    ref_by_num = load_reference().get("by_number", {})

    # 仅读取 train 集作为实证白名单，严格避免 holdout 泄漏
    train_teams = load_meta_teams(split="train")
    holdout_teams = load_meta_teams(split="holdout")

    train_sp_used: set[str] = set()
    train_skills_by_sp: dict[str, Counter] = defaultdict(Counter)
    train_bls_by_sp: dict[str, Counter] = defaultdict(Counter)
    train_ivs_by_sp: dict[str, Counter] = defaultdict(Counter)
    train_nats_by_sp: dict[str, Counter] = defaultdict(Counter)

    for t in train_teams:
        for s in t["sprites"]:
            nm = resolve_entry_name(s["name"])[0]
            train_sp_used.add(nm)
            bl = s.get("bloodline", "")
            if bl:
                train_bls_by_sp[nm][bl] += 1
            for sk in s.get("skills", []):
                train_skills_by_sp[nm][sk] += 1
            iv = tuple(sorted(s.get("iv_fixed") or []))
            if len(iv) == 3:
                train_ivs_by_sp[nm][iv] += 1
            if s.get("nature_fixed"):
                train_nats_by_sp[nm][s["nature_fixed"]] += 1

    global_iv_triples = build_global_iv_triples()
    iv_to_id = {tuple(tri): idx for idx, tri in enumerate(global_iv_triples)}

    # 计算各精灵的参考总权重以划分 tier1 / tier2
    ref_total_weight: dict[str, float] = {}
    ref_blocks: dict[str, dict] = {}
    for pname in SPRITE_RANDOM_POOL:
        _, eng, _ = resolve_entry_name(pname)
        sp = db.get(eng)
        if sp is None:
            continue
        picked = pick_entry(ref_by_num, sp.number, sp.name, sp.appearance or sp.form or "")
        block = picked[0] if isinstance(picked, tuple) and isinstance(picked[0], dict) else {}
        ref_blocks[pname] = block
        r_nat = _ranked(block, "nature")
        ref_total_weight[pname] = sum(w for _, w in r_nat)

    top_ref_names = {
        nm for nm, _ in sorted(ref_total_weight.items(), key=lambda x: -x[1])[:tier1_ref_top_n]
    }

    sprites_out: dict[str, dict] = {}
    skill_counts: list[int] = []
    bl_counts: list[int] = []
    iv_counts: list[int] = []
    nat_counts: list[int] = []

    for pname, pool_sks in SPRITE_RANDOM_POOL.items():
        _, eng, _ = resolve_entry_name(pname)
        sp = db.get(eng)
        if sp is None:
            continue

        pool_set = set(pool_sks)
        block = ref_blocks.get(pname, {})
        r_sk = _ranked(block, "skill")
        r_bl = _ranked(block, "blood")
        r_nat = _ranked(block, "nature")
        r_tal = _ranked(block, "talent")

        # ── 1) 血脉剪枝 ─────────────────────────────────
        l_bls = legal_bloodlines(sp, db)
        can_boss = BLOODLINE_CHIEF in l_bls
        chosen_bls: list[str] = []
        # 优先：train 实证血脉 -> 可首领化必留首领 -> reference Top-K -> 兜底合法血脉
        for bl, _ in train_bls_by_sp[pname].most_common():
            if bl in l_bls and bl not in chosen_bls:
                chosen_bls.append(bl)
        if can_boss and BLOODLINE_CHIEF not in chosen_bls:
            chosen_bls.append(BLOODLINE_CHIEF)
        for bl, _ in r_bl:
            if bl in l_bls and bl not in chosen_bls:
                chosen_bls.append(bl)
                if len(chosen_bls) >= max(top_k_bloodlines, len(train_bls_by_sp[pname])):
                    break
        if not chosen_bls:
            chosen_bls = sorted(l_bls)[:top_k_bloodlines]
        if len(chosen_bls) > max_bloodlines:
            # 保留 train 实证与首领，截断其余
            must_bl = list(train_bls_by_sp[pname].keys()) + ([BLOODLINE_CHIEF] if can_boss else [])
            kept = []
            for b in chosen_bls:
                if b in must_bl or len(kept) < max_bloodlines:
                    if b not in kept:
                        kept.append(b)
            chosen_bls = kept

        # ── 2) 实用技能剪枝 ──────────────────────────────
        chosen_sks: list[str] = []
        # (a) train 实证中出现在基础池的技能（保证 train 覆盖 100%）
        for sk, _ in train_skills_by_sp[pname].most_common():
            if sk in pool_set and sk not in chosen_sks:
                chosen_sks.append(sk)
        # (b) reference Top-K 合法技能
        ref_added = 0
        for sk, _ in r_sk:
            if sk in pool_set:
                if sk not in chosen_sks:
                    chosen_sks.append(sk)
                ref_added += 1
                if ref_added >= top_k_skills and len(chosen_sks) >= top_k_skills:
                    break
        # (c) 通用 PVP 功能技白名单（补齐到 max_skills 上限内）
        for sk in PVP_UTILITY_WHITELIST:
            if len(chosen_sks) >= max_skills:
                break
            if sk in pool_set and sk not in chosen_sks:
                chosen_sks.append(sk)
        # (d) 若仍不足 top_k_skills（例如无 wiki 参考的新宠），从池内按顺序补足
        for sk in pool_sks:
            if len(chosen_sks) >= min(top_k_skills, len(pool_sks)):
                break
            if sk not in chosen_sks:
                chosen_sks.append(sk)
        # 截断上限（但绝不丢掉 train 实证技能）
        if len(chosen_sks) > max_skills:
            must_sk = {sk for sk in train_skills_by_sp[pname] if sk in pool_set}
            kept_sk = [sk for sk in chosen_sks if sk in must_sk]
            for sk in chosen_sks:
                if len(kept_sk) >= max_skills:
                    break
                if sk not in kept_sk:
                    kept_sk.append(sk)
            chosen_sks = kept_sk

        # ── 3) 个体三项剪枝 ──────────────────────────────
        tal_weights = {
            TALENT_LABEL_TO_KEY[lbl]: w
            for lbl, w in r_tal
            if lbl in TALENT_LABEL_TO_KEY
        }
        chosen_iv_ids: list[int] = []
        # (a) train 实证 3 项个体
        for tri, _ in train_ivs_by_sp[pname].most_common():
            if tri in iv_to_id and iv_to_id[tri] not in chosen_iv_ids:
                chosen_iv_ids.append(iv_to_id[tri])
        # (b) 按 wiki 天赋权重 + 种族值排序补足至 top_k_ivs（且优先常见 6 套模板）
        scored_tris = sorted(
            [
                (
                    _score_iv_triple(tuple(tri), tal_weights, sp)
                    * (1.05 if idx < len(PRIORITY_IV_TRIPLES) else 1.0),
                    idx,
                )
                for idx, tri in enumerate(global_iv_triples)
            ],
            reverse=True,
        )
        for _, iv_id in scored_tris:
            if len(chosen_iv_ids) >= max(top_k_ivs, len(train_ivs_by_sp[pname])):
                break
            if iv_id not in chosen_iv_ids:
                chosen_iv_ids.append(iv_id)
        if len(chosen_iv_ids) > max_ivs:
            must_ivs = {iv_to_id[tri] for tri in train_ivs_by_sp[pname] if tri in iv_to_id}
            kept_iv = [i for i in chosen_iv_ids if i in must_ivs]
            for i in chosen_iv_ids:
                if len(kept_iv) >= max_ivs:
                    break
                if i not in kept_iv:
                    kept_iv.append(i)
            chosen_iv_ids = kept_iv

        # ── 4) 性格剪枝（严格绑定每套个体三项的硬不变量）──────────
        nat_rank = {n: w for n, w in r_nat}
        natures_by_iv: dict[str, list[str]] = {}
        for iv_id in chosen_iv_ids:
            iv_set = set(global_iv_triples[iv_id])
            legal_nats = _consistent_natures_for_iv(iv_set)
            # 先保留 train 实证中与该 iv 一致的性格
            chosen_nats: list[str] = []
            for nat, _ in train_nats_by_sp[pname].most_common():
                if nat in legal_nats and nat not in chosen_nats:
                    chosen_nats.append(nat)
            # 再按 wiki 权重排序补齐
            legal_sorted = sorted(legal_nats, key=lambda n: -nat_rank.get(n, 0.0))
            for nat in legal_sorted:
                if len(chosen_nats) >= max(min_natures_per_iv, min(max_natures_per_iv, 4)):
                    break
                if nat not in chosen_nats:
                    chosen_nats.append(nat)
            # 截断但不丢 train 实证
            if len(chosen_nats) > max_natures_per_iv:
                must_n = {n for n in train_nats_by_sp[pname] if n in legal_nats}
                kept_n = [n for n in chosen_nats if n in must_n]
                for n in chosen_nats:
                    if len(kept_n) >= max_natures_per_iv:
                        break
                    if n not in kept_n:
                        kept_n.append(n)
                chosen_nats = kept_n
            natures_by_iv[str(iv_id)] = chosen_nats
            nat_counts.append(len(chosen_nats))

        tier = 1 if (pname in train_sp_used or pname in top_ref_names) else 2
        sprites_out[pname] = {
            "number": sp.number,
            "tier": tier,
            "can_boss": can_boss,
            "skills": chosen_sks,
            "bloodlines": chosen_bls,
            "iv_triple_ids": chosen_iv_ids,
            "natures_by_iv": natures_by_iv,
        }
        skill_counts.append(len(chosen_sks))
        bl_counts.append(len(chosen_bls))
        iv_counts.append(len(chosen_iv_ids))

    table = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": {
            "top_k_skills": top_k_skills,
            "max_skills": max_skills,
            "top_k_bloodlines": top_k_bloodlines,
            "max_bloodlines": max_bloodlines,
            "top_k_ivs": top_k_ivs,
            "max_ivs": max_ivs,
            "min_natures_per_iv": min_natures_per_iv,
            "max_natures_per_iv": max_natures_per_iv,
            "whitelist_split": "train",
        },
        "global_iv_triples": global_iv_triples,
        "sprites": sprites_out,
    }

    # ── 覆盖率评估（区分 train 白名单 vs 盲测 holdout）─────────
    def eval_coverage(team_list: list[dict]) -> dict:
        sp_hit = sp_tot = 0
        sk_hit = sk_tot = 0
        bl_hit = bl_tot = 0
        iv_hit = iv_tot = 0
        nat_hit = nat_tot = 0
        for t in team_list:
            for s in t["sprites"]:
                nm = resolve_entry_name(s["name"])[0]
                sp_tot += 1
                entry = sprites_out.get(nm)
                if not entry:
                    continue
                sp_hit += 1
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
                if len(iv) == 3 and iv in iv_to_id:
                    iv_tot += 1
                    iv_id = iv_to_id[iv]
                    if iv_id in entry["iv_triple_ids"]:
                        iv_hit += 1
                        nat = s.get("nature_fixed", "")
                        if nat:
                            # 仅统计本身与 iv 一致的合法性格
                            p_s, m_s = NATURE_TABLE[nat]
                            if p_s in set(iv) and m_s not in set(iv):
                                nat_tot += 1
                                if nat in entry["natures_by_iv"].get(str(iv_id), []):
                                    nat_hit += 1
        return {
            "sprites": f"{sp_hit}/{sp_tot} ({sp_hit / max(1, sp_tot) * 100:.1f}%)",
            "skills": f"{sk_hit}/{sk_tot} ({sk_hit / max(1, sk_tot) * 100:.1f}%)",
            "bloodlines": f"{bl_hit}/{bl_tot} ({bl_hit / max(1, bl_tot) * 100:.1f}%)",
            "iv_triples": f"{iv_hit}/{iv_tot} ({iv_hit / max(1, iv_tot) * 100:.1f}%)",
            "consistent_natures": f"{nat_hit}/{nat_tot} ({nat_hit / max(1, nat_tot) * 100:.1f}%)",
        }

    avg_sk = sum(skill_counts) / len(skill_counts)
    avg_bl = sum(bl_counts) / len(bl_counts)
    avg_iv = sum(iv_counts) / len(iv_counts)
    avg_nat = sum(nat_counts) / len(nat_counts)
    avg_build_space = sum(
        math.comb(len(e["skills"]), 4)
        * len(e["bloodlines"])
        * sum(len(v) for v in e["natures_by_iv"].values())
        for e in sprites_out.values()
    ) / len(sprites_out)

    table["stats"] = {
        "total_sprites": len(sprites_out),
        "tier1_sprites": sum(1 for e in sprites_out.values() if e["tier"] == 1),
        "tier2_sprites": sum(1 for e in sprites_out.values() if e["tier"] == 2),
        "boss_capable_sprites": sum(1 for e in sprites_out.values() if e["can_boss"]),
        "skills_per_sprite": {
            "min": min(skill_counts),
            "avg": round(avg_sk, 2),
            "max": max(skill_counts),
        },
        "bloodlines_per_sprite": {
            "min": min(bl_counts),
            "avg": round(avg_bl, 2),
            "max": max(bl_counts),
        },
        "iv_triples_per_sprite": {
            "min": min(iv_counts),
            "avg": round(avg_iv, 2),
            "max": max(iv_counts),
        },
        "natures_per_iv": {
            "min": min(nat_counts),
            "avg": round(avg_nat, 2),
            "max": max(nat_counts),
        },
        "avg_single_sprite_build_combinations": int(round(avg_build_space)),
        "train_coverage": eval_coverage(train_teams),
        "blind_holdout_coverage": eval_coverage(holdout_teams),
    }

    problems = validate_pruning_table(table, SPRITE_RANDOM_POOL)
    if problems:
        raise RuntimeError(f"Generated pruning table failed validation ({len(problems)}): {problems[:10]}")
    return table


def main() -> int:
    parser = argparse.ArgumentParser(description="生成局外构筑剪枝表 build_pruning_table.json")
    parser.add_argument("--out", type=Path, default=_ROOT / DEFAULT_PRUNING_TABLE_PATH)
    parser.add_argument("--top-k-skills", type=int, default=12)
    parser.add_argument("--max-skills", type=int, default=16)
    parser.add_argument("--top-k-bloodlines", type=int, default=6)
    parser.add_argument("--max-bloodlines", type=int, default=8)
    args = parser.parse_args()

    table = generate_pruning_table(
        top_k_skills=args.top_k_skills,
        max_skills=args.max_skills,
        top_k_bloodlines=args.top_k_bloodlines,
        max_bloodlines=args.max_bloodlines,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已生成剪枝表 → {args.out}")
    print(json.dumps(table["stats"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
