"""backend/ai/service — 面向 API / 前端的在线适配层（懒加载，零顶层 torch）。"""

from __future__ import annotations

import sys as _sys

_LAZY_SUBMODULES: dict[str, str] = {
    "agent":         "backend.ai.service.agent",
    "advisor":       "backend.ai.service.advisor",
    "spire_advisor": "backend.ai.service.spire_advisor",
}

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "set_checkpoint":               ("backend.ai.service.agent", "set_checkpoint"),
    "PolicyAgent":                  ("backend.ai.service.agent", "PolicyAgent"),
    "NeuralMCTSAgent":              ("backend.ai.service.agent", "NeuralMCTSAgent"),
    "Advice":                       ("backend.ai.service.advisor", "Advice"),
    "advise_single":                ("backend.ai.service.advisor", "advise_single"),
    "advise":                       ("backend.ai.service.advisor", "advise"),
    "make_determinizations":        ("backend.ai.service.advisor", "make_determinizations"),
    "describe_action":              ("backend.ai.service.advisor", "describe_action"),
    "ActionRecommendation":         ("backend.ai.service.spire_advisor", "ActionRecommendation"),
    "DEFAULT_SPIRE_FOG_CHECKPOINT": ("backend.ai.service.spire_advisor", "DEFAULT_SPIRE_FOG_CHECKPOINT"),
    "LiveShadowBattle":             ("backend.ai.service.spire_advisor", "LiveShadowBattle"),
    "SpireAdvice":                  ("backend.ai.service.spire_advisor", "SpireAdvice"),
    "SpireAdvisor":                 ("backend.ai.service.spire_advisor", "SpireAdvisor"),
    "resolve_spire_checkpoint":     ("backend.ai.service.spire_advisor", "resolve_spire_checkpoint"),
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
