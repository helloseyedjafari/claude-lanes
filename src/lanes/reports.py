"""Each run's final message, saved as a markdown report per lane."""

from __future__ import annotations

import re
import time
from pathlib import Path

_STAMP_LENGTH = len("YYYYmmdd-HHMMSS")
_COLLISION_SUFFIX = re.compile(r"-(\d+)$")


def _lane_dir(state_dir: Path, lane_id: str) -> Path:
    return state_dir / "reports" / lane_id


def save_report(state_dir: Path, lane_id: str, text: str, tag: str, now: float) -> Path:
    """Write `text` to reports/<lane_id>/<local time>-<tag>.md and return the path.

    Two reports in the same second get -2, -3, ... rather than overwriting each other.
    """
    directory = _lane_dir(state_dir, lane_id)
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{tag}"
    attempt = 1
    while True:
        path = directory / (f"{stem}.md" if attempt == 1 else f"{stem}-{attempt}.md")
        try:
            with path.open("x", encoding="utf-8") as handle:
                handle.write(text)
        except FileExistsError:
            attempt += 1
            continue
        return path


def list_reports(state_dir: Path, lane_id: str) -> list[Path]:
    """The lane's reports, newest first."""
    directory = _lane_dir(state_dir, lane_id)
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.md"), key=_newest_key, reverse=True)


def _newest_key(path: Path) -> tuple[str, int, str]:
    # The timestamp sorts as text. Within one second a -N suffix means a later write.
    stem = path.stem
    suffix = _COLLISION_SUFFIX.search(stem)
    attempt = int(suffix.group(1)) if suffix else 1
    return stem[:_STAMP_LENGTH], attempt, stem
