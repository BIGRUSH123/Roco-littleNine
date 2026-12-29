"""预构建的精灵随机池 —— 最终形态 + 全部外观，**不含首领形态**。

首次运行扫描 data/sprites/ 目录，将过滤后的池保存为
backend/engine/ai/data/sprite_random_pool.json 文件。后续运行时直接加载 JSON 文件，
避免重复扫描所有精灵文件。

池条目 = （名字, 外观）：每个外观是独立条目（面板/技能可不同）。
过滤规则（form 只作阶段标记，外观在 appearance 字段）：
  1. **首领形态不入选**（form 含『首领』）：首领形态只能由基础形态 +
     首领血脉 + 「进化之力」变身得到，不能直接上场（2026-09-20 定稿；
     此前两者都进池，等于绕过了道具与血脉约束）；
  2. 前形态不入选：若某编号 N 是其他非首领条目的 pre_species，
     说明存在更高形态，则编号 N 的基础阶段剔除；
  3. 同编号第二形态（pre_species == 自身编号，非首领）保留。
"""

from __future__ import annotations

import json
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_DATA_DIR = _PROJECT_ROOT / "backend" / "engine" / "ai" / "data"
_POOL_FILE = _DATA_DIR / "sprite_random_pool.json"

from backend.common.skill_trait_ids import SKILL_ID_TO_NAME

SPRITE_RANDOM_POOL: dict[str, list[str]] = {}
"""精灵名 → 可用技能名列表（仅保留最高形态，排除首领形态）"""


def _build_pool() -> dict[str, list[str]]:
    sprites_dir = _PROJECT_ROOT / "data" / "sprites"
    skills_dir = _PROJECT_ROOT / "data" / "skills"
    on_disk: set[str] = set()
    disk_id_to_name: dict[int, str] = {}
    for sp in skills_dir.glob("*.json"):
        if sp.stem.startswith("_"):
            continue
        on_disk.add(sp.stem)
        try:
            sdata = json.loads(sp.read_text(encoding="utf-8"))
            sid_val = sdata.get("id")
            if isinstance(sid_val, int):
                disk_id_to_name[sid_val] = sp.stem
        except (json.JSONDecodeError, OSError):
            continue

    raw: list[dict] = []
    for path in sprites_dir.glob("*.json"):
        if path.stem.startswith("_"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, KeyError):
            continue
        name = data.get("name", path.stem.split("_", 1)[-1])
        form = str(data.get("form", "") or "").strip()
        appearance = str(data.get("appearance", "") or "").strip()
        if not appearance and form and "首领" not in form:
            appearance, form = form, ""  # 兼容旧数据：form 存的是外观名
        number = str(data.get("number", "")).strip()
        pre_species = str(data.get("pre_species", "")).strip()
        skill_ids = list(set(data.get("skills", []) + data.get("stone_skills", [])))
        skill_names: list[str] = []
        for sid in skill_ids:
            sname = SKILL_ID_TO_NAME.get(sid) or disk_id_to_name.get(sid)
            if sname and sname in on_disk:
                skill_names.append(sname)
        raw.append({
            "name": name,
            "form": form,
            "appearance": appearance,
            "number": number,
            "pre_species": pre_species,
            "skills": skill_names,
        })

    def is_boss(entry: dict) -> bool:
        return "首领" in entry["form"]

    # 被他人进化走的编号。首领形态不参与演化链计算（同编号首领化是"形态切换"）。
    evolved_from: set[str] = {
        e["pre_species"] for e in raw
        if e["pre_species"] and e["pre_species"] != e["number"] and not is_boss(e)
    }

    result: dict[str, list[str]] = {}
    for e in raw:
        if is_boss(e):
            # 首领形态只能由基础形态 + 首领血脉 + 进化之力变身得到，不能直接上场
            continue
        if not e["skills"]:
            continue
        pre, number = e["pre_species"], e["number"]
        if pre and pre == number:
            pass  # 同编号第二形态（首领/觉醒）→ 保留
        elif number in evolved_from:
            continue  # 该编号是某他人形态的前形态 → 剔除
        display = f"{e['name']}（{e['appearance']}）" if e["appearance"] else e["name"]
        result[display] = e["skills"]
    return result


def _init() -> None:
    global SPRITE_RANDOM_POOL
    if _POOL_FILE.exists():
        SPRITE_RANDOM_POOL.update(json.loads(_POOL_FILE.read_text(encoding="utf-8")))
    else:
        pool = _build_pool()
        _POOL_FILE.write_text(
            json.dumps(pool, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        SPRITE_RANDOM_POOL.update(pool)


_init()
