"""兼容转发：已迁移至 backend.ai.shared.history。"""

from backend.ai.shared.history import (
    _OPP,
    _OWN,
    HIST_ACTION_UNK,
    HIST_FEAT_DIM,
    _fill_one_side,
    _opp_fields,
    _own_fields,
    _per_turn_first,
    build_history_arrays,
)

__all__ = [
    "HIST_ACTION_UNK",
    "HIST_FEAT_DIM",
    "_OPP",
    "_OWN",
    "_fill_one_side",
    "_opp_fields",
    "_own_fields",
    "_per_turn_first",
    "build_history_arrays",
]
