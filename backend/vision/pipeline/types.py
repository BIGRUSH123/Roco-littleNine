"""backend/vision/pipeline/types.py — 视觉追踪管道的纯数据协议（观测帧、状态快照与领域事件）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from scripts import hud_ocr


class BattlePhase(str, Enum):
    IDLE = "IDLE"
    LEAD_SELECT = "LEAD_SELECT"
    TURN_DECISION = "TURN_DECISION"
    ACTION_RESOLVING = "ACTION_RESOLVING"
    FORCED_SWITCH = "FORCED_SWITCH"
    MATCH_END = "MATCH_END"


class SceneKind(str, Enum):
    """单帧界面分类结果（与具体识别手段解耦，未来可直接替换为轻量分类模型）。"""

    NO_HUD = "NO_HUD"
    LEAD_SELECT = "LEAD_SELECT"
    BATTLE_DECISION = "BATTLE_DECISION"
    BATTLE_ANIMATION = "BATTLE_ANIMATION"


@dataclass(frozen=True)
class SideVitals:
    """单帧顶栏识别出的单侧瞬时状态。"""

    name: str | None = None
    raw_name: str = ""
    is_leader_tag: bool = False
    hp: int | None = None
    max_hp: int | None = None
    hp_pct: float | None = None
    energy: int | None = None
    abnormals: dict[str, int] | None = None
    marks: dict[str, int] | None = None
    statuses: dict[str, int] | None = None
    traits: dict[str, int] | None = None


@dataclass
class SideSnapshot:
    """状态机持续维护的单侧最新快照（对外可序列化）。"""

    name: str | None = None
    raw_name: str = ""
    hp: int | None = None
    max_hp: int | None = None
    hp_pct: float | None = None
    energy: int | None = None
    fainted_count: int = 0
    abnormals: dict[str, int] | None = None
    marks: dict[str, int] | None = None
    statuses: dict[str, int] | None = None
    traits: dict[str, int] | None = None

    @property
    def lives(self) -> int:
        return max(0, 4 - self.fainted_count)

    def copy(self) -> SideSnapshot:
        return SideSnapshot(
            name=self.name,
            raw_name=self.raw_name,
            hp=self.hp,
            max_hp=self.max_hp,
            hp_pct=self.hp_pct,
            energy=self.energy,
            fainted_count=self.fainted_count,
            abnormals=dict(self.abnormals) if self.abnormals is not None else None,
            marks=dict(self.marks) if self.marks is not None else None,
            statuses=dict(self.statuses) if self.statuses is not None else None,
            traits=dict(self.traits) if self.traits is not None else None,
        )


@dataclass(frozen=True)
class CommittedBaseline:
    """最近一次提交回合时的基线快照，供语义推断器对比变化。"""

    turn: int
    own: SideSnapshot
    opp: SideSnapshot
    own_leader_evolved: bool = False
    opp_leader_evolved: bool = False


@dataclass
class TurnEventBuffer:
    """单回合内累积的播报事件去重缓冲。"""

    own_skills: list[hud_ocr.RecognizedActionToast] = field(default_factory=list)
    opp_skills: list[hud_ocr.RecognizedActionToast] = field(default_factory=list)
    own_switches: list[str] = field(default_factory=list)
    opp_switches: list[str] = field(default_factory=list)
    own_traits: list[str] = field(default_factory=list)
    opp_traits: list[str] = field(default_factory=list)
    own_items: list[str] = field(default_factory=list)
    opp_items: list[str] = field(default_factory=list)
    own_evolved_to: str | None = None
    opp_evolved_to: str | None = None

    def add_toast(self, toast: hud_ocr.RecognizedActionToast) -> bool:
        """去重写入一条播报事件；返回是否为本回合新增事件。"""
        if toast.kind == "skill" and toast.skill_name:
            target = self.own_skills if toast.side == "own" else self.opp_skills
            for idx, prev in enumerate(target):
                if prev.skill_name == toast.skill_name:
                    if (prev.energy_cost is None and toast.energy_cost is not None) or (
                        not prev.is_counter and toast.is_counter
                    ):
                        target[idx] = toast
                    return False
            target.append(toast)
            return True

        if toast.kind == "switch" and toast.switch_target:
            target = self.own_switches if toast.side == "own" else self.opp_switches
            if not target or target[-1] != toast.switch_target:
                target.append(toast.switch_target)
                return True
            return False

        if toast.kind == "trait" and toast.trait_name:
            target = self.own_traits if toast.side == "own" else self.opp_traits
            if toast.trait_name not in target:
                target.append(toast.trait_name)
                return True
            return False

        if toast.kind == "item" and toast.skill_name:
            target = self.own_items if toast.side == "own" else self.opp_items
            if toast.skill_name not in target:
                target.append(toast.skill_name)
                return True
            return False

        return False

    def has_action(self) -> bool:
        return bool(
            self.own_skills
            or self.opp_skills
            or self.own_switches
            or self.opp_switches
            or self.own_evolved_to
            or self.opp_evolved_to
        )

    def clear(self) -> None:
        self.own_skills.clear()
        self.opp_skills.clear()
        self.own_switches.clear()
        self.opp_switches.clear()
        self.own_traits.clear()
        self.opp_traits.clear()
        self.own_items.clear()
        self.opp_items.clear()
        self.own_evolved_to = None
        self.opp_evolved_to = None


@dataclass
class TurnCommit:
    """回合结算提交载荷，可直接喂给 LiveShadowBattle 的 simulate_turn + sync。"""

    turn: int
    timestamp_s: float
    frame_index: int
    own: SideSnapshot
    opp: SideSnapshot
    own_skill: str | None = None
    own_skill_cost: int | None = None
    own_switched_to: str | None = None
    own_fainted_delta: int = 0
    own_evolved_to: str | None = None
    opp_skill: str | None = None
    opp_skill_cost: int | None = None
    opp_is_counter: bool = False
    opp_switched_to: str | None = None
    opp_fainted_delta: int = 0
    traits: list[str] = field(default_factory=list)
    commit_reason: str = ""
    step_payload: dict[str, Any] | None = None
    sync_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FrameObservation:
    """单帧纯净观测结果：只表达当前帧看到了什么，不携带跨帧状态。"""

    frame_index: int
    timestamp_s: float
    scene: SceneKind
    hud_diff: float
    own_balls_raw: int | None = None
    opp_balls_raw: int | None = None
    own: SideVitals = field(default_factory=SideVitals)
    opp: SideVitals = field(default_factory=SideVitals)
    toasts: tuple[hud_ocr.RecognizedActionToast, ...] = ()
    decision_ui_ready: bool = False
    corner_energy: int | None = None
    ocr_ran: bool = False
    lead_team: tuple[hud_ocr.RecognizedSprite, ...] = ()
    opp_lead_team: tuple[hud_ocr.RecognizedSprite, ...] = ()
    scanned_own_skills: tuple[hud_ocr.RecognizedSkill, ...] = ()
    raw_ocr_debug: dict[str, list[str]] = field(default_factory=dict)

    @property
    def hud_stable(self) -> bool:
        return self.hud_diff < 12.0

    @property
    def hud_likely_present(self) -> bool:
        return (self.own_balls_raw is not None) or (self.opp_balls_raw is not None) or self.top_bar_detected

    @property
    def both_balls_visible(self) -> bool:
        return (self.own_balls_raw is not None) and (self.opp_balls_raw is not None)

    @property
    def top_bar_detected(self) -> bool:
        return bool(
            self.own.name
            and self.own.hp is not None
            and self.opp.name
            and self.opp.hp_pct is not None
        )


# ── 状态机对外发布的领域事件（供 auto_tracker 等消费方统一 match 分发） ─────────


@dataclass(frozen=True)
class LeadTeamDetected:
    lead_team: tuple[hud_ocr.RecognizedSprite, ...]
    opp_lead_team: tuple[hud_ocr.RecognizedSprite, ...]


@dataclass(frozen=True)
class TurnCommitted:
    commit: TurnCommit


@dataclass(frozen=True)
class OwnSkillsUpdated:
    sprite_name: str
    skills: tuple[str | None, ...]


@dataclass(frozen=True)
class MidturnStateChanged:
    reason: Literal["进化后重算", "敌方首领化重算", "道具后重算", "敌方愿力后重算", "补读能量后重算"]
    evolved_to: str | None = None
    opp_evolved_to: str | None = None
    mark_item_used: bool = False
    mark_opp_wish_used: bool = False


@dataclass(frozen=True)
class ForcedSwitchRequired:
    turn: int
    fainted_name: str | None = None


@dataclass(frozen=True)
class MatchEnded:
    turn: int
    own_fainted: int
    opp_fainted: int


BattleEvent = (
    LeadTeamDetected
    | TurnCommitted
    | OwnSkillsUpdated
    | MidturnStateChanged
    | ForcedSwitchRequired
    | MatchEnded
)
