"""backend/ai/datasets/pruning_table.py — 局外构筑剪枝表的加载、动作查询与合法性校验。

对应数据文件：`backend/engine/ai/data/build_pruning_table.json`
（由 `native/tools/build_pruning_table.py` 基于 SPRITE_RANDOM_POOL +
training_reference.json + meta_teams(split="train") 生成，严格不读取 holdout 队）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_PRUNING_TABLE_PATH = Path("backend/engine/ai/data/build_pruning_table.json")

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def pruning_table_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env = os.environ.get("ROCO_PRUNING_TABLE")
    return Path(env) if env else DEFAULT_PRUNING_TABLE_PATH


def load_pruning_table(path: str | Path | None = None) -> dict[str, Any]:
    """加载局外构筑剪枝表（带 mtime 缓存）。"""
    p = pruning_table_path(path)
    if not p.exists():
        raise FileNotFoundError(f"Pruning table not found: {p}")
    key = str(p)
    mtime = p.stat().st_mtime
    cached = _CACHE.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    data = json.loads(p.read_text(encoding="utf-8"))
    _CACHE[key] = (mtime, data)
    return data


def pruned_skills_with_bloodline(
    table: dict[str, Any],
    sprite_name: str,
    bloodline: str = "",
) -> list[str]:
    """返回该精灵剪枝后的可选技能列表（若选定血脉则自动并入对应血脉技能）。"""
    from backend.ai.datasets.meta_teams import _bloodline_skill_names

    entry = table["sprites"][sprite_name]
    skills = list(entry["skills"])
    if bloodline:
        for bsk in sorted(_bloodline_skill_names(sprite_name, bloodline)):
            if bsk not in skills:
                skills.append(bsk)
    return skills


def validate_pruning_table(
    table: dict[str, Any],
    sprite_skills: dict[str, list[str]] | None = None,
) -> list[str]:
    """全面校验剪枝表合法性，返回问题列表（空列表 = 100% 合法）。"""
    from backend.ai.datasets.build_from_reference import legal_bloodlines
    from backend.ai.datasets.meta_teams import resolve_entry_name
    from backend.ai.datasets.sprite_random_pool import SPRITE_RANDOM_POOL
    from backend.common.constants import BLOODLINES, STAT_KEYS
    from backend.common.nature import NATURE_TABLE
    from backend.sim.factory import SimFactory

    pool = sprite_skills if sprite_skills is not None else SPRITE_RANDOM_POOL
    factory = SimFactory()
    db = factory.sprite_db

    problems: list[str] = []
    iv_triples: list[list[str]] = table.get("global_iv_triples") or []
    if len(iv_triples) != 20:
        problems.append(f"global_iv_triples 长度 {len(iv_triples)} != 20")
    valid_stats = set(STAT_KEYS)
    for idx, tri in enumerate(iv_triples):
        if len(tri) != 3 or len(set(tri)) != 3 or not set(tri).issubset(valid_stats):
            problems.append(f"global_iv_triples[{idx}] 非法: {tri}")

    sprites: dict[str, dict[str, Any]] = table.get("sprites") or {}
    if set(sprites.keys()) != set(pool.keys()):
        missing = sorted(set(pool.keys()) - set(sprites.keys()))
        extra = sorted(set(sprites.keys()) - set(pool.keys()))
        if missing:
            problems.append(f"缺少池内精灵 {len(missing)} 只: {missing[:5]}")
        if extra:
            problems.append(f"多出非池内精灵 {len(extra)} 只: {extra[:5]}")

    for name, entry in sprites.items():
        if name not in pool:
            continue
        _, eng, _ = resolve_entry_name(name)
        sp = db.get(eng)
        if sp is None:
            problems.append(f"[{name}] SpriteDB 中找不到 {eng}")
            continue

        # 1. 技能均在 SPRITE_RANDOM_POOL 内，且数量 >= 4
        allowed_pool = set(pool[name])
        skills = entry.get("skills") or []
        if len(skills) < 4:
            problems.append(f"[{name}] 剪枝后技能不足 4 个: {len(skills)}")
        if len(skills) != len(set(skills)):
            problems.append(f"[{name}] 剪枝后技能有重复")
        bad_sk = [sk for sk in skills if sk not in allowed_pool]
        if bad_sk:
            problems.append(f"[{name}] 含非池内技能: {bad_sk[:5]}")

        # 2. 血脉合法且首领化标记一致
        l_bls = legal_bloodlines(sp, db)
        can_boss = "首领" in l_bls
        if bool(entry.get("can_boss")) != can_boss:
            problems.append(f"[{name}] can_boss={entry.get('can_boss')} 与引擎 {can_boss} 不一致")
        bls = entry.get("bloodlines") or []
        if not bls:
            problems.append(f"[{name}] 血脉列表为空")
        if can_boss and "首领" not in bls:
            problems.append(f"[{name}] 可首领化但血脉列表未包含首领")
        for bl in bls:
            if bl not in BLOODLINES or bl not in l_bls:
                problems.append(f"[{name}] 血脉非法: {bl}")

        # 3. 个体三项与性格一致性（加项 ∈ iv，减项 ∉ iv）
        iv_ids = entry.get("iv_triple_ids") or []
        if not iv_ids:
            problems.append(f"[{name}] iv_triple_ids 为空")
        nat_by_iv = entry.get("natures_by_iv") or {}
        for iv_id in iv_ids:
            if not (0 <= iv_id < len(iv_triples)):
                problems.append(f"[{name}] iv_id 越界: {iv_id}")
                continue
            tri_set = set(iv_triples[iv_id])
            nats = nat_by_iv.get(str(iv_id)) or []
            if not nats:
                problems.append(f"[{name}] iv_id={iv_id} 下无合法性格")
            for nat in nats:
                if nat not in NATURE_TABLE:
                    problems.append(f"[{name}] 性格无效: {nat}")
                    continue
                plus_s, minus_s = NATURE_TABLE[nat]
                if plus_s not in tri_set or minus_s in tri_set:
                    problems.append(
                        f"[{name}] iv={sorted(tri_set)} 与性格 {nat}(+{plus_s}/-{minus_s}) 冲突"
                    )
    return problems
