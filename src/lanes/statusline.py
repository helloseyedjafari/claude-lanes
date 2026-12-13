"""`lanes statusline`: what Claude Code runs to draw its status line in every lane and the manager.

Claude Code hands the command a JSON document on stdin that holds its own context-window figure
(`context_window.used_percentage`), the one thing lanes cannot work out from a transcript: the
transcript does not say how big the window is. This records the figure in
`<state dir>/context/<lane id>.json`, where `lanes status` reads it, and prints a short line for the
status line itself.

It runs after nearly every message, so it imports only the standard library and does one small
write. It must never break a session: any failure is an empty line and nothing written.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from pathlib import Path

CONTEXT_DIR = "context"  # one `<lane id>.json` per lane, and `manager.json`


def context_path(state_dir: Path, lane_id: str) -> Path:
    """Where the status line of `lane_id`'s session records its context figure."""
    return state_dir / CONTEXT_DIR / f"{lane_id}.json"


def as_number(value: object) -> float | None:
    """`value` as a finite number, or None: a JSON `true`, a string or NaN is not a figure."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def run_statusline(stdin_text: str, environ: Mapping[str, str], now: float) -> str:
    """Record the context figure in `stdin_text` for the lane named by `environ`, and return the
    status line to print.

    Without `LANES_LANE` and `LANES_STATE_DIR` (not one of lanes' own sessions), or on any error,
    nothing is written and the line is empty: a session of the developer's own that somehow runs
    this command is left alone."""
    try:
        return _record(stdin_text, environ, now)
    except Exception:
        return ""


def _record(stdin_text: str, environ: Mapping[str, str], now: float) -> str:
    lane = environ.get("LANES_LANE")
    state_dir = environ.get("LANES_STATE_DIR")
    if not lane or not state_dir or lane in (".", "..") or Path(lane).name != lane:
        return ""
    data = json.loads(stdin_text)
    session_id = data.get("session_id") if isinstance(data, dict) else None
    if not isinstance(session_id, str) or not session_id:
        return ""
    window = data.get("context_window")
    window = window if isinstance(window, dict) else {}
    percentage = as_number(window.get("used_percentage"))
    size = as_number(window.get("context_window_size"))
    _write_atomically(
        context_path(Path(state_dir), lane),
        {
            "session_id": session_id,
            "used_percentage": percentage,
            "context_window_size": None if size is None else int(size),
            "at": now,
        },
    )
    return f"lanes · {lane}" if percentage is None else f"lanes · {lane} · context {round(percentage)}%"


def _write_atomically(path: Path, document: dict) -> None:
    """Replace `path` with `document` in one step: `lanes status` never reads half of it, and the
    temporary file (in the same folder, so the rename cannot cross a filesystem) is not left
    behind when the write fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(document), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
