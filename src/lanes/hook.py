"""`lanes hook <Event>`: what Claude Code runs inside a lane session.

Each hook event becomes an event file in the inbox. On a lane's Stop, the hook first asks the
judge (a Haiku call, see `lanes.judge`) how the run ended, records the verdict in the event and
appends one line about it to `judge.log`.
It can also block the stop: when the judge says the run is waiting for the developer but the
message does not say so, or, when there is no verdict, when the message ends without a lanes marker.
Claude Code's continuation after a block is a new, usually short, message, so the blocked message
is kept in `<state_dir>/blocked/<lane>.md` and put in front of the continuation's message: the
report, the notes and the judge see the whole run's last words, not just the marker line.

When lanes takes over a developer's session it replays the conversation's last turn through this
hook with `LANES_TAKEOVER=1`: those Stop and StopFailure events are marked `taken_over` and never
blocked, since the turn ended long ago and there is nothing to continue.

The hook must never break a Claude session. Whatever goes wrong, it exits 0 with no output,
and the cause is appended to `hook-errors.log`.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import time
import traceback
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, assert_never

from lanes import inbox, paths
from lanes.config import DEFAULT_CLAUDE, DEFAULT_JUDGE_MODEL, RESERVED_ID
from lanes.machine import Event, EventKind
from lanes.protocol import (
    BLOCK_REASON,
    JUDGED_BLOCK_REASON,
    Outcome,
    Verdict,
    has_marker,
    last_marker,
)

if TYPE_CHECKING:
    from lanes.judge import Judgement

# `lanes.judge` (and with it subprocess) is imported only when a Stop is actually judged, so the
# other hook events stay as quick to start as they were.
JudgeFn = Callable[..., "Judgement"]

ERROR_LOG = "hook-errors.log"
BLOCKED_DIR = "blocked"  # one `<lane>.md` per lane whose Stop was blocked and has not continued yet
JUDGE_LOG = "judge.log"  # one line per judged stop: time, lane, verdict, reason

_KINDS = {
    "Stop": EventKind.STOP,
    "StopFailure": EventKind.STOP_FAILURE,
    "SessionStart": EventKind.SESSION_START,
    "UserPromptSubmit": EventKind.PROMPT_SUBMIT,
    "Notification": EventKind.NOTIFICATION,
}

_OK = (0, "")


def run_hook(
    event_name: str,
    stdin_text: str,
    env: Mapping[str, str],
    judge_fn: JudgeFn | None = None,
) -> tuple[int, str]:
    """Handle one hook call. Returns `(exit_code, stdout)`; the exit code is always 0.

    `judge_fn` stands in for `lanes.judge.judge`, for tests."""
    try:
        return _run(event_name, stdin_text, env, judge_fn)
    except Exception:
        _log(env, f"{event_name}: unexpected error\n{traceback.format_exc()}")
        return _OK


def _run(
    event_name: str, stdin_text: str, env: Mapping[str, str], judge_fn: JudgeFn | None
) -> tuple[int, str]:
    lane = env.get("LANES_LANE")
    if not lane:
        return _OK  # not a lane: nothing to record, not even a log line
    kind = _KINDS.get(event_name)
    if kind is None:
        return _OK
    try:
        data = json.loads(stdin_text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        _log(env, f"{event_name}: stdin is not a JSON object")
        return _OK
    state_dir = env.get("LANES_STATE_DIR")
    if not state_dir:
        raise RuntimeError("LANES_STATE_DIR is not set")

    root = Path(state_dir).expanduser()
    ev = _build_event(kind, lane, data)
    if env.get("LANES_TAKEOVER") == "1" and kind in (EventKind.STOP, EventKind.STOP_FAILURE):
        ev = dataclasses.replace(ev, taken_over=True)
    if _is_lane_stop(ev):
        ev = _continued(ev, env, root)
    if _is_run_end(ev):
        ev = dataclasses.replace(ev, verdict=_judged(ev, env, root, judge_fn))
        reason = _block_reason(ev, env)
        if reason is not None:
            _stash(ev, env, root)  # the continuation's Stop writes the event, with this in front
            return 0, json.dumps({"decision": "block", "reason": reason})
    inbox.write_event(root, ev)
    return _OK


def _is_lane_stop(ev: Event) -> bool:
    """A lane's Stop: the only event that keeps, reads or drops a blocked message. The manager is
    never blocked, so it never has one."""
    return ev.kind is EventKind.STOP and ev.lane != RESERVED_ID


def _stash_path(root: Path, lane: str) -> Path:
    return root / BLOCKED_DIR / f"{lane}.md"


def _continued(ev: Event, env: Mapping[str, str], root: Path) -> Event:
    """The Stop, with the message of the block it continues in front of its own message.

    A Stop that is not a continuation (`stop_hook_active` false) drops a stash left behind by a
    block whose continuation never came, such as a session that crashed. A continuation takes the
    stash (it is read, then deleted) and the event's message becomes `stash + blank line +
    continuation`. With no stash, a blank one, or one that cannot be read (logged), the message
    is its own. A blank continuation leaves the stash alone as the message.
    """
    path = _stash_path(root, ev.lane)
    stashed = ""
    try:
        if ev.stop_hook_active and path.is_file():
            stashed = path.read_text(encoding="utf-8")
    except Exception as exc:
        _log(env, f"Stop: could not read the blocked message in {path}: {type(exc).__name__}: {exc}")
    try:
        path.unlink(missing_ok=True)  # a stash that cannot be read must not linger either
    except Exception as exc:
        _log(env, f"Stop: could not delete the blocked message in {path}: {type(exc).__name__}: {exc}")
    if not stashed.strip():
        return ev
    if not ev.message.strip():
        return dataclasses.replace(ev, message=stashed)
    return dataclasses.replace(ev, message=f"{stashed}\n\n{ev.message}")


def _stash(ev: Event, env: Mapping[str, str], root: Path) -> None:
    """Keep the blocked message for the continuation's Stop. Atomic; never raises (a failure is
    logged, and the block still happens). A blank message is not kept."""
    if not ev.message.strip():
        return
    path = _stash_path(root, ev.lane)
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            tmp.write_text(ev.message, encoding="utf-8")
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    except Exception as exc:
        _log(env, f"Stop: could not keep the blocked message in {path}: {type(exc).__name__}: {exc}")


def _is_run_end(ev: Event) -> bool:
    """A lane's Stop with no background tasks or session crons: the one event the judge looks at.

    The manager's Stop is never judged or blocked, and a Stop while subagents, background tasks or
    scheduled crons (ScheduleWakeup, /loop, CronCreate) are still working is not the end of a run.
    """
    return (
        ev.kind is EventKind.STOP and ev.lane != RESERVED_ID and ev.background_tasks == 0
    )


def _judged(
    ev: Event, env: Mapping[str, str], state_dir: Path, judge_fn: JudgeFn | None
) -> Verdict:
    """What the judge says about the stop: UNJUDGED when it is off, has nothing to read, or could
    not answer.

    Every stop the judge was asked about gets a line in `judge.log`; an UNJUDGED answer also goes
    to `hook-errors.log` with its reason. A blank message is not sent and not logged. Never
    raises: the Stop must still be recorded."""
    if env.get("LANES_JUDGE") != "1" or not ev.message.strip():
        return Verdict.UNJUDGED
    verdict, reason = _ask(ev, env, state_dir, judge_fn)
    # Four fields on every line: an empty reason is written "-" so readers can split on spaces.
    _append(env, JUDGE_LOG, f"{ev.lane} {verdict} {_one_line(reason)[:300] or '-'}")
    if verdict is Verdict.UNJUDGED:
        _log(env, f"Stop: not judged: {reason}")
    return verdict


def _ask(
    ev: Event, env: Mapping[str, str], state_dir: Path, judge_fn: JudgeFn | None
) -> tuple[Verdict, str]:
    """Call the judge. Any failure, the judge's own or not, comes back as UNJUDGED with a reason."""
    try:
        claude = shlex.split(env.get("LANES_CLAUDE") or DEFAULT_CLAUDE)
    except ValueError as exc:
        return Verdict.UNJUDGED, f"LANES_CLAUDE cannot be split: {exc}"
    try:
        if judge_fn is None:
            from lanes.judge import judge as judge_fn
        result = judge_fn(
            ev.message,
            claude,
            env.get("LANES_JUDGE_MODEL") or DEFAULT_JUDGE_MODEL,
            env.get("LANES_DONE_PATTERN"),
            cwd=state_dir,
            protocol=env.get("LANES_PROTOCOL") == "1",
        )
        return result.verdict, result.reason
    except Exception as exc:
        return Verdict.UNJUDGED, f"the judge raised {type(exc).__name__}: {exc}"


def _block_reason(ev: Event, env: Mapping[str, str]) -> str | None:
    """Why lanes should block this Stop, or None to let it end.

    Only when the protocol is on and the stop is not already the continuation of a block. Never
    for a replayed stop (`taken_over`): its turn ended long ago and there is nothing to continue.
    A WAITING verdict blocks unless the message already ends in the WAITING marker; with no
    verdict, a message that ends without any marker (or done-pattern match) blocks, as before."""
    if env.get("LANES_PROTOCOL") != "1" or ev.stop_hook_active or ev.taken_over:
        return None
    match ev.verdict:
        case Verdict.WAITING:
            return None if last_marker(ev.message) is Outcome.WAITING else JUDGED_BLOCK_REASON
        case Verdict.UNJUDGED:
            return None if has_marker(ev.message, _done_pattern(env)) else BLOCK_REASON
        case Verdict.DONE | Verdict.NOTHING_TO_DO:
            return None
        case _:
            assert_never(ev.verdict)


def _done_pattern(env: Mapping[str, str]) -> re.Pattern[str] | None:
    """The lane's done pattern, compiled with `re.M`. An invalid one counts as no pattern."""
    raw = env.get("LANES_DONE_PATTERN")
    if not raw:
        return None
    try:
        return re.compile(raw, re.M)
    except Exception as exc:
        _log(env, f"ignoring invalid LANES_DONE_PATTERN {raw!r}: {exc}")
        return None


def _build_event(kind: EventKind, lane: str, data: dict[str, Any]) -> Event:
    common = {
        "kind": kind,
        "lane": lane,
        "ts": time.time(),
        "session_id": _opt_str(data.get("session_id")),
    }
    match kind:
        case EventKind.STOP:
            return Event(
                **common,
                message=_str(data.get("last_assistant_message")),
                stop_hook_active=bool(data.get("stop_hook_active")),
                background_tasks=_task_count(data.get("background_tasks"))
                + _task_count(data.get("session_crons")),
            )
        case EventKind.STOP_FAILURE:
            return Event(
                **common,
                error=_opt_str(data.get("error")),
                message=_str(data.get("last_assistant_message")),
            )
        case EventKind.SESSION_START:
            return Event(
                **common,
                source=_opt_str(data.get("source")),
                transcript_path=_opt_str(data.get("transcript_path")),
            )
        case EventKind.PROMPT_SUBMIT:
            return Event(**common, prompt=_opt_str(data.get("prompt")))
        case EventKind.NOTIFICATION:
            return Event(
                **common,
                message=_str(data.get("message")),
                notification_type=_opt_str(data.get("notification_type")),
            )
    raise ValueError(f"unmapped event kind {kind!r}")


def _task_count(value: object) -> int:
    """How many background tasks (or session crons) a Stop reports.

    A list counts its items. A value that is not a list (an unexpected shape) means tasks may be
    running, so it counts as one: lanes does not block a stop while tasks could be working.
    Absent or null means none.
    """
    if value is None:
        return 0
    return len(value) if isinstance(value, list) else 1


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _log(env: Mapping[str, str], text: str) -> None:
    """Append a timestamped entry to `hook-errors.log`. Never raises."""
    _append(env, ERROR_LOG, text)


def _append(env: Mapping[str, str], name: str, text: str) -> None:
    """Append a timestamped line to `<state dir>/<name>`. Never raises."""
    try:
        raw = env.get("LANES_STATE_DIR")
        root = Path(raw).expanduser() if raw else paths.state_dir()
        root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with open(root / name, "a", encoding="utf-8") as log:
            log.write(f"{stamp} {text.rstrip()}\n")
    except Exception:
        pass
