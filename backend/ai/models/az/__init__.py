"""backend/ai/models/az — AlphaZero / MCTS 世代模型、编码与词表（懒加载）。

顶层 import 不直接触发 torch 导入。
"""

from __future__ import annotations

import sys as _sys

_LAZY_IMPORTS: dict[str, tuple[str, tuple[str, ...]]] = {
    # model
    "EntityBottleneckNet":  ("backend.ai.models.az.model", ("EntityBottleneckNet",)),
    "ModularBattleNet":     ("backend.ai.models.az.model", ("ModularBattleNet",)),
    "ResidualBlock":        ("backend.ai.models.az.model", ("ResidualBlock",)),
    "MutualCrossAttention": ("backend.ai.models.az.model", ("MutualCrossAttention",)),
    # encoder
    "encode_battle_state":     ("backend.ai.models.az.encoder", ("encode_battle_state",)),
    "tokenize_effects":        ("backend.ai.models.az.encoder", ("tokenize_effects",)),
    "tokenize_effects_to_ids": ("backend.ai.models.az.encoder", ("tokenize_effects_to_ids",)),
    "tokenize_effect_dfs":     ("backend.ai.models.az.encoder", ("tokenize_effect_dfs",)),
    "MAX_SEQ_LEN":             ("backend.ai.models.az.encoder", ("MAX_SEQ_LEN",)),
    # vocab
    "ALL_TOKENS":   ("backend.ai.models.az.vocab", ("ALL_TOKENS",)),
    "VOCAB_SIZE":   ("backend.ai.models.az.vocab", ("VOCAB_SIZE",)),
    "VOCAB_TO_ID":  ("backend.ai.models.az.vocab", ("VOCAB_TO_ID",)),
    "ID_TO_VOCAB":  ("backend.ai.models.az.vocab", ("ID_TO_VOCAB",)),
    "VAL_NUMERIC":  ("backend.ai.models.az.vocab", ("VAL_NUMERIC",)),
    "get_token_id": ("backend.ai.models.az.vocab", ("get_token_id",)),
    "get_token":    ("backend.ai.models.az.vocab", ("get_token",)),
    "is_special":   ("backend.ai.models.az.vocab", ("is_special",)),
    "is_opcode":    ("backend.ai.models.az.vocab", ("is_opcode",)),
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
