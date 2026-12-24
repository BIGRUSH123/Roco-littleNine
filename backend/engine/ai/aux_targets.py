"""兼容转发：已迁移至 backend.ai.shared.aux_targets。"""

from backend.ai.shared.aux_targets import (
    _FAINT_END,
    _FAINT_SOON,
    _FINAL_FAINTS,
    _HP_DROP_SOON,
    AUX_DIM,
    AUX_HORIZON,
    OPP_ACTION_DIM,
    OPP_ACTION_UNK,
    aux_layout,
    derive_aux_targets,
    derive_final_hp_targets,
    derive_opp_action_targets,
)

__all__ = [
    "AUX_DIM",
    "AUX_HORIZON",
    "OPP_ACTION_DIM",
    "OPP_ACTION_UNK",
    "_FAINT_END",
    "_FAINT_SOON",
    "_FINAL_FAINTS",
    "_HP_DROP_SOON",
    "aux_layout",
    "derive_aux_targets",
    "derive_final_hp_targets",
    "derive_opp_action_targets",
]
