"""兼容转发：已迁移至 backend.ai.service.agent（透明模块别名，兼容 monkeypatch）。"""

import sys as _sys

import backend.ai.service.agent as _target

_sys.modules[__name__] = _target
