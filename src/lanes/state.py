"""The daemon's state: enums for every multi-state concept, the records, and their store."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path


class LaneState(StrEnum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    WAITING_ON_YOU = "WAITING_ON_YOU"
    DONE = "DONE"
    NOTHING_TO_DO = "NOTHING_TO_DO"
    LIMITED = "LIMITED"
    RETRYING = "RETRYING"  # stopped on an API error; lanes types `try again` at `until`
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    CRASHED = "CRASHED"
    # One of the developer's own Claude sessions holds the lane's place (see `LaneRecord.hold`).
    # The lane has no session of its own yet, and it is not mid-run: lanes types nothing anywhere.
    OUTSIDE = "OUTSIDE"


# States in which a run is in progress. lanes never types into a lane that is mid-run, except
# `continue` into a LIMITED one and `try again` into a RETRYING one (a pausing or stopping one
# too: its turn has ended).
MID_RUN = frozenset(
    {
        LaneState.RUNNING,
        LaneState.WAITING_ON_YOU,
        LaneState.LIMITED,
        LaneState.RETRYING,
        LaneState.STOPPING,
    }
)


class StopTarget(StrEnum):
    """What a STOPPING lane becomes when its run ends."""

    PAUSE = "PAUSE"
    STOP = "STOP"
    REMOVE = "REMOVE"


class OutsidePlan(StrEnum):
    """What lanes does about the developer's open session that holds a lane's place."""

    TAKE_OVER = "TAKE_OVER"  # close it when its turn ends and resume the conversation in the lane
    WAIT = "WAIT"  # leave it alone; start the lane's own session once the developer has closed it


class OutsideStatus(StrEnum):
    """How the developer's session that holds a lane's place is, as `outside.watch` sees it."""

    GONE = "GONE"  # the session has exited, or the record no longer describes that session
    IDLE = "IDLE"  # open, and its turn has ended
    BUSY = "BUSY"  # open and doing something (or lanes cannot tell right now)
    # The session is gone, but another live session has its conversation open (the developer
    # reopened it): lanes waits for that one to close too, and never closes it itself.
    ELSEWHERE = "ELSEWHERE"


class SessionKind(StrEnum):
    """What kind of Claude Code session the developer has open, as its record's `kind` says."""

    INTERACTIVE = "interactive"  # one the developer typed into, in a terminal
    # One that runs under Claude Code's background-session service (`claude agents`): it has no
    # terminal to signal, and is ended with `claude stop <job id>`.
    BACKGROUND = "bg"


class ClosePhase(StrEnum):
    """How far lanes is with closing the developer's session for a take-over."""

    OPEN = "OPEN"  # lanes has not signalled it
    SIGNALLED = "SIGNALLED"  # lanes sent SIGTERM; the session has `CLOSE_TIMEOUT_SECONDS` to exit
    OVERDUE = "OVERDUE"  # it was still open after that, and the notice went out


class Takeover(StrEnum):
    """Where a lane is with carrying on the developer's conversation that lanes closed."""

    NONE = "NONE"  # nothing of the developer's conversation is pending
    RESUMING = "RESUMING"  # the lane's next launch resumes `LaneRecord.takeover_id`
    # Resumed. How that conversation last ended is being read and replayed as a Stop; a prompt
    # typed into the lane first means that turn is over and the replayed Stop is stale.
    REPLAY_PENDING = "REPLAY_PENDING"


@dataclass
class OutsideHold:
    """The developer's open session that an OUTSIDE lane is waiting for."""

    plan: OutsidePlan
    pid: int
    proc_start: str  # `ps -o lstart=` of `pid`, whitespace-collapsed: tells a reused pid apart
    session_id: str
    name: str
    # When the process started, as Claude Code's record says (epoch seconds; 0.0 when it did not
    # say). Compared with `ps` in the C locale, it tells a reused pid apart whatever locale
    # `proc_start` was written in.
    started_at: float = 0.0
    # The daemon's: how far the closing of the session is, and when lanes sent SIGTERM (meaningful
    # once `close` is not OPEN).
    close: ClosePhase = ClosePhase.OPEN
    signalled_at: float = 0.0
    # How the session is ended: SIGTERM for an interactive one, `claude stop <job_id>` for a
    # background one. A hold saved before background sessions were known has neither field, and
    # is an interactive session.
    kind: SessionKind = SessionKind.INTERACTIVE
    job_id: str = ""  # the background session's job id, the argument of `claude stop`


class ManagerState(StrEnum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    IDLE = "IDLE"
    BUSY = "BUSY"  # working on a turn
    WAITING = "WAITING"  # its turn ended with background work still running (it waits to push)
    RETRYING = "RETRYING"  # its turn ended on an API error; lanes types `try again` at `retry_at`


@dataclass
class LaneRecord:
    lane_id: str
    state: LaneState
    since: float
    note: str = ""
    until: float | None = None
    next_command: str | None = None
    session_id: str | None = None
    last_message: str = ""
    wake_pending: bool = False
    last_wake: float = 0.0
    stop_target: StopTarget | None = None
    # While STOPPING, what the run itself is doing (RUNNING, WAITING_ON_YOU, LIMITED or RETRYING);
    # None otherwise.
    run_state: LaneState | None = None
    runs: int = 0
    # The start timeout has been reported for this STARTING spell. It only means something
    # inside one spell: every state change resets it.
    start_overdue: bool = False
    # A PAUSED lane's session has a turn open (the developer typed into it, or Claude Code resumed
    # on its own). A resume types `/clear`, so it waits for the turn to end. Like `start_overdue`
    # it only means something inside one spell: every state change resets it.
    turn_open: bool = False
    # API errors in a row, for the retry backoff: 0 after a normal Stop or a new run. `retried_at`
    # is when lanes (or the developer) last retried; a failure within ten minutes of it continues
    # the streak, a later one starts it again.
    failures: int = 0
    retried_at: float = 0.0
    # The developer's session an OUTSIDE lane waits for; None in every other state.
    hold: OutsideHold | None = None
    # The developer's conversation a take-over carries on, and how far it is (see `Takeover`).
    # `takeover_id` is that conversation's id while `takeover` is not NONE, and "" otherwise.
    takeover: Takeover = Takeover.NONE
    takeover_id: str = ""


@dataclass
class ManagerRecord:
    state: ManagerState
    since: float
    last_clear_day: str | None = None
    last_launch: float = 0.0
    typed_at: float = 0.0  # when lanes last typed into it (0: never)
    # The manager's own retry after an API error, as a lane's `until`, `failures` and `retried_at`:
    # `retry_at` is set only while RETRYING.
    retry_at: float | None = None
    failures: int = 0
    retried_at: float = 0.0


@dataclass
class DaemonState:
    lanes: dict[str, LaneRecord]
    manager: ManagerRecord
    heads: dict[str, str]
    idle_notified: dict[str, bool]
    pending_notifications: list[str]

    @classmethod
    def empty(cls) -> DaemonState:
        return cls(
            lanes={},
            manager=ManagerRecord(state=ManagerState.STOPPED, since=0.0),
            heads={},
            idle_notified={},
            pending_notifications=[],
        )


def _lane_record(raw: dict) -> LaneRecord:
    stop_target = raw.get("stop_target")
    run_state = raw.get("run_state")
    hold = raw.get("hold")
    if hold is not None:
        hold = OutsideHold(
            **{
                **hold,
                "plan": OutsidePlan(hold["plan"]),
                "close": ClosePhase(hold.get("close", ClosePhase.OPEN)),
                "kind": SessionKind(hold.get("kind", SessionKind.INTERACTIVE)),
            }
        )
    return LaneRecord(
        **{
            **raw,
            "state": LaneState(raw["state"]),
            "stop_target": None if stop_target is None else StopTarget(stop_target),
            "run_state": None if run_state is None else LaneState(run_state),
            "hold": hold,
            "takeover": Takeover(raw.get("takeover", Takeover.NONE)),
        }
    )


def _manager_record(raw: dict) -> ManagerRecord:
    return ManagerRecord(**{**raw, "state": ManagerState(raw["state"])})


class StateStore:
    """`state.json`, read whole and written atomically."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> DaemonState:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return DaemonState.empty()
        return DaemonState(
            lanes={lane_id: _lane_record(rec) for lane_id, rec in raw["lanes"].items()},
            manager=_manager_record(raw["manager"]),
            heads=raw["heads"],
            idle_notified=raw["idle_notified"],
            pending_notifications=raw["pending_notifications"],
        )

    def save(self, s: DaemonState) -> None:
        """Write to a temp file in the same directory, then `os.replace` it into place."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(asdict(s), indent=2, sort_keys=True) + "\n"
        fd, tmp = tempfile.mkstemp(
            dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise


# What the CLI tells the daemon about the developer's open sessions, as JSON: lane id to hold.
# Only what the CLI knows travels; the daemon fills in `close` and `signalled_at`.
_HOLD_KEYS = ("plan", "pid", "proc_start", "session_id", "name", "started_at", "kind", "job_id")
# Text from a CLI that predates background sessions lacks these two: it describes an interactive
# session.
_OPTIONAL_HOLD_KEYS = frozenset({"kind", "job_id"})


def holds_to_json(holds: Mapping[str, OutsideHold]) -> str:
    return json.dumps(
        {
            lane_id: {
                "plan": str(hold.plan),
                "pid": hold.pid,
                "proc_start": hold.proc_start,
                "session_id": hold.session_id,
                "name": hold.name,
                "started_at": hold.started_at,
                # Only a background hold carries these: a daemon from before background sessions
                # reads an interactive hold as it always has, and refuses only what it cannot end.
                **(
                    {"kind": str(hold.kind), "job_id": hold.job_id}
                    if hold.kind is SessionKind.BACKGROUND
                    else {}
                ),
            }
            for lane_id, hold in holds.items()
        },
        sort_keys=True,
    )


def holds_from_json(text: str) -> dict[str, OutsideHold]:
    """Read `holds_to_json` text back. Raises ValueError, naming the lane, on anything else:
    the daemon refuses to start on a hold it cannot trust rather than guess."""
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError("holds must be a JSON object of lane id to hold")
    return {lane_id: _hold_from_json(lane_id, hold) for lane_id, hold in raw.items()}


def _hold_from_json(lane_id: str, raw: object) -> OutsideHold:
    if not isinstance(raw, dict):
        raise ValueError(f"hold for {lane_id!r} must be an object")
    required = set(_HOLD_KEYS) - _OPTIONAL_HOLD_KEYS
    if not required <= set(raw) <= set(_HOLD_KEYS):
        optional = ", ".join(sorted(_OPTIONAL_HOLD_KEYS))
        raise ValueError(
            f"hold for {lane_id!r} must have the keys {', '.join(_HOLD_KEYS)} "
            f"(only {optional} may be left out)"
        )
    try:
        plan = OutsidePlan(raw["plan"])
    except ValueError:
        raise ValueError(f"hold for {lane_id!r} has an unknown plan {raw['plan']!r}") from None
    pid = raw["pid"]
    if not isinstance(pid, int) or isinstance(pid, bool):
        raise ValueError(f"hold for {lane_id!r} has a pid that is not an integer")
    for key in ("proc_start", "session_id", "name"):
        if not isinstance(raw[key], str):
            raise ValueError(f"hold for {lane_id!r} has a {key} that is not text")
    started_at = raw["started_at"]
    if not isinstance(started_at, int | float) or isinstance(started_at, bool):
        raise ValueError(f"hold for {lane_id!r} has a started_at that is not a number")
    try:
        kind = SessionKind(raw.get("kind", SessionKind.INTERACTIVE))
    except ValueError:
        raise ValueError(f"hold for {lane_id!r} has an unknown kind {raw['kind']!r}") from None
    job_id = raw.get("job_id", "")
    if not isinstance(job_id, str):
        raise ValueError(f"hold for {lane_id!r} has a job_id that is not text")
    return OutsideHold(
        plan=plan,
        pid=pid,
        proc_start=raw["proc_start"],
        session_id=raw["session_id"],
        name=raw["name"],
        started_at=float(started_at),
        kind=kind,
        job_id=job_id,
    )
