"""兼容转发：已迁移至 backend.ai.shared.determinism。"""

from backend.ai.shared.determinism import _reexec_argv, ensure_hash_seed

__all__ = ["_reexec_argv", "ensure_hash_seed"]
