"""backend/ai/models/spire — Spire PPO 世代模型、编码与向量环境服务（懒加载）。

顶层 import 不直接触发 torch 导入。
"""

from __future__ import annotations

import sys as _sys

_LAZY_SUBMODULES: dict[str, str] = {
    "spire_encoder":    "backend.ai.models.spire.spire_encoder",
    "spire_model":      "backend.ai.models.spire.spire_model",
    "spire_vec_server": "backend.ai.models.spire.spire_vec_server",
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
