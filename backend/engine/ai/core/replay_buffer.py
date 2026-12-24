"""兼容别名：已迁入 backend.ai.training.replay_buffer。"""

import sys as _sys

import backend.ai.training.replay_buffer as _target

_sys.modules[__name__] = _target
