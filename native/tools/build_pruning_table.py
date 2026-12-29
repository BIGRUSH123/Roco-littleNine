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

# 通用高价值 PVP 功能/联防/天气/清印记/反制技能（用于语义加分，不再是唯一入口）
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
    "守护咒",
    "移花接木",
    "漫反射",
    "摇篮曲",
    "精神扰乱",
    "无畏之心",
    "血气",
    "嗜痛",
)

# 高价值机制关键词（结合 data/skills/*.json 的 effects / description 自动识别）
_HIGH_VALUE_MECHANIC_KEYWORDS: tuple[str, ...] = (
    "印记",
    "冻结",
    "灼烧",
    "中毒",
    "寄生",
    "脱离",
    "更换",
    "先手",
    "应对",
    "天气",
    "驱散",
    "回复",
    "减伤",
    "护盾",
    "能耗",
    "眩晕",
    "打断",
    "连击",
    "吸血",
    "复活",
)

_SKILL_META_CACHE: dict[str, dict] = {}
_SKILLS_DIR = _ROOT / "data" / "skills"


def _load_skill_meta(skill_name: str) -> dict:
    cached = _SKILL_META_CACHE.get(skill_name)
    if cached is not None:
        return cached
    p = _SKILLS_DIR / f"{skill_name}.json"
    meta: dict = {}
    if p.exists():
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
    _SKILL_META_CACHE[skill_name] = meta
    return meta


def _is_pure_vanilla_attack(meta: dict) -> bool:
    """无特效、无特殊先手的纯白板物攻/魔攻技能。"""
    stype = str(meta.get("skill_type", ""))
    if stype not in ("物攻", "魔攻"):
        return False
    if meta.get("effects"):
        return False
    if int(meta.get("priority") or 0) != 0:
        return False
    return True


def _filter_noise_skills(
    pool_sks: list[str],
    sp,
    must_keep: set[str],
    *,
    min_keep: int = 12,
) -> list[str]:
    """反向去噪：仅剔除明显无价值的白板垃圾技，绝不误删机制技、高威本系技或 train 实证技。

    剔除规则（均跳过 must_keep）：
      1. 偏科宠（|atk - sp_atk| >= 30）的错攻向纯白板输出技；
      2. 同系同攻向纯白板输出技中，被更优技能严格支配（power <= 且 energy >=，至少一项严格劣）者；
      3. 威力 <= 45 的极低威纯白板过渡技。
    """
    if len(pool_sks) <= min_keep:
        return list(pool_sks)

    metas = {sk: _load_skill_meta(sk) for sk in pool_sks}
    is_phys_heavy = (sp.atk - sp.sp_atk) >= 30
    is_spec_heavy = (sp.sp_atk - sp.atk) >= 30
    wrong_cat = "魔攻" if is_phys_heavy else ("物攻" if is_spec_heavy else "")

    # 预收集纯白板输出技按 (element, skill_type) 分组用于严格支配判定
    vanilla_groups: dict[tuple[str, str], list[tuple[str, int, int]]] = defaultdict(list)
    for sk in pool_sks:
        m = metas[sk]
        if _is_pure_vanilla_attack(m):
            elem = str(m.get("element", ""))
            stype = str(m.get("skill_type", ""))
            pw = int(m.get("power") or 0)
            ec = int(m.get("energy_cost") or 0)
            vanilla_groups[(elem, stype)].append((sk, pw, ec))

    dominated: set[str] = set()
    for group in vanilla_groups.values():
        for sk_a, pw_a, ec_a in group:
            for sk_b, pw_b, ec_b in group:
                if sk_a == sk_b:
                    continue
                if pw_b >= pw_a and ec_b <= ec_a and (pw_b > pw_a or ec_b < ec_a):
                    dominated.add(sk_a)
                    break

    kept: list[str] = []
    dropped: list[str] = []
    for sk in pool_sks:
        if sk in must_keep:
            kept.append(sk)
            continue
        m = metas[sk]
        if _is_pure_vanilla_attack(m):
            stype = str(m.get("skill_type", ""))
            pw = int(m.get("power") or 0)
            if wrong_cat and stype == wrong_cat:
                dropped.append(sk)
                continue
            if sk in dominated:
                dropped.append(sk)
                continue
            if pw <= 45:
                dropped.append(sk)
                continue
        kept.append(sk)

    # 若过滤后不足 min_keep，按威力降序从 dropped 补回
    if len(kept) < min(min_keep, len(pool_sks)):
        dropped.sort(key=lambda s: -int(metas[s].get("power") or 0))
        for sk in dropped:
            if len(kept) >= min(min_keep, len(pool_sks)):
                break
            kept.append(sk)
    return kept


def _score_skill_for_sprite(
    sk: str,
    sp,
    *,
    train_cnt: int,
    wiki_weight: float,
) -> tuple[float, float]:
    """返回 `(rank_score, sample_weight)`。

    - `rank_score` 用于超过 `max_skills`（如多技宠）时的截断排序：
      以技能语义价值 + 主攻向本系强度为核心，wiki 旧统计经 log1p 压缩仅作柔和先验。
    - `sample_weight` 写入剪枝表用于搜索/采样时的加权抽取：
      保证高频实证技优先收敛，同时给低权重/新技能石保留保底探索概率（floor >= 1.0）。
    """
    m = _load_skill_meta(sk)
    stype = str(m.get("skill_type", ""))
    elem = str(m.get("element", ""))
    pw = int(m.get("power") or 0)
    prio = int(m.get("priority") or 0)
    effects = m.get("effects") or []
    desc = str(m.get("description", ""))

    sp_elems = set(sp.attributes or [])
    is_phys_heavy = (sp.atk - sp.sp_atk) >= 30
    is_spec_heavy = (sp.sp_atk - sp.atk) >= 30
    matches_offense = (
        (stype == "物攻" and not is_spec_heavy)
        or (stype == "魔攻" and not is_phys_heavy)
    )
    wrong_offense = (
        (stype == "物攻" and is_spec_heavy)
        or (stype == "魔攻" and is_phys_heavy)
    )

    sem_score = 0.0
    if effects:
        sem_score += 10.0
    if prio != 0:
        sem_score += 8.0
    if any(k in desc for k in _HIGH_VALUE_MECHANIC_KEYWORDS):
        sem_score += 12.0
    if stype in ("状态", "防御"):
        sem_score += 6.0
    if stype in ("物攻", "魔攻"):
        if matches_offense:
            if elem in sp_elems and pw >= 80:
                sem_score += 14.0
            elif pw >= 90:
                sem_score += 8.0
            elif pw >= 60:
                sem_score += 4.0
        elif wrong_offense:
            sem_score -= 10.0
    if sk in PVP_UTILITY_WHITELIST:
        sem_score += 10.0

    # wiki 统计已偏旧，使用 log1p 温和压缩，防止旧统计一刀切新技能石
    wiki_prior = 2.5 * math.log1p(max(0.0, float(wiki_weight)))
    train_bonus = 1000.0 + 20.0 * math.log1p(train_cnt) if train_cnt > 0 else 0.0
    rank_score = train_bonus + sem_score + wiki_prior

    # 采样权重（floor = 1.0，使冷门/新技能石始终可被抽到）
    sample_w = (
        1.0
        + 0.05 * max(0.0, sem_score)
        + 0.35 * math.log1p(max(0.0, float(wiki_weight)))
        + 1.2 * math.log1p(train_cnt)
    )
    return rank_score, round(sample_w, 3)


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
    top_k_skills: int = 24,
    max_skills: int = 28,
    top_k_bloodlines: int = 8,
    max_bloodlines: int = 10,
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

        # ── 2) 实用技能剪枝（v2：反向去噪 + 语义打分 + 解耦采样权重）──────
        must_sk = {sk for sk in train_skills_by_sp[pname] if sk in pool_set}
        wiki_sk_weight = {sk: float(w) for sk, w in r_sk}
        cleaned_pool = _filter_noise_skills(
            list(pool_sks),
            sp,
            must_sk,
            min_keep=min(12, len(pool_sks)),
        )
        scored_sks: list[tuple[float, float, str]] = []
        for sk in cleaned_pool:
            rank_s, sample_w = _score_skill_for_sprite(
                sk,
                sp,
                train_cnt=int(train_skills_by_sp[pname].get(sk, 0)),
                wiki_weight=wiki_sk_weight.get(sk, 0.0),
            )
            scored_sks.append((rank_s, sample_w, sk))
        scored_sks.sort(key=lambda x: (-x[0], x[2]))

        # 保留全部 train 实证技 + 按语义/柔和先验排序至 max_skills 上限
        chosen_sks: list[str] = []
        skill_weights: dict[str, float] = {}
        for _, sw, sk in scored_sks:
            if sk in must_sk:
                chosen_sks.append(sk)
                skill_weights[sk] = sw
        cap = max(max_skills, len(chosen_sks))
        for _, sw, sk in scored_sks:
            if len(chosen_sks) >= cap:
                break
            if sk not in skill_weights:
                chosen_sks.append(sk)
                skill_weights[sk] = sw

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
            "skill_weights": skill_weights,
            "bloodlines": chosen_bls,
            "iv_triple_ids": chosen_iv_ids,
            "natures_by_iv": natures_by_iv,
        }
        skill_counts.append(len(chosen_sks))
        bl_counts.append(len(chosen_bls))
        iv_counts.append(len(chosen_iv_ids))

    table = {
        "version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": {
            "strategy": "negative_noise_filter_plus_semantic_weights",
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
    parser.add_argument("--top-k-skills", type=int, default=24)
    parser.add_argument("--max-skills", type=int, default=28)
    parser.add_argument("--top-k-bloodlines", type=int, default=8)
    parser.add_argument("--max-bloodlines", type=int, default=10)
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
