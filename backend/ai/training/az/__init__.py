"""backend/ai/training/az — AlphaZero 训练管线（懒加载）。"""

from __future__ import annotations

import sys as _sys

_LAZY_SUBMODULES: dict[str, str] = {
    "selfplay":        "backend.ai.training.az.selfplay",
    "selfplay_worker": "backend.ai.training.az.selfplay_worker",
    "learner":         "backend.ai.training.az.learner",
    "gating":          "backend.ai.training.az.gating",
    "cli":             "backend.ai.training.az.cli",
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


__all__ = list(_LAZY_SUBMODULES.keys())
