"""backend/ai/datasets — 数据构建与加载脚本入口（不含超大静态 JSON）。"""

from __future__ import annotations

import sys as _sys

_LAZY_SUBMODULES: dict[str, str] = {
    "meta_teams":           "backend.ai.datasets.meta_teams",
    "build_from_reference": "backend.ai.datasets.build_from_reference",
    "role_from_reference":  "backend.ai.datasets.role_from_reference",
    "sprite_random_pool":   "backend.ai.datasets.sprite_random_pool",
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
