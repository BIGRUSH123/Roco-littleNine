"""兼容转发：已迁移至 backend.ai.service.advisor（透明模块别名，兼容 monkeypatch）。"""

import sys as _sys

import backend.ai.service.advisor as _target

_sys.modules[__name__] = _target
