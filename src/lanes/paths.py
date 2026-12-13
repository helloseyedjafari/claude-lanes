"""Where lanes keeps its configuration and its state."""

from __future__ import annotations

import os
from pathlib import Path

STATE_SUBDIRS = ("inbox", "replies", "reports")


def _env(name: str) -> str | None:
    """An environment variable's value, with empty counting as unset."""
    return os.environ.get(name) or None


def config_path() -> Path:
    """`$LANES_CONFIG`, else `$XDG_CONFIG_HOME/lanes/config.toml`, else `~/.config/lanes/config.toml`."""
    if override := _env("LANES_CONFIG"):
        return Path(override).expanduser()
    base = Path(_env("XDG_CONFIG_HOME") or "~/.config").expanduser()
    return base / "lanes" / "config.toml"


def state_dir() -> Path:
    """`$LANES_STATE_DIR`, else `$XDG_STATE_HOME/lanes`, else `~/.local/state/lanes`.

    The directory and its `inbox/`, `replies/` and `reports/` subdirectories are created.
    """
    if override := _env("LANES_STATE_DIR"):
        root = Path(override).expanduser()
    else:
        base = Path(_env("XDG_STATE_HOME") or "~/.local/state").expanduser()
        root = base / "lanes"
    for sub in STATE_SUBDIRS:
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root
