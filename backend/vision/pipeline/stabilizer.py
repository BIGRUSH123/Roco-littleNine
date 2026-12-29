"""backend/vision/pipeline/stabilizer.py — 视觉时序去抖与时间门控通用原语。

将原本散落在 BattleFlowFSM 中的帧计数、时间差计算与单调滤波统一收口为小而纯的组件。
"""

from __future__ import annotations

from collections import deque
from typing import Generic, TypeVar

T = TypeVar("T")


class MonotonicBallFilter:
    """稳定帧 + 3 帧中值 + 单调非递减阵亡球滤波器，屏蔽红色特效瞬时跳变与偶发漏检。"""

    def __init__(self, window: int = 3, max_fainted: int = 4) -> None:
        self._buf: deque[int] = deque(maxlen=max(1, window))
        self._value: int = 0
        self._max_fainted = max_fainted

    @property
    def value(self) -> int:
        return self._value

    def reset(self) -> None:
        self._buf.clear()
        self._value = 0

    def update(self, raw: int | None, *, is_stable: bool) -> int:
        if raw is None or not is_stable:
            return self._value
        clamped = max(0, min(self._max_fainted, int(raw)))
        self._buf.append(clamped)
        if len(self._buf) >= 2:
            med = int(sorted(self._buf)[len(self._buf) // 2])
            if med > self._value:
                self._value = med
        return self._value


class StableSignal(Generic[T]):
    """连续 min_frames 帧观测一致才判定为稳定，替代散落的 *_same_count 计数器。"""

    def __init__(self, min_frames: int = 2) -> None:
        self._min_frames = max(1, min_frames)
        self._last: T | None = None
        self._count: int = 0

    @property
    def count(self) -> int:
        return self._count

    @property
    def current(self) -> T | None:
        return self._last

    @property
    def is_stable(self) -> bool:
        return self._last is not None and self._count >= self._min_frames

    def update(self, value: T) -> bool:
        if value == self._last:
            self._count += 1
        else:
            self._last = value
            self._count = 1
        return self.is_stable

    def reset_streak(self) -> None:
        self._count = 0

    def clear(self) -> None:
        self._last = None
        self._count = 0


class ElapsedGate:
    """可重置的单调时间门控，统一管理宽限期、静默期与节流间隔。"""

    def __init__(self) -> None:
        self._since_s: float | None = None
        self._max_elapsed_s: float = 0.0

    @property
    def active(self) -> bool:
        return self._since_s is not None

    @property
    def max_elapsed_s(self) -> float:
        return self._max_elapsed_s

    def start_if_inactive(self, now_s: float) -> None:
        if self._since_s is None:
            self._since_s = now_s

    def mark(self, now_s: float) -> None:
        self._since_s = now_s

    def elapsed(self, now_s: float) -> float:
        if self._since_s is None:
            return 0.0
        dt = max(0.0, now_s - self._since_s)
        if dt > self._max_elapsed_s:
            self._max_elapsed_s = dt
        return dt

    def reached(self, now_s: float, threshold_s: float) -> bool:
        return self._since_s is not None and self.elapsed(now_s) >= threshold_s

    def reset(self, *, keep_max: bool = False) -> None:
        self._since_s = None
        if not keep_max:
            self._max_elapsed_s = 0.0
