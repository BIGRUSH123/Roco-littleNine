"""兼容别名：已迁入 backend.ai.training.ppo.core。"""

import sys as _sys

import backend.ai.training.ppo.core as _target

_sys.modules[__name__] = _target
