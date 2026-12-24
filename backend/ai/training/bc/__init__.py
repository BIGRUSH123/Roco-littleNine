"""backend/ai/training/bc — 行为克隆（BC）录制与预训练管线（懒加载）。"""

from __future__ import annotations

import sys as _sys

_LAZY_SUBMODULES: dict[str, str] = {
    "bc_record":        "backend.ai.training.bc.bc_record",
    "bc_pretrain":      "backend.ai.training.bc.bc_pretrain",
    "dataset_temporal": "backend.ai.training.bc.dataset_temporal",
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
