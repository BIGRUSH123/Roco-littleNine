"""精灵头像与技能图标视觉匹配模块（基于 OpenCV + NumPy 零额外模型依赖）。"""

from backend.vision.index_builder import DEFAULT_INDEX_PATH, DEFAULT_META_PATH, build_vision_index
from backend.vision.matcher import MatchResult, VisionMatcher

__all__ = [
    "DEFAULT_INDEX_PATH",
    "DEFAULT_META_PATH",
    "MatchResult",
    "VisionMatcher",
    "build_vision_index",
]
