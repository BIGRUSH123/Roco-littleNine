"""backend/vision/pipeline/fsm.py — 分阶段、事件驱动的对局流程有限状态机。

核心设计：
- 彻底拆分感知（FrameExtractor）、稳定滤波（stabilizer）、语义推断（TransitionInferer）与状态转移（PhaseHandler）；
- 每个 BattlePhase 对应一个独立的小型 Handler 类（30~60 行）；
- 对外发布统一的 BattleEvent 领域事件流，消费方（auto_tracker）无需再偷读任何私有字段；
- 同时保留 process_frame() / flush_final() / 公共属性，向后兼容 eval_capture_fsm.py 等调用方。
"""

from __future__ import annotations

from typing import Any, Protocol

from PIL import Image

from backend.vision.pipeline.extractor import FrameExtractor, SceneClassifier
from backend.vision.pipeline.inferer import TransitionInferer
from backend.vision.pipeline.stabilizer import ElapsedGate, MonotonicBallFilter, StableSignal
from backend.vision.pipeline.types import (
    BattleEvent,
    BattlePhase,
    CommittedBaseline,
    ForcedSwitchRequired,
    FrameObservation,
    LeadTeamDetected,
    MatchEnded,
    MidturnStateChanged,
    OwnSkillsUpdated,
    SceneKind,
    SideSnapshot,
    TurnCommit,
    TurnCommitted,
    TurnEventBuffer,
)
from scripts import hud_ocr


class BattleContext:
    """状态机内部共享上下文，统一托管稳定信号、计时门控与提交基线。"""

    def __init__(
        self,
        inferer: TransitionInferer,
        *,
        no_hud_end_seconds: float = 18.0,
        settle_quiet_seconds: float = 2.6,
        min_turn_gap_seconds: float = 3.2,
    ) -> None:
        self.inferer = inferer
        self.no_hud_end_seconds = no_hud_end_seconds
        self.settle_quiet_seconds = settle_quiet_seconds
        self.min_turn_gap_seconds = min_turn_gap_seconds

        self.phase: BattlePhase = BattlePhase.IDLE
        self.turn: int = 0
        self.lead_team: list[hud_ocr.RecognizedSprite] = []
        self.opp_lead_team: list[hud_ocr.RecognizedSprite] = []
        self.own: SideSnapshot = SideSnapshot()
        self.opp: SideSnapshot = SideSnapshot()
        self.buffer: TurnEventBuffer = TurnEventBuffer()
        self.commits: list[TurnCommit] = []

        # 通用去抖与时间门控原语
        self.own_balls = MonotonicBallFilter(window=3)
        self.opp_balls = MonotonicBallFilter(window=3)
        self.vitals_stable: StableSignal[tuple[Any, ...]] = StableSignal(min_frames=2)
        self.no_hud_gate = ElapsedGate()
        self.opening_gate = ElapsedGate()
        self.resolving_gate = ElapsedGate()
        self.quiet_gate = ElapsedGate()
        self.turn_gap_gate = ElapsedGate()

        # 对局累积知识与基线
        self.baseline: CommittedBaseline | None = None
        self.own_leader_evolved: bool = False
        self.opp_leader_evolved: bool = False
        self.midturn_own_evolved_to: str | None = None
        self.midturn_opp_evolved_to: str | None = None
        self.pending_settle_after_action: bool = False
        self.saw_decision_ui_gone: bool = False
        self.decision_ui_gone_streak: int = 0
        self.vitals_frozen_gate = ElapsedGate()

        self.seen_opp_skills: dict[str, list[str]] = {}
        self.scanned_own_skills: dict[str, list[str | None]] = {}
        self.skills_scan_version: int = 0
        self.last_own_vitals_by_name: dict[str, dict[str, Any]] = {}
        self.fainted_own_names: set[str] = set()

        # 避免同一回合重复发射相同中盘事件的去重游标
        self.lead_reported: bool = False
        self.opp_lead_reported: bool = False
        self.last_forced_switch_turn: int | None = None
        self.last_advised_own: tuple[str | None, int | None, int | None] = (None, None, None)
        self.last_advised_opp: tuple[str | None, float | None, int | None] = (None, None, None)
        self.last_probe: dict[str, Any] = {}
        self.last_ocr_raw: dict[str, list[str]] = {}

    def record_decision_ui_presence(self, obs: FrameObservation) -> None:
        """连续 >=2 帧未见决策 UI 才确认进入了出招/动画期，过滤单帧右下角按钮 OCR 漏检。"""
        if obs.hud_likely_present and obs.decision_ui_ready:
            self.decision_ui_gone_streak = 0
        else:
            self.decision_ui_gone_streak += 1
            if self.decision_ui_gone_streak >= 2:
                self.saw_decision_ui_gone = True

    def absorb_midturn_baseline(self) -> None:
        """中盘道具/首领化触发后刷新基线并清空动画标志，防止过场动画结束后被误判为新回合。"""
        if self.baseline is not None:
            self.baseline = CommittedBaseline(
                turn=self.baseline.turn,
                own=self.own.copy(),
                opp=self.opp.copy(),
                own_leader_evolved=self.own_leader_evolved,
                opp_leader_evolved=self.opp_leader_evolved,
            )
        self.last_advised_own = (self.own.name, self.own.hp, self.own.energy)
        self.last_advised_opp = (self.opp.name, self.opp.hp_pct, self.opp.energy)
        self.saw_decision_ui_gone = False
        self.decision_ui_gone_streak = 0
        self.no_hud_gate.reset()
        self.resolving_gate.reset()
        if not self.pending_settle_after_action:
            self.buffer.clear()

    def get_own_skills(self, name: str | None) -> list[str | None] | None:
        if not name:
            return None
        slots = self.scanned_own_skills.get(name)
        if not slots or not any(slots):
            return None
        return list(slots)

    def skills_complete_for_active(self) -> bool:
        slots = self.scanned_own_skills.get(self.own.name) if self.own.name else None
        return bool(slots and not any(s is None for s in slots))

    def merge_scanned_skills(self, sprite_name: str, sk_list: tuple[hud_ocr.RecognizedSkill, ...]) -> OwnSkillsUpdated | None:
        if not sprite_name or not sk_list:
            return None
        cached = self.scanned_own_skills.get(sprite_name)
        slots: list[str | None] = list(cached) if cached is not None else [None, None, None, None]
        changed = False
        for idx, s in enumerate(sk_list):
            sname = getattr(s, "name", None)
            if not sname:
                continue
            slot_i = getattr(s, "slot_index", None)
            if slot_i is None or not (0 <= int(slot_i) < 4):
                slot_i = idx if idx < 4 else None
            if slot_i is None:
                continue
            slot_i = int(slot_i)
            if slots[slot_i] is None and sname not in slots:
                slots[slot_i] = sname
                changed = True
        if changed and any(slots):
            self.scanned_own_skills[sprite_name] = slots
            self.skills_scan_version += 1
            return OwnSkillsUpdated(sprite_name=sprite_name, skills=tuple(slots))
        return None

    def ingest_toasts(self, obs: FrameObservation) -> None:
        for t in obs.toasts:
            # 刚提交完换宠/强制换宠恢复后，屏幕上可能仍残留「换上了 X」播报；
            # 不可能换上当前已在场精灵，未进入新回合结算时直接忽略以防重复推进回合
            if (
                t.kind == "switch"
                and not self.pending_settle_after_action
                and self.baseline is not None
                and t.switch_target
                and (
                    (t.side == "own" and t.switch_target == self.baseline.own.name)
                    or (t.side == "opp" and t.switch_target == self.baseline.opp.name)
                )
            ):
                continue
            if not self.buffer.add_toast(t):
                continue
            if self.inferer.is_leader_toast(t):
                if t.side == "own":
                    self.own_leader_evolved = True
                    if t.actor_name:
                        self.buffer.own_evolved_to = t.actor_name
                else:
                    self.opp_leader_evolved = True
                    if t.actor_name:
                        self.buffer.opp_evolved_to = t.actor_name
            if t.kind in ("skill", "switch"):
                self.pending_settle_after_action = True
                self.quiet_gate.mark(obs.timestamp_s)
                self.vitals_stable.reset_streak()
                self.vitals_frozen_gate.reset()
                if self.phase == BattlePhase.TURN_DECISION:
                    self.phase = BattlePhase.ACTION_RESOLVING
                    self.resolving_gate.mark(obs.timestamp_s)

    def ingest_vitals(self, obs: FrameObservation) -> list[BattleEvent]:
        """更新双方快照、首领化判定、技能栏合并与稳定信号，返回可能触发的中盘事件。"""
        events: list[BattleEvent] = []
        midturn_evolved = False

        # 我方顶栏与首领化
        if obs.own.name:
            is_leader, evolved_name = self.inferer.detect_leader_evolution(
                "own",
                obs.own,
                self.baseline,
                already_evolved=self.own_leader_evolved,
            )
            if is_leader:
                self.own_leader_evolved = True
            if evolved_name:
                # 实机中进化之力在选完技能后随回合过场动画播放，经历过 UI 消失即属于新回合结算而非中盘重算
                if self.pending_settle_after_action or self.saw_decision_ui_gone:
                    if self.buffer.own_evolved_to is None:
                        self.buffer.own_evolved_to = evolved_name
                        self.quiet_gate.mark(obs.timestamp_s)
                elif self.midturn_own_evolved_to != evolved_name:
                    self.midturn_own_evolved_to = evolved_name
                    midturn_evolved = True
                    events.append(
                        MidturnStateChanged(
                            reason="进化后重算",
                            evolved_to=evolved_name,
                            mark_item_used=True,
                        )
                    )
            if self.own.name and obs.own.name != self.own.name:
                # 换宠或首领进化后特性必然变更，立即清空旧特性
                self.own.traits = None
                if not evolved_name:
                    # 切换到不同精灵时清空旧能量、旧异常与旧精灵态，避免当帧漏读时继承上一只精灵的脏状态
                    self.own.energy = None
                    self.own.abnormals = None
                    self.own.statuses = None
            self.own.name = obs.own.name
            self.own.raw_name = obs.own.raw_name

        if obs.own.hp is not None:
            self.own.hp = obs.own.hp
            self.own.max_hp = obs.own.max_hp
            self.own.hp_pct = obs.own.hp_pct
            # 无 HUD 长动画 + 满血上限真实变化兜底检测首领化
            is_leader, _ = self.inferer.detect_leader_evolution(
                "own",
                obs.own,
                self.baseline,
                already_evolved=self.own_leader_evolved,
                no_hud_gap_s=self.no_hud_gate.max_elapsed_s,
                has_switch=bool(self.buffer.own_switches),
                fainted_unchanged=(
                    self.baseline is None or self.own_balls.value == self.baseline.own.fainted_count
                ),
            )
            if is_leader:
                self.own_leader_evolved = True

        if obs.own.energy is not None:
            self.own.energy = obs.own.energy
        if obs.own.abnormals is not None:
            self.own.abnormals = dict(obs.own.abnormals)
        if obs.own.marks is not None:
            self.own.marks = dict(obs.own.marks)
        if obs.own.statuses is not None:
            self.own.statuses = dict(obs.own.statuses)
        if obs.own.traits is not None:
            self.own.traits = dict(obs.own.traits)
        self.own.fainted_count = self.own_balls.value

        if self.own.name and self.own.hp is not None:
            self.last_own_vitals_by_name[self.own.name] = {
                "hp": self.own.hp,
                "max_hp": self.own.max_hp,
                "hp_pct": self.own.hp_pct,
                "energy": self.own.energy,
            }
            if self.own.hp == 0:
                self.fainted_own_names.add(self.own.name)
            elif self.own.hp > 0:
                self.fainted_own_names.discard(self.own.name)

        # 敌方顶栏与首领化
        if obs.opp.name:
            opp_leader, opp_ev = self.inferer.detect_leader_evolution(
                "opp",
                obs.opp,
                self.baseline,
                already_evolved=self.opp_leader_evolved,
            )
            if opp_leader:
                self.opp_leader_evolved = True
            if opp_ev:
                if self.pending_settle_after_action or self.saw_decision_ui_gone:
                    if self.buffer.opp_evolved_to is None:
                        self.buffer.opp_evolved_to = opp_ev
                elif self.midturn_opp_evolved_to != opp_ev:
                    self.midturn_opp_evolved_to = opp_ev
                    midturn_evolved = True
                    events.append(MidturnStateChanged(reason="敌方首领化重算", opp_evolved_to=opp_ev))
            if self.opp.name and obs.opp.name != self.opp.name:
                self.opp.traits = None
                if not opp_ev:
                    self.opp.energy = None
                    self.opp.abnormals = None
                    self.opp.statuses = None
            self.opp.name = obs.opp.name
            self.opp.raw_name = obs.opp.raw_name

        if obs.opp.hp_pct is not None:
            self.opp.hp_pct = obs.opp.hp_pct
        if obs.opp.energy is not None:
            self.opp.energy = obs.opp.energy
        if obs.opp.abnormals is not None:
            self.opp.abnormals = dict(obs.opp.abnormals)
        if obs.opp.marks is not None:
            self.opp.marks = dict(obs.opp.marks)
        if obs.opp.statuses is not None:
            self.opp.statuses = dict(obs.opp.statuses)
        if obs.opp.traits is not None:
            self.opp.traits = dict(obs.opp.traits)
        self.opp.fainted_count = self.opp_balls.value

        if midturn_evolved:
            self.absorb_midturn_baseline()

        # 技能栏增量补齐
        if obs.scanned_own_skills and self.own.name:
            sk_ev = self.merge_scanned_skills(self.own.name, obs.scanned_own_skills)
            if sk_ev is not None and self.turn > 0 and self.phase == BattlePhase.TURN_DECISION and not self.pending_settle_after_action:
                events.append(sk_ev)
                self.last_advised_own = (self.own.name, self.own.hp, self.own.energy)

        # 刷新稳定信号与静止计时器
        prev_sig = self.vitals_stable.current
        cur_sig = (self.own.name, self.own.hp, self.own.energy, self.opp.name, self.opp.hp_pct, self.opp.energy)
        self.vitals_stable.update(cur_sig)
        if cur_sig != prev_sig:
            self.vitals_frozen_gate.mark(obs.timestamp_s)
        else:
            self.vitals_frozen_gate.start_if_inactive(obs.timestamp_s)
        return events

    def emit_commit(
        self,
        *,
        frame_index: int,
        timestamp_s: float,
        is_opening: bool,
        reason: str = "",
    ) -> TurnCommitted:
        """封存本回合提交载荷并刷新基线。"""
        self.turn += 1
        self.turn_gap_gate.mark(timestamp_s)
        self.pending_settle_after_action = False
        self.resolving_gate.reset()

        own_snap = self.own.copy()
        opp_snap = self.opp.copy()
        prev_own_fainted = self.baseline.own.fainted_count if self.baseline else 0
        prev_opp_fainted = self.baseline.opp.fainted_count if self.baseline else 0
        prev_own_name = self.baseline.own.name if self.baseline else None
        prev_opp_name = self.baseline.opp.name if self.baseline else None

        own_faint_delta = max(0, own_snap.fainted_count - prev_own_fainted)
        opp_faint_delta = max(0, opp_snap.fainted_count - prev_opp_fainted)

        (
            own_primary,
            own_passives,
            opp_primary,
            opp_passives,
            own_sw,
            opp_sw,
            step_payload_raw,
        ) = self.inferer.infer_step_actions(
            self.buffer,
            own_faint_delta=own_faint_delta,
            opp_faint_delta=opp_faint_delta,
            baseline_opp_name=prev_opp_name,
            cur_opp_name=opp_snap.name,
        )

        if opp_primary and opp_primary.skill_name and opp_primary.skill_name != "聚能":
            actor = opp_primary.actor_name or prev_opp_name or opp_snap.name
            if actor:
                pool = self.seen_opp_skills.setdefault(actor, [])
                if opp_primary.skill_name not in pool:
                    pool.append(opp_primary.skill_name)

        traits = [
            *(f"我方:{t}" for t in self.buffer.own_traits),
            *(f"我方触发:{p}" for p in own_passives),
            *(f"敌方:{t}" for t in self.buffer.opp_traits),
            *(f"敌方触发:{p}" for p in opp_passives),
        ]

        sync_payload: dict[str, Any] = {
            "advance_turn": False,
            "own": {
                "active_name": own_snap.name,
                "hp": own_snap.hp,
                "max_hp": own_snap.max_hp,
                "hp_pct": own_snap.hp_pct,
                "energy": own_snap.energy,
                "lives": own_snap.lives,
            },
            "opp": {
                "active_name": opp_snap.name,
                "hp_pct": opp_snap.hp_pct,
                "energy": opp_snap.energy,
                "lives": opp_snap.lives,
                "alive_count": max(0, 6 - opp_snap.fainted_count),
                "revealed_skills_by_sprite": {k: list(v) for k, v in self.seen_opp_skills.items()} or None,
            },
        }
        scanned_sk = self.get_own_skills(own_snap.name)
        if scanned_sk:
            sync_payload["own"]["skills"] = scanned_sk
        if own_snap.abnormals is not None:
            sync_payload["own"]["abnormals"] = dict(own_snap.abnormals)
        if own_snap.marks is not None:
            sync_payload["own"]["marks"] = dict(own_snap.marks)
        if own_snap.statuses is not None:
            sync_payload["own"]["statuses"] = dict(own_snap.statuses)
        if own_snap.traits is not None:
            sync_payload["own"]["traits"] = dict(own_snap.traits)
        if self.buffer.own_evolved_to:
            sync_payload["own"]["evolved_to"] = self.buffer.own_evolved_to
        if self.own_leader_evolved:
            sync_payload["own"]["leader_evolved"] = True
        if self.buffer.own_items:
            sync_payload["own"]["item_used"] = self.buffer.own_items[-1]
        if opp_snap.abnormals is not None:
            sync_payload["opp"]["abnormals"] = dict(opp_snap.abnormals)
        if opp_snap.marks is not None:
            sync_payload["opp"]["marks"] = dict(opp_snap.marks)
        if opp_snap.statuses is not None:
            sync_payload["opp"]["statuses"] = dict(opp_snap.statuses)
        if opp_snap.traits is not None:
            sync_payload["opp"]["traits"] = dict(opp_snap.traits)
        if self.opp_leader_evolved:
            sync_payload["opp"]["leader_evolved"] = True
        if self.buffer.opp_items:
            sync_payload["opp"]["item_used"] = self.buffer.opp_items[-1]

        bench_updates: list[dict[str, Any]] = []
        if is_opening and self.lead_team:
            for m in self.lead_team:
                if getattr(m, "name", None) and getattr(m, "max_hp", None):
                    bench_updates.append({"name": m.name, "max_hp": int(m.max_hp)})
        if prev_own_name and own_snap.name != prev_own_name:
            if own_faint_delta > 0 or prev_own_name in self.fainted_own_names:
                self.fainted_own_names.add(prev_own_name)
            else:
                prev_v = self.last_own_vitals_by_name.get(prev_own_name)
                if prev_v and prev_v.get("hp") is not None:
                    bench_updates.append(
                        {
                            "name": prev_own_name,
                            "hp": prev_v["hp"],
                            "max_hp": prev_v.get("max_hp"),
                            "energy": prev_v.get("energy"),
                        }
                    )
        if own_snap.name and own_snap.hp is not None and own_snap.hp > 0:
            self.fainted_own_names.discard(own_snap.name)
        for fname in sorted(self.fainted_own_names):
            if fname != own_snap.name or (own_snap.hp is not None and own_snap.hp == 0):
                bench_updates.append({"name": fname, "is_fainted": True})
        if bench_updates:
            sync_payload["own"]["bench_updates"] = bench_updates
        if opp_faint_delta > 0 and prev_opp_name and opp_snap.name != prev_opp_name:
            sync_payload["opp"]["fainted_names"] = [prev_opp_name]

        commit = TurnCommit(
            turn=self.turn,
            timestamp_s=timestamp_s,
            frame_index=frame_index,
            own=own_snap,
            opp=opp_snap,
            own_skill=own_primary.skill_name if own_primary else None,
            own_skill_cost=own_primary.energy_cost if own_primary else None,
            own_switched_to=own_sw,
            own_fainted_delta=own_faint_delta,
            own_evolved_to=self.buffer.own_evolved_to,
            opp_skill=opp_primary.skill_name if opp_primary else None,
            opp_skill_cost=opp_primary.energy_cost if opp_primary else None,
            opp_is_counter=bool(opp_primary.is_counter) if opp_primary else False,
            opp_switched_to=opp_sw,
            opp_fainted_delta=opp_faint_delta,
            traits=traits,
            commit_reason=reason or ("opening" if is_opening else "turn_commit"),
            step_payload=None if is_opening else step_payload_raw,
            sync_payload=sync_payload,
        )
        self.commits.append(commit)

        self.baseline = CommittedBaseline(
            turn=self.turn,
            own=own_snap,
            opp=opp_snap,
            own_leader_evolved=self.own_leader_evolved,
            opp_leader_evolved=self.opp_leader_evolved,
        )
        self.last_advised_own = (own_snap.name, own_snap.hp, own_snap.energy)
        self.last_advised_opp = (opp_snap.name, opp_snap.hp_pct, opp_snap.energy)
        self.last_forced_switch_turn = None
        self.midturn_own_evolved_to = None
        self.midturn_opp_evolved_to = None
        self.saw_decision_ui_gone = False
        self.decision_ui_gone_streak = 0
        self.no_hud_gate.reset()
        self.vitals_frozen_gate.reset()
        self.buffer.clear()
        return TurnCommitted(commit=commit)


# ── 分阶段状态处理器（每个 Handler 仅管理本阶段内转移） ──────────────────────


class PhaseHandler(Protocol):
    def handle(self, ctx: BattleContext, obs: FrameObservation) -> list[BattleEvent]: ...


class _PreBattleHandler:
    """IDLE 与 LEAD_SELECT 共享的开局阶段处理：采集双方预览阵容 + 提交首回合。"""

    def handle(self, ctx: BattleContext, obs: FrameObservation) -> list[BattleEvent]:
        events: list[BattleEvent] = []
        if obs.lead_team and not ctx.lead_team:
            ctx.lead_team = list(obs.lead_team)
            ctx.phase = BattlePhase.LEAD_SELECT
        if obs.opp_lead_team and not ctx.opp_lead_team:
            ctx.opp_lead_team = list(obs.opp_lead_team)

        has_opp_preview = len(ctx.opp_lead_team) >= 3
        if len(ctx.lead_team) >= 4 and (not ctx.lead_reported or (has_opp_preview and not ctx.opp_lead_reported)):
            ctx.lead_reported = True
            if has_opp_preview:
                ctx.opp_lead_reported = True
            events.append(LeadTeamDetected(tuple(ctx.lead_team), tuple(ctx.opp_lead_team)))

        if not obs.ocr_ran:
            return events

        ctx.ingest_toasts(obs)
        if not obs.hud_likely_present:
            return events
        ctx.ingest_vitals(obs)

        if ctx.own.name and ctx.own.hp is not None and ctx.opp.name and ctx.opp.hp_pct is not None:
            ctx.opening_gate.start_if_inactive(obs.timestamp_s)
            has_skills = bool(ctx.get_own_skills(ctx.own.name))
            if not has_skills and obs.corner_energy is None and not ctx.opening_gate.reached(obs.timestamp_s, 1.2):
                return events
            ctx.phase = BattlePhase.TURN_DECISION
            events.append(
                ctx.emit_commit(
                    frame_index=obs.frame_index,
                    timestamp_s=obs.timestamp_s,
                    is_opening=True,
                    reason="opening",
                )
            )
        return events


def _try_commit_turn(ctx: BattleContext, obs: FrameObservation) -> list[BattleEvent]:
    """TURN_DECISION 与 ACTION_RESOLVING 共享的回合边界结算判定。

    核心不变量：
    - 绝不在决策菜单未出现（decision_ui_ready=False）时提前提交，彻底杜绝对手长思考或脱离换宠时“一回合拆成两回合”；
    - 所有正常与兜底提交路径均以决策 UI 模板匹配/识别恢复（decision_ui_ready=True）为硬门禁。
    """
    turn_gap_ok = ctx.turn_gap_gate.reached(obs.timestamp_s, ctx.min_turn_gap_seconds)
    if not turn_gap_ok:
        return []

    commit_reason: str | None = None

    # 路径 1：已捕获本回合播报，且决策 UI 已重新出现（收紧静默等待至 0.55s 降低延迟）
    if (
        ctx.pending_settle_after_action
        and ctx.buffer.has_action()
        and obs.decision_ui_ready
        and ctx.quiet_gate.reached(obs.timestamp_s, 0.55)
    ):
        commit_reason = "toast_decision_ui"

    # 路径 2：无播报（如聚能/首领化过场/播报漏扫），但确认经历过 >=2 帧决策 UI 消失后重新回到决策 UI，且核心状态稳定且发生显著变化
    elif (
        obs.decision_ui_ready
        and ctx.saw_decision_ui_gone
        and ctx.vitals_stable.is_stable
        and (
            ctx.buffer.own_evolved_to is not None
            or ctx.buffer.opp_evolved_to is not None
            or ctx.inferer.is_major_vitals_change(
                ctx.own,
                ctx.opp,
                ctx.baseline,
                ignore_own_hp_and_name=ctx.midturn_own_evolved_to is not None,
            )
        )
    ):
        commit_reason = "fallback_decision_ui"

    # 路径 2b：快速无播报回合防卡死（未锁存 saw_decision_ui_gone 或播报时，需额外满足至少 4.0s 回合间隔，防早提交）
    elif (
        obs.decision_ui_ready
        and ctx.vitals_stable.is_stable
        and ctx.baseline is not None
        and (
            ctx.pending_settle_after_action
            or ctx.saw_decision_ui_gone
            or ctx.turn_gap_gate.reached(obs.timestamp_s, max(ctx.min_turn_gap_seconds, 4.0))
        )
        and (
            (ctx.own.hp is not None and ctx.baseline.own.hp is not None and (ctx.baseline.own.hp - ctx.own.hp) >= 5)
            or (ctx.opp.hp_pct is not None and ctx.baseline.opp.hp_pct is not None and (ctx.baseline.opp.hp_pct - ctx.opp.hp_pct) >= 3.0)
            or (ctx.own.name is not None and ctx.baseline.own.name is not None and ctx.own.name != ctx.baseline.own.name)
            or (ctx.opp.name is not None and ctx.baseline.opp.name is not None and ctx.opp.name != ctx.baseline.opp.name)
            or ctx.own.fainted_count != ctx.baseline.own.fainted_count
            or ctx.opp.fainted_count != ctx.baseline.opp.fainted_count
        )
    ):
        commit_reason = "fallback_combat_vitals"

    if commit_reason is None:
        return []

    if ctx.inferer.is_own_fainted(ctx.own, ctx.baseline):
        ctx.phase = BattlePhase.FORCED_SWITCH
        ctx.resolving_gate.reset()
        return _maybe_emit_forced_switch(ctx)

    ctx.phase = BattlePhase.TURN_DECISION
    return [
        ctx.emit_commit(
            frame_index=obs.frame_index,
            timestamp_s=obs.timestamp_s,
            is_opening=False,
            reason=commit_reason,
        )
    ]


def _maybe_emit_forced_switch(ctx: BattleContext) -> list[BattleEvent]:
    fainted_name = ctx.own.name or (ctx.baseline.own.name if ctx.baseline else None)
    if fainted_name:
        ctx.fainted_own_names.add(fainted_name)
    # 我方 4 点魔力值已耗尽（lives == 0）说明对局已判负，不再触发强制换宠推荐
    if ctx.own.lives <= 0:
        return []
    if ctx.last_forced_switch_turn != ctx.turn:
        ctx.last_forced_switch_turn = ctx.turn
        return [ForcedSwitchRequired(turn=ctx.turn, fainted_name=fainted_name)]
    return []


class _TurnDecisionHandler:
    """等待玩家决策阶段：捕获中盘进化/道具/技能栏同步，或切入动画/结算。"""

    def handle(self, ctx: BattleContext, obs: FrameObservation) -> list[BattleEvent]:
        if not obs.ocr_ran:
            return []
        ctx.record_decision_ui_presence(obs)
        ctx.ingest_toasts(obs)
        if not obs.hud_likely_present:
            ctx.phase = BattlePhase.ACTION_RESOLVING
            ctx.resolving_gate.start_if_inactive(obs.timestamp_s)
            return []

        events = ctx.ingest_vitals(obs)
        if ctx.vitals_stable.is_stable and ctx.inferer.is_own_fainted(ctx.own, ctx.baseline):
            ctx.phase = BattlePhase.FORCED_SWITCH
            events.extend(_maybe_emit_forced_switch(ctx))
            return events

        commit_evs = _try_commit_turn(ctx, obs)
        if commit_evs:
            return commit_evs

        # 中盘无播报道具/愿力重算（仅在未进入动作结算且稳定时触发，触发后刷新基线防误提交）
        if not ctx.pending_settle_after_action and ctx.vitals_stable.is_stable and not events:
            mid_ev = ctx.inferer.detect_midturn_item_or_wish(
                ctx.own,
                ctx.opp,
                ctx.last_advised_own,
                ctx.last_advised_opp,
                saw_decision_ui_gone=ctx.saw_decision_ui_gone,
                opp_leader_evolved=ctx.opp_leader_evolved,
            )
            if mid_ev is not None:
                ctx.absorb_midturn_baseline()
                events.append(mid_ev)
        return events


class _ResolvingHandler:
    """回合动作结算中：聚合播报并等待回到决策点提交，或防止无播报动画滞留。"""

    def handle(self, ctx: BattleContext, obs: FrameObservation) -> list[BattleEvent]:
        if not obs.ocr_ran:
            return []
        ctx.record_decision_ui_presence(obs)
        ctx.ingest_toasts(obs)
        if not obs.hud_likely_present:
            return []

        events = ctx.ingest_vitals(obs)
        if ctx.vitals_stable.is_stable and ctx.inferer.is_own_fainted(ctx.own, ctx.baseline):
            ctx.phase = BattlePhase.FORCED_SWITCH
            ctx.resolving_gate.reset()
            events.extend(_maybe_emit_forced_switch(ctx))
            return events

        commit_evs = _try_commit_turn(ctx, obs)
        if commit_evs:
            return commit_evs

        # 防滞留：无播报动作结束后界面已回到稳定决策态
        if (
            not ctx.pending_settle_after_action
            and ctx.vitals_stable.is_stable
            and obs.decision_ui_ready
        ):
            ctx.phase = BattlePhase.TURN_DECISION
            ctx.resolving_gate.reset()
        return events


class _ForcedSwitchHandler:
    """强制换宠阶段：等待己方换上存活替补宠后立即提交新回合。"""

    def handle(self, ctx: BattleContext, obs: FrameObservation) -> list[BattleEvent]:
        if not obs.ocr_ran:
            return []
        ctx.ingest_toasts(obs)
        if not obs.hud_likely_present:
            return []
        ctx.ingest_vitals(obs)

        prev_own_name = ctx.baseline.own.name if ctx.baseline else None
        is_new_living_own = bool(
            ctx.own.name
            and ctx.own.name != prev_own_name
            and ctx.own.name not in ctx.fainted_own_names
            and ctx.own.hp is not None
            and ctx.own.hp > 0
        )
        # 快速通道：决策栏已恢复、顶栏已是不同的存活精灵且当帧已读到新宠能量（防漏读时沿用阵亡宠脏能量）
        fast_ready = obs.decision_ui_ready and obs.own.energy is not None
        if is_new_living_own and (fast_ready or ctx.vitals_stable.is_stable):
            ctx.phase = BattlePhase.TURN_DECISION
            ctx.resolving_gate.reset()
            return [
                ctx.emit_commit(
                    frame_index=obs.frame_index,
                    timestamp_s=obs.timestamp_s,
                    is_opening=False,
                    reason="forced_switch_recovery",
                )
            ]
        return []


class BattleFlowFSM:
    """实战对局流程状态机：单帧观测 → 稳定滤波 → 分阶段转移 → 领域事件流。"""

    def __init__(
        self,
        known_sprites: list[str],
        known_skills: list[str],
        layout: dict[str, tuple[float, float, float, float]],
        *,
        leader_sprite_names: set[str] | None = None,
        engine: Any | None = None,
        scene_classifier: SceneClassifier | None = None,
        no_hud_end_seconds: float = 18.0,
        settle_quiet_seconds: float = 2.6,
        min_turn_gap_seconds: float = 3.2,
    ) -> None:
        self.known_sprites = known_sprites
        self.known_skills = known_skills
        self.layout = layout
        self.engine = engine or hud_ocr.get_ocr_engine()

        self._extractor = FrameExtractor(
            known_sprites,
            known_skills,
            layout,
            engine=self.engine,
            scene_classifier=scene_classifier,
        )
        self._inferer = TransitionInferer(leader_sprite_names=leader_sprite_names)
        self._ctx = BattleContext(
            self._inferer,
            no_hud_end_seconds=no_hud_end_seconds,
            settle_quiet_seconds=settle_quiet_seconds,
            min_turn_gap_seconds=min_turn_gap_seconds,
        )
        pre_battle = _PreBattleHandler()
        self._handlers: dict[BattlePhase, PhaseHandler] = {
            BattlePhase.IDLE: pre_battle,
            BattlePhase.LEAD_SELECT: pre_battle,
            BattlePhase.TURN_DECISION: _TurnDecisionHandler(),
            BattlePhase.ACTION_RESOLVING: _ResolvingHandler(),
            BattlePhase.FORCED_SWITCH: _ForcedSwitchHandler(),
        }

    # ── 公开只读属性（兼容旧调用方） ─────────────────────────────────────────

    @property
    def phase(self) -> BattlePhase:
        return self._ctx.phase

    @property
    def turn(self) -> int:
        return self._ctx.turn

    @property
    def lead_team(self) -> list[hud_ocr.RecognizedSprite]:
        return self._ctx.lead_team

    @property
    def opp_lead_team(self) -> list[hud_ocr.RecognizedSprite]:
        return self._ctx.opp_lead_team

    @property
    def own(self) -> SideSnapshot:
        return self._ctx.own

    @property
    def opp(self) -> SideSnapshot:
        return self._ctx.opp

    @property
    def commits(self) -> list[TurnCommit]:
        return self._ctx.commits

    @property
    def own_leader_evolved(self) -> bool:
        return self._ctx.own_leader_evolved

    @property
    def opp_leader_evolved(self) -> bool:
        return self._ctx.opp_leader_evolved

    @property
    def last_probe(self) -> dict[str, Any]:
        return self._ctx.last_probe

    @property
    def last_ocr_raw(self) -> dict[str, list[str]]:
        return self._ctx.last_ocr_raw

    @property
    def last_timing_ms(self) -> dict[str, Any]:
        return dict(getattr(self._extractor, "last_timing_ms", {}) or {})

    def get_own_skills(self, name: str | None) -> list[str | None] | None:
        return self._ctx.get_own_skills(name)

    def get_status_detail(self, now_s: float) -> dict[str, Any]:
        """返回供悬浮窗实时展示的细粒度状态与耗时遥测。"""
        ctx = self._ctx
        timing = self.last_timing_ms
        pending_toasts: list[str] = []
        buf = ctx.buffer
        if getattr(buf, "own_skill", None):
            pending_toasts.append(str(buf.own_skill))
        if getattr(buf, "opp_skill", None):
            pending_toasts.append(str(buf.opp_skill))
        for sw in (getattr(buf, "own_switches", None) or ()):
            pending_toasts.append(f"换{sw}")
        for sw in (getattr(buf, "opp_switches", None) or ()):
            pending_toasts.append(f"敌换{sw}")
        pending_toasts = pending_toasts[:3]
        toast_preview = "/".join(pending_toasts)

        quiet_s = ctx.quiet_gate.elapsed(now_s) if ctx.quiet_gate.active else 0.0
        streak = int(ctx.vitals_stable.count)
        min_f = int(getattr(ctx.vitals_stable, "_min_frames", 2))
        has_act = bool(buf.has_action())
        busy = False

        if ctx.phase == BattlePhase.IDLE:
            sub = "监听画面中，等待进入对局"
        elif ctx.phase == BattlePhase.LEAD_SELECT:
            sub = "已识别阵容，等待开局" if ctx.lead_team else "识别双方阵容中..."
            busy = not bool(ctx.lead_team)
        elif ctx.phase == BattlePhase.FORCED_SWITCH:
            prev_own_name = ctx.baseline.own.name if ctx.baseline else None
            if (
                ctx.own.name
                and ctx.own.name != prev_own_name
                and ctx.own.name not in ctx.fainted_own_names
                and ctx.own.hp is not None
                and ctx.own.hp > 0
            ):
                sub = f"已见换上「{ctx.own.name}」· 确认中..."
                busy = True
            else:
                sub = "等待选择换上精灵"
        elif ctx.phase == BattlePhase.MATCH_END:
            sub = "对局结束，准备下一局"
        elif ctx.phase == BattlePhase.ACTION_RESOLVING:
            busy = True
            if has_act and toast_preview:
                if ctx.decision_ui_gone_streak == 0 and ctx.saw_decision_ui_gone:
                    sub = f"已见播报({toast_preview}) · 静默确认 {min(quiet_s, 0.55):.1f}/0.6s"
                else:
                    sub = f"已见播报({toast_preview}) · 等决策栏"
            else:
                sub = "动作播放中 · 监听播报"
        else:  # TURN_DECISION
            if ctx.pending_settle_after_action and has_act:
                busy = True
                sub = f"已见播报({toast_preview}) · 等结算" if toast_preview else "已见播报 · 等结算"
            elif ctx.saw_decision_ui_gone and not ctx.vitals_stable.is_stable:
                busy = True
                sub = f"决策栏恢复 · 稳定确认 {streak}/{min_f}"
            elif ctx.saw_decision_ui_gone:
                busy = True
                sub = "等待回合切换确认"
            else:
                sub = "等待本回合操作"

        return {
            "sub_status": sub,
            "busy": busy,
            "pending_toasts": pending_toasts,
            "quiet_elapsed_s": round(quiet_s, 2),
            "saw_ui_gone": bool(ctx.saw_decision_ui_gone),
            "vitals_streak": streak,
            "vitals_min_frames": min_f,
            "timing_ms": timing,
        }

    # ── 主推进入口 ──────────────────────────────────────────────────────────

    def step_observation(self, obs: FrameObservation) -> list[BattleEvent]:
        """纯观测驱动入口：不依赖 PIL.Image / OCR，可直接用于离线回放与单元测试。"""
        ctx = self._ctx
        ctx.last_probe = {
            "own_balls": obs.own_balls_raw,
            "opp_balls": obs.opp_balls_raw,
            "hud_diff": round(float(obs.hud_diff), 1),
            "scene": obs.scene.value,
        }
        if obs.raw_ocr_debug:
            ctx.last_ocr_raw = obs.raw_ocr_debug

        if ctx.phase == BattlePhase.MATCH_END:
            return []

        # 1. 全局退局宽限门控（避开首领化无 HUD 动画，胜负已分时 3 秒速退）
        if obs.hud_likely_present:
            ctx.no_hud_gate.reset(keep_max=True)
        elif ctx.phase not in (BattlePhase.IDLE, BattlePhase.LEAD_SELECT):
            ctx.no_hud_gate.start_if_inactive(obs.timestamp_s)
            # PVP 胜负按 4 点魔力值（lives == 0）判定，而非 6 只精灵阵亡数
            decided = (ctx.own.lives <= 0) or (ctx.opp.lives <= 0)
            end_threshold = 3.0 if decided else ctx.no_hud_end_seconds
            if ctx.no_hud_gate.reached(obs.timestamp_s, end_threshold):
                ctx.phase = BattlePhase.MATCH_END
                return [
                    MatchEnded(
                        turn=ctx.turn,
                        own_fainted=ctx.own.fainted_count,
                        opp_fainted=ctx.opp.fainted_count,
                    )
                ]

        # 2. 更新单调阵亡球滤波（仅在顶栏稳定且双侧球条均可见时采样）
        balls_stable = obs.hud_stable and obs.both_balls_visible
        ctx.own_balls.update(obs.own_balls_raw, is_stable=balls_stable)
        ctx.opp_balls.update(obs.opp_balls_raw, is_stable=balls_stable)

        # 3. 委派当前阶段处理器
        handler = self._handlers.get(ctx.phase)
        if handler is None:
            return []
        return handler.handle(ctx, obs)

    def step(
        self,
        img: Image.Image,
        *,
        frame_index: int,
        timestamp_s: float,
    ) -> list[BattleEvent]:
        """新主入口：输入单帧客户区画面，返回本帧产生的所有领域事件。"""
        ctx = self._ctx
        allow_static_skip = (
            ctx.turn > 0
            and ctx.phase == BattlePhase.TURN_DECISION
            and not ctx.pending_settle_after_action
            and ctx.skills_complete_for_active()
        )
        obs = self._extractor.extract(
            img,
            frame_index=frame_index,
            timestamp_s=timestamp_s,
            hint_phase=ctx.phase,
            has_lead_team=bool(ctx.lead_team),
            has_opp_lead_team=bool(ctx.opp_lead_team),
            active_own_name=ctx.own.name,
            own_team_names=[m.name for m in ctx.lead_team if getattr(m, "name", None)],
            need_skill_scan=not ctx.skills_complete_for_active(),
            allow_static_skip=allow_static_skip,
        )
        return self.step_observation(obs)

    def process_frame(
        self,
        img: Image.Image,
        *,
        frame_index: int,
        timestamp_s: float,
    ) -> TurnCommit | None:
        """向后兼容入口（供 eval_capture_fsm.py 等调用方使用）。"""
        for ev in self.step(img, frame_index=frame_index, timestamp_s=timestamp_s):
            if isinstance(ev, TurnCommitted):
                return ev.commit
        return None

    def flush_final(self, *, frame_index: int, timestamp_s: float) -> TurnCommit | None:
        """录屏或对局结束时，如果缓冲中还有最后一回合未提交的动作事件，强制落盘提交。"""
        ctx = self._ctx
        if ctx.turn > 0 and ctx.pending_settle_after_action and ctx.buffer.has_action():
            ev = ctx.emit_commit(frame_index=frame_index, timestamp_s=timestamp_s, is_opening=False)
            return ev.commit
        return None
