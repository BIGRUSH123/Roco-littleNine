"""backend/vision/pipeline — 视觉感知、候选融合与事件驱动对局状态机管道。"""

from backend.vision.pipeline.abnormal_detector import AbnormalDetectResult, AbnormalIconDetector
from backend.vision.pipeline.extractor import FrameExtractor, RawSceneSignals, RuleSceneClassifier, SceneClassifier
from backend.vision.pipeline.fsm import BattleContext, BattleFlowFSM
from backend.vision.pipeline.fusion import (
    CandidateFusionScorer,
    FusionConfig,
    FusionResult,
    ScoredCandidate,
    arbitrate_ocr_vision,
)
from backend.vision.pipeline.inferer import TransitionInferer, parse_toast_lines, pick_primary_skill
from backend.vision.pipeline.stabilizer import ElapsedGate, MonotonicBallFilter, StableSignal
from backend.vision.pipeline.trait_detector import (
    DEFAULT_OPP_GROUND_STATUS_ROI,
    DEFAULT_OWN_GROUND_STATUS_ROI,
    DetectedGroundSlot,
    GroundStatusTraitDetector,
    GroundTraitDetectResult,
    SpriteTraitInfo,
    SpriteTraitRegistry,
)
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
    SideVitals,
    TurnCommit,
    TurnCommitted,
    TurnEventBuffer,
)

__all__ = [
    "AbnormalDetectResult",
    "AbnormalIconDetector",
    "BattleContext",
    "BattleEvent",
    "BattleFlowFSM",
    "BattlePhase",
    "CandidateFusionScorer",
    "CommittedBaseline",
    "DEFAULT_OPP_GROUND_STATUS_ROI",
    "DEFAULT_OWN_GROUND_STATUS_ROI",
    "DetectedGroundSlot",
    "ElapsedGate",
    "ForcedSwitchRequired",
    "FrameExtractor",
    "FrameObservation",
    "GroundStatusTraitDetector",
    "GroundTraitDetectResult",
    "FusionConfig",
    "FusionResult",
    "LeadTeamDetected",
    "MatchEnded",
    "MidturnStateChanged",
    "MonotonicBallFilter",
    "OwnSkillsUpdated",
    "RawSceneSignals",
    "RuleSceneClassifier",
    "SceneClassifier",
    "SceneKind",
    "ScoredCandidate",
    "SideSnapshot",
    "SideVitals",
    "SpriteTraitInfo",
    "SpriteTraitRegistry",
    "StableSignal",
    "TransitionInferer",
    "TurnCommit",
    "TurnCommitted",
    "TurnEventBuffer",
    "arbitrate_ocr_vision",
    "parse_toast_lines",
    "pick_primary_skill",
]
