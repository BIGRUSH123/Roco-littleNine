"""兼容别名：已迁入 backend.ai.training.ppo.agents。"""

import sys as _sys

import backend.ai.training.ppo.agents as _target

_sys.modules[__name__] = _target
