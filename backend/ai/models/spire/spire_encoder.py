"""backend/ai/models/spire/spire_encoder.py — SpireNet/AlphaDefect 风格状态编码器

核心改进（对照 AlphaDefect / SpireNet 消融结论）：
  1. 显式实体 ID（species / trait / skill）：0=PAD/UNK，1..N 确定性字典序索引。
  2. 引擎预计算的公开信息后果（Engine-Computed Consequences）：
     - 己方 10 个技能槽：合法性、修正后真实能耗、剩余能量、精确估伤占血比、
       含星陨追加伤占比、一击斩杀/二击斩杀标志、双属性克制倍率、本系加成、
       技能级先手判定、应对类型、蓄力预判。
     - 对方 10 个技能槽：技能 ID、元素、能量可支付性、对我方估伤/斩杀威胁、
       先手差、应对类型、克制倍率（消除旧编码器对敌方技能与特性的盲区）。
     - 己方 5 个板凳槽：进场印记伤害、进场致死、换上对敌最强伤/斩杀、
       换上承伤/被秒风险、换上先手权。
     - 局面级战术后果：先手权、速度差、双方最强伤、双方回合末 tick 伤害与致死、
       对手撤退倾向、满能聚能空过标志、魔力差、全队血量比差。
  3. 跳过 384 长度 AST 展平：大幅降低 CPU 编码与 Transformer 前向耗时，
     并确保全部数值有限（防 float 溢出污染梯度）。

全部特征严格来自双方可见的公开规则/引擎纯计算，不泄露任何隐藏信息，
且完整尊重 `mask_opp_bench`。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from backend.ai.heuristic.tactics import (
    attack_priority,
    best_attack_priority,
    predict_turn_end_damage,
    starfall_bonus,
    switch_in_damage,
)
from backend.ai.models.az.encoder import (
    _ABNORMAL_MAX,
    _ELEMENT_TO_ID,
    _SKILL_TYPE_MAP,
    _SKILL_TYPE_NUM,
    _WEATHER_TO_ID,
    ABNORMAL_ORDER,
    DEVOTION_ORDER,
    _active_at_index,
    _classify_marks_global,
    _sum_mark_stacks,
)
from backend.common.constants import ITEM_VARIANT_SLOTS
from backend.common.skill_trait_ids import SKILL_ID_TO_NAME
from backend.common.sprite_db import _display_key, _normalize_form_appearance
from backend.sim.action import Action
from backend.sim.agent import gather_is_noop
from backend.sim.battleskill import SkillUse
from backend.sim.resolver import _would_charge

if TYPE_CHECKING:
    from backend.sim.battle import Battle
    from backend.sim.player import Player
    from backend.sim.sprite import Sprite


# ═══════════════════════════════════════════════════════════════════
# 维度常量与键契约
# ═══════════════════════════════════════════════════════════════════

SPRITE_STATS_DIM = 7
SPRITE_BASE_STATES_DIM = 25
OWN_SKILL_FEAT_DIM = 25
OPP_SKILL_FEAT_DIM = 14
BENCH_CONSEQ_DIM = 11
GLOBAL_FEAT_DIM = 34

# 稠密短视距辅助监督契约（纯 Python 常量，供编码/采样/模型共享，不引入 torch 依赖）
# 8 维：[Δown_hp_1, Δopp_hp_1, Δown_alive_1, Δopp_alive_1, Δown_hp_2, Δopp_hp_2, Δown_alive_2, Δopp_alive_2]
# 单位为“满血精灵等效数”与“存活精灵数”（6v6 下与 1 只精灵同量纲 O(0.2–1.0)）。
SHORT_HORIZON_DIM = 8
# 剩余回合 6 桶上界：[1-2, 3-5, 6-10, 11-18, 19-30, 31+]
TURNS_LEFT_EDGES: tuple[int, ...] = (2, 5, 10, 18, 30)
NUM_TURNS_LEFT_BUCKETS = len(TURNS_LEFT_EDGES) + 1


def turns_left_to_bucket(rem_turns: int) -> int:
    """将距离终局的剩余回合数映射为 0..NUM_TURNS_LEFT_BUCKETS-1 桶索引。"""
    r = int(rem_turns)
    for idx, edge in enumerate(TURNS_LEFT_EDGES):
        if r <= edge:
            return idx
    return len(TURNS_LEFT_EDGES)

SPIRE_OBS_KEYS: frozenset[str] = frozenset({
    "sprite_ids",
    "trait_ids",
    "sprite_elements",
    "sprite_stats",
    "sprite_states",
    "skill_ids",
    "skill_elements",
    "skill_features",
    "opp_skill_ids",
    "opp_skill_elements",
    "opp_skill_features",
    "bench_conseq",
    "form_elements",
    "form_avail",
    "global_features",
    "global_elements",
})

_STAT_CLIP = 50000.0
_DATA_DIR = Path(__file__).resolve().parents[4] / "data"
_DEFAULT_NORMAL_ELEM_ID = _ELEMENT_TO_ID.get("普通", 0)
_ABNORMAL_SLOTS: tuple[tuple[str, int, float], ...] = tuple(
    (an, 11 + i, float(_ABNORMAL_MAX.get(an, 1)))
    for i, an in enumerate(ABNORMAL_ORDER)
)
# (name, form, appearance, ability, elements_tuple) -> (species_id, trait_id, elem0, elem1)
_SPECIES_META_CACHE: dict[tuple[str, str, str, str, tuple[str, ...]], tuple[int, int, int, int]] = {}


# ═══════════════════════════════════════════════════════════════════
# 确定性实体词表（惰性初始化，跨进程顺序完全一致）
# ═══════════════════════════════════════════════════════════════════

_VOCAB_CACHE: dict[str, dict[str, int]] | None = None


def _build_entity_vocabs() -> dict[str, dict[str, int]]:
    """从 data/sprites、data/skills、data/traits 构造确定性 1-based ID 映射。"""
    global _VOCAB_CACHE
    if _VOCAB_CACHE is not None:
        return _VOCAB_CACHE

    # 1. 精灵物种（按 display_key，并补充裸 name 兜底映射）
    species_keys: set[str] = set()
    bare_names: set[str] = set()
    sprites_dir = _DATA_DIR / "sprites"
    if sprites_dir.exists():
        for path in sorted(sprites_dir.glob("*.json")):
            if path.name.startswith("_"):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            name = str(raw.get("name", "") or "").strip()
            if not name:
                continue
            form, appearance = _normalize_form_appearance(raw)
            dkey = _display_key(name, form, appearance)
            species_keys.add(dkey)
            bare_names.add(name)
    all_species = sorted(species_keys | bare_names)
    species_to_id = {k: i + 1 for i, k in enumerate(all_species)}

    # 2. 技能
    skill_names: set[str] = set()
    skills_dir = _DATA_DIR / "skills"
    if skills_dir.exists():
        ids_path = skills_dir / "_ids.json"
        if ids_path.exists():
            try:
                raw = json.loads(ids_path.read_text(encoding="utf-8"))
                ids_map = raw.get("ids", raw) if isinstance(raw, dict) else {}
                if isinstance(ids_map, dict):
                    skill_names.update(str(k) for k in ids_map)
            except (OSError, json.JSONDecodeError):
                pass
        for path in skills_dir.glob("*.json"):
            if not path.name.startswith("_"):
                skill_names.add(path.stem)
    skill_to_id = {k: i + 1 for i, k in enumerate(sorted(skill_names))}

    # 3. 特性
    trait_names: set[str] = set()
    traits_dir = _DATA_DIR / "traits"
    if traits_dir.exists():
        ids_path = traits_dir / "_ids.json"
        if ids_path.exists():
            try:
                raw = json.loads(ids_path.read_text(encoding="utf-8"))
                ids_map = raw.get("ids", raw) if isinstance(raw, dict) else {}
                if isinstance(ids_map, dict):
                    trait_names.update(str(k) for k in ids_map)
            except (OSError, json.JSONDecodeError):
                pass
        for path in traits_dir.glob("*.json"):
            if not path.name.startswith("_"):
                trait_names.add(path.stem)
    trait_to_id = {k: i + 1 for i, k in enumerate(sorted(trait_names))}

    _VOCAB_CACHE = {
        "species": species_to_id,
        "skill": skill_to_id,
        "trait": trait_to_id,
    }
    return _VOCAB_CACHE


def get_entity_vocab_sizes() -> tuple[int, int, int]:
    """返回 (species_vocab_size, skill_vocab_size, trait_vocab_size)，均含 0=PAD/UNK。"""
    vocabs = _build_entity_vocabs()
    return (
        len(vocabs["species"]) + 1,
        len(vocabs["skill"]) + 1,
        len(vocabs["trait"]) + 1,
    )


def lookup_species_id(sprite: Sprite | None) -> int:
    if sprite is None or getattr(sprite, "species", None) is None:
        return 0
    vocabs = _build_entity_vocabs()["species"]
    sp = sprite.species
    dname = sp.display_name() if hasattr(sp, "display_name") else getattr(sp, "name", "")
    sid = vocabs.get(dname, 0)
    if sid:
        return sid
    return vocabs.get(getattr(sp, "name", ""), 0)


def lookup_trait_id(sprite: Sprite | None) -> int:
    if sprite is None or getattr(sprite, "_trait_suppressed", False):
        return 0
    sp = getattr(sprite, "species", None)
    ability = getattr(sp, "ability", "") if sp is not None else ""
    if not ability:
        return 0
    return _build_entity_vocabs()["trait"].get(ability, 0)


def lookup_skill_id(name: str) -> int:
    if not name:
        return 0
    return _build_entity_vocabs()["skill"].get(name, 0)


# ═══════════════════════════════════════════════════════════════════
# 辅助计算（纯只读、无副作用、严格有限值）
# ═══════════════════════════════════════════════════════════════════

def _safe_clip(val: float, lo: float, hi: float) -> float:
    if not math.isfinite(val):
        return hi if val > 0 else lo
    return lo if val < lo else (hi if val > hi else val)


def _element_mult_log2(battle: Battle, atk_element: str, defender: Sprite | None) -> float:
    """属性克制倍率转 log2/2 ∈ [-1, 1]（0.25→-1, 0.5→-0.5, 1→0, 2→0.5, 4→1）。"""
    if not atk_element or defender is None:
        return 0.0
    try:
        mult = float(battle.globals._element_mult(atk_element, defender))
    except Exception:
        mult = 1.0
    if mult <= 0.0 or not math.isfinite(mult):
        return -1.0
    return _safe_clip(math.log2(mult) * 0.5, -1.0, 1.0)


def _estimate_skill_damage(
    battle: Battle,
    attacker: Sprite,
    defender: Sprite,
    skill,
    skill_index: int,
    attacker_team: str,
    defender_team: str,
    *,
    skip_pay_check: bool = False,
    skip_charge_check: bool = False,
    has_starfall: bool | None = None,
) -> tuple[int, int]:
    """返回 (基础估伤, 含星陨追加伤)。非攻击技或异常返回 (0, 0)。"""
    if not getattr(skill, "is_attack", False):
        return 0, 0
    try:
        dmg, _ = battle._resolver.calc_damage(
            attacker,
            defender,
            SkillUse(battle_skill=skill, skill_index=skill_index),
            battle.globals,
            attacker_team=attacker_team,
            skip_pay_check=skip_pay_check,
            skip_charge_check=skip_charge_check,
        )
    except Exception:
        dmg = 0
    dmg = max(0, int(dmg))
    if dmg <= 0:
        return 0, 0
    if has_starfall is False:
        return dmg, dmg
    try:
        bonus = int(starfall_bonus(battle, attacker, defender, skill, defender_team))
    except Exception:
        bonus = 0
    return dmg, dmg + max(0, bonus)


def _best_attack_damage(
    battle: Battle,
    attacker: Sprite | None,
    defender: Sprite | None,
    attacker_team: str,
    defender_team: str,
    *,
    check_legality: bool = True,
) -> int:
    """精灵当前对目标可打出的最高单发估伤（含星陨）。"""
    if attacker is None or defender is None or attacker.is_fainted or defender.is_fainted:
        return 0
    best = 0
    for i, sk in enumerate(attacker.skills or ()):
        if sk is None or not getattr(sk, "is_attack", False):
            continue
        if sk.sealed or sk.cooldown > 0:
            continue
        if check_legality:
            try:
                if not battle.action_legality(attacker_team, Action(kind="skill", skill_index=i)).ok:
                    continue
            except Exception:
                pass
        _, total = _estimate_skill_damage(
            battle, attacker, defender, sk, i, attacker_team, defender_team
        )
        if total > best:
            best = total
    return best


def _effective_cost_and_payable(
    battle: Battle, team: str, sprite: Sprite, sk, skill_index: int
) -> tuple[float, bool]:
    """返回 (有效能耗, 当前是否可支付)。"""
    try:
        can_pay, cost, _ = battle.can_pay_skill_energy_cost(team, sprite, sk, skill_index)
        return float(cost), bool(can_pay)
    except Exception:
        cost = float(getattr(sk, "energy_cost", 0))
        return cost, sprite.energy >= cost


def _fill_sprite_base(
    battle: Battle,
    idx: int,
    sprite: Sprite | None,
    sprite_ids: np.ndarray,
    trait_ids: np.ndarray,
    sprite_elements: np.ndarray,
    sprite_stats: np.ndarray,
    sprite_states: np.ndarray,
) -> None:
    """填充单只精灵的基础实体特征（ID + 特性 + 属性 + 面板 + 25 维状态）。"""
    if sprite is None:
        return

    sp = sprite.species
    if sp is not None:
        ability = getattr(sp, "ability", "") or ""
        elems = getattr(sp, "elements", ()) or ()
        elems_key = elems if type(elems) is tuple else tuple(elems)
        sp_key = (
            getattr(sp, "name", "") or "",
            getattr(sp, "form", "") or "",
            getattr(sp, "appearance", "") or "",
            ability,
            elems_key,
        )
        cached = _SPECIES_META_CACHE.get(sp_key)
        if cached is not None:
            species_id, trait_id, elem0, elem1 = cached
        else:
            vocabs = _build_entity_vocabs()
            dname = sp.display_name() if hasattr(sp, "display_name") else getattr(sp, "name", "")
            species_id = vocabs["species"].get(dname, 0)
            if not species_id:
                species_id = vocabs["species"].get(getattr(sp, "name", ""), 0)
            trait_id = vocabs["trait"].get(ability, 0) if ability else 0
            elem0 = _ELEMENT_TO_ID.get(elems_key[0], 0) if elems_key else _DEFAULT_NORMAL_ELEM_ID
            elem1 = _ELEMENT_TO_ID.get(elems_key[1], 0) if len(elems_key) > 1 else 0
            _SPECIES_META_CACHE[sp_key] = (species_id, trait_id, elem0, elem1)
        sprite_ids[idx] = species_id
        trait_ids[idx] = 0 if sprite._trait_suppressed else trait_id
        sprite_elements[idx, 0] = elem0
        sprite_elements[idx, 1] = elem1
    else:
        sprite_elements[idx, 0] = _DEFAULT_NORMAL_ELEM_ID

    # ── 面板 7 维（限幅，防止 double_positive 等机制产生 inf 污染训练）──
    cur_hp = float(sprite.current_hp)
    max_hp = float(sprite.max_hp if sprite.max_hp > 1 else 1)
    sprite_stats[idx, 0] = cur_hp if 0.0 <= cur_hp <= _STAT_CLIP else (_STAT_CLIP if cur_hp > _STAT_CLIP else 0.0)
    sprite_stats[idx, 1] = max_hp if 1.0 <= max_hp <= _STAT_CLIP else (_STAT_CLIP if max_hp > _STAT_CLIP else 1.0)

    has_cache = hasattr(sprite, "_cached_stages")
    if has_cache:
        if sprite._effects_dirty:
            sprite._rebuild_effects_cache()
        stages = sprite._cached_stages
        abnormals = sprite._cached_abnormals
        charging = sprite._cached_charging
    else:
        snap = sprite.get_effects_snapshot()
        stages = snap["stages"]
        abnormals = snap["abnormals"]
        charging = snap["charging"]

    init = sprite.initial_stats
    mods = sprite._modifiers
    if stages:
        atk_s = int(stages.get("atk", 0))
        def_s = int(stages.get("def", 0))
        spa_s = int(stages.get("sp_atk", 0))
        spd_s = int(stages.get("sp_def", 0))
        spe_s = int(stages.get("speed", 0))
    else:
        atk_s = def_s = spa_s = spd_s = spe_s = 0

    v = float(max(0, round(init.get("atk", 0) * (1.0 + atk_s / 10.0))))
    sprite_stats[idx, 2] = v if 0.0 <= v <= _STAT_CLIP else (_STAT_CLIP if v > _STAT_CLIP else 0.0)
    v = float(max(0, round(init.get("def", 0) * (1.0 + def_s / 10.0))))
    sprite_stats[idx, 3] = v if 0.0 <= v <= _STAT_CLIP else (_STAT_CLIP if v > _STAT_CLIP else 0.0)
    v = float(max(0, round(init.get("sp_atk", 0) * (1.0 + spa_s / 10.0))))
    sprite_stats[idx, 4] = v if 0.0 <= v <= _STAT_CLIP else (_STAT_CLIP if v > _STAT_CLIP else 0.0)
    v = float(max(0, round(init.get("sp_def", 0) * (1.0 + spd_s / 10.0))))
    sprite_stats[idx, 5] = v if 0.0 <= v <= _STAT_CLIP else (_STAT_CLIP if v > _STAT_CLIP else 0.0)
    if has_cache:
        total_spe = init.get("speed", 0) + spe_s * 10 + (stages.get("speed_flat", 0) if stages else 0)
        spe_ratio = mods.get("speed", 0.0) if mods else 0.0
        if spe_ratio:
            total_spe = total_spe * (1.0 + spe_ratio)
        v = float(max(0, round(total_spe)))
    else:
        v = float(max(0, sprite.effective_stat("speed")))
    sprite_stats[idx, 6] = v if 0.0 <= v <= _STAT_CLIP else (_STAT_CLIP if v > _STAT_CLIP else 0.0)

    s = sprite_states[idx]
    max_en = float(sprite.max_energy)
    en_ratio = float(sprite.energy) / (max_en if max_en > 1.0 else 1.0)
    s[0] = en_ratio if 0.0 <= en_ratio <= 2.0 else (2.0 if en_ratio > 2.0 else 0.0)
    s[1] = 1.0 if sprite.is_fainted else 0.0
    hp_ratio = cur_hp / (max_hp if max_hp > 1.0 else 1.0)
    s[2] = hp_ratio if 0.0 <= hp_ratio <= 1.0 else (1.0 if hp_ratio > 1.0 else 0.0)
    lt = float(sprite.locked_turns) / 3.0
    s[3] = lt if lt < 1.0 else 1.0
    s[4] = 1.0 if charging else 0.0
    s[5] = 1.0 if sprite.pending_return else 0.0
    s[6] = 1.0 if sprite.first_action else 0.0
    s[7] = 1.0 if sprite.extra_skill_use else 0.0
    s[8] = 1.0 if sprite.interrupted else 0.0
    et = float(battle.turn - sprite.entry_turn) / 20.0
    s[9] = et if 0.0 <= et <= 1.0 else (1.0 if et > 1.0 else 0.0)
    s[10] = 1.0 if sprite._trait_suppressed else 0.0

    if abnormals:
        for an, col, denom in _ABNORMAL_SLOTS:
            stacks = abnormals.get(an, 0)
            if stacks:
                av = float(stacks) / denom
                s[col] = av if 0.0 <= av <= 1.0 else (1.0 if av > 1.0 else 0.0)

    if stages:
        v = float(atk_s) / 10.0
        s[18] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)
        v = float(def_s) / 10.0
        s[19] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)
        v = float(spa_s) / 10.0
        s[20] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)
        v = float(spd_s) / 10.0
        s[21] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)
        v = float(spe_s) / 10.0
        s[22] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)
    if mods:
        pm = int(mods.get("power", 0))
        if pm:
            v = float(pm) / 10.0
            s[23] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)
        em = int(mods.get("energy_cost", 0))
        if em:
            v = float(em) / 10.0
            s[24] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)


def state_potential(
    battle: Battle,
    perspective: str = "A",
    *,
    lives_weight: float = 0.4,
    hp_weight: float = 0.2,
) -> float:
    """势能函数 Φ(s) ∈ [-(lw+hw), +(lw+hw)]，供策略不变的 PBRS 奖励塑形使用。"""
    own: Player = battle.player_a if perspective == "A" else battle.player_b
    opp: Player = battle.player_b if perspective == "A" else battle.player_a

    lives_diff = (float(own.lives) - float(opp.lives)) / 4.0

    own_hp = sum(max(0, int(s.current_hp)) for s in (own.team or ()))
    own_max = max(1, sum(max(1, int(s.max_hp)) for s in (own.team or ())))
    opp_hp = sum(max(0, int(s.current_hp)) for s in (opp.team or ()))
    opp_max = max(1, sum(max(1, int(s.max_hp)) for s in (opp.team or ())))
    hp_diff = (own_hp / own_max) - (opp_hp / opp_max)

    return _safe_clip(lives_weight * lives_diff + hp_weight * hp_diff, -1.0, 1.0)


# ═══════════════════════════════════════════════════════════════════
# 真实 PVP 信息迷雾：公开物种本系先验威胁 & 已揭示实体判定（零私有信息泄露）
# ═══════════════════════════════════════════════════════════════════

# 物种展示名/名 → 帕累托最优公开本系攻击轮廓 tuple[(cost, power, cat, element), ...]
# cat ∈ {"phys", "mag", "dyn"}；仅来自 data/sprites/*.json 原生技能池与 data/skills/*.json 公开数据。
_SPECIES_STAB_PRIOR_CACHE: dict[str, tuple[tuple[int, int, str, str], ...]] | None = None
_FOG_SKILL_SLOTS_CAP = 4


def _get_species_stab_priors() -> dict[str, tuple[tuple[int, int, str, str], ...]]:
    """懒加载并缓存公开图鉴的物种本系攻击先验表（首次 fog_of_war 编码时构建一次）。"""
    global _SPECIES_STAB_PRIOR_CACHE
    if _SPECIES_STAB_PRIOR_CACHE is not None:
        return _SPECIES_STAB_PRIOR_CACHE

    skill_info: dict[str, tuple[int, int, str, str]] = {}
    skills_dir = _DATA_DIR / "skills"
    if skills_dir.exists():
        for path in skills_dir.glob("*.json"):
            if path.name.startswith("_"):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            st = str(raw.get("skill_type", "") or "")
            if st == "物攻":
                cat = "phys"
            elif st == "魔攻":
                cat = "mag"
            elif st == "动态攻击":
                cat = "dyn"
            else:
                continue
            power = int(raw.get("power", 0) or 0)
            if power <= 0:
                continue
            cost = max(0, int(raw.get("energy_cost", 0) or 0))
            elem = str(raw.get("element", "") or "")
            if not elem:
                continue
            skill_info[path.stem] = (cost, min(power, 140), cat, elem)

    priors: dict[str, tuple[tuple[int, int, str, str], ...]] = {}
    sprites_dir = _DATA_DIR / "sprites"
    if sprites_dir.exists():
        for path in sprites_dir.glob("*.json"):
            if path.name.startswith("_"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            name = str(data.get("name", "") or "").strip()
            if not name:
                continue
            form, appearance = _normalize_form_appearance(data)
            dname = _display_key(name, form, appearance)
            raw_attrs = data.get("attributes") or ()
            if isinstance(raw_attrs, str):
                attrs = {e.strip() for e in raw_attrs.split(",") if e.strip()}
            else:
                attrs = {str(e).strip() for e in raw_attrs if str(e).strip()}

            # 仅用原生 skills 列表中的本系攻击技，避免海量技能石导致过度悲观
            by_group: dict[tuple[str, str], list[tuple[int, int]]] = {}
            for sid in data.get("skills") or ():
                sname = SKILL_ID_TO_NAME.get(sid)
                if not sname:
                    continue
                info = skill_info.get(sname)
                if info is None:
                    continue
                cost, power, cat, elem = info
                if attrs and elem not in attrs:
                    continue
                by_group.setdefault((elem, cat), []).append((cost, power))

            pareto: list[tuple[int, int, str, str]] = []
            for (elem, cat), pairs in sorted(by_group.items()):
                pairs.sort(key=lambda x: (x[0], -x[1]))
                best_p = -1
                for cost, power in pairs:
                    if power > best_p:
                        pareto.append((cost, power, cat, elem))
                        best_p = power
            entry = tuple(pareto)
            if entry:
                priors[dname] = entry
                priors.setdefault(name, entry)

    _SPECIES_STAB_PRIOR_CACHE = priors
    return priors


def _sprite_stages_readonly(sprite: Sprite) -> dict[str, int]:
    if hasattr(sprite, "_cached_stages"):
        if sprite._effects_dirty:
            sprite._rebuild_effects_cache()
        return sprite._cached_stages
    return sprite.get_effects_snapshot().get("stages", {})


def _estimate_public_prior_damage(
    battle: Battle,
    attacker: Sprite | None,
    defender: Sprite | None,
) -> int:
    """仅用场上公开信息（物种原生本系技能池 + 可见能量/面板/阶数/属性）估算保守威胁伤害。

    严禁读取 `attacker.skills`，确保零私有配招泄露。
    """
    if (
        attacker is None
        or defender is None
        or attacker.is_fainted
        or defender.is_fainted
        or attacker.get_stacks("眩晕") > 0
    ):
        return 0
    if (
        getattr(attacker, "_charging", False)
        and int(attacker._modifiers.get("charge_any_skill", 0) or 0) <= 0
    ):
        return 0

    sp = getattr(attacker, "species", None)
    priors_map = _get_species_stab_priors()
    profiles: tuple[tuple[int, int, str, str], ...] = ()
    if sp is not None:
        dname = sp.display_name() if hasattr(sp, "display_name") else getattr(sp, "name", "")
        profiles = priors_map.get(dname) or priors_map.get(getattr(sp, "name", ""), ())
        if not profiles:
            elems = tuple(getattr(sp, "elements", ()) or ())
            if elems:
                profiles = tuple((2, 75, "dyn", e) for e in elems)
    if not profiles:
        profiles = ((2, 65, "dyn", "普通"),)

    atk_en = int(attacker.energy)
    en_mod = int(attacker._modifiers.get("energy_cost", 0) or 0)
    atk_init = attacker.initial_stats
    def_init = defender.initial_stats
    atk_stages = _sprite_stages_readonly(attacker)
    def_stages = _sprite_stages_readonly(defender)

    raw_atk = float(max(1, atk_init.get("atk", 1)))
    raw_spa = float(max(1, atk_init.get("sp_atk", 1)))
    raw_def = float(max(1, def_init.get("def", 1)))
    raw_spd = float(max(1, def_init.get("sp_def", 1)))
    atk_s = float(atk_stages.get("atk", 0))
    spa_s = float(atk_stages.get("sp_atk", 0))
    def_s = float(def_stages.get("def", 0))
    spd_s = float(def_stages.get("sp_def", 0))

    phys_ratio = (raw_atk / raw_def) * max(0.1, 1.0 + (atk_s - def_s) * 0.1)
    mag_ratio = (raw_spa / raw_spd) * max(0.1, 1.0 + (spa_s - spd_s) * 0.1)
    dyn_ratio = mag_ratio if (raw_spa * (1.0 + spa_s * 0.1)) > (raw_atk * (1.0 + atk_s * 0.1)) else phys_ratio

    g = battle.globals
    best = 0
    for base_cost, power, cat, elem in profiles:
        eff_cost = base_cost + en_mod
        if eff_cost < 0:
            eff_cost = 0
        if eff_cost > atk_en:
            continue
        try:
            type_mult = float(g._element_mult(elem, defender))
        except Exception:
            type_mult = 1.0
        if type_mult <= 0.0 or not math.isfinite(type_mult):
            continue
        ratio = mag_ratio if cat == "mag" else (phys_ratio if cat == "phys" else dyn_ratio)
        dmg = round((37.0 / 41.0) * ratio * power * 1.25 * type_mult)
        if dmg > best:
            best = dmg
    return int(best)


def _is_opp_sprite_revealed(
    battle: Battle,
    opp: Player,
    team_idx: int,
    sprite: Sprite,
    seen_opp_sprites: set[int] | None,
) -> bool:
    """判断对方精灵是否已在本局中亮过相（当前在场 / 历史见过 / 进过场 / 已力竭 / 用过招）。"""
    if team_idx == opp.active_index:
        return True
    sid = id(sprite)
    if seen_opp_sprites is not None and sid in seen_opp_sprites:
        return True
    if sprite.is_fainted or getattr(sprite, "entry_turn", 0) > 0 or sprite.get_counter("times_entered") > 0:
        return True
    vm = getattr(battle, "_vm_engine", None)
    return bool(vm is not None and sid in getattr(vm, "_skill_history", ()))


def _revealed_opp_skill_names(
    battle: Battle,
    opp_active: Sprite | None,
    seen_opp_skills: dict[int, set[str]] | None = None,
) -> set[str]:
    """收集对方当前在场精灵已在本局暴露过的技能名（已使用 / 正在蓄力 / 外部跟踪）。"""
    if opp_active is None:
        return set()
    revealed: set[str] = set()
    sid = id(opp_active)
    if seen_opp_skills is not None:
        ext = seen_opp_skills.get(sid)
        if ext:
            revealed.update(ext)
    counters = getattr(opp_active, "counters", None)
    if counters:
        for k, v in counters.items():
            if v and k.startswith("skill_used:"):
                revealed.add(k[11:])
    vm = getattr(battle, "_vm_engine", None)
    hist = getattr(vm, "_skill_history", None) if vm is not None else None
    if hist:
        for entry in hist.get(sid, ()):
            if entry and entry[0]:
                revealed.add(str(entry[0]))
    if getattr(opp_active, "_charging", False):
        try:
            _, charged_bs = battle._charged_skill(opp_active)
            if charged_bs is not None and getattr(charged_bs, "name", ""):
                revealed.add(str(charged_bs.name))
        except Exception:
            pass
    return revealed


# ═══════════════════════════════════════════════════════════════════
# 主编码入口
# ═══════════════════════════════════════════════════════════════════

def encode_spire_state(
    battle: Battle,
    *,
    perspective: str = "A",
    mask_opp_bench: bool = False,
    fog_of_war: bool = False,
    seen_opp_sprites: set[int] | None = None,
    seen_opp_skills: dict[int, set[str]] | None = None,
) -> dict[str, np.ndarray]:
    """将 Battle 编码为 SpireNet/AlphaDefect 风格的实体 + 预计算后果字典。

    模式说明：
      - 默认 (`mask_opp_bench=False, fog_of_war=False`)：完全信息。
      - `mask_opp_bench=True`（旧兼容模式）：隐藏对方全部 5 个板凳槽位，但场上配招仍可见。
      - `fog_of_war=True`（真实 PVP 暗后排 + 暗配招）：
        1. 对方板凳仅显示本局已出场过的精灵（按确定性物种顺序紧凑填入，不泄露未出场精灵及槽位）；
        2. 对方场上技能仅显示已释放/蓄力过的技能（按确定性顺序紧凑填入，不泄露未亮招及槽位）；
        3. 未亮满 4 招时，威胁特征（`global_features[18]` / `bench_conseq[:, 5:7]`）用
           「已揭示技能威胁」与「物种公开本系先验威胁」取 max，消除 0 威胁误导；
        4. 对方先手仅由已揭示技能推算，不偷看未亮先制技；
        5. 对方道具在首次使用前隐藏；全队血量差不偷看未出场板凳血量（按满血 1.0 估计）。
    """
    own: Player = battle.player_a if perspective == "A" else battle.player_b
    opp: Player = battle.player_b if perspective == "A" else battle.player_a
    own_team = "A" if perspective == "A" else "B"
    opp_team = "B" if own_team == "A" else "A"

    own_active = _active_at_index(own)
    opp_active = _active_at_index(opp)

    # ── 1. 精灵实体 (12 只：0=己方场上, 1..5=己方板凳, 6=对方场上, 7..11=对方板凳) ──
    sprite_ids = np.zeros((12,), dtype=np.int32)
    trait_ids = np.zeros((12,), dtype=np.int32)
    sprite_elements = np.zeros((12, 2), dtype=np.int32)
    sprite_stats = np.zeros((12, SPRITE_STATS_DIM), dtype=np.float32)
    sprite_states = np.zeros((12, SPRITE_BASE_STATES_DIM), dtype=np.float32)

    _fill_sprite_base(battle, 0, own_active, sprite_ids, trait_ids, sprite_elements, sprite_stats, sprite_states)
    own_bench_sprites: list[tuple[int, int, Sprite]] = []  # (bench_slot, team_idx, sprite)
    slot = 0
    for team_idx, sp in enumerate(own.team or ()):
        if team_idx == own.active_index:
            continue
        if slot >= 5:
            break
        _fill_sprite_base(battle, 1 + slot, sp, sprite_ids, trait_ids, sprite_elements, sprite_stats, sprite_states)
        own_bench_sprites.append((slot, team_idx, sp))
        slot += 1

    _fill_sprite_base(battle, 6, opp_active, sprite_ids, trait_ids, sprite_elements, sprite_stats, sprite_states)
    opp_revealed_indices: set[int] = set()
    if fog_of_war:
        revealed_bench: list[tuple[int, int, Sprite]] = []
        for team_idx, sp in enumerate(opp.team or ()):
            if _is_opp_sprite_revealed(battle, opp, team_idx, sp, seen_opp_sprites):
                opp_revealed_indices.add(team_idx)
                if team_idx != opp.active_index:
                    revealed_bench.append((lookup_species_id(sp), 1 if sp.is_fainted else 0, sp))
        revealed_bench.sort(key=lambda x: (x[0], x[1]))
        for slot, (_, _, sp) in enumerate(revealed_bench[:5]):
            _fill_sprite_base(battle, 7 + slot, sp, sprite_ids, trait_ids, sprite_elements, sprite_stats, sprite_states)
    elif not mask_opp_bench:
        slot = 0
        for team_idx, sp in enumerate(opp.team or ()):
            if team_idx == opp.active_index:
                continue
            if slot >= 5:
                break
            _fill_sprite_base(battle, 7 + slot, sp, sprite_ids, trait_ids, sprite_elements, sprite_stats, sprite_states)
            slot += 1

    # ── 2. 速度、先手与星陨印记基准（整决策只算一次）──
    skill_vocab = _build_entity_vocabs()["skill"]
    g = battle.globals
    try:
        own_spe_pen = g.mark_speed_penalty(own_team)
        opp_spe_pen = g.mark_speed_penalty(opp_team)
    except AttributeError:
        own_spe_pen = 0
        opp_spe_pen = 0
    own_eff_spe = (own_active.effective_stat("speed") - own_spe_pen) if own_active else 0
    opp_eff_spe = (opp_active.effective_stat("speed") - opp_spe_pen) if opp_active else 0
    own_best_prio = best_attack_priority(own_active) if own_active else 0
    revealed_opp_skills: set[str] | None = (
        _revealed_opp_skill_names(battle, opp_active, seen_opp_skills) if fog_of_war else None
    )
    if fog_of_war:
        opp_best_prio = 0
        if opp_active is not None and revealed_opp_skills:
            for sk in opp_active.skills or ():
                if sk is None or sk.name not in revealed_opp_skills:
                    continue
                if not getattr(sk, "is_attack", False) or sk.sealed or sk.cooldown > 0:
                    continue
                if opp_active.energy >= max(0, int(getattr(sk, "energy_cost", 0))):
                    p = attack_priority(opp_active, sk)
                    if p > opp_best_prio:
                        opp_best_prio = p
    else:
        opp_best_prio = best_attack_priority(opp_active) if opp_active else 0

    mark_effects = getattr(g, "mark_effects", None)
    if mark_effects:
        has_starfall_own = any(
            getattr(m, "name", "") == "星陨印记" and (getattr(m, "stacks", 0) or 0) > 0
            for m in (mark_effects.get(own_team) or ())
        )
        has_starfall_opp = any(
            getattr(m, "name", "") == "星陨印记" and (getattr(m, "stacks", 0) or 0) > 0
            for m in (mark_effects.get(opp_team) or ())
        )
    else:
        has_starfall_own = False
        has_starfall_opp = False

    # ── 3. 己方 10 技能槽 + 引擎预计算后果 ──
    skill_ids = np.zeros((10,), dtype=np.int32)
    skill_elements = np.zeros((10, 2), dtype=np.int32)
    skill_features = np.zeros((10, OWN_SKILL_FEAT_DIM), dtype=np.float32)
    own_best_dmg = 0

    if own_active is not None:
        own_elems = set(getattr(own_active.species, "elements", ()) or ())
        opp_cur_hp = max(1, int(opp_active.current_hp)) if opp_active else 1
        opp_max_hp = max(1, int(opp_active.max_hp)) if opp_active else 1
        opp_alive_active = opp_active is not None and not opp_active.is_fainted
        own_not_fainted = not own_active.is_fainted
        own_can_act = own_not_fainted and own_active.get_stacks("眩晕") <= 0
        own_is_charging = bool(getattr(own_active, "_charging", False))
        if own_is_charging:
            _, own_charged_bs = battle._charged_skill(own_active)
            own_charge_any = int(own_active._modifiers.get("charge_any_skill", 0) or 0) > 0
        else:
            own_charged_bs = None
            own_charge_any = False

        for i, sk in enumerate((own_active.skills or ())[:10]):
            if sk is None:
                continue
            sk_name = sk.name
            sk_elem = sk.element
            skill_ids[i] = skill_vocab.get(sk_name, 0) if sk_name else 0
            skill_elements[i, 0] = _ELEMENT_TO_ID.get(sk_elem, 0)

            f = skill_features[i]
            # 基础 11 维
            v = float(sk.power) / 200.0
            f[0] = v if 0.0 <= v <= 5.0 else (5.0 if v > 5.0 else 0.0)
            v = float(sk.energy_cost) / 10.0
            f[1] = v if 0.0 <= v <= 3.0 else (3.0 if v > 3.0 else 0.0)
            f[2] = 1.0 if sk.sealed else 0.0
            v = float(sk.cooldown) / 5.0
            f[3] = v if 0.0 <= v <= 2.0 else (2.0 if v > 2.0 else 0.0)
            type_idx = _SKILL_TYPE_MAP.get(sk.skill_type, 0)
            if 0 <= type_idx < _SKILL_TYPE_NUM:
                f[4 + type_idx] = 1.0
            v = float(getattr(sk, "combo", 1)) / 5.0
            f[9] = v if 0.0 <= v <= 3.0 else (3.0 if v > 3.0 else 0.0)
            v = float(getattr(sk, "_transmission", 0)) / 3.0
            f[10] = v if -1.0 <= v <= 2.0 else (2.0 if v > 2.0 else -1.0)

            # 预计算后果 14 维 (indices 11..24)
            eff_cost, can_pay = _effective_cost_and_payable(battle, own_team, own_active, sk, i)
            if not own_can_act or sk.sealed or sk.cooldown > 0 or not can_pay:
                is_legal = False
            elif own_is_charging:
                releases = own_charged_bs is not None and own_charged_bs is sk
                usable = (
                    bool(getattr(getattr(sk, "base", None), "usable_while_charging", False))
                    or own_charge_any
                )
                is_legal = releases or usable
            else:
                is_legal = True

            f[11] = 1.0 if is_legal else 0.0
            v = eff_cost / 10.0
            f[12] = v if 0.0 <= v <= 3.0 else (3.0 if v > 3.0 else 0.0)
            v = (float(own_active.energy) - eff_cost) / 10.0
            f[13] = v if -1.0 <= v <= 2.0 else (2.0 if v > 2.0 else -1.0)

            will_charge = _would_charge(battle, sk, own_active)
            if can_pay and not will_charge and opp_alive_active and own_not_fainted and getattr(sk, "is_attack", False):
                raw_dmg, total_dmg = _estimate_skill_damage(
                    battle, own_active, opp_active, sk, i, own_team, opp_team,
                    skip_pay_check=True, skip_charge_check=True, has_starfall=has_starfall_opp,
                )
            else:
                raw_dmg, total_dmg = 0, 0

            if is_legal and total_dmg > own_best_dmg:
                own_best_dmg = total_dmg

            v = raw_dmg / opp_cur_hp
            f[14] = v if 0.0 <= v <= 2.0 else (2.0 if v > 2.0 else 0.0)
            v = total_dmg / opp_max_hp
            f[15] = v if 0.0 <= v <= 2.0 else (2.0 if v > 2.0 else 0.0)
            f[16] = 1.0 if (is_legal and total_dmg >= opp_cur_hp and opp_alive_active) else 0.0
            f[17] = 1.0 if (is_legal and 2 * total_dmg >= opp_cur_hp and opp_alive_active) else 0.0
            f[18] = _element_mult_log2(battle, sk_elem, opp_active)
            f[19] = 1.0 if (sk_elem and sk_elem in own_elems) else 0.0

            sk_prio = attack_priority(own_active, sk)
            sk_faster = (sk_prio > opp_best_prio) or (sk_prio == opp_best_prio and own_eff_spe >= opp_eff_spe)
            f[20] = 1.0 if sk_faster else 0.0
            v = float(sk_prio) / 4.0
            f[21] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)
            cnt = sk.counter
            f[22] = 1.0 if cnt == "攻击" else 0.0
            f[23] = 1.0 if cnt == "防御" else 0.0
            f[24] = 1.0 if will_charge else 0.0

    # ── 4. 对方 10 技能槽 + 对我方威胁后果（顺带收集 opp_legal_attacks 供板凳复用）──
    opp_skill_ids = np.zeros((10,), dtype=np.int32)
    opp_skill_elements = np.zeros((10, 2), dtype=np.int32)
    opp_skill_features = np.zeros((10, OPP_SKILL_FEAT_DIM), dtype=np.float32)
    opp_best_dmg = 0
    opp_legal_attacks: list[tuple[int, object]] = []

    if opp_active is not None:
        own_cur_hp = max(1, int(own_active.current_hp)) if own_active else 1
        own_alive_active = own_active is not None and not own_active.is_fainted
        opp_not_fainted = not opp_active.is_fainted
        opp_can_act = opp_not_fainted and opp_active.get_stacks("眩晕") <= 0
        opp_is_charging = bool(getattr(opp_active, "_charging", False))
        if opp_is_charging:
            _, opp_charged_bs = battle._charged_skill(opp_active)
            opp_charge_any = int(opp_active._modifiers.get("charge_any_skill", 0) or 0) > 0
        else:
            opp_charged_bs = None
            opp_charge_any = False

        opp_all_skills = opp_active.skills or ()
        if fog_of_war:
            rev_set = revealed_opp_skills or set()
            opp_skill_entries = sorted(
                (
                    (i, sk)
                    for i, sk in enumerate(opp_all_skills)
                    if sk is not None and sk.name in rev_set
                ),
                key=lambda pair: (skill_vocab.get(pair[1].name, 0), pair[1].name),
            )
            has_unrevealed_opp_skills = len(rev_set) < _FOG_SKILL_SLOTS_CAP
        else:
            opp_skill_entries = [(i, sk) for i, sk in enumerate(opp_all_skills) if sk is not None]
            has_unrevealed_opp_skills = False

        for out_idx, (i, sk) in enumerate(opp_skill_entries):
            eff_cost, can_pay = _effective_cost_and_payable(battle, opp_team, opp_active, sk, i)
            is_atk = bool(getattr(sk, "is_attack", False))
            opp_will_charge = _would_charge(battle, sk, opp_active) if (is_atk and can_pay) else False

            # 收集对方可合法打出的非蓄力攻击技（供 Section 5 5 个板凳槽复用，避免 5x 重复查合法性）
            if is_atk and can_pay and not opp_will_charge and opp_can_act and not sk.sealed and sk.cooldown <= 0:
                if not opp_is_charging:
                    opp_legal_attacks.append((i, sk))
                else:
                    releases = opp_charged_bs is not None and opp_charged_bs is sk
                    usable = (
                        bool(getattr(getattr(sk, "base", None), "usable_while_charging", False))
                        or opp_charge_any
                    )
                    if releases or usable:
                        opp_legal_attacks.append((i, sk))

            slot_i = out_idx if fog_of_war else i
            if slot_i >= 10:
                continue

            sk_name = sk.name
            sk_elem = sk.element
            opp_skill_ids[slot_i] = skill_vocab.get(sk_name, 0) if sk_name else 0
            opp_skill_elements[slot_i, 0] = _ELEMENT_TO_ID.get(sk_elem, 0)

            f = opp_skill_features[slot_i]
            v = float(sk.power) / 200.0
            f[0] = v if 0.0 <= v <= 5.0 else (5.0 if v > 5.0 else 0.0)
            v = eff_cost / 10.0
            f[1] = v if 0.0 <= v <= 3.0 else (3.0 if v > 3.0 else 0.0)
            usable_now = can_pay and not sk.sealed and sk.cooldown <= 0
            f[2] = 1.0 if usable_now else 0.0
            f[3] = 1.0 if (sk.sealed or sk.cooldown > 0) else 0.0
            type_idx = _SKILL_TYPE_MAP.get(sk.skill_type, 0)
            if 0 <= type_idx < _SKILL_TYPE_NUM:
                f[4 + type_idx] = 1.0

            if is_atk and can_pay and not opp_will_charge and own_alive_active and opp_not_fainted:
                _, total_dmg = _estimate_skill_damage(
                    battle, opp_active, own_active, sk, i, opp_team, own_team,
                    skip_pay_check=True, skip_charge_check=True, has_starfall=has_starfall_own,
                )
            else:
                total_dmg = 0

            if usable_now and total_dmg > opp_best_dmg:
                opp_best_dmg = total_dmg

            v = total_dmg / own_cur_hp
            f[9] = v if 0.0 <= v <= 2.0 else (2.0 if v > 2.0 else 0.0)
            f[10] = 1.0 if (usable_now and total_dmg >= own_cur_hp and own_alive_active) else 0.0
            opp_prio = attack_priority(opp_active, sk)
            v = float(opp_prio - own_best_prio) / 4.0
            f[11] = v if -1.0 <= v <= 1.0 else (1.0 if v > 1.0 else -1.0)
            cnt = sk.counter
            if cnt == "攻击":
                f[12] = 1.0
            elif cnt == "防御":
                f[12] = -1.0
            elif cnt == "状态":
                f[12] = 0.5
            f[13] = _element_mult_log2(battle, sk_elem, own_active)

        if has_unrevealed_opp_skills and own_alive_active and opp_can_act:
            prior_dmg = _estimate_public_prior_damage(battle, opp_active, own_active)
            if prior_dmg > opp_best_dmg:
                opp_best_dmg = prior_dmg
    else:
        has_unrevealed_opp_skills = False

    # ── 5. 己方 5 个板凳槽位换宠预计算后果 ──
    bench_conseq = np.zeros((5, BENCH_CONSEQ_DIM), dtype=np.float32)
    opp_cur_hp = max(1, int(opp_active.current_hp)) if opp_active else 1
    opp_alive_active = opp_active is not None and not opp_active.is_fainted
    if own_active is not None and own_active.is_fainted:
        can_switch_base = True
    elif own_active is None:
        can_switch_base = False
    else:
        can_switch_base = (
            own_active.get_stacks("眩晕") <= 0
            and getattr(own_active, "locked_turns", 0) <= 0
        )

    own_last_sw_out = int(getattr(own, "last_switched_out_index", -1))
    for b_slot, _team_idx, sp in own_bench_sprites:
        if sp.is_fainted:
            continue
        row = bench_conseq[b_slot]
        sp_hp = max(1, int(sp.current_hp))
        in_dmg = switch_in_damage(battle, own_team, sp)

        dmg_to_opp = 0
        if opp_alive_active:
            for si, ssk in enumerate(sp.skills or ()):
                if ssk is None or not getattr(ssk, "is_attack", False) or ssk.sealed or ssk.cooldown > 0:
                    continue
                _, total = _estimate_skill_damage(
                    battle, sp, opp_active, ssk, si, own_team, opp_team,
                    has_starfall=has_starfall_opp,
                )
                if total > dmg_to_opp:
                    dmg_to_opp = total

        dmg_from_opp = 0
        if opp_alive_active and opp_legal_attacks:
            for oi, osk in opp_legal_attacks:
                _, total = _estimate_skill_damage(
                    battle, opp_active, sp, osk, oi, opp_team, own_team,
                    skip_pay_check=True, skip_charge_check=True, has_starfall=has_starfall_own,
                )
                if total > dmg_from_opp:
                    dmg_from_opp = total
        if has_unrevealed_opp_skills and opp_alive_active:
            prior_b = _estimate_public_prior_damage(battle, opp_active, sp)
            if prior_b > dmg_from_opp:
                dmg_from_opp = prior_b

        if opp_active is not None:
            sp_p = best_attack_priority(sp)
            if sp_p != opp_best_prio:
                b_first = sp_p > opp_best_prio
            else:
                b_first = (sp.effective_stat("speed") - own_spe_pen) >= opp_eff_spe
        else:
            b_first = True

        row[0] = 1.0 if can_switch_base else 0.0
        v = in_dmg / sp_hp
        row[1] = v if 0.0 <= v <= 2.0 else (2.0 if v > 2.0 else 0.0)
        row[2] = 1.0 if in_dmg >= sp_hp else 0.0
        v = dmg_to_opp / opp_cur_hp
        row[3] = v if 0.0 <= v <= 2.0 else (2.0 if v > 2.0 else 0.0)
        row[4] = 1.0 if (opp_alive_active and dmg_to_opp >= opp_cur_hp) else 0.0
        v = dmg_from_opp / sp_hp
        row[5] = v if 0.0 <= v <= 2.0 else (2.0 if v > 2.0 else 0.0)
        row[6] = 1.0 if dmg_from_opp >= max(1, sp_hp - in_dmg) else 0.0
        row[7] = 1.0 if b_first else 0.0
        v = float(sp.current_hp) / max(float(sp.max_hp), 1.0)
        row[8] = v if 0.0 <= v <= 1.0 else (1.0 if v > 1.0 else 0.0)
        v = float(sp.energy) / max(float(sp.max_energy), 1.0)
        row[9] = v if 0.0 <= v <= 2.0 else (2.0 if v > 2.0 else 0.0)
        row[10] = 1.0 if _team_idx == own_last_sw_out else 0.0

    # ── 6. 首领形态候选块 (动作 17-21) ──
    form_elements = np.zeros((ITEM_VARIANT_SLOTS, 2), dtype=np.int32)
    form_avail = np.zeros((ITEM_VARIANT_SLOTS,), dtype=np.float32)
    try:
        candidates = battle.item_variants(own_team)
    except AttributeError:
        candidates = []
    for k, species in enumerate(candidates[:ITEM_VARIANT_SLOTS]):
        form_avail[k] = 1.0
        elems = tuple(species.elements or ())
        if elems:
            form_elements[k, 0] = _ELEMENT_TO_ID.get(elems[0], 0)
            if len(elems) > 1:
                form_elements[k, 1] = _ELEMENT_TO_ID.get(elems[1], 0)

    # ── 7. 全局特征 (基础 15 维 + 战术后果 16 维 = 31 维) ──
    global_features = np.zeros((GLOBAL_FEAT_DIM,), dtype=np.float32)
    global_elements = np.zeros((1,), dtype=np.int32)

    global_features[0] = _safe_clip(float(battle.turn) / 150.0, 0.0, 2.0)
    global_features[1] = _safe_clip(float(g.weather_turns) / 8.0, 0.0, 1.0)
    global_features[2] = _safe_clip(float(own.lives) / 6.0, 0.0, 2.0)
    global_features[3] = _safe_clip(float(opp.lives) / 6.0, 0.0, 2.0)

    own_pos, own_neg = _classify_marks_global(g, own_team)
    opp_pos, opp_neg = _classify_marks_global(g, opp_team)
    global_features[4] = _safe_clip(_sum_mark_stacks(own_pos) / 50.0, 0.0, 2.0)
    global_features[5] = _safe_clip(_sum_mark_stacks(own_neg) / 50.0, 0.0, 2.0)
    global_features[6] = _safe_clip(_sum_mark_stacks(opp_pos) / 50.0, 0.0, 2.0)
    global_features[7] = _safe_clip(_sum_mark_stacks(opp_neg) / 50.0, 0.0, 2.0)

    item_own = own.item
    global_features[8] = 1.0 if item_own is not None else 0.0
    global_features[9] = float(item_own.uses) / max(float(item_own.max_uses), 1.0) if item_own else 0.0
    global_features[10] = 1.0 if (item_own and item_own.is_exhausted) else 0.0

    item_opp = opp.item
    opp_item_visible = (
        item_opp is not None
        and (
            not fog_of_war
            or item_opp.uses > 0
            or item_opp.is_exhausted
        )
    )
    global_features[11] = 1.0 if opp_item_visible else 0.0
    global_features[12] = (
        float(item_opp.uses) / max(float(item_opp.max_uses), 1.0) if opp_item_visible else 0.0
    )
    global_features[13] = 1.0 if (opp_item_visible and item_opp.is_exhausted) else 0.0

    dev_own = getattr(own, "devotion", {}) or {}
    max_dev = max((dev_own.get(dn, 0) for dn in DEVOTION_ORDER), default=0)
    global_features[14] = _safe_clip(float(max_dev) / 5.0, 0.0, 2.0)

    # 战术后果 16 维 (indices 15..30)
    own_cur_hp = max(1, int(own_active.current_hp)) if own_active else 1
    own_tick = predict_turn_end_damage(battle, own_active, own_team) if (own_active and not own_active.is_fainted) else 0
    opp_tick = predict_turn_end_damage(battle, opp_active, opp_team) if (opp_active and not opp_active.is_fainted) else 0
    if own_active and opp_active:
        own_first = (own_best_prio > opp_best_prio) if (own_best_prio != opp_best_prio) else (own_eff_spe >= opp_eff_spe)
    else:
        own_first = False

    own_alive = 0
    own_hp_sum = 0
    own_max_sum = 0
    for s in (own.team or ()):
        if not s.is_fainted:
            own_alive += 1
        hp_v = int(s.current_hp)
        if hp_v > 0:
            own_hp_sum += hp_v
        mhp_v = int(s.max_hp)
        own_max_sum += mhp_v if mhp_v > 1 else 1
    if own_max_sum < 1:
        own_max_sum = 1

    opp_alive = 0
    opp_hp_sum = 0
    opp_max_sum = 0
    opp_has_bench_alive = False
    opp_fog_ratio_sum = 0.0
    opp_team_list = opp.team or ()
    for ti, s in enumerate(opp_team_list):
        if not s.is_fainted:
            opp_alive += 1
            if ti != opp.active_index:
                opp_has_bench_alive = True
        if fog_of_war:
            if s.is_fainted:
                pass
            elif ti in opp_revealed_indices:
                mhp_v = max(1, int(s.max_hp))
                opp_fog_ratio_sum += max(0, int(s.current_hp)) / mhp_v
            else:
                # 未出场过的健康板凳按满血 1.0 估计，绝不偷看隐藏 max_hp 或残血
                opp_fog_ratio_sum += 1.0
        else:
            hp_v = int(s.current_hp)
            if hp_v > 0:
                opp_hp_sum += hp_v
            mhp_v = int(s.max_hp)
            opp_max_sum += mhp_v if mhp_v > 1 else 1
    if opp_max_sum < 1:
        opp_max_sum = 1
    opp_hp_ratio = (
        opp_fog_ratio_sum / max(1, len(opp_team_list))
        if fog_of_war
        else (opp_hp_sum / opp_max_sum)
    )

    opp_likely_sw = (
        opp_has_bench_alive
        and opp_active is not None
        and opp_active.current_hp > 0
        and (own_best_dmg >= opp_active.current_hp or opp_tick >= opp_active.current_hp)
    )

    global_features[15] = 1.0 if own_first else 0.0
    global_features[16] = _safe_clip(float(own_eff_spe - opp_eff_spe) / 200.0, -2.0, 2.0)
    global_features[17] = _safe_clip(own_best_dmg / opp_cur_hp, 0.0, 2.0)
    global_features[18] = _safe_clip(opp_best_dmg / own_cur_hp, 0.0, 2.0)
    global_features[19] = _safe_clip(own_tick / own_cur_hp, 0.0, 2.0)
    global_features[20] = _safe_clip(opp_tick / opp_cur_hp, 0.0, 2.0)
    global_features[21] = 1.0 if (own_active and not own_active.is_fainted and own_tick >= own_cur_hp) else 0.0
    global_features[22] = 1.0 if (opp_active and not opp_active.is_fainted and opp_tick >= opp_cur_hp) else 0.0
    global_features[23] = 1.0 if opp_likely_sw else 0.0
    global_features[24] = 1.0 if (own_active and gather_is_noop(own_active)) else 0.0
    global_features[25] = 1.0 if (own_active is None or own_active.is_fainted) else 0.0
    global_features[26] = float(own_alive) / 6.0
    global_features[27] = float(opp_alive) / 6.0
    global_features[28] = _safe_clip((own_hp_sum / own_max_sum) - opp_hp_ratio, -1.0, 1.0)
    global_features[29] = _safe_clip((float(own.lives) - float(opp.lives)) / 4.0, -1.5, 1.5)
    global_features[30] = (
        _safe_clip(float(own_active.energy) / max(float(own_active.max_energy), 1.0), 0.0, 2.0)
        if own_active else 0.0
    )
    global_features[31] = _safe_clip(
        float(getattr(own, "consec_voluntary_switches", 0)) / 4.0, 0.0, 2.0
    )
    global_features[32] = _safe_clip(
        float(getattr(opp, "consec_voluntary_switches", 0)) / 4.0, 0.0, 2.0
    )
    global_features[33] = (
        1.0
        if (
            item_own is not None
            and item_own.uses > 0
            and int(getattr(item_own, "last_use_turn", 0)) == int(battle.turn)
        )
        else 0.0
    )

    global_elements[0] = _WEATHER_TO_ID.get(g.weather or "none", 0)

    return {
        "sprite_ids": sprite_ids,
        "trait_ids": trait_ids,
        "sprite_elements": sprite_elements,
        "sprite_stats": sprite_stats,
        "sprite_states": sprite_states,
        "skill_ids": skill_ids,
        "skill_elements": skill_elements,
        "skill_features": skill_features,
        "opp_skill_ids": opp_skill_ids,
        "opp_skill_elements": opp_skill_elements,
        "opp_skill_features": opp_skill_features,
        "bench_conseq": bench_conseq,
        "form_elements": form_elements,
        "form_avail": form_avail,
        "global_features": global_features,
        "global_elements": global_elements,
    }
