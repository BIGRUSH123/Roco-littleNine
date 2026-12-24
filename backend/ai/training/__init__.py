"""backend/ai/training — 离线/在线训练与自博弈管线（懒加载，零顶层 torch）。

  az/  AlphaZero 自博弈与门控训练管线
  ppo/ Spire PPO 管线
  bc/  行为克隆（BC）录制与预训练
"""

from __future__ import annotations

import sys as _sys

_LAZY_SUBMODULES: dict[str, str] = {
    "replay_buffer": "backend.ai.training.replay_buffer",
    "evaluate":      "backend.ai.training.evaluate",
    "fixed_rule":    "backend.ai.training.fixed_rule",
    "fixed_task":    "backend.ai.training.fixed_task",
    "run_logger":    "backend.ai.training.run_logger",
    "battle_log":    "backend.ai.training.battle_log",
    "baseline":      "backend.ai.training.baseline",
}

_lazy_cache: dict[str, object] = {}


def __getattr__(name: str) -> object:
    if name in _lazy_cache:
        return _lazy_cache[name]
    mod_path = _LAZY_SUBMODULES.get(name)
    if mod_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    __import__(mod_path)
    module = _sys.modules[mod_path]
    _lazy_cache[name] = module
    globals()[name] = module
    return module


__all__ = ["az", "ppo", "bc", *_LAZY_SUBMODULES.keys()]
