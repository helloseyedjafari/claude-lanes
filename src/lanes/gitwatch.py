"""Read a branch head, so the daemon can tell when new commits have landed."""

from __future__ import annotations

import subprocess
from pathlib import Path

_GIT_TIMEOUT_SECONDS = 10.0


def branch_head(repo: Path, branch: str | None) -> str | None:
    """The commit `branch` (or HEAD, when None) points at in `repo`; None on any failure."""
    ref = branch or "HEAD"
    if ref.startswith("-"):
        return None  # never let a configured name be read as a git option
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", ref],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    head = done.stdout.strip()
    return head if done.returncode == 0 and head else None
