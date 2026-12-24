"""backend/ai/heuristic — 启发式 / 规则 AI 统一入口（懒加载）。

迁移期间暂转发至 backend.sim.*；后续分批物理迁入后保持接口不变。
注意：旧版 backend.sim.agent (v1) 已计划归档/废弃，不再纳入推荐入口。
"""

from __future__ import annotations

import sys as _sys

_LAZY_SUBMODULES: dict[str, str] = {
    "agent_v2":    "backend.ai.heuristic.agent_v2",
    "agent_v3":    "backend.ai.heuristic.agent_v3",
    "belief":      "backend.ai.heuristic.belief",
    "ev":          "backend.ai.heuristic.ev",
    "plan":        "backend.ai.heuristic.plan",
    "tactics":     "backend.ai.heuristic.tactics",
    "value":       "backend.ai.heuristic.value",
    "item_policy": "backend.ai.heuristic.item_policy",
    "experts":     "backend.ai.heuristic.experts",
}

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "RuleAgentV2":    ("backend.ai.heuristic.agent_v2", "RuleAgentV2"),
    "SpriteStrategy": ("backend.ai.heuristic.agent_v2", "SpriteStrategy"),
    "TeamStrategy":   ("backend.ai.heuristic.agent_v2", "TeamStrategy"),
    "RuleAgentV3":    ("backend.ai.heuristic.agent_v3", "RuleAgentV3"),
    "V3Params":       ("backend.ai.heuristic.agent_v3", "V3Params"),
}

_lazy_cache: dict[str, object] = {}


def __getattr__(name: str) -> object:
    if name in _lazy_cache:
        return _lazy_cache[name]
    if name in _LAZY_SUBMODULES:
        mod_path = _LAZY_SUBMODULES[name]
        __import__(mod_path)
        module = _sys.modules[mod_path]
        _lazy_cache[name] = module
        globals()[name] = module
        return module
    if name in _LAZY_ATTRS:
        mod_path, attr = _LAZY_ATTRS[name]
        __import__(mod_path)
        obj = getattr(_sys.modules[mod_path], attr)
        _lazy_cache[name] = obj
        globals()[name] = obj
        return obj
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = list(_LAZY_SUBMODULES.keys()) + list(_LAZY_ATTRS.keys())
