"""backend/ai/models/spire/spire_catalog.py — 静态图鉴与 JSON IR 机制特征表构造器

借鉴 SpireNet（YuuLuo/spirenet）的静态图鉴 / 机制编码器思路：
将 `data/skills/*.json`、`data/traits/*.json`、`data/sprites/*.json` 中每个实体的
静态结构化属性与 JSON IR 操作码/触发器/效果语义编译为确定性 float32 特征矩阵，
按 `spire_encoder.py` 的 1-based 词表索引对齐（0 号行恒全零，对应 PAD/UNK 与信息迷雾遮蔽）。

纯 Python + NumPy 实现，严禁导入 torch，以保证常驻 VecEnv worker 零 torch 内存开销。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from backend.ai.models.az.encoder import _ELEMENT_TO_ID, _SKILL_TYPE_MAP, _SKILL_TYPE_NUM
from backend.ai.models.spire.spire_encoder import _build_entity_vocabs
from backend.common.sprite_db import _display_key, _normalize_form_appearance

_DATA_DIR = Path(__file__).resolve().parents[4] / "data"

# ═══════════════════════════════════════════════════════════════════
# 1. 固定语义词典（顺序确定，写入模型 buffer 后跨版本自包含）
# ═══════════════════════════════════════════════════════════════════

_NUM_ELEMENTS = 18  # _ELEMENT_TO_ID 值域 1..18

_COUNTER_TO_IDX: dict[str, int] = {
    "": 0,
    "无": 0,
    "攻击": 1,
    "防御": 2,
    "状态": 3,
}

# 技能 IR 操作码主集合（28 维），罕见别名映射到对应语义桶
_SKILL_OPS: tuple[str, ...] = (
    "stat_stage",
    "power_mod",
    "mult_mod",
    "abnormal",
    "energize",
    "mark",
    "observer",
    "heal",
    "dispel",
    "escape",
    "flag_set",
    "devotion",
    "interrupt",
    "weather",
    "double",
    "return",
    "exchange",
    "steal",
    "charge",
    "lock",
    "hit",
    "defer",
    "replay",
    "burst_grant",
    "tick",
    "redirect",
    "inherit",
    "borrow",
)
_SKILL_OP_IDX: dict[str, int] = {op: i for i, op in enumerate(_SKILL_OPS)}
_SKILL_OP_ALIAS: dict[str, str] = {
    "stat_random": "stat_stage",
    "stat_convert": "stat_stage",
    "starfall_trigger": "mark",
    "replace_skill": "flag_set",
    "skill_rotate": "flag_set",
    "reset": "dispel",
    "counter": "observer",
    "count": "observer",
    "schedule": "defer",
    "mod": "mult_mod",
}

# 特性 Observer 触发钩子（12 维）
_TRAIT_LISTEN_GROUPS: tuple[tuple[str, ...], ...] = (
    ("post_entry",),
    ("post_skill",),
    ("pre_calc", "pre_modifier", "pre_resolve"),
    ("turn_end",),
    ("turn_start",),
    ("post_damage",),
    ("post_counter",),
    ("post_leave",),
    ("post_enemy_leave",),
    ("post_abnormal_apply", "post_abnormal_tick"),
    ("post_positive_change", "post_energy_change"),
    ("pre_defend", "post_charge", "post_ko"),
)
_TRAIT_LISTEN_TO_IDX: dict[str, int] = {
    hook: idx for idx, group in enumerate(_TRAIT_LISTEN_GROUPS) for hook in group
}

# 特性 IR 操作码主集合（24 维）
_TRAIT_OPS: tuple[str, ...] = (
    "observer",
    "mult_mod",
    "stat_stage",
    "power_mod",
    "energize",
    "flag_set",
    "abnormal",
    "heal",
    "mark",
    "aura",
    "lives",
    "steal",
    "escape",
    "devotion",
    "transform",
    "team_counter",
    "inherit",
    "morph",
    "burst_grant",
    "replay_branch",
    "defer",
    "dispel",
    "revive",
    "element_convert",
)
_TRAIT_OP_IDX: dict[str, int] = {op: i for i, op in enumerate(_TRAIT_OPS)}
_TRAIT_OP_ALIAS: dict[str, str] = {
    "counter": "team_counter",
    "grant_choice": "flag_set",
    "effect_delta": "mult_mod",
    "gain_skills": "flag_set",
    "return": "escape",
    "exchange": "steal",
    "hit": "power_mod",
    "tick": "abnormal",
}

_SELF_TARGETS = frozenset({
    "sprite_self", "self", "own", "skill_off_0", "skill_at_1", "skill_at_2", "skill_at_3", "skill_at_4",
})
_OPP_TARGETS = frozenset({
    "sprite_opp", "opp", "target", "skill_opp_current",
})
_OWN_TEAM_TARGETS = frozenset({
    "team_own", "own_team", "team_own_benched", "sprite_bench", "ally_new", "team_both",
})
_OPP_TEAM_TARGETS = frozenset({
    "team_opp", "opp_team", "team_opp_all", "enemy_new", "team_both",
})
_BENCH_INHERIT_TARGETS = frozenset({
    "sprite_bench", "ally_new", "enemy_new", "entering", "team_own_benched",
})

_CORE_ABNORMALS: tuple[str, ...] = ("灼烧", "冻结", "中毒", "萌化", "眩晕")
_CORE_ABNORMAL_IDX: dict[str, int] = {nm: i for i, nm in enumerate(_CORE_ABNORMALS)}

_TRAIT_CORE_ABNORMALS: tuple[str, ...] = ("中毒", "冻结", "灼烧", "萌化")
_TRAIT_ABNORMAL_IDX: dict[str, int] = {nm: i for i, nm in enumerate(_TRAIT_CORE_ABNORMALS)}

# 维度常量
# 技能：elem(18) + stype(5) + counter(4) + num_attrs(6) + flags(7)
#     + ops(28) + semantics(20) + abn_marks(8) = 96
SKILL_CATALOG_DIM = _NUM_ELEMENTS + _SKILL_TYPE_NUM + 4 + 6 + 7 + len(_SKILL_OPS) + 20 + 8
# 特性：listens(12) + ops(24) + semantics(18) + abn_marks(6) + complexity(2) = 62
TRAIT_CATALOG_DIM = len(_TRAIT_LISTEN_GROUPS) + len(_TRAIT_OPS) + 18 + 6 + 2
# 物种：base_stats_and_skew(8) + elem(18) + meta(4) = 30
SPECIES_CATALOG_DIM = 8 + _NUM_ELEMENTS + 4


# ═══════════════════════════════════════════════════════════════════
# 2. 轻量只读 JSON IR 递归扫描辅助
# ═══════════════════════════════════════════════════════════════════

def _as_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)) and math.isfinite(float(val)):
        return float(val)
    if isinstance(val, dict):
        inner = val.get("value")
        if isinstance(inner, (int, float)) and not isinstance(inner, bool) and math.isfinite(float(inner)):
            return float(inner)
    return None


def _clip(v: float, lo: float, hi: float) -> float:
    if not math.isfinite(v):
        return hi if v > 0 else lo
    return lo if v < lo else (hi if v > hi else v)


def _walk_dicts(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_dicts(item)


def _extract_cond_names(obj: Any) -> set[str]:
    names: set[str] = set()
    for d in _walk_dicts(obj):
        c = d.get("cond")
        if isinstance(c, str) and c:
            names.add(c)
        elif isinstance(c, dict):
            sub = c.get("cond")
            if isinstance(sub, str) and sub:
                names.add(sub)
            for k in ("and", "or", "not", "compare", "have", "element", "weather_is"):
                if k in c:
                    names.add(k)
    return names


# ═══════════════════════════════════════════════════════════════════
# 3. 单实体特征编码（Skill / Trait / Species）
# ═══════════════════════════════════════════════════════════════════

def encode_skill_catalog_entry(raw: dict[str, Any]) -> np.ndarray:
    """将单个技能 JSON 编译为 `SKILL_CATALOG_DIM` 维静态属性 + IR 语义向量。"""
    vec = np.zeros((SKILL_CATALOG_DIM,), dtype=np.float32)
    off = 0

    # A. 结构化属性：元素(18) + 类型(5) + 应对(4) + 数值(6) = 33
    el_id = _ELEMENT_TO_ID.get(str(raw.get("element", "") or ""), 0)
    if 1 <= el_id <= _NUM_ELEMENTS:
        vec[off + el_id - 1] = 1.0
    off += _NUM_ELEMENTS

    st_idx = _SKILL_TYPE_MAP.get(str(raw.get("skill_type", "") or ""), -1)
    if 0 <= st_idx < _SKILL_TYPE_NUM:
        vec[off + st_idx] = 1.0
    off += _SKILL_TYPE_NUM

    cnt_idx = _COUNTER_TO_IDX.get(str(raw.get("counter", "") or ""), 0)
    vec[off + cnt_idx] = 1.0
    off += 4

    power = float(raw.get("power", 0) or 0)
    cost = float(raw.get("energy_cost", 0) or 0)
    prio = float(raw.get("priority", 0) or 0)
    tag_val = raw.get("tag", "")
    is_swift = (tag_val == "迅捷") or (isinstance(tag_val, list) and "迅捷" in tag_val)
    if is_swift and prio == 0.0:
        prio = 1.0
    combo = float(raw.get("combo", 1) or 1)
    trans = float(raw.get("transmission", 0) or 0)
    effects = raw.get("effects") or []

    # 扫描 IR 补充 priority 修正
    ir_prio = 0.0
    for node in _walk_dicts(effects):
        if node.get("attr") == "priority":
            nv = _as_float(node.get("delta"))
            if nv is None:
                nv = _as_float(node.get("value"))
            if nv is not None and abs(nv) > abs(ir_prio):
                ir_prio = nv
    eff_prio = prio if prio != 0.0 else ir_prio

    vec[off + 0] = _clip(power / 100.0, 0.0, 3.0)
    vec[off + 1] = _clip(cost / 5.0, 0.0, 3.0)
    vec[off + 2] = _clip(eff_prio / 4.0, -2.0, 2.0)
    vec[off + 3] = _clip((combo - 1.0) / 4.0, 0.0, 3.0)
    vec[off + 4] = _clip(trans / 3.0, -1.0, 2.0)
    vec[off + 5] = _clip(len(effects) / 6.0, 0.0, 2.0)
    off += 6

    # B. 顶层机制标志 (7)
    vec[off + 0] = 1.0 if raw.get("choices") else 0.0
    vec[off + 1] = 1.0 if raw.get("qiaobian") else 0.0
    vec[off + 2] = 1.0 if (is_swift or eff_prio > 0.0) else 0.0
    vec[off + 3] = 1.0 if raw.get("morph") else 0.0
    vec[off + 4] = 1.0 if raw.get("passive") else 0.0
    vec[off + 5] = 1.0 if raw.get("use_devotion") else 0.0
    vec[off + 6] = 1.0 if raw.get("usable_while_charging") else 0.0
    off += 7

    # C. JSON IR 操作码集合 (28)
    op_off = off
    off += len(_SKILL_OPS)

    # D. 方向/极性/条件语义 (20)
    sem_off = off
    off += 20

    # E. 异常与印记家族 (8)
    abn_off = off

    # 遍历 effects + choices 全部 IR 节点
    ir_roots: list[Any] = [effects]
    if raw.get("choices"):
        ir_roots.append(raw["choices"])
    if raw.get("qiaobian"):
        ir_roots.append(raw["qiaobian"])

    for node in _walk_dicts(ir_roots):
        op = node.get("op")
        if isinstance(op, str) and op:
            canon = _SKILL_OP_ALIAS.get(op, op)
            oidx = _SKILL_OP_IDX.get(canon)
            if oidx is not None:
                vec[op_off + oidx] = 1.0

        tgt = str(node.get("target", "") or "")
        is_self = tgt in _SELF_TARGETS
        is_opp = tgt in _OPP_TARGETS
        is_own_team = tgt in _OWN_TEAM_TARGETS
        is_opp_team = tgt in _OPP_TEAM_TARGETS
        if is_self:
            vec[sem_off + 0] = 1.0
        if is_opp:
            vec[sem_off + 1] = 1.0
        if is_own_team:
            vec[sem_off + 2] = 1.0
        if is_opp_team:
            vec[sem_off + 3] = 1.0

        # 能力阶数极性（区分己方强化 vs 敌方削弱）
        if op == "stat_stage":
            stat = str(node.get("stat", "") or "")
            steps = _as_float(node.get("steps"))
            if steps is None:
                steps = _as_float(node.get("value"))
            mag = math.log1p(abs(steps)) / 2.5 if steps is not None else 0.5
            positive = (steps is None) or (steps > 0)
            if (is_self or is_own_team) and positive:
                if stat in ("atk", "sp_atk"):
                    vec[sem_off + 4] = max(vec[sem_off + 4], mag)
                elif stat in ("def", "sp_def"):
                    vec[sem_off + 5] = max(vec[sem_off + 5], mag)
                elif stat == "speed":
                    vec[sem_off + 6] = max(vec[sem_off + 6], mag)
            elif (is_opp or is_opp_team) and not positive:
                if stat in ("atk", "sp_atk"):
                    vec[sem_off + 7] = max(vec[sem_off + 7], mag)
                elif stat in ("def", "sp_def"):
                    vec[sem_off + 8] = max(vec[sem_off + 8], mag)
                elif stat == "speed":
                    vec[sem_off + 9] = max(vec[sem_off + 9], mag)

        # 能量 / 能耗 / 减伤 / 吸血语义
        if op == "energize":
            delta = _as_float(node.get("delta"))
            if delta is None:
                delta = _as_float(node.get("value"))
            if (is_self or is_own_team) and (delta is None or delta > 0):
                vec[sem_off + 10] = max(vec[sem_off + 10], _clip((delta or 2.0) / 5.0, 0.2, 2.0))
            elif (is_opp or is_opp_team) and (delta is None or delta < 0):
                vec[sem_off + 11] = max(vec[sem_off + 11], _clip(abs(delta or 2.0) / 5.0, 0.2, 2.0))
        elif op == "power_mod" and node.get("attr") == "energy_cost":
            delta = _as_float(node.get("delta"))
            if (is_self or is_own_team) and (delta is not None and delta < 0):
                vec[sem_off + 12] = max(vec[sem_off + 12], _clip(abs(delta) / 4.0, 0.2, 2.0))
            elif (is_opp or is_opp_team) and (delta is not None and delta > 0):
                vec[sem_off + 13] = max(vec[sem_off + 13], _clip(delta / 4.0, 0.2, 2.0))
        elif op == "mult_mod":
            attr = str(node.get("attr", "") or "")
            if attr == "damage_reduction":
                vec[sem_off + 14] = 1.0
            elif attr == "life_drain":
                vec[sem_off + 15] = 1.0

        # 异常与印记
        if op == "abnormal":
            nm = str(node.get("name", "") or "")
            aidx = _CORE_ABNORMAL_IDX.get(nm)
            if aidx is not None:
                vec[abn_off + aidx] = 1.0
            else:
                vec[abn_off + 5] = 1.0
        elif op in ("mark", "starfall_trigger"):
            nm = str(node.get("name", "") or "")
            if nm == "星陨印记" or op == "starfall_trigger":
                vec[abn_off + 6] = 1.0
            else:
                vec[abn_off + 7] = 1.0

    conds = _extract_cond_names(ir_roots)
    if "counter_succeeded" in conds or "prev_counter_succeeded" in conds:
        vec[sem_off + 16] = 1.0
    if "opp_switched" in conds or "self_switched" in conds:
        vec[sem_off + 17] = 1.0
    if conds & {"first_action", "first_action_battle", "burst", "is_first", "sprite_entered"}:
        vec[sem_off + 18] = 1.0
    if conds & {"compare", "hp_below", "have", "have_skill_of", "charged", "weather_is", "on_ko", "on_damage_taken"}:
        vec[sem_off + 19] = 1.0

    return vec


def encode_trait_catalog_entry(raw: dict[str, Any]) -> np.ndarray:
    """将单个特性 JSON 编译为 `TRAIT_CATALOG_DIM` 维 IR 机制语义向量。"""
    vec = np.zeros((TRAIT_CATALOG_DIM,), dtype=np.float32)
    listen_off = 0
    op_off = len(_TRAIT_LISTEN_GROUPS)
    sem_off = op_off + len(_TRAIT_OPS)
    abn_off = sem_off + 18
    cmp_off = abn_off + 6

    effects = raw.get("effects") or []
    n_observers = 0
    has_skill_where = False

    if raw.get("passive"):
        vec[listen_off + len(_TRAIT_LISTEN_GROUPS) - 1] = 1.0

    for node in _walk_dicts(effects):
        listen = node.get("listen")
        if isinstance(listen, str):
            lidx = _TRAIT_LISTEN_TO_IDX.get(listen)
            if lidx is not None:
                vec[listen_off + lidx] = 1.0
        elif isinstance(listen, list):
            for item in listen:
                if isinstance(item, str):
                    lidx = _TRAIT_LISTEN_TO_IDX.get(item)
                    if lidx is not None:
                        vec[listen_off + lidx] = 1.0

        op = node.get("op")
        if isinstance(op, str) and op:
            if op == "observer":
                n_observers += 1
            if op == "aura":
                vec[listen_off + len(_TRAIT_LISTEN_GROUPS) - 1] = 1.0
            canon = _TRAIT_OP_ALIAS.get(op, op)
            oidx = _TRAIT_OP_IDX.get(canon)
            if oidx is not None:
                vec[op_off + oidx] = 1.0

        if "skill_where" in node or "skill_filter" in node:
            has_skill_where = True

        tgt = str(node.get("target", "") or "")
        if tgt in _SELF_TARGETS:
            vec[sem_off + 0] = 1.0
        if tgt in _OPP_TARGETS:
            vec[sem_off + 1] = 1.0
        if tgt in _OWN_TEAM_TARGETS:
            vec[sem_off + 2] = 1.0
        if tgt in _OPP_TEAM_TARGETS:
            vec[sem_off + 3] = 1.0
        if tgt in _BENCH_INHERIT_TARGETS:
            vec[sem_off + 4] = 1.0

        attr = str(node.get("attr", "") or "")
        stat = str(node.get("stat", "") or "")
        if attr in ("power_mult", "damage_mult", "power"):
            vec[sem_off + 5] = 1.0
        if attr in ("energy_cost", "energy_cost_delta_mult", "max_energy") or op == "energize":
            vec[sem_off + 6] = 1.0
        if attr == "damage_reduction":
            vec[sem_off + 7] = 1.0
        if attr == "life_drain":
            vec[sem_off + 8] = 1.0
        if attr in ("combo", "combo_mult", "combo_set"):
            vec[sem_off + 9] = 1.0
        if stat in ("atk", "sp_atk") or attr in ("atk", "sp_atk"):
            vec[sem_off + 10] = 1.0
        if stat in ("def", "sp_def") or attr in ("def", "sp_def"):
            vec[sem_off + 11] = 1.0
        if stat == "speed" or attr in ("speed", "speed_flat", "priority"):
            vec[sem_off + 12] = 1.0

        if op == "abnormal":
            nm = str(node.get("name", "") or "")
            aidx = _TRAIT_ABNORMAL_IDX.get(nm)
            if aidx is not None:
                vec[abn_off + aidx] = 1.0
            else:
                vec[abn_off + 5] = 1.0
        elif op == "mark":
            nm = str(node.get("name", "") or "")
            if nm == "星陨印记":
                vec[abn_off + 4] = 1.0
            else:
                vec[abn_off + 5] = 1.0

    conds = _extract_cond_names(effects)
    if "sprite_entered" in conds:
        vec[sem_off + 13] = 1.0
    if "skill_use" in conds or "have_skill_of" in conds:
        vec[sem_off + 14] = 1.0
    if conds & {"compare", "hp_below", "energy_le", "energy_eq", "have"}:
        vec[sem_off + 15] = 1.0
    if conds & {"element", "weather_is", "team_has_element"}:
        vec[sem_off + 16] = 1.0
    if conds & {"counter_succeeded", "on_ko", "on_self_ko", "on_damage_taken"}:
        vec[sem_off + 17] = 1.0
    if "always" in conds:
        vec[listen_off + len(_TRAIT_LISTEN_GROUPS) - 1] = 1.0

    vec[cmp_off + 0] = _clip(n_observers / 4.0, 0.0, 2.0)
    vec[cmp_off + 1] = 1.0 if has_skill_where else 0.0
    return vec


def encode_species_catalog_entry(raw: dict[str, Any]) -> np.ndarray:
    """将单个物种 JSON 编译为 `SPECIES_CATALOG_DIM` 维静态种族值与属性画像。"""
    vec = np.zeros((SPECIES_CATALOG_DIM,), dtype=np.float32)
    hp = float(raw.get("hp", 0) or 0)
    atk = float(raw.get("atk", 0) or 0)
    spa = float(raw.get("sp_atk", 0) or 0)
    dfn = float(raw.get("def", 0) or 0)
    spd = float(raw.get("sp_def", 0) or 0)
    spe = float(raw.get("speed", 0) or 0)
    bst = hp + atk + spa + dfn + spd + spe

    vec[0] = _clip(hp / 150.0, 0.0, 3.0)
    vec[1] = _clip(atk / 150.0, 0.0, 3.0)
    vec[2] = _clip(spa / 150.0, 0.0, 3.0)
    vec[3] = _clip(dfn / 150.0, 0.0, 3.0)
    vec[4] = _clip(spd / 150.0, 0.0, 3.0)
    vec[5] = _clip(spe / 150.0, 0.0, 3.0)
    vec[6] = _clip(bst / 700.0, 0.0, 3.0)
    vec[7] = _clip((atk - spa) / 100.0, -2.0, 2.0)

    raw_attrs = raw.get("attributes") or ()
    attrs = [e.strip() for e in raw_attrs.split(",")] if isinstance(raw_attrs, str) else list(raw_attrs)
    for el in attrs:
        el_id = _ELEMENT_TO_ID.get(str(el).strip(), 0)
        if 1 <= el_id <= _NUM_ELEMENTS:
            vec[8 + el_id - 1] = 1.0

    meta_off = 8 + _NUM_ELEMENTS
    vec[meta_off + 0] = 1.0 if raw.get("form") else 0.0
    vec[meta_off + 1] = 1.0 if raw.get("pre_species") else 0.0
    vec[meta_off + 2] = 1.0 if raw.get("ability") else 0.0
    n_skills = len(raw.get("skills") or ())
    vec[meta_off + 3] = _clip(math.log1p(n_skills) / 4.0, 0.0, 2.0)
    return vec


# ═══════════════════════════════════════════════════════════════════
# 4. 词表对齐静态特征矩阵构建与惰性缓存
# ═══════════════════════════════════════════════════════════════════

_CATALOG_TABLES_CACHE: dict[str, np.ndarray] | None = None


def build_static_catalog_tables(
    *,
    species_vocab_size: int | None = None,
    skill_vocab_size: int | None = None,
    trait_vocab_size: int | None = None,
) -> dict[str, np.ndarray]:
    """返回词表对齐的静态图鉴/IR 特征矩阵（0 号行全零，行 i 对应词表 ID i）。"""
    global _CATALOG_TABLES_CACHE
    if _CATALOG_TABLES_CACHE is None:
        vocabs = _build_entity_vocabs()
        n_sp = len(vocabs["species"]) + 1
        n_sk = len(vocabs["skill"]) + 1
        n_tr = len(vocabs["trait"]) + 1

        skill_tbl = np.zeros((n_sk, SKILL_CATALOG_DIM), dtype=np.float32)
        skills_dir = _DATA_DIR / "skills"
        if skills_dir.exists():
            for path in sorted(skills_dir.glob("*.json")):
                if path.name.startswith("_"):
                    continue
                idx = vocabs["skill"].get(path.stem, 0)
                if not idx:
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                skill_tbl[idx] = encode_skill_catalog_entry(raw)

        trait_tbl = np.zeros((n_tr, TRAIT_CATALOG_DIM), dtype=np.float32)
        traits_dir = _DATA_DIR / "traits"
        if traits_dir.exists():
            for path in sorted(traits_dir.glob("*.json")):
                if path.name.startswith("_"):
                    continue
                idx = vocabs["trait"].get(path.stem, 0)
                if not idx:
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                trait_tbl[idx] = encode_trait_catalog_entry(raw)

        species_tbl = np.zeros((n_sp, SPECIES_CATALOG_DIM), dtype=np.float32)
        sprites_dir = _DATA_DIR / "sprites"
        filled_bare: set[int] = set()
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
                form, app = _normalize_form_appearance(raw)
                dkey = _display_key(name, form, app)
                feat = encode_species_catalog_entry(raw)
                idx = vocabs["species"].get(dkey, 0)
                if idx:
                    species_tbl[idx] = feat
                bare_idx = vocabs["species"].get(name, 0)
                if bare_idx and (bare_idx not in filled_bare or (not form and not app)):
                    species_tbl[bare_idx] = feat
                    filled_bare.add(bare_idx)

        _CATALOG_TABLES_CACHE = {
            "species": species_tbl,
            "skill": skill_tbl,
            "trait": trait_tbl,
        }

    def _fit(tbl: np.ndarray, target_rows: int | None) -> np.ndarray:
        if target_rows is None or target_rows == tbl.shape[0]:
            return tbl.copy()
        out = np.zeros((int(target_rows), tbl.shape[1]), dtype=np.float32)
        rows = min(int(target_rows), tbl.shape[0])
        out[:rows] = tbl[:rows]
        return out

    return {
        "species": _fit(_CATALOG_TABLES_CACHE["species"], species_vocab_size),
        "skill": _fit(_CATALOG_TABLES_CACHE["skill"], skill_vocab_size),
        "trait": _fit(_CATALOG_TABLES_CACHE["trait"], trait_vocab_size),
    }


__all__ = [
    "SKILL_CATALOG_DIM",
    "SPECIES_CATALOG_DIM",
    "TRAIT_CATALOG_DIM",
    "build_static_catalog_tables",
    "encode_skill_catalog_entry",
    "encode_species_catalog_entry",
    "encode_trait_catalog_entry",
]
