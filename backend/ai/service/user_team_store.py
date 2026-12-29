"""backend/ai/service/user_team_store.py — 本地用户队伍库与血脉纠偏持久化存储。

提供：
  1. 游戏导出队伍码（如 `# 魔法：进化之力` / `# 火神：首领血脉、{火云车、吹火、防御、暗突袭}`）解析；
  2. 本地 JSON 持久化（`data/advisor_user_store.json`），保存用户常用队伍与单宠血脉记忆；
  3. 自动追踪开局时的队伍自动匹配（按识别出的首发精灵名单重合度自动套用真实血脉/道具/技能）。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from backend.common.constants import BLOODLINES

ROOT = Path(__file__).resolve().parent.parent.parent.parent
DEFAULT_STORE_PATH = ROOT / "data" / "advisor_user_store.json"

NON_LEADER_MARKER = "__NON_LEADER__"

_BLOODLINE_SET: frozenset[str] = frozenset(BLOODLINES)
_ITEM_ALIASES: dict[str, str] = {
    "进化之力": "进化之力",
    "首领进化": "进化之力",
    "愿力": "愿力",
    "无": "无",
    "不带": "无",
    "无道具": "无",
}


def normalize_bloodline_name(raw: str | None) -> str | None:
    """将游戏导出文本中的血脉名（如 `首领血脉`、`火系血脉`、`首领`）规范化为引擎 `BLOODLINES` 值。"""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s == NON_LEADER_MARKER:
        return NON_LEADER_MARKER
    if s in _BLOODLINE_SET:
        return s
    cleaned = re.sub(r"(?:系)?血脉$", "", s).strip()
    if cleaned in _BLOODLINE_SET:
        return cleaned
    return None


def parse_game_team_code(team_code: str, *, fallback_name: str | None = None) -> dict[str, Any]:
    """解析《洛克王国：世界》导出的队伍文本码。

    兼容示例格式：
        ### 春兔爱火神
        # 魔法：进化之力
        #
        # 春花兔：幽系血脉、{甜心续航、勾魂、抽枝、移花接木}
        # 火神：首领血脉、{火云车、吹火、防御、暗突袭}
    """
    if not team_code or not team_code.strip():
        raise ValueError("队伍代码不能为空")

    title = (fallback_name or "").strip()
    item: str | None = None
    team: list[dict[str, Any]] = []

    for raw_line in team_code.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # 标题行：### 队名
        m_title = re.match(r"^#{2,}\s*(.+)$", line)
        if m_title:
            if not title:
                title = m_title.group(1).strip()
            continue

        # 去掉可选前导 `#`
        body = re.sub(r"^#+\s*", "", line).strip()
        if not body:
            continue

        # 魔法/道具行
        m_item = re.match(r"^(?:魔法|道具)\s*[:：]\s*(.+)$", body)
        if m_item:
            raw_item = m_item.group(1).strip()
            item = _ITEM_ALIASES.get(raw_item, raw_item)
            continue

        # 精灵配置行：<精灵名>[:：]<血脉与技能>
        m_sprite = re.match(r"^([^:：]+?)\s*[:：]\s*(.+)$", body)
        if not m_sprite:
            continue

        sp_name = m_sprite.group(1).strip()
        rest = m_sprite.group(2).strip()
        if not sp_name or sp_name in ("队伍", "名称", "队名", "备注"):
            if sp_name in ("队伍", "名称", "队名") and not title:
                title = rest
            continue

        # 提取括号内的技能列表（支持 {a、b} / [a, b] / （a、b））
        skills: list[str] = []
        m_skills = re.search(r"[\{\[\(（]([^\}\]\)\）]+)[\}\]\)\）]", rest)
        if m_skills:
            skill_text = m_skills.group(1)
            skills = [
                sk.strip()
                for sk in re.split(r"[、,，/|]+", skill_text)
                if sk.strip()
            ][:4]
            rest_no_skills = (rest[: m_skills.start()] + " " + rest[m_skills.end() :]).strip()
        else:
            rest_no_skills = rest

        # 提取血脉
        bloodline: str | None = None
        for token in re.split(r"[、,，\s/|]+", rest_no_skills):
            nb = normalize_bloodline_name(token)
            if nb and nb != NON_LEADER_MARKER:
                bloodline = nb
                break

        team.append({
            "name": sp_name,
            "bloodline": bloodline,
            "skills": skills,
            "form": "",
        })

    if not team:
        raise ValueError("未能从文本中解析出任何精灵配置，请检查格式（示例：# 火神：首领血脉、{火云车、吹火、防御、暗突袭}）")

    if not item:
        has_leader = any(sp.get("bloodline") == "首领" for sp in team)
        item = "进化之力" if has_leader else "愿力"

    if not title:
        title = "、".join(sp["name"] for sp in team[:3]) + (f" 等{len(team)}宠" if len(team) > 3 else "")

    return {
        "name": title,
        "item": item,
        "team": team[:6],
    }


class UserAdvisorStore:
    """线程安全的本地用户队伍库 + 单宠血脉覆写存储。"""

    def __init__(self, path: Path | str = DEFAULT_STORE_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "teams": [], "bloodline_overrides": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"version": 1, "teams": [], "bloodline_overrides": {}}
            teams = data.get("teams")
            overrides = data.get("bloodline_overrides")
            return {
                "version": int(data.get("version", 1)),
                "teams": list(teams) if isinstance(teams, list) else [],
                "bloodline_overrides": dict(overrides) if isinstance(overrides, dict) else {},
            }
        except Exception:
            return {"version": 1, "teams": [], "bloodline_overrides": {}}

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get_all(self) -> dict[str, Any]:
        with self._lock:
            data = self._load_unlocked()
            return {
                "teams": list(data["teams"]),
                "bloodline_overrides": dict(data["bloodline_overrides"]),
            }

    def list_teams(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._load_unlocked()["teams"])

    def get_team(self, team_id: str) -> dict[str, Any] | None:
        with self._lock:
            for t in self._load_unlocked()["teams"]:
                if t.get("id") == team_id:
                    return dict(t)
        return None

    def save_team(
        self,
        *,
        name: str,
        team: list[dict[str, Any]],
        item: str | None = None,
        team_id: str | None = None,
        source_code: str | None = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip() or "自定义队伍"
        norm_team: list[dict[str, Any]] = []
        for sp in team[:6]:
            nm = str(sp.get("name") or "").strip()
            if not nm:
                continue
            nb = normalize_bloodline_name(sp.get("bloodline"))
            if nb == NON_LEADER_MARKER:
                nb = None
            norm_team.append({
                "name": nm,
                "bloodline": nb,
                "skills": [str(sk).strip() for sk in (sp.get("skills") or []) if str(sk).strip()][:4],
                "form": str(sp.get("form") or "").strip(),
            })
        if not norm_team:
            raise ValueError("队伍至少需要包含 1 只精灵")

        resolved_item = item or ("进化之力" if any(s.get("bloodline") == "首领" for s in norm_team) else "愿力")
        now = round(time.time(), 2)

        with self._lock:
            data = self._load_unlocked()
            teams: list[dict[str, Any]] = data["teams"]
            existing_idx = None
            if team_id:
                existing_idx = next((i for i, t in enumerate(teams) if t.get("id") == team_id), None)
            if existing_idx is None:
                existing_idx = next((i for i, t in enumerate(teams) if t.get("name") == clean_name), None)

            entry = {
                "id": (teams[existing_idx]["id"] if existing_idx is not None else uuid.uuid4().hex[:10]),
                "name": clean_name,
                "item": resolved_item,
                "team": norm_team,
                "updated_at": now,
            }
            if source_code:
                entry["source_code"] = source_code

            if existing_idx is not None:
                teams[existing_idx] = entry
            else:
                teams.insert(0, entry)

            self._save_unlocked(data)
            return dict(entry)

    def import_team_code(self, team_code: str, *, name: str | None = None) -> dict[str, Any]:
        parsed = parse_game_team_code(team_code, fallback_name=name)
        return self.save_team(
            name=parsed["name"],
            team=parsed["team"],
            item=parsed["item"],
            source_code=team_code.strip(),
        )

    def delete_team(self, team_id: str) -> bool:
        with self._lock:
            data = self._load_unlocked()
            before = len(data["teams"])
            data["teams"] = [t for t in data["teams"] if t.get("id") != team_id]
            if len(data["teams"]) == before:
                return False
            self._save_unlocked(data)
            return True

    def get_bloodline_overrides(self) -> dict[str, str]:
        with self._lock:
            return dict(self._load_unlocked()["bloodline_overrides"])

    def set_bloodline_override(self, sprite_name: str, bloodline: str | None) -> dict[str, str]:
        clean = (sprite_name or "").strip()
        if not clean:
            raise ValueError("sprite_name 不能为空")
        with self._lock:
            data = self._load_unlocked()
            overrides: dict[str, str] = data["bloodline_overrides"]
            if bloodline is None or not str(bloodline).strip():
                overrides.pop(clean, None)
            else:
                nb = normalize_bloodline_name(bloodline)
                if not nb:
                    raise ValueError(f"无效的血脉值: {bloodline!r}")
                overrides[clean] = nb
            self._save_unlocked(data)
            return dict(overrides)

    def match_team(self, detected_names: list[str], *, min_overlap: int = 4) -> dict[str, Any] | None:
        """按开局识别到的精灵名单自动匹配本地队伍库中重合度最高的一套队。"""
        clean_detected = {str(n).strip() for n in detected_names if str(n).strip()}
        if not clean_detected:
            return None

        required = min(min_overlap, len(clean_detected))
        if len(clean_detected) < 3:
            # 只有 1~2 只宠时不做模糊自动匹配，避免误套用其他队伍
            return None

        best_team: dict[str, Any] | None = None
        best_key: tuple[int, float, float] = (0, 0.0, 0.0)

        for t in self.list_teams():
            t_names = {str(sp.get("name") or "").strip() for sp in (t.get("team") or []) if sp.get("name")}
            if not t_names:
                continue
            overlap = len(clean_detected & t_names)
            if overlap < required:
                continue
            ratio = overlap / max(1, len(clean_detected | t_names))
            updated = float(t.get("updated_at") or 0.0)
            key = (overlap, ratio, updated)
            if key > best_key:
                best_key = key
                best_team = dict(t)

        return best_team


_DEFAULT_STORE = UserAdvisorStore()


def get_user_advisor_store() -> UserAdvisorStore:
    return _DEFAULT_STORE
