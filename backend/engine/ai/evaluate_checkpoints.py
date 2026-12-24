"""兼容别名：已迁入 backend.ai.training.evaluate。"""

import sys as _sys

import backend.ai.training.evaluate as _target

if __name__ == "__main__":
    _target.main()
else:
    _sys.modules[__name__] = _target
