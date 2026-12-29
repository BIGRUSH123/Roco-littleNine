"""backend/ai/teambuilder/encoding.py — 局外阵容特征编码与剪枝表采样/扰动工具。

将任意 6 宠阵容（来自 meta_teams.json 或 build_pruning_table.json）编码为：
  - 离散 ID（species_ids, skill_ids, bloodline_ids, item_id）
  - 连续静态特征（最终六维、属性多热、首领/首发标志、个体/性格偏移、技能威力/能耗/先手/类型/属性/本系/应对标志）
使胜率代理模型既能利用 ID Embedding 记住热门组合，又能靠数值与属性特征泛化到冷门精灵。
"""
from __future__ import annotations

import copy
import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from backend.ai.datasets.meta_teams import resolve_entry_name
from backend.ai.datasets.pruning_table import pruned_skills_with_bloodline
from backend.ai.datasets.sprite_random_pool import SPRITE_RANDOM_POOL
from backend.common.constants import BLOODLINES, STAT_KEYS
from backend.common.formulas import StatsCalc
from backend.common.nature import NATURE_MINUS_COEFF, NATURE_PLUS_COEFF, NATURE_TABLE
from backend.common.skill_trait_ids import SKILL_ID_TO_NAME
from backend.sim.factory import SimFactory
from backend.sim.player import Item

ROOT = Path(__file__).resolve().parents[3]
_SKILLS_DIR = ROOT / "data" / "skills"

# 18 个常规属性（顺序固定）
ELEMENTS_18: tuple[str, ...] = (
    "普通", "火", "水", "草", "电", "冰", "地", "石", "武",
    "虫", "翼", "萌", "毒", "幽", "恶", "幻", "光", "龙",
)
# 补上机械共 19 个对战属性
ELEMENTS_19: tuple[str, ...] = ELEMENTS_18 + ("机械",)
ELEM_TO_IDX: dict[str, int] = {e: i for i, e in enumerate(ELEMENTS_19)}

SKILL_CATS: tuple[str, ...] = ("物攻", "魔攻", "防御", "状态")
CAT_TO_IDX: dict[str, int] = {c: i for i, c in enumerate(SKILL_CATS)}

# 连续特征维度常量
# sprite_cont: 6(最终六维) + 19(属性多热) + 2(can_boss, is_chief) + 6(iv_fixed) + 6(nature_delta) = 39
SPRITE_CONT_DIM = 6 + len(ELEMENTS_19) + 2 + 6 + 6
# skill_cont: 3(power, energy, priority) + 4(cat) + 19(element) + 2(has_counter, is_stab) = 28
SKILL_CONT_DIM = 3 + len(SKILL_CATS) + len(ELEMENTS_19) + 2

_SKILL_JSON_CACHE: dict[str, dict[str, Any]] = {}


def _load_skill_meta(name: str) -> dict[str, Any]:
    cached = _SKILL_JSON_CACHE.get(name)
    if cached is not None:
        return cached
    p = _SKILLS_DIR / f"{name}.json"
    meta: dict[str, Any] = {}
    if p.exists():
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
    _SKILL_JSON_CACHE[name] = meta
    return meta


@dataclass(frozen=True)
class TeamBuildVocab:
    """局外构筑固定词表（0 保留给 PAD/UNK）。"""

    species_to_id: dict[str, int]
    skill_to_id: dict[str, int]
    bloodline_to_id: dict[str, int]

    @property
    def num_species(self) -> int:
        return len(self.species_to_id) + 1

    @property
    def num_skills(self) -> int:
        return len(self.skill_to_id) + 1

    @property
    def num_bloodlines(self) -> int:
        return len(self.bloodline_to_id) + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "species_to_id": self.species_to_id,
            "skill_to_id": self.skill_to_id,
            "bloodline_to_id": self.bloodline_to_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TeamBuildVocab:
        return cls(
            species_to_id={str(k): int(v) for k, v in d["species_to_id"].items()},
            skill_to_id={str(k): int(v) for k, v in d["skill_to_id"].items()},
            bloodline_to_id={str(k): int(v) for k, v in d["bloodline_to_id"].items()},
        )

    @classmethod
    def build_default(cls, factory: SimFactory | None = None) -> TeamBuildVocab:
        sp_names = sorted(SPRITE_RANDOM_POOL.keys())
        species_to_id = {nm: i + 1 for i, nm in enumerate(sp_names)}

        all_skills: set[str] = set()
        for sks in SPRITE_RANDOM_POOL.values():
            all_skills.update(sks)
        db = (factory or SimFactory()).sprite_db
        for nm in sp_names:
            _, eng, _ = resolve_entry_name(nm)
            sp = db.get(eng)
            if sp is not None:
                for sid in (sp.bloodline_skills or {}).values():
                    if str(sid).isdigit():
                        snm = SKILL_ID_TO_NAME.get(int(sid))
                        if snm:
                            all_skills.add(snm)
        skill_to_id = {sk: i + 1 for i, sk in enumerate(sorted(all_skills))}
        bloodline_to_id = {bl: i + 1 for i, bl in enumerate(BLOODLINES)}
        return cls(
            species_to_id=species_to_id,
            skill_to_id=skill_to_id,
            bloodline_to_id=bloodline_to_id,
        )


def _iv_dict_from_entry(entry: dict[str, Any]) -> dict[str, int]:
    iv_fixed = entry.get("iv_fixed") or []
    return {k: (10 if k in iv_fixed else 0) for k in STAT_KEYS}


def encode_team(
    team: dict[str, Any],
    vocab: TeamBuildVocab,
    factory: SimFactory,
) -> dict[str, np.ndarray]:
    """将 6 宠队伍 dict 编码为固定形状的 numpy 特征字典。"""
    db = factory.sprite_db
    calc = StatsCalc()

    species_ids = np.zeros((6,), dtype=np.int64)
    skill_ids = np.zeros((6, 4), dtype=np.int64)
    bloodline_ids = np.zeros((6,), dtype=np.int64)
    sprite_cont = np.zeros((6, SPRITE_CONT_DIM), dtype=np.float32)
    skill_cont = np.zeros((6, 4, SKILL_CONT_DIM), dtype=np.float32)

    item_str = str(team.get("item", "愿力") or "愿力")
    item_id = np.int64(1 if item_str == "进化之力" else 0)

    sprites = list(team.get("sprites") or [])[:6]
    for i, entry in enumerate(sprites):
        raw_name = str(entry.get("name", ""))
        pool_name, eng_name, _ = resolve_entry_name(raw_name)
        species_ids[i] = vocab.species_to_id.get(pool_name, 0)

        bl = str(entry.get("bloodline", "") or "")
        bloodline_ids[i] = vocab.bloodline_to_id.get(bl, 0)

        nat = str(entry.get("nature_fixed", "") or "")
        iv_dict = _iv_dict_from_entry(entry)

        sp = db.get(eng_name)
        sp_elems: set[str] = set()
        if sp is not None:
            sp_elems = set(sp.attributes or [])
            if bl and bl in ELEM_TO_IDX:
                sp_elems.add(bl)
            res = calc.compute(sp, nature=nat or None, iv=iv_dict)
            st = res.final_stats
            # 6 维最终面板归一化
            sprite_cont[i, 0] = float(st.get("hp", 0)) / 500.0
            sprite_cont[i, 1] = float(st.get("atk", 0)) / 300.0
            sprite_cont[i, 2] = float(st.get("sp_atk", 0)) / 300.0
            sprite_cont[i, 3] = float(st.get("def", 0)) / 300.0
            sprite_cont[i, 4] = float(st.get("sp_def", 0)) / 300.0
            sprite_cont[i, 5] = float(st.get("speed", 0)) / 250.0
            # 19 维属性多热
            for el in sp.attributes or []:
                eidx = ELEM_TO_IDX.get(el)
                if eidx is not None:
                    sprite_cont[i, 6 + eidx] = 1.0
            # can_boss, is_chief
            can_boss = bool(
                not sp.is_leader_stage()
                and db.leader_form_candidates(sp.number, sp.appearance or sp.form)
            )
            sprite_cont[i, 25] = 1.0 if can_boss else 0.0
            sprite_cont[i, 26] = 1.0 if bl == "首领" else 0.0

        # 6 维 iv_fixed
        for k_idx, st_key in enumerate(STAT_KEYS):
            sprite_cont[i, 27 + k_idx] = 1.0 if iv_dict.get(st_key, 0) >= 10 else 0.0
        # 6 维性格增减偏移
        if nat in NATURE_TABLE:
            plus_s, minus_s = NATURE_TABLE[nat]
            for k_idx, st_key in enumerate(STAT_KEYS):
                if st_key == plus_s:
                    sprite_cont[i, 33 + k_idx] = float(NATURE_PLUS_COEFF - 1.0)
                elif st_key == minus_s:
                    sprite_cont[i, 33 + k_idx] = float(NATURE_MINUS_COEFF - 1.0)

        # 4 个技能编码
        sks = list(entry.get("skills") or [])[:4]
        for j, sk_name in enumerate(sks):
            skill_ids[i, j] = vocab.skill_to_id.get(sk_name, 0)
            smeta = _load_skill_meta(sk_name)
            power = float(smeta.get("power") or 0)
            energy = float(smeta.get("energy_cost") or smeta.get("energy") or 0)
            priority = float(smeta.get("priority") or 0)
            skill_cont[i, j, 0] = power / 150.0
            skill_cont[i, j, 1] = energy / 10.0
            skill_cont[i, j, 2] = priority / 5.0
            cat_idx = CAT_TO_IDX.get(str(smeta.get("skill_type", "")))
            if cat_idx is not None:
                skill_cont[i, j, 3 + cat_idx] = 1.0
            el_str = str(smeta.get("element", ""))
            el_idx = ELEM_TO_IDX.get(el_str)
            if el_idx is not None:
                skill_cont[i, j, 7 + el_idx] = 1.0
            has_counter = str(smeta.get("counter", "") or "") not in ("", "无")
            skill_cont[i, j, 26] = 1.0 if has_counter else 0.0
            skill_cont[i, j, 27] = 1.0 if (el_str and el_str in sp_elems) else 0.0

    return {
        "species_ids": species_ids,
        "skill_ids": skill_ids,
        "bloodline_ids": bloodline_ids,
        "item_id": item_id,
        "sprite_cont": sprite_cont,
        "skill_cont": skill_cont,
    }


def build_team_objects(team: dict[str, Any], factory: SimFactory) -> tuple[list, Item]:
    """将队伍 dict 构建为 SimFactory Sprite 列表 + 队伍 Item（供 RustBattleEnv 使用）。"""
    sprites = []
    has_chief = False
    for entry in team["sprites"]:
        raw_name = str(entry["name"])
        pool_name, _, rewritten = resolve_entry_name(raw_name)
        bl = str(entry.get("bloodline") or ("首领" if rewritten else ""))
        if bl == "首领":
            has_chief = True
        nat = str(entry.get("nature_fixed") or "") or None
        iv = _iv_dict_from_entry(entry)
        sp = factory.build_sprite(
            pool_name,
            list(entry["skills"]),
            nature=nat,
            iv=iv,
            bloodline=bl,
        )
        sprites.append(sp)
    item_str = str(team.get("item") or ("进化之力" if has_chief else "愿力"))
    item = Item.leader() if (item_str == "进化之力" or has_chief) else Item.wish()
    return sprites, item


def _weighted_sample_skills(
    cand_skills: list[str],
    skill_weights: dict[str, float] | None,
    k: int,
    rng: random.Random,
) -> list[str]:
    """按剪枝表中的 `skill_weights` 无放回加权抽取 k 个技能（缺失权重时平滑回退均匀采样）。"""
    if k <= 0 or not cand_skills:
        return []
    if k >= len(cand_skills):
        out = list(cand_skills)
        rng.shuffle(out)
        return out
    if not skill_weights:
        return rng.sample(cand_skills, k)
    # 血脉解锁技能若不在基础权重字典中，赋予均值权重（鼓励探索血脉独占技）
    known_w = [float(skill_weights[s]) for s in cand_skills if s in skill_weights and float(skill_weights[s]) > 0]
    default_w = (sum(known_w) / len(known_w)) if known_w else 1.5
    pool = list(cand_skills)
    weights = [max(0.1, float(skill_weights.get(s, default_w))) for s in pool]
    chosen: list[str] = []
    for _ in range(k):
        total = sum(weights)
        r = rng.random() * total
        acc = 0.0
        pick_idx = len(pool) - 1
        for idx, w in enumerate(weights):
            acc += w
            if r <= acc:
                pick_idx = idx
                break
        chosen.append(pool.pop(pick_idx))
        weights.pop(pick_idx)
    return chosen


def _sample_single_sprite_from_table(
    sprite_name: str,
    table: dict[str, Any],
    rng: random.Random,
    *,
    allow_chief: bool = True,
) -> dict[str, Any]:
    entry = table["sprites"][sprite_name]
    bls = list(entry["bloodlines"])
    if not allow_chief:
        non_chief = [b for b in bls if b != "首领"]
        if non_chief:
            bls = non_chief
    bl = rng.choice(bls)
    cand_skills = pruned_skills_with_bloodline(table, sprite_name, bl)
    k = min(4, len(cand_skills))
    skills = _weighted_sample_skills(cand_skills, entry.get("skill_weights"), k, rng)
    iv_id = rng.choice(entry["iv_triple_ids"])
    iv_fixed = list(table["global_iv_triples"][iv_id])
    nats = entry["natures_by_iv"][str(iv_id)]
    nat = rng.choice(nats)
    return {
        "name": sprite_name,
        "skills": skills,
        "iv_fixed": iv_fixed,
        "bloodline": bl,
        "nature_fixed": nat,
    }


def sample_team_from_pruning_table(
    table: dict[str, Any],
    rng: random.Random,
    *,
    tier1_only: bool = True,
    max_chief: int = 2,
    name: str = "pruned_random",
) -> dict[str, Any]:
    """从剪枝表中采样一支 100% 合法的 6 宠队伍（同图鉴编号互斥）。"""
    all_names = [
        nm
        for nm, e in table["sprites"].items()
        if (not tier1_only or int(e.get("tier", 2)) == 1)
    ]
    rng.shuffle(all_names)
    chosen_names: list[str] = []
    seen_nums: set[str] = set()
    for nm in all_names:
        num = str(table["sprites"][nm].get("number", ""))
        if num and num in seen_nums:
            continue
        seen_nums.add(num)
        chosen_names.append(nm)
        if len(chosen_names) == 6:
            break

    sprites = []
    chief_cnt = 0
    for nm in chosen_names:
        sp_dict = _sample_single_sprite_from_table(
            nm, table, rng, allow_chief=(chief_cnt < max_chief)
        )
        if sp_dict["bloodline"] == "首领":
            chief_cnt += 1
        sprites.append(sp_dict)

    item = "进化之力" if chief_cnt > 0 else "愿力"
    return {
        "name": name,
        "item": item,
        "sprites": sprites,
    }


def perturb_team_from_pruning_table(
    base_team: dict[str, Any],
    table: dict[str, Any],
    rng: random.Random,
    *,
    n_edits: int = 1,
) -> dict[str, Any]:
    """在剪枝表范围内对基础队伍做 1–2 处局部扰动（换招 / 换血脉 / 换个体性格 / 换 1 宠）。"""
    team = {
        "name": f"{base_team.get('name', 'team')}_pert",
        "item": base_team.get("item", "愿力"),
        "sprites": [copy.deepcopy(s) for s in base_team["sprites"]],
    }
    # 归一化成员名
    for s in team["sprites"]:
        s["name"] = resolve_entry_name(s["name"])[0]

    used_nums = {
        str(table["sprites"][s["name"]]["number"])
        for s in team["sprites"]
        if s["name"] in table["sprites"]
    }
    tier1_names = [nm for nm, e in table["sprites"].items() if int(e.get("tier", 2)) == 1]

    for _ in range(max(1, n_edits)):
        slot = rng.randrange(len(team["sprites"]))
        sp_entry = team["sprites"][slot]
        nm = sp_entry["name"]
        if nm not in table["sprites"]:
            continue
        mode = rng.choice(["skill", "skill", "iv_nat", "bloodline", "swap_sprite"])
        if mode == "skill":
            bl = str(sp_entry.get("bloodline", "") or "")
            cand = pruned_skills_with_bloodline(table, nm, bl)
            others = [sk for sk in cand if sk not in sp_entry["skills"]]
            if others and sp_entry["skills"]:
                idx = rng.randrange(len(sp_entry["skills"]))
                wmap = table["sprites"][nm].get("skill_weights")
                sp_entry["skills"][idx] = _weighted_sample_skills(others, wmap, 1, rng)[0]
        elif mode == "iv_nat":
            t_entry = table["sprites"][nm]
            iv_id = rng.choice(t_entry["iv_triple_ids"])
            sp_entry["iv_fixed"] = list(table["global_iv_triples"][iv_id])
            sp_entry["nature_fixed"] = rng.choice(t_entry["natures_by_iv"][str(iv_id)])
        elif mode == "bloodline":
            t_entry = table["sprites"][nm]
            new_bl = rng.choice(t_entry["bloodlines"])
            sp_entry["bloodline"] = new_bl
            # 若原技能含旧血脉独占技，则替换为新血脉下合法技能
            allowed = set(pruned_skills_with_bloodline(table, nm, new_bl))
            for j, sk in enumerate(sp_entry["skills"]):
                if sk not in allowed:
                    repl = [x for x in allowed if x not in sp_entry["skills"]]
                    if repl:
                        sp_entry["skills"][j] = rng.choice(repl)
        elif mode == "swap_sprite":
            old_num = str(table["sprites"][nm]["number"])
            cands = [
                c
                for c in tier1_names
                if str(table["sprites"][c]["number"]) not in (used_nums - {old_num})
            ]
            if cands:
                new_nm = rng.choice(cands)
                used_nums.discard(old_num)
                used_nums.add(str(table["sprites"][new_nm]["number"]))
                team["sprites"][slot] = _sample_single_sprite_from_table(new_nm, table, rng)

    has_chief = any(s.get("bloodline") == "首领" for s in team["sprites"])
    team["item"] = "进化之力" if has_chief else "愿力"
    return team


def perturb_cultivation_only(
    base_team: dict[str, Any],
    table: dict[str, Any],
    rng: random.Random,
    *,
    n_edits: int = 1,
    edit_kind: str | None = None,
) -> tuple[dict[str, Any], str]:
    """锁死 6 只精灵物种不变，仅对单宠培养维度（技能 / 血脉 / 个体与性格）做精细扰动。

    返回 `(mutated_team, last_edit_kind)`，保证全队最多 1 个首领血脉且技能与血脉兼容。
    """
    team = {
        "name": f"{base_team.get('name', 'team')}_cult",
        "item": str(base_team.get("item", "愿力")),
        "sprites": [copy.deepcopy(s) for s in base_team["sprites"]],
    }
    for s in team["sprites"]:
        pool_nm, _, rewritten = resolve_entry_name(str(s["name"]))
        s["name"] = pool_nm
        if rewritten and not s.get("bloodline"):
            s["bloodline"] = "首领"

    kinds = ("skill", "skill", "iv_nat", "iv_nat", "bloodline")
    applied_kind = edit_kind or "skill"

    for _ in range(max(1, n_edits)):
        valid_slots = [i for i, s in enumerate(team["sprites"]) if s["name"] in table["sprites"]]
        if not valid_slots:
            break
        slot = rng.choice(valid_slots)
        sp_entry = team["sprites"][slot]
        nm = sp_entry["name"]
        t_entry = table["sprites"][nm]
        mode = edit_kind if edit_kind in ("skill", "iv_nat", "bloodline") else rng.choice(kinds)
        applied_kind = mode

        if mode == "skill":
            bl = str(sp_entry.get("bloodline", "") or "")
            cand = pruned_skills_with_bloodline(table, nm, bl)
            others = [sk for sk in cand if sk not in sp_entry["skills"]]
            if others and sp_entry["skills"]:
                idx = rng.randrange(len(sp_entry["skills"]))
                wmap = t_entry.get("skill_weights")
                sp_entry["skills"][idx] = _weighted_sample_skills(others, wmap, 1, rng)[0]
        elif mode == "iv_nat":
            iv_ids = list(t_entry["iv_triple_ids"])
            cur_iv = list(sp_entry.get("iv_fixed") or [])
            cur_nat = str(sp_entry.get("nature_fixed", "") or "")
            candidates_pair: list[tuple[list[str], str]] = []
            for iv_id in iv_ids:
                iv_triple = list(table["global_iv_triples"][iv_id])
                for nat in t_entry["natures_by_iv"][str(iv_id)]:
                    if iv_triple != cur_iv or nat != cur_nat:
                        candidates_pair.append((iv_triple, nat))
            if candidates_pair:
                new_iv, new_nat = rng.choice(candidates_pair)
                sp_entry["iv_fixed"] = new_iv
                sp_entry["nature_fixed"] = new_nat
        elif mode == "bloodline":
            other_has_chief = any(
                i != slot and s.get("bloodline") == "首领"
                for i, s in enumerate(team["sprites"])
            )
            cur_bl = str(sp_entry.get("bloodline", "") or "")
            cands = [
                b
                for b in t_entry["bloodlines"]
                if b != cur_bl and (b != "首领" or not other_has_chief)
            ]
            if cands:
                new_bl = rng.choice(cands)
                sp_entry["bloodline"] = new_bl
                allowed = pruned_skills_with_bloodline(table, nm, new_bl)
                allowed_set = set(allowed)
                for j, sk in enumerate(sp_entry["skills"]):
                    if sk not in allowed_set:
                        repl = [x for x in allowed if x not in sp_entry["skills"]]
                        if repl:
                            sp_entry["skills"][j] = rng.choice(repl)

    # 强约束兜底：确保全队最多 1 个首领血脉（兼容源数据含多首领候选的情况）
    chief_seen = False
    for sp_entry in team["sprites"]:
        if sp_entry.get("bloodline") == "首领":
            if not chief_seen:
                chief_seen = True
            else:
                nm = sp_entry["name"]
                t_entry = table["sprites"].get(nm)
                if t_entry:
                    non_chief = [b for b in t_entry["bloodlines"] if b != "首领"]
                    if non_chief:
                        new_bl = rng.choice(non_chief)
                        sp_entry["bloodline"] = new_bl
                        allowed = pruned_skills_with_bloodline(table, nm, new_bl)
                        allowed_set = set(allowed)
                        for j, sk in enumerate(sp_entry["skills"]):
                            if sk not in allowed_set:
                                repl = [x for x in allowed if x not in sp_entry["skills"]]
                                if repl:
                                    sp_entry["skills"][j] = rng.choice(repl)

    has_chief = any(s.get("bloodline") == "首领" for s in team["sprites"])
    team["item"] = "进化之力" if has_chief else "愿力"
    return team, applied_kind
