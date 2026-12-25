"""Allow `python -m backend.ai.benchmark`."""
from __future__ import annotations

from backend.ai.benchmark.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
