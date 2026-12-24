"""backend/engine/ai/core — 向后兼容门面（所有实现已迁入 backend/ai/）。

保留懒加载以防止 Windows multiprocessing.spawn 子进程循环重入。
"""

import sys as _sys

_LAZY_IMPORTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "ModularBattleNet": ("backend.ai.models.az.model", ("ModularBattleNet",)),
    "ResidualBlock": ("backend.ai.models.az.model", ("ResidualBlock",)),
    "MutualCrossAttention": ("backend.ai.models.az.model", ("MutualCrossAttention",)),
    "encode_battle_state": ("backend.ai.models.az.encoder", ("encode_battle_state",)),
    "tokenize_effects": ("backend.ai.models.az.encoder", ("tokenize_effects",)),
    "tokenize_effects_to_ids": ("backend.ai.models.az.encoder", ("tokenize_effects_to_ids",)),
    "tokenize_effect_dfs": ("backend.ai.models.az.encoder", ("tokenize_effect_dfs",)),
    "MAX_SEQ_LEN": ("backend.ai.models.az.encoder", ("MAX_SEQ_LEN",)),
    "PolicyValueEvaluator": ("backend.ai.search.evaluator", ("PolicyValueEvaluator",)),
    "TorchEvaluator": ("backend.ai.search.evaluator", ("TorchEvaluator",)),
    "QueuePolicyEvaluator": ("backend.ai.search.evaluator", ("QueuePolicyEvaluator",)),
    "QueueModelEvaluator": ("backend.ai.search.evaluator", ("QueueModelEvaluator",)),
    "BatchedInferenceServer": ("backend.ai.search.evaluator", ("BatchedInferenceServer",)),
    "BatchedModelInferenceServer": ("backend.ai.search.evaluator", ("BatchedModelInferenceServer",)),
    "INFERENCE_STOP": ("backend.ai.search.evaluator", ("INFERENCE_STOP",)),
    "NUM_ACTIONS": ("backend.ai.search.mcts", ("NUM_ACTIONS",)),
    "MCTSNode": ("backend.ai.search.mcts", ("MCTSNode",)),
    "NetworkPolicyAgent": ("backend.ai.search.mcts", ("NetworkPolicyAgent",)),
    "action_index_to_action": ("backend.ai.search.mcts", ("action_index_to_action",)),
    "get_valid_actions": ("backend.ai.search.mcts", ("get_valid_actions",)),
    "mcts_search": ("backend.ai.search.mcts", ("mcts_search",)),
    "policy_select_idx": ("backend.ai.search.mcts", ("policy_select_idx",)),
    "DEFAULT_DRAW_MARGIN": ("backend.ai.shared.outcome", ("DEFAULT_DRAW_MARGIN",)),
    "DEFAULT_EVAL_MAX_TURNS": ("backend.ai.shared.outcome", ("DEFAULT_EVAL_MAX_TURNS",)),
    "DEFAULT_SELFPLAY_MAX_TURNS": ("backend.ai.shared.outcome", ("DEFAULT_SELFPLAY_MAX_TURNS",)),
    "battle_outcome_a": ("backend.ai.shared.outcome", ("battle_outcome_a",)),
    "eval_score_for_candidate": ("backend.ai.shared.outcome", ("eval_score_for_candidate",)),
    "format_reason_counts": ("backend.ai.shared.outcome", ("format_reason_counts",)),
    "ALL_TOKENS": ("backend.ai.models.az.vocab", ("ALL_TOKENS",)),
    "VOCAB_SIZE": ("backend.ai.models.az.vocab", ("VOCAB_SIZE",)),
    "VOCAB_TO_ID": ("backend.ai.models.az.vocab", ("VOCAB_TO_ID",)),
    "ID_TO_VOCAB": ("backend.ai.models.az.vocab", ("ID_TO_VOCAB",)),
    "VAL_NUMERIC": ("backend.ai.models.az.vocab", ("VAL_NUMERIC",)),
    "get_token_id": ("backend.ai.models.az.vocab", ("get_token_id",)),
    "get_token": ("backend.ai.models.az.vocab", ("get_token",)),
    "is_special": ("backend.ai.models.az.vocab", ("is_special",)),
    "is_opcode": ("backend.ai.models.az.vocab", ("is_opcode",)),
    "is_condition": ("backend.ai.models.az.vocab", ("is_condition",)),
}

_lazy_cache: dict[str, object] = {}


def __getattr__(name: str) -> object:
    if name in _lazy_cache:
        return _lazy_cache[name]
    info = _LAZY_IMPORTS.get(name)
    if info is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_path, attrs = info
    __import__(mod_path)
    module = _sys.modules[mod_path]
    for attr in attrs:
        obj = getattr(module, attr)
        _lazy_cache[attr] = obj
        globals()[attr] = obj
    return _lazy_cache[name]


__all__ = list(_LAZY_IMPORTS.keys())
