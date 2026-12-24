"""backend/engine/ai/core/spire_encoder.py — SpireNet/AlphaDefect 风格状态编码器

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

from backend.common.constants import ITEM_VARIANT_SLOTS
from backend.common.sprite_db import _display_key, _normalize_form_appearance
from backend.engine.ai.core.encoder import (
    _ABNORMAL_MAX,
    _SKILL_TYPE_MAP,
    _SKILL_TYPE_NUM,
    ABNORMAL_ORDER,
    DEVOTION_ORDER,
    ELEMENT_ORDER,
    WEATHER_ORDER,
    _active_at_index,
    _classify_marks_global,
    _get_cat_id,
    _sum_mark_stacks,
)
from backend.sim.action import Action
from backend.sim.agent import gather_is_noop
from backend.sim.battleskill import SkillUse
from backend.sim.resolver import _would_charge
from backend.sim.tactics import (
    attack_priority,
    best_attack_priority,
    effective_speed,
    moves_first,
    opponent_likely_switch,
    predict_turn_end_damage,
    starfall_bonus,
    switch_in_damage,
)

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
BENCH_CONSEQ_DIM = 10
GLOBAL_FEAT_DIM = 31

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
        )
    except Exception:
        dmg = 0
    dmg = max(0, int(dmg))
    if dmg <= 0:
        return 0, 0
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

    sprite_ids[idx] = lookup_species_id(sprite)
    trait_ids[idx] = lookup_trait_id(sprite)

    # ── 面板 7 维（限幅，防止 double_positive 等机制产生 inf 污染训练）──
    sprite_stats[idx, 0] = _safe_clip(float(sprite.current_hp), 0.0, _STAT_CLIP)
    sprite_stats[idx, 1] = _safe_clip(float(max(sprite.max_hp, 1)), 1.0, _STAT_CLIP)

    snap = sprite.get_effects_snapshot()
    stages = snap["stages"]
    init = sprite.initial_stats
    atk_s = int(stages.get("atk", 0))
    def_s = int(stages.get("def", 0))
    spa_s = int(stages.get("sp_atk", 0))
    spd_s = int(stages.get("sp_def", 0))
    spe_s = int(stages.get("speed", 0))

    sprite_stats[idx, 2] = _safe_clip(float(max(0, round(init.get("atk", 0) * (1.0 + atk_s / 10.0)))), 0.0, _STAT_CLIP)
    sprite_stats[idx, 3] = _safe_clip(float(max(0, round(init.get("def", 0) * (1.0 + def_s / 10.0)))), 0.0, _STAT_CLIP)
    sprite_stats[idx, 4] = _safe_clip(float(max(0, round(init.get("sp_atk", 0) * (1.0 + spa_s / 10.0)))), 0.0, _STAT_CLIP)
    sprite_stats[idx, 5] = _safe_clip(float(max(0, round(init.get("sp_def", 0) * (1.0 + spd_s / 10.0)))), 0.0, _STAT_CLIP)
    sprite_stats[idx, 6] = _safe_clip(float(max(0, sprite.effective_stat("speed"))), 0.0, _STAT_CLIP)

    elems = getattr(sprite.species, "elements", ()) or ()
    sprite_elements[idx, 0] = _get_cat_id(elems[0], ELEMENT_ORDER) if elems else _get_cat_id("普通", ELEMENT_ORDER)
    sprite_elements[idx, 1] = _get_cat_id(elems[1], ELEMENT_ORDER) if len(elems) > 1 else 0

    s = sprite_states[idx]
    s[0] = _safe_clip(float(sprite.energy) / max(float(sprite.max_energy), 1.0), 0.0, 2.0)
    s[1] = 1.0 if sprite.is_fainted else 0.0
    s[2] = _safe_clip(float(sprite.current_hp) / max(float(sprite.max_hp), 1.0), 0.0, 1.0)
    s[3] = min(float(sprite.locked_turns) / 3.0, 1.0)
    s[4] = 1.0 if snap["charging"] else 0.0
    s[5] = 1.0 if sprite.pending_return else 0.0
    s[6] = 1.0 if sprite.first_action else 0.0
    s[7] = 1.0 if sprite.extra_skill_use else 0.0
    s[8] = 1.0 if sprite.interrupted else 0.0
    s[9] = _safe_clip(float(battle.turn - sprite.entry_turn) / 20.0, 0.0, 1.0)
    s[10] = 1.0 if sprite._trait_suppressed else 0.0

    abnormals = snap["abnormals"]
    for i, an in enumerate(ABNORMAL_ORDER):
        stacks = abnormals.get(an, 0)
        s[11 + i] = _safe_clip(float(stacks) / float(_ABNORMAL_MAX.get(an, 1)), 0.0, 1.0)

    s[18] = _safe_clip(float(atk_s) / 10.0, -1.0, 1.0)
    s[19] = _safe_clip(float(def_s) / 10.0, -1.0, 1.0)
    s[20] = _safe_clip(float(spa_s) / 10.0, -1.0, 1.0)
    s[21] = _safe_clip(float(spd_s) / 10.0, -1.0, 1.0)
    s[22] = _safe_clip(float(spe_s) / 10.0, -1.0, 1.0)
    s[23] = _safe_clip(float(int(sprite._modifiers.get("power", 0))) / 10.0, -1.0, 1.0)
    s[24] = _safe_clip(float(int(sprite._modifiers.get("energy_cost", 0))) / 10.0, -1.0, 1.0)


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
# 主编码入口
# ═══════════════════════════════════════════════════════════════════

def encode_spire_state(
    battle: Battle,
    *,
    perspective: str = "A",
    mask_opp_bench: bool = False,
) -> dict[str, np.ndarray]:
    """将 Battle 编码为 SpireNet/AlphaDefect 风格的实体 + 预计算后果字典。"""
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
    if not mask_opp_bench:
        slot = 0
        for team_idx, sp in enumerate(opp.team or ()):
            if team_idx == opp.active_index:
                continue
            if slot >= 5:
                break
            _fill_sprite_base(battle, 7 + slot, sp, sprite_ids, trait_ids, sprite_elements, sprite_stats, sprite_states)
            slot += 1

    # ── 2. 速度与先手基准 ──
    own_eff_spe = effective_speed(battle, own_active, own_team) if own_active else 0
    opp_eff_spe = effective_speed(battle, opp_active, opp_team) if opp_active else 0
    own_best_prio = best_attack_priority(own_active) if own_active else 0
    opp_best_prio = best_attack_priority(opp_active) if opp_active else 0

    # ── 3. 己方 10 技能槽 + 引擎预计算后果 ──
    skill_ids = np.zeros((10,), dtype=np.int32)
    skill_elements = np.zeros((10, 2), dtype=np.int32)
    skill_features = np.zeros((10, OWN_SKILL_FEAT_DIM), dtype=np.float32)
    own_best_dmg = 0

    if own_active is not None:
        own_elems = set(getattr(own_active.species, "elements", ()) or ())
        opp_cur_hp = max(1, int(opp_active.current_hp)) if opp_active else 1
        opp_max_hp = max(1, int(opp_active.max_hp)) if opp_active else 1

        for i, sk in enumerate((own_active.skills or ())[:10]):
            if sk is None:
                continue
            skill_ids[i] = lookup_skill_id(sk.name)
            skill_elements[i, 0] = _get_cat_id(sk.element, ELEMENT_ORDER)

            f = skill_features[i]
            # 基础 11 维
            f[0] = _safe_clip(float(sk.power) / 200.0, 0.0, 5.0)
            f[1] = _safe_clip(float(sk.energy_cost) / 10.0, 0.0, 3.0)
            f[2] = 1.0 if sk.sealed else 0.0
            f[3] = _safe_clip(float(sk.cooldown) / 5.0, 0.0, 2.0)
            type_idx = _SKILL_TYPE_MAP.get(sk.skill_type, 0)
            if 0 <= type_idx < _SKILL_TYPE_NUM:
                f[4 + type_idx] = 1.0
            f[9] = _safe_clip(float(getattr(sk, "combo", 1)) / 5.0, 0.0, 3.0)
            f[10] = _safe_clip(float(getattr(sk, "_transmission", 0)) / 3.0, -1.0, 2.0)

            # 预计算后果 14 维 (indices 11..24)
            try:
                is_legal = bool(battle.action_legality(own_team, Action(kind="skill", skill_index=i)).ok)
            except Exception:
                is_legal = False
            eff_cost, _can_pay = _effective_cost_and_payable(battle, own_team, own_active, sk, i)
            f[11] = 1.0 if is_legal else 0.0
            f[12] = _safe_clip(eff_cost / 10.0, 0.0, 3.0)
            f[13] = _safe_clip((float(own_active.energy) - eff_cost) / 10.0, -1.0, 2.0)

            if opp_active is not None and not opp_active.is_fainted and not own_active.is_fainted:
                raw_dmg, total_dmg = _estimate_skill_damage(
                    battle, own_active, opp_active, sk, i, own_team, opp_team
                )
            else:
                raw_dmg, total_dmg = 0, 0

            if is_legal and total_dmg > own_best_dmg:
                own_best_dmg = total_dmg

            f[14] = _safe_clip(raw_dmg / opp_cur_hp, 0.0, 2.0)
            f[15] = _safe_clip(total_dmg / opp_max_hp, 0.0, 2.0)
            f[16] = 1.0 if (is_legal and total_dmg >= opp_cur_hp and opp_active and not opp_active.is_fainted) else 0.0
            f[17] = 1.0 if (is_legal and 2 * total_dmg >= opp_cur_hp and opp_active and not opp_active.is_fainted) else 0.0
            f[18] = _element_mult_log2(battle, sk.element, opp_active)
            f[19] = 1.0 if (sk.element and sk.element in own_elems) else 0.0

            sk_prio = attack_priority(own_active, sk)
            sk_faster = (sk_prio > opp_best_prio) or (sk_prio == opp_best_prio and own_eff_spe >= opp_eff_spe)
            f[20] = 1.0 if sk_faster else 0.0
            f[21] = _safe_clip(float(sk_prio) / 4.0, -1.0, 1.0)
            f[22] = 1.0 if sk.counter == "攻击" else 0.0
            f[23] = 1.0 if sk.counter == "防御" else 0.0
            f[24] = 1.0 if _would_charge(battle, sk, own_active) else 0.0

    # ── 4. 对方 10 技能槽 + 对我方威胁后果 ──
    opp_skill_ids = np.zeros((10,), dtype=np.int32)
    opp_skill_elements = np.zeros((10, 2), dtype=np.int32)
    opp_skill_features = np.zeros((10, OPP_SKILL_FEAT_DIM), dtype=np.float32)
    opp_best_dmg = 0

    if opp_active is not None:
        own_cur_hp = max(1, int(own_active.current_hp)) if own_active else 1
        for i, sk in enumerate((opp_active.skills or ())[:10]):
            if sk is None:
                continue
            opp_skill_ids[i] = lookup_skill_id(sk.name)
            opp_skill_elements[i, 0] = _get_cat_id(sk.element, ELEMENT_ORDER)

            f = opp_skill_features[i]
            eff_cost, can_pay = _effective_cost_and_payable(battle, opp_team, opp_active, sk, i)
            f[0] = _safe_clip(float(sk.power) / 200.0, 0.0, 5.0)
            f[1] = _safe_clip(eff_cost / 10.0, 0.0, 3.0)
            f[2] = 1.0 if (can_pay and not sk.sealed and sk.cooldown <= 0) else 0.0
            f[3] = 1.0 if (sk.sealed or sk.cooldown > 0) else 0.0
            type_idx = _SKILL_TYPE_MAP.get(sk.skill_type, 0)
            if 0 <= type_idx < _SKILL_TYPE_NUM:
                f[4 + type_idx] = 1.0

            if own_active is not None and not own_active.is_fainted and not opp_active.is_fainted:
                _, total_dmg = _estimate_skill_damage(
                    battle, opp_active, own_active, sk, i, opp_team, own_team
                )
            else:
                total_dmg = 0

            if f[2] > 0.5 and total_dmg > opp_best_dmg:
                opp_best_dmg = total_dmg

            f[9] = _safe_clip(total_dmg / own_cur_hp, 0.0, 2.0)
            f[10] = 1.0 if (f[2] > 0.5 and total_dmg >= own_cur_hp and own_active and not own_active.is_fainted) else 0.0
            opp_prio = attack_priority(opp_active, sk)
            f[11] = _safe_clip(float(opp_prio - own_best_prio) / 4.0, -1.0, 1.0)
            if sk.counter == "攻击":
                f[12] = 1.0
            elif sk.counter == "防御":
                f[12] = -1.0
            elif sk.counter == "状态":
                f[12] = 0.5
            f[13] = _element_mult_log2(battle, sk.element, own_active)

    # ── 5. 己方 5 个板凳槽位换宠预计算后果 ──
    bench_conseq = np.zeros((5, BENCH_CONSEQ_DIM), dtype=np.float32)
    opp_cur_hp = max(1, int(opp_active.current_hp)) if opp_active else 1
    for b_slot, team_idx, sp in own_bench_sprites:
        if sp.is_fainted:
            continue
        row = bench_conseq[b_slot]
        if own_active is not None and own_active.is_fainted:
            can_switch = True
        else:
            try:
                can_switch = bool(battle.action_legality(own_team, Action(kind="switch", switch_index=team_idx)).ok)
            except Exception:
                can_switch = (own_active is None or own_active.locked_turns <= 0)
        sp_hp = max(1, int(sp.current_hp))
        in_dmg = switch_in_damage(battle, own_team, sp)
        dmg_to_opp = _best_attack_damage(
            battle, sp, opp_active, own_team, opp_team, check_legality=False
        )
        dmg_from_opp = _best_attack_damage(
            battle, opp_active, sp, opp_team, own_team, check_legality=True
        )
        b_first = moves_first(battle, sp, own_team, opp_active, opp_team) if opp_active else True

        row[0] = 1.0 if can_switch else 0.0
        row[1] = _safe_clip(in_dmg / sp_hp, 0.0, 2.0)
        row[2] = 1.0 if in_dmg >= sp_hp else 0.0
        row[3] = _safe_clip(dmg_to_opp / opp_cur_hp, 0.0, 2.0)
        row[4] = 1.0 if (opp_active and not opp_active.is_fainted and dmg_to_opp >= opp_cur_hp) else 0.0
        row[5] = _safe_clip(dmg_from_opp / sp_hp, 0.0, 2.0)
        row[6] = 1.0 if dmg_from_opp >= max(1, sp_hp - in_dmg) else 0.0
        row[7] = 1.0 if b_first else 0.0
        row[8] = _safe_clip(float(sp.current_hp) / max(float(sp.max_hp), 1.0), 0.0, 1.0)
        row[9] = _safe_clip(float(sp.energy) / max(float(sp.max_energy), 1.0), 0.0, 2.0)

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
            form_elements[k, 0] = _get_cat_id(elems[0], ELEMENT_ORDER)
            if len(elems) > 1:
                form_elements[k, 1] = _get_cat_id(elems[1], ELEMENT_ORDER)

    # ── 7. 全局特征 (基础 15 维 + 战术后果 16 维 = 31 维) ──
    global_features = np.zeros((GLOBAL_FEAT_DIM,), dtype=np.float32)
    global_elements = np.zeros((1,), dtype=np.int32)
    g = battle.globals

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
    global_features[11] = 1.0 if item_opp is not None else 0.0
    global_features[12] = float(item_opp.uses) / max(float(item_opp.max_uses), 1.0) if item_opp else 0.0
    global_features[13] = 1.0 if (item_opp and item_opp.is_exhausted) else 0.0

    dev_own = getattr(own, "devotion", {}) or {}
    max_dev = max((dev_own.get(dn, 0) for dn in DEVOTION_ORDER), default=0)
    global_features[14] = _safe_clip(float(max_dev) / 5.0, 0.0, 2.0)

    # 战术后果 16 维 (indices 15..30)
    own_cur_hp = max(1, int(own_active.current_hp)) if own_active else 1
    own_tick = predict_turn_end_damage(battle, own_active, own_team) if (own_active and not own_active.is_fainted) else 0
    opp_tick = predict_turn_end_damage(battle, opp_active, opp_team) if (opp_active and not opp_active.is_fainted) else 0
    own_first = moves_first(battle, own_active, own_team, opp_active, opp_team) if (own_active and opp_active) else False

    own_alive = sum(1 for s in (own.team or ()) if not s.is_fainted)
    opp_alive = sum(1 for s in (opp.team or ()) if not s.is_fainted)
    own_hp_sum = sum(max(0, int(s.current_hp)) for s in (own.team or ()))
    own_max_sum = max(1, sum(max(1, int(s.max_hp)) for s in (own.team or ())))
    opp_hp_sum = sum(max(0, int(s.current_hp)) for s in (opp.team or ()))
    opp_max_sum = max(1, sum(max(1, int(s.max_hp)) for s in (opp.team or ())))

    global_features[15] = 1.0 if own_first else 0.0
    global_features[16] = _safe_clip(float(own_eff_spe - opp_eff_spe) / 200.0, -2.0, 2.0)
    global_features[17] = _safe_clip(own_best_dmg / opp_cur_hp, 0.0, 2.0)
    global_features[18] = _safe_clip(opp_best_dmg / own_cur_hp, 0.0, 2.0)
    global_features[19] = _safe_clip(own_tick / own_cur_hp, 0.0, 2.0)
    global_features[20] = _safe_clip(opp_tick / opp_cur_hp, 0.0, 2.0)
    global_features[21] = 1.0 if (own_active and not own_active.is_fainted and own_tick >= own_cur_hp) else 0.0
    global_features[22] = 1.0 if (opp_active and not opp_active.is_fainted and opp_tick >= opp_cur_hp) else 0.0
    global_features[23] = 1.0 if opponent_likely_switch(battle, own_team, opp, own_best_dmg) else 0.0
    global_features[24] = 1.0 if (own_active and gather_is_noop(own_active)) else 0.0
    global_features[25] = 1.0 if (own_active is None or own_active.is_fainted) else 0.0
    global_features[26] = float(own_alive) / 6.0
    global_features[27] = float(opp_alive) / 6.0
    global_features[28] = _safe_clip((own_hp_sum / own_max_sum) - (opp_hp_sum / opp_max_sum), -1.0, 1.0)
    global_features[29] = _safe_clip((float(own.lives) - float(opp.lives)) / 4.0, -1.5, 1.5)
    global_features[30] = (
        _safe_clip(float(own_active.energy) / max(float(own_active.max_energy), 1.0), 0.0, 2.0)
        if own_active else 0.0
    )

    global_elements[0] = _get_cat_id(g.weather or "none", WEATHER_ORDER)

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
