"""Preserve the initial model independently of mutable best/latest checkpoints."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def preserve_initial_baseline(model, checkpoints_dir: str) -> tuple[Path, bool]:
    """Create M0 once, atomically; resuming a run never replaces its baseline."""
    directory = Path(checkpoints_dir)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / "model_rl_m0.pt"
    if destination.exists():
        return destination, False
    fd, temporary = tempfile.mkstemp(prefix=".m0-", suffix=".pt", dir=directory)
    os.close(fd)
    try:
        model.save(temporary)
        try:
            # Unlike replace(), a link cannot overwrite an existing M0, even
            # when two training invocations start concurrently.
            os.link(temporary, destination)
        except FileExistsError:
            return destination, False
        except PermissionError:
            # Windows policies/sandboxes may disallow hardlinks; fall back to
            # exclusive creation (O_CREAT|O_EXCL), which also never overwrites.
            try:
                out_fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                return destination, False
            try:
                with os.fdopen(out_fd, "wb") as dst, open(temporary, "rb") as src:
                    dst.write(src.read())
            except Exception:
                destination.unlink(missing_ok=True)
                raise
        return destination, True
    finally:
        Path(temporary).unlink(missing_ok=True)
