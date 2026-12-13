"""What `lanes status` knows about a session beyond the daemon's saved state: when it last did
anything, whether it has gone quiet, how full its context is, and what Claude Code says it is doing.

Everything here only reads files Claude Code (and lanes' own status line) wrote, and none of it
raises: a file that is missing, half written or not what it should be is "unknown", never an error,
because `lanes status` has to work with the daemon stopped and with Claude Code's files in any state.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path

from lanes.state import LaneState
from lanes.statusline import as_number, context_path

# A running lane with no change to its transcript (or its subagents') for this long is flagged:
# a run can legitimately take hours, but not hours without a single message or tool result.
QUIET_AFTER_SECONDS = 15 * 60


class Activity(StrEnum):
    """Whether a lane's session is doing anything, for a lane that is running."""

    ACTIVE = "ACTIVE"  # running, and its transcript changed in the last 15 minutes
    QUIET = "QUIET"  # running, but nothing has changed for 15 minutes or more
    UNREAD = "UNREAD"  # running, but its transcript cannot be found
    NOT_RUNNING = "NOT_RUNNING"  # every other state: there is no run to be quiet about


def _read_json(path: Path) -> dict | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def project_folders(projects_dir: Path) -> list[Path]:
    """The per-project folders of Claude Code's `projects/` folder, where the transcripts are.

    `lanes status` lists them once and hands the list to every `last_activity` call: it is polled
    every few seconds, and the listing does not depend on the session."""
    try:
        return [folder for folder in projects_dir.iterdir() if folder.is_dir()]
    except OSError:
        return []


def last_activity(
    session_id: str, projects_dir: Path, folders: Sequence[Path] | None = None
) -> float | None:
    """When the session last changed, in epoch seconds: the newest modification time of its
    transcript, `<folder>/<id>.jsonl`, and of its subagents' transcripts anywhere under
    `<folder>/<id>/subagents/`. None when there is no transcript.

    The subagents count because a session that waits for them writes nothing itself for as long as
    they work, and it is not stuck. The folder is not known (it is the session's directory with its
    separators turned into dashes), so every project folder is looked in: those of `folders` when
    the caller listed them already (`project_folders`), else those of `projects_dir`."""
    if not session_id or Path(session_id).name != session_id or session_id in (".", ".."):
        return None
    if folders is None:
        folders = project_folders(projects_dir)
    newest: float | None = None
    for folder in folders:
        paths = [folder / f"{session_id}.jsonl"]
        try:
            paths.extend((folder / session_id / "subagents").rglob("*.jsonl"))
        except OSError:
            pass
        for path in paths:
            mtime = _mtime(path)
            if mtime is not None and (newest is None or mtime > newest):
                newest = mtime
    return newest


def activity(state: str, run_state: str | None, last: float | None, now: float) -> Activity:
    """How a lane's session is doing. A lane is running when its state is RUNNING, or when it is
    STOPPING and the run it is stopping after is RUNNING (the stop waits for that run's turn to
    end, and a run that has gone quiet is exactly what the developer wants to see then)."""
    running = state == LaneState.RUNNING or (
        state == LaneState.STOPPING and run_state == LaneState.RUNNING
    )
    if not running:
        return Activity.NOT_RUNNING
    if last is None:
        return Activity.UNREAD
    return Activity.QUIET if now - last >= QUIET_AFTER_SECONDS else Activity.ACTIVE


def context_percent(state_dir: Path, lane_id: str, session_id: str | None) -> int | None:
    """How full the context window of `session_id` is, as a rounded percentage, from the figure
    the lane's status line recorded. None when it recorded none, or when the figure it recorded
    belongs to another session: after a `/clear` or a relaunch the old figure stays in the file
    until the new session's status line first runs, and must not be shown for the new session."""
    if not session_id:
        return None
    record = _read_json(context_path(state_dir, lane_id))
    if record is None or record.get("session_id") != session_id:
        return None
    percentage = as_number(record.get("used_percentage"))
    return None if percentage is None else round(percentage)


def manager_session(state_dir: Path, last_launch: float | None) -> str | None:
    """The session id of the manager's open session, from the context file its own status line
    wrote, when that was written at or after `last_launch`. The manager's saved state holds no
    session id, and a file from before the latest launch is an earlier session's. None when the
    launch time is not known, or there is no usable file."""
    if last_launch is None:
        return None
    record = _read_json(context_path(state_dir, "manager"))
    if record is None:
        return None
    written = as_number(record.get("at"))
    session_id = record.get("session_id")
    if written is None or written < last_launch or not isinstance(session_id, str) or not session_id:
        return None
    return session_id


def session_records(sessions_dir: Path) -> dict[str, dict]:
    """Claude Code's session records (`<pid>.json`) by the session id each one holds.

    Read without checking that the process is alive: this is for display, and Claude Code removes
    a record when its session exits. A session id with more than one record (a crash left an old
    one beside the resumed session's) takes the most recently written."""
    try:
        paths = list(sessions_dir.glob("*.json"))
    except OSError:
        return {}
    found = []
    for path in paths:
        record = _read_json(path)
        session_id = record.get("sessionId") if record is not None else None
        written = _mtime(path)
        if record is None or not isinstance(session_id, str) or not session_id or written is None:
            continue
        found.append((written, path.name, session_id, record))
    found.sort(key=lambda item: item[:2])
    return {session_id: record for _, _, session_id, record in found}
