"""backend/ai/search — 搜索与批量推理（懒加载，零顶层 torch）。"""

from __future__ import annotations

import sys as _sys

_LAZY_SUBMODULES: dict[str, str] = {
    "mcts":           "backend.ai.search.mcts",
    "mcts_actions":   "backend.ai.search.mcts_actions",
    "mcts_agents":    "backend.ai.search.mcts_agents",
    "mcts_parallel":  "backend.ai.search.mcts_parallel",
    "evaluator":      "backend.ai.search.evaluator",
    "parallel_agent": "backend.ai.search.parallel_agent",
    "benchmark_mcts": "backend.ai.search.benchmark_mcts",
}

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "NUM_ACTIONS":                 ("backend.ai.search.mcts", "NUM_ACTIONS"),
    "MCTSNode":                    ("backend.ai.search.mcts", "MCTSNode"),
    "NetworkPolicyAgent":          ("backend.ai.search.mcts", "NetworkPolicyAgent"),
    "action_index_to_action":      ("backend.ai.search.mcts", "action_index_to_action"),
    "get_valid_actions":           ("backend.ai.search.mcts", "get_valid_actions"),
    "mcts_search":                 ("backend.ai.search.mcts", "mcts_search"),
    "policy_select_idx":           ("backend.ai.search.mcts", "policy_select_idx"),
    "PolicyValueEvaluator":        ("backend.ai.search.evaluator", "PolicyValueEvaluator"),
    "TorchEvaluator":              ("backend.ai.search.evaluator", "TorchEvaluator"),
    "QueuePolicyEvaluator":        ("backend.ai.search.evaluator", "QueuePolicyEvaluator"),
    "QueueModelEvaluator":         ("backend.ai.search.evaluator", "QueueModelEvaluator"),
    "BatchedInferenceServer":      ("backend.ai.search.evaluator", "BatchedInferenceServer"),
    "BatchedModelInferenceServer": ("backend.ai.search.evaluator", "BatchedModelInferenceServer"),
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
