"""backend/ai/service/auto_tracker.py — 面向 Tauri 吸附式悬浮窗的后台全自动对局追踪服务。

核心机制：
  - 独立后台守护线程每 ~0.9s 只读截取「洛克王国」游戏窗口客户区，驱动 BattleFlowFSM；
  - 选首发阶段自动采集 6 宠阵容与真实满血上限；
  - 首回合开场自动在 advisor_sessions 创建 LiveShadowBattle 会话并生成 Top-K 推荐；
  - 后续每回合结算完成自动执行 evolve_own_sprite_to_leader → simulate_turn → sync → advise；
  - Tauri 吸附悬浮窗（OverlayApp.vue）通过现有的 /api/advisor/latest 轮询零改造实时刷新技能角标与胜率。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[3]


def _load_default_skill_builds() -> dict[str, dict[str, Any]]:
    """索引 meta_teams.json + scraped_teams.json 中的默认技能与血脉（点开技能面板前兜底）。"""
    builds: dict[str, dict[str, Any]] = {}
    data_dir = ROOT / "backend" / "engine" / "ai" / "data"
    meta_path = data_dir / "meta_teams.json"
    if meta_path.exists():
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            teams = data if isinstance(data, list) else data.get("teams", [])
            for team in teams:
                for m in team.get("team") or team.get("sprites") or []:
                    nm = str(m.get("name") or "").strip()
                    if nm and nm not in builds and m.get("skills"):
                        builds[nm] = {
                            "skills": list(m.get("skills") or [])[:4],
                            "bloodline": m.get("bloodline"),
                        }
        except Exception:
            pass
    scraped_path = data_dir / "scraped_teams.json"
    if scraped_path.exists():
        try:
            sdata = json.loads(scraped_path.read_text(encoding="utf-8"))
            items = sdata if isinstance(sdata, list) else sdata.get("teams", [])
            pat = re.compile(r"#\s*([^：:（(]+?)(?:[（(][^）)]+[）)])?[：:]\s*([^、,]+)血脉[、,]\s*\{([^}]+)\}")
            for it in items:
                code = str(it.get("gameTeamCode") or "")
                for m in pat.finditer(code):
                    nm = m.group(1).strip()
                    bl = m.group(2).strip().replace("系", "")
                    sks = [s.strip() for s in re.split(r"[、,，]", m.group(3)) if s.strip()]
                    if nm and nm not in builds and sks:
                        builds[nm] = {"skills": sks[:4], "bloodline": bl}
        except Exception:
            pass
    return builds


class BattleAutoTracker:
    """后台 BattleFlowFSM 追踪器，直接驱动 advisor_sessions 供吸附悬浮窗实时消费。"""

    def __init__(
        self,
        *,
        factory: Any,
        advisor_sessions: dict[str, dict[str, Any]],
        is_night_fn: Callable[[], bool],
        sessions_lock: threading.RLock | None = None,
        use_shadow_simulation: bool = False,
    ) -> None:
        self._factory = factory
        self._advisor_sessions = advisor_sessions
        self._is_night_fn = is_night_fn
        self._sessions_lock = sessions_lock or threading.RLock()
        # 默认走 HUD 权威幂等同步（不调用 simulate_turn 增量推演，避免脱节/误判阵亡）；
        # 保留 simulate_turn 路径以便后续按需开启（如用于下回合预测）。
        self._use_shadow_simulation: bool = bool(use_shadow_simulation)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running: bool = False

        self._target_title: str = "洛克王国"
        self._item: str | None = "进化之力"
        self._model_path: str | None = None
        self._device: str = "cpu"
        self._top_k: int = 6
        self._preset_team: list[dict[str, Any]] | None = None
        self._matched_team_name: str | None = None
        self._matched_team_item: str | None = None
        self._default_builds: dict[str, dict[str, Any]] = {}
        self._known_pools_cache: tuple[list[str], list[str]] | None = None
        self._leader_names_cache: set[str] | None = None

        # 运行期可观测状态
        self._phase: str = "STOPPED"
        self._window_title: str = ""
        self._layout_name: str = ""
        self._session_id: str | None = None
        self._turn: int = 0
        self._commits_count: int = 0
        self._lead_team: list[dict[str, Any]] = []
        self._lead_recommendation: dict[str, Any] | None = None
        self._capture_mode: str = ""
        self._activity: str = "未开启自动追踪"
        self._activity_busy: bool = False
        self._activity_updated_at: float = 0.0
        self._frame_count: int = 0
        self._last_summary: str = "未启动"
        self._last_error: str = ""
        self._last_warnings: list[str] = []
        self._pending_toasts: list[str] = []
        self._last_cap_ms: int = 0
        self._last_ocr_ms: int = 0
        self._last_skills_ms: int = 0
        self._last_infer_ms: int = 0
        self._last_scan_mode: str = ""
        self._last_commit_at: float = 0.0
        self._slow_warn: bool = False

    def _set_activity(self, text: str, *, busy: bool = False, phase: str | None = None) -> None:
        with self._lock:
            self._activity = text
            self._activity_busy = busy
            self._activity_updated_at = time.time()
            if phase is not None:
                self._phase = phase

    def _collect_known_pools(self) -> tuple[list[str], list[str]]:
        sprites: set[str] = set()
        skills: set[str] = set()

        for folder, target in ((ROOT / "data" / "sprites", sprites), (ROOT / "data" / "skills", skills)):
            if folder.is_dir():
                for p in folder.glob("*.json"):
                    if p.name.startswith("_"):
                        continue
                    try:
                        data = json.loads(p.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and isinstance(data.get("name"), str):
                            target.add(data["name"])
                        elif isinstance(data, list):
                            for item in data:
                                if isinstance(item, dict) and isinstance(item.get("name"), str):
                                    target.add(item["name"])
                    except Exception:
                        pass
        if not sprites:
            sprites.update(getattr(self._factory.sprite_db, "_by_name", {}).keys())
        return sorted(sprites), sorted(skills)

    def _collect_leader_sprite_names(self) -> set[str]:
        leaders: set[str] = set()
        db = getattr(self._factory, "sprite_db", None)
        if db is None:
            return leaders
        for paths in getattr(db, "_by_number", {}).values():
            for p in paths:
                try:
                    sp = db._read_one(p)
                    if sp is not None and sp.is_leader_stage():
                        leaders.add(sp.name)
                except Exception:
                    pass
        return leaders

    def _find_window(self, target_title: str) -> tuple[int, str, tuple[int, int, int, int]] | None:
        from scripts import hud_layout

        # 优先按用户配置的窗口标题关键字匹配，同时跳过浏览器/编辑器/本浮层窗口
        kw = (target_title or "").strip().lower()
        ignore_tokens = (
            "rocoadvisoroverlay",
            "chrome",
            "edge",
            "firefox",
            "brave",
            "visual studio code",
            "cursor",
            "windsurf",
            "powershell",
            "windows terminal",
            "cmd.exe",
        )
        if kw:
            best: tuple[int, int, str, tuple[int, int, int, int]] | None = None
            for hwnd, title, rect in hud_layout.list_visible_windows():
                low = title.lower()
                if kw not in low:
                    continue
                if "rocoadvisoroverlay" in low:
                    continue
                penalty = 100 if any(tok in low for tok in ignore_tokens) else 0
                score = penalty + len(title)
                if best is None or score < best[0]:
                    best = (score, hwnd, title, rect)
            if best is not None:
                return best[1], best[2], best[3]
        return hud_layout.find_game_window()

    def start(
        self,
        *,
        target_title: str = "洛克王国",
        item: str | None = "进化之力",
        team: list[dict[str, Any]] | None = None,
        model_path: str | None = None,
        device: str = "cpu",
        top_k: int = 24,
    ) -> dict[str, Any]:
        with self._lock:
            if self._running:
                self._stop_event.set()
                old_t = self._thread
            else:
                old_t = None

        if old_t is not None and old_t.is_alive():
            old_t.join(timeout=2.0)

        with self._lock:
            old_sid = self._session_id
            self._target_title = (target_title or "洛克王国").strip()
            self._item = item if item != "无" else None
            self._preset_team = list(team) if team else None
            self._model_path = model_path
            self._device = device or "cpu"
            self._top_k = max(1, min(24, int(top_k or 24)))
            if not self._default_builds:
                self._default_builds = _load_default_skill_builds()

            # 为每次启动分配独立的 stop_event，避免旧线程仍在加载模型时被 clear() 复活造成双线程并发
            stop_event = threading.Event()
            self._stop_event = stop_event
            self._running = True
            self._phase = "LOADING"
            self._session_id = None
            self._turn = 0
            self._commits_count = 0
            self._lead_team = []
            self._lead_recommendation = None
            self._frame_count = 0
            self._activity = "加载模型与词表中..."
            self._activity_busy = True
            self._activity_updated_at = time.time()
            self._last_summary = "正在加载模型与词表..."
            self._last_error = ""
            self._last_warnings = []
            self._pending_toasts = []
            self._last_cap_ms = 0
            self._last_ocr_ms = 0
            self._last_skills_ms = 0
            self._last_infer_ms = 0
            self._last_scan_mode = ""
            self._last_commit_at = 0.0
            self._slow_warn = False
            self._append_diag_log({
                "ts": round(time.time(), 2),
                "event": "session_start",
                "target_title": self._target_title,
                "item": self._item,
            })

            self._thread = threading.Thread(
                target=self._run_loop,
                args=(stop_event,),
                name="battle-auto-tracker",
                daemon=True,
            )
            self._thread.start()
        if old_sid:
            with self._sessions_lock:
                self._advisor_sessions.pop(old_sid, None)
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            old_sid = self._session_id
            self._stop_event.set()
            self._running = False
            self._phase = "STOPPED"
            self._session_id = None
            self._lead_recommendation = None
            self._activity = "自动追踪已停止"
            self._activity_busy = False
            self._activity_updated_at = time.time()
            self._last_summary = "自动追踪已停止"
        if old_sid:
            with self._sessions_lock:
                self._advisor_sessions.pop(old_sid, None)
        return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "phase": self._phase,
                "target_title": self._target_title,
                "window_title": self._window_title,
                "layout": self._layout_name,
                "capture_mode": self._capture_mode,
                "session_id": self._session_id,
                "turn": self._turn,
                "commits_count": self._commits_count,
                "lead_team": list(self._lead_team),
                "lead_recommendation": self._lead_recommendation,
                "matched_team_name": self._matched_team_name,
                "activity": self._activity,
                "activity_busy": self._activity_busy,
                "activity_updated_at": self._activity_updated_at,
                "frame_count": self._frame_count,
                "last_summary": self._last_summary,
                "last_error": self._last_error,
                "last_warnings": list(self._last_warnings),
                "pending_toasts": list(self._pending_toasts),
                "last_cap_ms": self._last_cap_ms,
                "last_ocr_ms": self._last_ocr_ms,
                "last_skills_ms": self._last_skills_ms,
                "last_infer_ms": self._last_infer_ms,
                "last_scan_mode": self._last_scan_mode,
                "last_commit_at": self._last_commit_at,
                "slow_warn": self._slow_warn,
            }

    def _build_team_specs(self, lead_team: list[Any], fallback_own_name: str | None) -> list[dict[str, Any]]:
        from backend.ai.service.user_team_store import NON_LEADER_MARKER, get_user_advisor_store

        names: list[str] = [m.name for m in lead_team if getattr(m, "name", None)]
        if not names and self._preset_team:
            names = [str(sp.get("name") or "").strip() for sp in self._preset_team if sp.get("name")]
        if not names and fallback_own_name:
            names = [fallback_own_name]

        store = get_user_advisor_store()
        effective_preset = self._preset_team
        self._matched_team_name = None
        self._matched_team_item = None

        if not effective_preset and names:
            matched = store.match_team(names)
            if matched:
                effective_preset = list(matched.get("team") or [])
                self._matched_team_name = str(matched.get("name") or "") or None
                self._matched_team_item = matched.get("item") or None

        preset_by_name: dict[str, dict[str, Any]] = {}
        for sp in effective_preset or []:
            nm = str(sp.get("name") or "").strip()
            if nm:
                preset_by_name[nm] = sp

        bl_overrides = store.get_bloodline_overrides()

        specs: list[dict[str, Any]] = []
        seen: set[str] = set()
        for nm in names[:6]:
            if nm in seen:
                continue
            seen.add(nm)
            if nm in preset_by_name:
                sp = preset_by_name[nm]
                specs.append({
                    "name": nm,
                    "skills": list(sp.get("skills") or []),
                    "bloodline": sp.get("bloodline"),
                    "form": sp.get("form") or "",
                    "skills_confirmed": bool(sp.get("skills")),
                })
            else:
                meta = self._default_builds.get(nm, {})
                bl = meta.get("bloodline")
                ov = bl_overrides.get(nm)
                if ov == NON_LEADER_MARKER:
                    if bl == "首领":
                        bl = None
                elif ov:
                    bl = ov
                specs.append({
                    "name": nm,
                    "skills": list(meta.get("skills") or []),
                    "bloodline": bl,
                    "form": "",
                    "skills_confirmed": False,
                })
        return specs

    def _append_diag_log(self, event: dict[str, Any]) -> None:
        try:
            log_path = ROOT / "logs" / "auto_tracker_latest.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # 超过 1.5MB 时在新对局启动自动保留最近 200 行，防止长时挂机日志无限增长
            if event.get("event") == "session_start" and log_path.exists() and log_path.stat().st_size > 1_500_000:
                tail = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-200:]
                log_path.write_text("\n".join(tail) + ("\n" if tail else ""), encoding="utf-8")
            with log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _handle_commit(self, commit: Any, lead_team: list[Any], advisor: Any) -> None:
        from backend.ai.service.spire_advisor import LiveShadowBattle

        sync_p = json.loads(json.dumps(commit.sync_payload, ensure_ascii=False))
        own_sync = sync_p.get("own") or {}
        opp_sync = sync_p.get("opp") or {}
        step_p = commit.step_payload

        warnings: list[str] = []
        self._set_activity(f"第 {commit.turn} 回合 · 推理中...", busy=True)

        with self._lock:
            sid = self._session_id

        with self._sessions_lock:
            entry = self._advisor_sessions.get(sid) if sid else None

            if entry is None:
                team_specs = self._build_team_specs(lead_team, commit.own.name)
                lead_idx = next(
                    (i for i, s in enumerate(team_specs) if s["name"] == commit.own.name),
                    0,
                )
                effective_item = self._matched_team_item or self._item
                if effective_item == "无":
                    effective_item = None
                shadow = LiveShadowBattle(
                    self._factory,
                    team_specs,
                    lead_index=lead_idx,
                    own_item=effective_item,
                    opp_team_size=6,
                    opp_lead=commit.opp.name,
                    night=self._is_night_fn(),
                )
                sid = uuid.uuid4().hex[:12]
                self._advisor_sessions[sid] = {
                    "shadow": shadow,
                    "advisor": advisor,
                    "created_at": time.time(),
                }
                if len(self._advisor_sessions) > 4:
                    oldest = next(iter(self._advisor_sessions))
                    self._advisor_sessions.pop(oldest, None)
            else:
                shadow = entry["shadow"]
                if step_p and getattr(self, "_use_shadow_simulation", False):
                    if own_sync.get("evolved_to"):
                        warnings.extend(shadow.evolve_own_sprite_to_leader(own_sync["evolved_to"]))
                    eff_own_kind = step_p.get("own_kind")
                    eff_own_skill = step_p.get("own_skill_name")
                    own_sw_idx = None
                    active_own_now = shadow.battle.player_a.active
                    synced_own_name = own_sync.get("active_name")
                    # 若漏扫换宠播报导致“上一只精灵没有该技能，但顶栏已换成新精灵”，先按换宠推进避免误报回退聚能
                    if (
                        eff_own_kind == "skill"
                        and eff_own_skill
                        and synced_own_name
                        and synced_own_name != active_own_now.name
                        and not any(bs.name == eff_own_skill for bs in active_own_now.skills)
                    ):
                        cand_sw_idx = shadow._resolve_own_index(name=synced_own_name)
                        if cand_sw_idx is not None:
                            eff_own_kind = "switch"
                            eff_own_skill = None
                            own_sw_idx = cand_sw_idx
                    if eff_own_kind == "switch" and own_sw_idx is None:
                        sw_target = step_p.get("own_switch_name") or commit.own_switched_to or synced_own_name
                        own_sw_idx = shadow._resolve_own_index(name=sw_target)
                    own_rep_idx = (
                        shadow._resolve_own_index(name=synced_own_name)
                        if synced_own_name
                        else None
                    )
                    # 若此前 commit_wait_skills 或 forced_switch_recovery 已把目标精灵切上场，
                    # 后续补读技能/重复帧再以同槽位 switch 提交且敌方无有效动作时，跳过空推演避免误报回退聚能
                    is_dup_same_slot_switch = (
                        eff_own_kind == "switch"
                        and own_sw_idx is not None
                        and own_sw_idx == shadow.battle.player_a.active_index
                        and not step_p.get("opp_skill_name")
                        and not step_p.get("opp_switch_name")
                    )
                    if not is_dup_same_slot_switch:
                        _logs, step_w = shadow.simulate_turn(
                            own_kind=eff_own_kind,
                            own_skill_name=eff_own_skill,
                            own_switch_index=own_sw_idx,
                            own_replacement_index=own_rep_idx,
                            opp_active_name=step_p.get("opp_active_name"),
                            opp_kind=step_p.get("opp_kind") or "gather",
                            opp_skill_name=step_p.get("opp_skill_name"),
                            opp_switch_name=step_p.get("opp_switch_name"),
                        )
                        warnings.extend(step_w)

            sync_w = shadow.sync(
                turn=commit.turn,
                advance_turn=False,
                own_active_name=own_sync.get("active_name"),
                own_evolved_to=own_sync.get("evolved_to"),
                own_leader_evolved=bool(own_sync.get("leader_evolved")),
                own_hp=own_sync.get("hp"),
                own_max_hp=own_sync.get("max_hp"),
                own_hp_pct=own_sync.get("hp_pct"),
                own_energy=own_sync.get("energy"),
                own_lives=own_sync.get("lives"),
                own_skills=own_sync.get("skills"),
                own_item_used=own_sync.get("item_used"),
                own_abnormals=own_sync.get("abnormals"),
                own_marks=own_sync.get("marks"),
                own_statuses=own_sync.get("statuses"),
                own_traits=own_sync.get("traits"),
                own_bench_updates=own_sync.get("bench_updates"),
                opp_active_name=opp_sync.get("active_name"),
                opp_leader_evolved=bool(opp_sync.get("leader_evolved")),
                opp_item_used=opp_sync.get("item_used"),
                opp_hp_pct=opp_sync.get("hp_pct"),
                opp_energy=opp_sync.get("energy"),
                opp_lives=opp_sync.get("lives"),
                opp_revealed_skills_by_sprite=opp_sync.get("revealed_skills_by_sprite"),
                opp_fainted_names=opp_sync.get("fainted_names"),
                opp_alive_count=opp_sync.get("alive_count"),
                opp_abnormals=opp_sync.get("abnormals"),
                opp_marks=opp_sync.get("marks"),
                opp_statuses=opp_sync.get("statuses"),
                opp_traits=opp_sync.get("traits"),
                replace_abnormals=True,
            )
            warnings.extend(sync_w)

            pa = shadow.battle.player_a
            confirmed_slots = shadow._confirmed_own_skill_slots.get(pa.active_index) or set()
            has_confirmed_skills = bool(confirmed_slots) or bool(own_sync.get("skills"))
            if not has_confirmed_skills:
                # 逻辑门：未知技能的新上场宠暂不前向推理，先等待玩家点开技能栏读取真实技能
                shadow._awaiting_own_skills = True
                active_disp = commit.own.name or pa.active.name
                self._append_diag_log({
                    "ts": round(time.time(), 2),
                    "event": "commit_wait_skills",
                    "turn": commit.turn,
                    "own_name": active_disp,
                    "own_hp": [commit.own.hp, commit.own.max_hp],
                    "warnings": warnings,
                })
                with self._lock:
                    self._session_id = sid
                    self._turn = commit.turn
                    self._commits_count += 1
                    self._lead_recommendation = None
                    self._activity = f"请点开技能栏读取「{active_disp}」技能"
                    self._activity_busy = True
                    self._activity_updated_at = time.time()
                    self._last_summary = f"T{commit.turn:02d} {active_disp} 尚未读取技能，等待点开技能栏..."
                    self._last_warnings = warnings
                    self._last_error = ""
                return

            shadow._awaiting_own_skills = False
            t_inf0 = time.perf_counter()
            advice = shadow.advise(advisor, top_k=self._top_k)
            infer_ms = int(round((time.perf_counter() - t_inf0) * 1000.0))
            diag_skills = [f"{s.name}{'(sealed)' if s.sealed else ''}" for s in pa.active.skills]
            diag_is_leader = pa.active.species.is_leader_stage()
            diag_item_exhausted = bool(pa.item.is_exhausted) if pa.item else None

        best = advice.best_action
        best_lbl = f"{best.label} ({best.prob * 100:.0f}%)" if best else "-"
        summary = (
            f"T{commit.turn:02d} {commit.own.name or '?'}(★{commit.own.energy}) vs "
            f"{commit.opp.name or '?'}(★{commit.opp.energy}) · 胜率 {advice.win_prob * 100:.1f}% · 推荐 {best_lbl}"
        )
        now_ts = time.time()
        self._append_diag_log({
            "ts": round(now_ts, 2),
            "event": "commit",
            "turn": commit.turn,
            "commit_reason": getattr(commit, "commit_reason", ""),
            "infer_ms": infer_ms,
            "ocr_ms": self._last_ocr_ms,
            "cap_ms": self._last_cap_ms,
            "own_name": commit.own.name,
            "own_raw": commit.own.raw_name,
            "own_hp": [commit.own.hp, commit.own.max_hp],
            "own_energy": commit.own.energy,
            "own_abnormals": own_sync.get("abnormals"),
            "own_marks": own_sync.get("marks"),
            "own_statuses": own_sync.get("statuses"),
            "own_traits": own_sync.get("traits"),
            "own_skill": commit.own_skill,
            "opp_name": commit.opp.name,
            "opp_hp_pct": commit.opp.hp_pct,
            "opp_energy": commit.opp.energy,
            "opp_abnormals": opp_sync.get("abnormals"),
            "opp_marks": opp_sync.get("marks"),
            "opp_statuses": opp_sync.get("statuses"),
            "opp_traits": opp_sync.get("traits"),
            "opp_skill": commit.opp_skill,
            "own_skills_ocr": own_sync.get("skills"),
            "own_skills_shadow": diag_skills,
            "own_evolved_to": own_sync.get("evolved_to"),
            "own_leader_evolved": bool(own_sync.get("leader_evolved")),
            "shadow_is_leader": diag_is_leader,
            "item_exhausted": diag_item_exhausted,
            "top3": [(a.label, round(a.prob, 3)) for a in advice.top_actions[:3]],
            "post_item_top1": (advice.post_item["top_actions"][0]["label"] if advice.post_item and advice.post_item.get("top_actions") else None),
            "warnings": warnings,
        })

        with self._lock:
            self._session_id = sid
            self._turn = commit.turn
            self._commits_count += 1
            self._lead_recommendation = None
            self._last_infer_ms = infer_ms
            self._last_commit_at = now_ts
            self._pending_toasts = []
            self._activity = "等待本回合操作"
            self._activity_busy = False
            self._activity_updated_at = now_ts
            self._last_summary = summary
            self._last_warnings = warnings
            self._last_error = ""

    def _handle_forced_switch(self, fsm: Any, advisor: Any) -> None:
        self._set_activity("强制换宠 · 推理中...", busy=True)
        with self._lock:
            sid = self._session_id
        with self._sessions_lock:
            entry = self._advisor_sessions.get(sid) if sid else None
            if entry is None:
                return
            shadow = entry["shadow"]
            # _handle_forced_switch 仅用于临时推理“换谁上场”；本回合的真实动作结算会由随后的
            # forced_switch_recovery 调 simulate_turn 补跑。若此处把扣完命后的 own_lives 和 hp=0
            # 永久写进 shadow.battle，后续 simulate_turn 会对同一次阵亡再扣 1 点魔力（如 1→0 误判已输）。
            prev_own_active = shadow.battle.player_a.active
            prev_own_hp = prev_own_active.current_hp
            prev_own_lives = shadow.battle.player_a.lives
            prev_opp_lives = shadow.battle.player_b.lives
            try:
                warnings = shadow.sync(
                    advance_turn=False,
                    own_active_name=fsm.own.name,
                    own_hp=0,
                    own_lives=fsm.own.lives,
                    opp_active_name=fsm.opp.name,
                    opp_hp_pct=fsm.opp.hp_pct,
                    opp_energy=fsm.opp.energy,
                    opp_lives=fsm.opp.lives,
                    opp_alive_count=max(0, 6 - fsm.opp.fainted_count),
                    opp_abnormals=getattr(fsm.opp, "abnormals", None),
                    opp_marks=getattr(fsm.opp, "marks", None),
                    opp_statuses=getattr(fsm.opp, "statuses", None),
                    replace_abnormals=True,
                )
                advice = shadow.advise(advisor, top_k=self._top_k)
            finally:
                prev_own_active.current_hp = prev_own_hp
                shadow.battle.player_a.lives = prev_own_lives
                shadow.battle.player_b.lives = prev_opp_lives
        best = advice.best_action
        best_lbl = f"{best.label} ({best.prob * 100:.0f}%)" if best else "-"
        summary = (
            f"T{fsm.turn:02d} {fsm.own.name or '?'} 阵亡 · 强制换宠推荐 {best_lbl} · "
            f"胜率 {advice.win_prob * 100:.1f}%"
        )
        self._append_diag_log({
            "ts": round(time.time(), 2),
            "event": "forced_switch",
            "turn": fsm.turn,
            "own_name": fsm.own.name,
            "own_fainted": fsm.own.fainted_count,
            "opp_name": fsm.opp.name,
            "opp_hp_pct": fsm.opp.hp_pct,
            "opp_energy": fsm.opp.energy,
            "top3": [(a.label, round(a.prob, 3)) for a in advice.top_actions[:3]],
            "warnings": warnings,
        })
        with self._lock:
            self._activity = "等待选择换上精灵"
            self._activity_busy = False
            self._activity_updated_at = time.time()
            self._last_summary = summary
            self._last_warnings = warnings
            self._last_error = ""

    def _handle_midturn_resync(
        self,
        fsm: Any,
        advisor: Any,
        *,
        reason: str,
        mark_item_used: bool = False,
        evolved_to: str | None = None,
        mark_opp_wish_used: bool = False,
        opp_evolved_to: str | None = None,
    ) -> None:
        self._set_activity(f"{reason} · 推理中...", busy=True)
        with self._lock:
            sid = self._session_id
        with self._sessions_lock:
            entry = self._advisor_sessions.get(sid) if sid else None
            if entry is None:
                return
            shadow = entry["shadow"]
            warnings: list[str] = []
            if evolved_to:
                warnings.extend(shadow.evolve_own_sprite_to_leader(evolved_to))
            elif mark_item_used:
                item = shadow.battle.player_a.item
                # 非进化类道具（如愿力，全场 2 次）在回合内血量/能量跳变时扣减 1 次；进化之力仅由首领化消耗
                if item is not None and item.name != "进化之力" and item.can_use(shadow.battle.turn):
                    item.use(shadow.battle.turn)

            sync_w = shadow.sync(
                turn=fsm.turn,
                advance_turn=False,
                own_active_name=fsm.own.name,
                own_evolved_to=evolved_to,
                own_leader_evolved=bool(getattr(fsm, "own_leader_evolved", False)),
                own_hp=fsm.own.hp,
                own_max_hp=fsm.own.max_hp,
                own_hp_pct=fsm.own.hp_pct,
                own_energy=fsm.own.energy,
                own_lives=fsm.own.lives,
                own_skills=fsm.get_own_skills(fsm.own.name),
                own_abnormals=getattr(fsm.own, "abnormals", None),
                own_marks=getattr(fsm.own, "marks", None),
                own_statuses=getattr(fsm.own, "statuses", None),
                own_traits=getattr(fsm.own, "traits", None),
                opp_active_name=opp_evolved_to or fsm.opp.name,
                opp_leader_evolved=bool(getattr(fsm, "opp_leader_evolved", False) or opp_evolved_to),
                opp_item_used="愿力" if mark_opp_wish_used else None,
                opp_hp_pct=fsm.opp.hp_pct,
                opp_energy=fsm.opp.energy,
                opp_lives=fsm.opp.lives,
                opp_alive_count=max(0, 6 - fsm.opp.fainted_count),
                opp_abnormals=getattr(fsm.opp, "abnormals", None),
                opp_marks=getattr(fsm.opp, "marks", None),
                opp_statuses=getattr(fsm.opp, "statuses", None),
                opp_traits=getattr(fsm.opp, "traits", None),
                replace_abnormals=True,
            )
            warnings.extend(sync_w)
            pa = shadow.battle.player_a
            confirmed_slots = shadow._confirmed_own_skill_slots.get(pa.active_index) or set()
            if not confirmed_slots and not fsm.get_own_skills(fsm.own.name):
                shadow._awaiting_own_skills = True
                active_disp = fsm.own.name or pa.active.name
                with self._lock:
                    self._activity = f"请点开技能栏读取「{active_disp}」技能"
                    self._activity_busy = True
                    self._activity_updated_at = time.time()
                return
            shadow._awaiting_own_skills = False
            advice = shadow.advise(advisor, top_k=self._top_k)
            diag_skills = [f"{s.name}{'(sealed)' if s.sealed else ''}" for s in pa.active.skills]
            diag_is_leader = pa.active.species.is_leader_stage()
            diag_item_exhausted = bool(pa.item.is_exhausted) if pa.item else None
        best = advice.best_action
        best_lbl = f"{best.label} ({best.prob * 100:.0f}%)" if best else "-"
        summary = (
            f"T{fsm.turn:02d} {fsm.own.name or '?'}(★{fsm.own.energy}) [{reason}] · "
            f"胜率 {advice.win_prob * 100:.1f}% · 推荐 {best_lbl}"
        )
        self._append_diag_log({
            "ts": round(time.time(), 2),
            "event": "resync",
            "reason": reason,
            "turn": fsm.turn,
            "own_name": fsm.own.name,
            "own_raw": fsm.own.raw_name,
            "own_hp": [fsm.own.hp, fsm.own.max_hp],
            "own_skills_ocr": fsm.get_own_skills(fsm.own.name),
            "own_skills_shadow": diag_skills,
            "own_evolved_to": evolved_to,
            "own_leader_evolved": bool(getattr(fsm, "own_leader_evolved", False)),
            "shadow_is_leader": diag_is_leader,
            "item_exhausted": diag_item_exhausted,
            "top3": [(a.label, round(a.prob, 3)) for a in advice.top_actions[:3]],
            "warnings": warnings,
        })
        with self._lock:
            self._activity = "等待本回合操作"
            self._activity_busy = False
            self._activity_updated_at = time.time()
            self._last_summary = summary
            self._last_warnings = warnings
            self._last_error = ""

    def _handle_lead_detected(
        self,
        lead_team: tuple[Any, ...],
        opp_lead_team: tuple[Any, ...],
        advisor: Any,
    ) -> None:
        self._set_activity("首发推演中...", busy=True)
        lead_info = [
            {"name": m.name, "max_hp": m.max_hp}
            for m in lead_team
            if getattr(m, "name", None)
        ]
        opp_preview_names = [
            m.name
            for m in opp_lead_team
            if getattr(m, "name", None)
        ]
        rec: dict[str, Any] | None = None
        rec_err = ""
        try:
            from backend.ai.service.spire_advisor import recommend_lead

            team_specs = self._build_team_specs(list(lead_team), None)
            if team_specs:
                rec = recommend_lead(
                    self._factory,
                    advisor,
                    team_specs,
                    opp_preview_names=opp_preview_names if len(opp_preview_names) >= 3 else None,
                    own_item=self._item,
                    night=self._is_night_fn(),
                )
        except Exception as exc:
            rec = None
            rec_err = str(exc)
        self._append_diag_log({
            "ts": round(time.time(), 2),
            "event": "lead_detected",
            "lead_team": [x["name"] for x in lead_info],
            "opp_preview": opp_preview_names,
            "rec_ok": bool(rec and rec.get("candidates")),
            "error": rec_err or None,
        })
        top_cand = (rec.get("candidates") or [None])[0] if rec else None
        mode_tag = "明牌" if (rec and rec.get("mode") == "open_preview") else "盲选"
        if top_cand:
            lead_summary = (
                f"战前{mode_tag}推荐首发: {top_cand['name']} "
                f"({top_cand['win_prob'] * 100:.1f}%) · 阵容: "
                + ", ".join(x["name"] for x in lead_info)
            )
        else:
            lead_summary = "已识别首发 6 宠: " + ", ".join(
                f"{x['name']}({x['max_hp'] or '?'})" for x in lead_info
            )
        with self._lock:
            self._lead_team = lead_info
            self._lead_recommendation = rec
            self._activity = "首发推荐已就绪，等待开局" if top_cand else f"已识别 {len(lead_info)} 宠，等待进入战斗"
            self._activity_busy = False
            self._activity_updated_at = time.time()
            self._last_summary = lead_summary

    def _run_loop(self, stop_event: threading.Event) -> None:
        from backend.ai.service.spire_advisor import SpireAdvisor
        from backend.vision.pipeline import (
            BattleFlowFSM,
            BattlePhase,
            ForcedSwitchRequired,
            LeadTeamDetected,
            MatchEnded,
            MidturnStateChanged,
            OwnSkillsUpdated,
            TurnCommitted,
        )
        from scripts import hud_layout

        try:
            if self._known_pools_cache is None:
                self._known_pools_cache = self._collect_known_pools()
            if self._leader_names_cache is None:
                self._leader_names_cache = self._collect_leader_sprite_names()
            known_sprites, known_skills = self._known_pools_cache
            leader_sprite_names = self._leader_names_cache
            advisor = SpireAdvisor(checkpoint=self._model_path, device=self._device, fog_of_war=True)
        except Exception as exc:
            if stop_event.is_set():
                return
            self._append_diag_log({
                "ts": round(time.time(), 2),
                "event": "init_error",
                "error": str(exc),
            })
            with self._lock:
                self._running = False
                self._phase = "ERROR"
                self._activity = "初始化失败"
                self._activity_busy = False
                self._activity_updated_at = time.time()
                self._last_error = f"初始化模型或词表失败: {exc}"
                self._last_summary = self._last_error
            return

        if stop_event.is_set():
            return

        self._set_activity(f"查找「{self._target_title}」窗口中...", busy=False, phase="WAITING_WINDOW")

        fsm: BattleFlowFSM | None = None
        frame_idx = 0
        start_ts = time.monotonic()
        cached_hwnd: int = 0
        cached_size: tuple[int, int] = (0, 0)
        cached_rect: tuple[int, int, int, int] | None = None
        cached_layout: dict[str, Any] | None = None
        pw_fail_streak = 0
        wgc_session: Any = None
        wgc_disabled_until: float = 0.0

        try:
            while not stop_event.is_set():
                t0 = time.monotonic()
                try:
                    if cached_rect is None or not hud_layout.is_window_alive(cached_hwnd) or frame_idx % 10 == 0:
                        found = self._find_window(self._target_title)
                        if found is None:
                            if wgc_session is not None:
                                wgc_session.stop()
                                wgc_session = None
                            cached_hwnd = 0
                            cached_rect = None
                            with self._lock:
                                self._phase = "WAITING_WINDOW"
                                self._capture_mode = ""
                                self._activity = "等待游戏窗口出现..."
                                self._activity_busy = False
                                self._activity_updated_at = time.time()
                                self._last_summary = f"未检测到「{self._target_title}」窗口（或已最小化），等待中..."
                            stop_event.wait(1.5)
                            continue
                        hwnd, title, rect = found
                        cw, ch = rect[2] - rect[0], rect[3] - rect[1]
                        layout_name, layout = hud_layout.select_layout_for_size(cw, ch)
                        if cached_hwnd != hwnd or cached_size != (cw, ch):
                            self._append_diag_log({
                                "ts": round(time.time(), 2),
                                "event": "window_matched",
                                "title": title,
                                "size": [cw, ch],
                                "layout": layout_name,
                            })
                            if wgc_session is not None:
                                wgc_session.stop()
                                wgc_session = None
                        cached_hwnd = hwnd
                        cached_size = (cw, ch)
                        cached_rect = rect
                        if fsm is None or cached_layout != layout:
                            cached_layout = layout
                            fsm = BattleFlowFSM(
                                known_sprites,
                                known_skills,
                                layout,
                                leader_sprite_names=leader_sprite_names,
                            )
                            start_ts = t0
                            frame_idx = 0
                        with self._lock:
                            self._window_title = title
                            self._layout_name = f"{layout_name} ({cw}×{ch})"
                            if self._phase == "WAITING_WINDOW":
                                self._phase = "IDLE"
                                self._activity = "已绑定窗口，识别画面中..."
                                self._activity_busy = True
                                self._activity_updated_at = time.time()

                    assert cached_rect is not None and fsm is not None

                    # 1) 优先使用持久 WGC 后台抓窗会话（被遮挡也能只截纯净游戏画面）
                    t_cap0 = time.perf_counter()
                    img = None
                    cap_mode = ""
                    if cached_hwnd and time.monotonic() >= wgc_disabled_until:
                        if wgc_session is None or not wgc_session.is_alive():
                            if wgc_session is not None:
                                wgc_session.stop()
                            cand = hud_layout.WGCWindowCapture(cached_hwnd, min_interval_ms=250)
                            if cand.start():
                                img = cand.wait_for_frame(timeout_s=1.8)
                                if img is not None:
                                    wgc_session = cand
                                    cap_mode = "wgc"
                                else:
                                    cand.stop()
                                    wgc_session = None
                                    wgc_disabled_until = time.monotonic() + 30.0
                            else:
                                wgc_session = None
                                wgc_disabled_until = time.monotonic() + 30.0
                        else:
                            img = wgc_session.get_latest(max_age_s=5.0)
                            if img is not None:
                                cap_mode = "wgc"

                    # 2) WGC 不可用时降级：PrintWindow -> ImageGrab
                    if img is None:
                        try_pw = pw_fail_streak < 3 or (frame_idx % 30 == 0)
                        img, cap_mode = hud_layout.capture_window(
                            cached_hwnd,
                            cached_rect,
                            prefer_wgc=False,
                            prefer_printwindow=try_pw,
                        )
                        if cap_mode == "printwindow":
                            pw_fail_streak = 0
                        else:
                            pw_fail_streak = min(pw_fail_streak + 1, 10)
                    cap_ms = int(round((time.perf_counter() - t_cap0) * 1000.0))

                    with self._lock:
                        self._capture_mode = cap_mode
                        self._last_cap_ms = cap_ms

                    if img is None:
                        stop_event.wait(0.8)
                        continue

                    # 仅当降级到桌面截屏（ImageGrab）且游戏不在前台时，冻结状态机防止切屏误判
                    if cap_mode not in ("wgc", "printwindow") and not hud_layout.is_window_foreground(cached_hwnd):
                        with self._lock:
                            self._activity = "游戏未在前台，暂停识别"
                            self._activity_busy = False
                            self._activity_updated_at = time.time()
                            self._last_summary = "桌面截屏模式：游戏不在前台，已暂停识别等待切回"
                        stop_event.wait(0.8)
                        continue

                    frame_idx += 1
                    now_rel_s = t0 - start_ts
                    events = fsm.step(img, frame_index=frame_idx, timestamp_s=now_rel_s)

                    detail = fsm.get_status_detail(now_rel_s) if hasattr(fsm, "get_status_detail") else {}
                    timing = detail.get("timing_ms") or {}
                    ocr_ms = int(round(float(timing.get("ocr_ms") or 0.0)))
                    skills_ms = int(round(float(timing.get("skills_ms") or 0.0)))
                    scan_mode = str(timing.get("mode") or "")
                    pending_toasts = list(detail.get("pending_toasts") or [])

                    has_lead_rec = bool(self._lead_recommendation and self._lead_recommendation.get("candidates"))
                    if fsm.phase == BattlePhase.LEAD_SELECT and has_lead_rec:
                        act_text, act_busy = "首发推荐已就绪，等待开局", False
                    else:
                        act_text = str(detail.get("sub_status") or "监听对局画面中")
                        act_busy = bool(detail.get("busy"))

                    if fsm.phase == BattlePhase.TURN_DECISION and self._session_id:
                        with self._sessions_lock:
                            cur_entry = self._advisor_sessions.get(self._session_id)
                            cur_shadow = cur_entry["shadow"] if cur_entry else None
                            if cur_shadow is not None and getattr(cur_shadow, "_awaiting_own_skills", False):
                                act_text = f"请点开技能栏读取「{fsm.own.name or cur_shadow.battle.player_a.active.name}」技能"
                                act_busy = True
                    with self._lock:
                        self._phase = fsm.phase.value
                        self._frame_count = frame_idx
                        self._activity = act_text
                        self._activity_busy = act_busy
                        self._activity_updated_at = time.time()
                        self._pending_toasts = pending_toasts
                        self._last_scan_mode = scan_mode
                        if scan_mode in ("full", "toast_fast"):
                            self._last_ocr_ms = ocr_ms
                            self._slow_warn = ocr_ms >= 1800
                        if skills_ms > 0:
                            self._last_skills_ms = skills_ms

                    if fsm.turn == 0 and frame_idx % 5 == 0:
                        probe = fsm.last_probe or {}
                        raw_ocr = fsm.last_ocr_raw or {}
                        self._append_diag_log({
                            "ts": round(time.time(), 2),
                            "event": "fsm_probe",
                            "frame": frame_idx,
                            "cap_mode": cap_mode,
                            "cap_ms": cap_ms,
                            "ocr_ms": ocr_ms,
                            "skills_ms": skills_ms,
                            "scan_mode": scan_mode,
                            "phase": fsm.phase.value,
                            "own_balls": probe.get("own_balls"),
                            "opp_balls": probe.get("opp_balls"),
                            "own_name": fsm.own.name,
                            "own_hp": fsm.own.hp,
                            "opp_name": fsm.opp.name,
                            "opp_hp_pct": fsm.opp.hp_pct,
                            "l_raw": raw_ocr.get("l"),
                            "r_raw": raw_ocr.get("r"),
                            "lead_count": len(fsm.lead_team),
                        })

                    # 3) 纯事件分发：不再直接偷读 FSM 私有字段
                    for ev in events:
                        if isinstance(ev, LeadTeamDetected):
                            self._handle_lead_detected(ev.lead_team, ev.opp_lead_team, advisor)
                        elif isinstance(ev, TurnCommitted):
                            self._handle_commit(ev.commit, fsm.lead_team, advisor)
                        elif isinstance(ev, OwnSkillsUpdated) and self._session_id:
                            self._handle_midturn_resync(fsm, advisor, reason="技能栏同步")
                        elif isinstance(ev, MidturnStateChanged) and self._session_id:
                            self._handle_midturn_resync(
                                fsm,
                                advisor,
                                reason=ev.reason,
                                mark_item_used=ev.mark_item_used,
                                evolved_to=ev.evolved_to,
                                mark_opp_wish_used=ev.mark_opp_wish_used,
                                opp_evolved_to=ev.opp_evolved_to,
                            )
                        elif isinstance(ev, ForcedSwitchRequired) and self._session_id:
                            self._handle_forced_switch(fsm, advisor)
                        elif isinstance(ev, MatchEnded):
                            self._append_diag_log({
                                "ts": round(time.time(), 2),
                                "event": "match_end",
                                "turn": ev.turn,
                                "own_fainted": ev.own_fainted,
                                "opp_fainted": ev.opp_fainted,
                            })
                            with self._lock:
                                old_sid = self._session_id
                                self._session_id = None
                                self._turn = 0
                                self._lead_team = []
                                self._lead_recommendation = None
                                self._pending_toasts = []
                                self._last_commit_at = 0.0
                                self._slow_warn = False
                                self._activity = "对局结束，等待下一局"
                                self._activity_busy = False
                                self._activity_updated_at = time.time()
                                self._last_summary = "对局结束，已自动重置并等待下一局"
                            if old_sid:
                                with self._sessions_lock:
                                    self._advisor_sessions.pop(old_sid, None)
                            fsm = BattleFlowFSM(
                                known_sprites,
                                known_skills,
                                cached_layout,
                                leader_sprite_names=leader_sprite_names,
                            )
                            start_ts = time.monotonic()
                            frame_idx = 0
                            break
                except Exception as exc:
                    self._append_diag_log({
                        "ts": round(time.time(), 2),
                        "event": "error",
                        "error": str(exc),
                    })
                    with self._lock:
                        self._last_error = str(exc)

                elapsed = time.monotonic() - t0
                stop_event.wait(max(0.06, 0.35 - elapsed))
        finally:
            if wgc_session is not None:
                wgc_session.stop()
