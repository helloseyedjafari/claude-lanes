"""The daemon: feeds hook events, CLI commands and one-second ticks to the state machine, and
executes the actions it returns (typing into tmux sessions, saving reports, launching and killing
sessions).

`startup()` takes the lock and reconciles `state.json` with the tmux sessions that are alive.
`step()` is one iteration of the loop, and `run_forever()` calls it once a second. The state
machine never touches I/O, so everything with a side effect happens here.
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import datetime
import fcntl
import json
import logging
import os
import shlex
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from lanes import inbox, outside
from lanes.config import RESERVED_ID, Config, ConfigError, Lane, Project, load_config
from lanes.gitwatch import branch_head
from lanes.keepawake import KeepAwake, desired_hold, on_ac_power
from lanes.launcher import (
    lane_argv,
    lane_env,
    manager_argv,
    manager_env,
    write_hooks_settings,
)
from lanes.machine import (
    Action,
    CloseOutside,
    Command,
    CommandKind,
    Event,
    EventKind,
    JudgeLastTurn,
    Kill,
    Launch,
    Notify,
    SaveReport,
    Step,
    TickContext,
    Type,
    manager_on_event,
    manager_on_tick,
    on_command,
    on_event,
    on_tick,
    outside_note,
    project_idle,
)
from lanes.paths import STATE_SUBDIRS
from lanes.protocol import Verdict
from lanes.reports import save_report
from lanes.state import (
    MID_RUN,
    DaemonState,
    LaneRecord,
    LaneState,
    ManagerRecord,
    ManagerState,
    ClosePhase,
    OutsideHold,
    OutsidePlan,
    OutsideStatus,
    SessionKind,
    StateStore,
    StopTarget,
    Takeover,
    holds_from_json,
)
from lanes.tmux import Tmux, TmuxError, clean_env

LOCK_FILE = "daemon.lock"
PID_FILE = "daemon.pid"
LOG_FILE = "daemon.log"
STATE_FILE = "state.json"

_MANAGER = RESERVED_ID
_AC_REFRESH_SECONDS = 60.0
_LOCK_ATTEMPTS = 3  # a `lanes status` holds the lock for an instant; a second try gets past it
_LOCK_RETRY_SECONDS = 0.05
# How long lanes holds back for a manager that is WAITING (its turn ended with background work
# running: the skill's 90 s wait before a push, maybe a retry), counted from when lanes last typed
# into it. Within it, nothing more is typed into the manager and a stop waits; after it, a WAITING
# manager counts as idle (it is running some long job of its own).
_PUSH_HOLD_SECONDS = 240.0
# How long a stop waits for the manager once the lanes have settled (or since lanes last typed
# into it, if later): long enough for the push the manager is waiting to send.
_STOP_GRACE_SECONDS = _PUSH_HOLD_SECONDS
_MANAGER_START_SECONDS = 90.0  # as long as a lane gets by default
_LOG_EVERY_SECONDS = 60.0  # an error that repeats every step is logged this often
_REPLAY_LIMIT = 3  # a Type that fails is undone and tried again this many times, then given up
_MANAGER_TURN_SECONDS = 30.0  # a line typed to the manager should have started a turn by then
_NOTIFY_PREFIX = "(lanes) notify: "
_NOTIFY_MAX = 1000  # the longest line typed to the manager
_PROMPT_MAX = 200  # how much of an unanswered prompt the note and the push quote
_FOUND_NOTE = "found a running session; state unknown"
_SETTLED = frozenset({LaneState.STOPPED, LaneState.PAUSED, LaneState.CRASHED})
_NEEDS_ALIVE = frozenset({CommandKind.RESUME, CommandKind.RESTART, CommandKind.DROP})
_WHOLE_DAEMON = frozenset({CommandKind.STOP, CommandKind.STOP_NOW})
# These make sense for one lane only: what a project's lanes would each do is not one answer.
_LANE_ONLY = frozenset(
    {CommandKind.DROP, CommandKind.NEXT, CommandKind.POKE, CommandKind.RESTART}
)
# The command strings the inbox accepts for a lane. `remove` is the machine's own: only a reload
# of the config removes a lane.
_LANE_COMMANDS = {kind.value: kind for kind in CommandKind if kind is not CommandKind.REMOVE}

# `spawn(argv, env, stdin_text)`: start a process and not wait for it.
Spawn = Callable[[list[str], dict[str, str], str], None]


class _Presence(StrEnum):
    """Whether a session that a Type failed on is still there."""

    PRESENT = "PRESENT"
    GONE = "GONE"
    UNKNOWN = "UNKNOWN"  # tmux could not be asked


class Phase(StrEnum):
    """Where the daemon is in its life. One value, so a stop and a SIGTERM cannot both be 'on'."""

    RUNNING = "RUNNING"  # the normal state
    STOPPING = "STOPPING"  # a graceful stop is in progress: the lanes are finishing their runs
    STOPPING_NOW = "STOPPING_NOW"  # `stop --now`: the sessions are killed, nothing is waited for
    STOPPED = "STOPPED"  # the stop completed: `run_forever` returns
    EXITING = "EXITING"  # SIGTERM: `run_forever` returns, and the lanes keep running


_STOPPING = frozenset({Phase.STOPPING, Phase.STOPPING_NOW})
_ACTIVE = frozenset({Phase.RUNNING, *_STOPPING})


class AlreadyRunning(SystemExit):
    """Another daemon holds the lock. A `SystemExit`, so a caller that ignores it just exits."""


def lock_held(state_dir: Path) -> bool:
    """True when a daemon holds the lock in `state_dir`. Creates nothing."""
    try:
        fd = os.open(Path(state_dir) / LOCK_FILE, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def read_pid(state_dir: Path) -> int | None:
    """The pid the daemon wrote at startup; None when there is none."""
    try:
        return int((Path(state_dir) / PID_FILE).read_text().strip())
    except (OSError, ValueError):
        return None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _unstop(rec: LaneRecord, now: float) -> LaneRecord:
    """A STOPPING lane back to what its run was doing: the machine's `resume` of a pending pause.

    `until` stays, so a limit or API-error retry that was waiting is not lost.
    """
    return dataclasses.replace(
        rec,
        state=rec.run_state or LaneState.RUNNING,
        since=now,
        stop_target=None,
        run_state=None,
        start_overdue=False,
    )


def _notification_line(pending: list[str]) -> tuple[int, str]:
    """How many pending entries go out now, and the one line that tells the manager.

    A run of notifications becomes `(lanes) notify: <a> | <b> | ...`. Any other entry (a `/clear` that waited for the manager to start) goes alone: it has to take
    effect before anything is typed after it. An empty line means the entries say nothing.
    """
    if not pending:
        return 0, ""
    if not pending[0].startswith(_NOTIFY_PREFIX):
        return 1, _one_line(pending[0])
    count, texts = 0, []
    for entry in pending:
        if not entry.startswith(_NOTIFY_PREFIX):
            break
        count += 1
        if text := _one_line(entry[len(_NOTIFY_PREFIX) :]):
            texts.append(text)
    return count, _NOTIFY_PREFIX + " | ".join(texts) if texts else ""


@dataclass
class _Pass:
    """What one `step()` works with."""

    now: float
    alive: set[str]  # tmux sessions that exist, adjusted for the Launch and Kill actions queued
    known: bool = True  # False when tmux could not be read: `alive` is empty, not a fact
    actions: list[Action] = field(default_factory=list)
    finished: set[str] = field(default_factory=set)  # lanes whose run ended DONE in this step
    ticked: dict[str, LaneRecord | ManagerRecord] = field(default_factory=dict)
    # The record each lane had before the first step of this pass that queued a Type for it, and
    # the events applied to the lane since (a failed Type puts the record back and replays them).
    undo: dict[str, LaneRecord | ManagerRecord] = field(default_factory=dict)
    replay: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Lanes whose record must stay as this pass left it even if a Type fails: something after the
    # snapshot already acted outside the record (a Kill, a Launch, a saved report, a cancelled stop)
    # and a restore plus replay would undo or repeat it.
    frozen: set[str] = field(default_factory=set)
    late: bool = False  # the events being applied came from the drain just before the Types
    command: dict[str, Any] | None = None  # the inbox body of the command being run
    command_id: str | None = None  # the command being run, if someone is waiting for its reply
    # lane -> (command id, the reply line) for a Type that a command queued: a failed Type
    # rewrites that line, since the command did not do what the line says
    command_typed: dict[str, tuple[str, str]] = field(default_factory=dict)
    replies: list[tuple[str, bool, str]] = field(default_factory=list)  # (command id, ok, message)


class Daemon:
    def __init__(
        self,
        config_path: Path,
        state_dir: Path,
        tmux: Tmux,
        lanes_cmd: list[str],
        clock: Callable[[], float] = time.time,
        keep_awake: KeepAwake | None = None,
        holds: Mapping[str, OutsideHold] | None = None,
        sessions_dir: Path | None = None,
        spawn: Spawn | None = None,
    ) -> None:
        """`holds` are the developer's open sessions that hold a lane's place, by lane id: at
        startup, each lane that would launch becomes OUTSIDE instead (see `_reconcile`).
        `sessions_dir` is where Claude Code keeps its session records; `spawn` starts the
        `lanes hook` that classifies a taken-over conversation (both are for tests)."""
        self.config_path = Path(config_path)
        self.state_dir = Path(state_dir)
        self.tmux = tmux
        self.lanes_cmd = list(lanes_cmd)
        self.clock = clock
        self.keep_awake = keep_awake if keep_awake is not None else KeepAwake()
        self.phase = Phase.RUNNING
        self._holds = dict(holds or {})
        self._sessions_dir = (
            Path(sessions_dir) if sessions_dir is not None else outside.claude_sessions_dir()
        )
        self._spawn: Spawn = spawn if spawn is not None else self._popen
        self._children: list[subprocess.Popen[bytes]] = []  # started by `_popen`, not yet reaped

        self._store = StateStore(self.state_dir / STATE_FILE)
        self._state = DaemonState.empty()
        self._saved: str | None = None
        self._cfg: Config | None = None
        self._settings: Path | None = None
        self._lock_fd: int | None = None
        self._log = logging.getLogger(f"lanes.daemon.{id(self)}")
        self._log.propagate = False
        self._handler: logging.Handler | None = None

        self._term_installed = False
        self._old_term: Any = None  # the SIGTERM handler `startup` replaced
        self._signals: collections.deque[dict[str, Any]] = collections.deque()
        self._carry: list[dict[str, Any]] = []  # inbox items read too late for this step
        self._carry_finished: set[str] = set()  # runs that ended in the late drain
        self._deferred: list[dict[str, Any]] = []  # commands waiting for tmux to be readable
        self._retiring: dict[str, Lane] = {}  # removed from the config, finishing their run
        self._last_poll: dict[str, float] = {}
        self._settled_since: float | None = None  # when every lane had settled, during a stop
        self._slow_start: float | None = None  # the `since` of the manager spell already logged
        self._type_notified: set[str] = set()  # lanes the manager was told about a failed Type
        # Failed Types per session since one last went through: how often the record was put back
        # for another try. Above `_REPLAY_LIMIT` the daemon has given up and said so.
        self._type_failures: dict[str, int] = {}
        # When lanes last typed into the manager and no PROMPT_SUBMIT has said a turn started.
        self._manager_typed_at: float | None = None
        self._logged: dict[str, float] = {}  # when a repeating error was last logged, by key
        self._on_ac = True
        self._ac_read_at: float | None = None

    # --- lifecycle -----------------------------------------------------------------------

    @property
    def cfg(self) -> Config:
        assert self._cfg is not None, "startup() has not run"
        return self._cfg

    def startup(self) -> None:
        """Take the lock, load everything, reconcile with tmux, and process the inbox backlog.

        SIGTERM is taken from here on, so one that arrives during startup also ends the daemon the
        clean way: `run_forever` sees the request before its first step. `close` gives the
        handler back.
        """
        self._install_term_handler()
        try:
            self._take_lock()
        except BaseException:
            self._restore_term_handler()
            raise
        try:
            self._open_log()
            self._cfg = load_config(self.config_path)
            self._state = self._store.load()
            # What a daemon that died left in `inbox/processing/` was read but maybe never saved:
            # it goes before everything in the inbox.
            self._carry = inbox.recover(self.state_dir)
            self._settings = write_hooks_settings(self.state_dir, self.lanes_cmd)
            self._reconcile(self.clock())
            self._save()  # `lanes start` reads this as soon as the first reply comes
        except BaseException:
            self.close()
            raise
        self._log.info("daemon started (pid %d)", os.getpid())
        try:
            self.step()
        except Exception:
            self._log.exception("the first step failed")

    def close(self) -> None:
        """Release the keep-awake hold and the lock, and give SIGTERM back. Safe to call twice."""
        self.keep_awake.release()
        if self._lock_fd is not None:
            if read_pid(self.state_dir) == os.getpid():
                (self.state_dir / PID_FILE).unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None
        if self._handler is not None:
            self._log.removeHandler(self._handler)
            self._handler.close()
            self._handler = None
        self._restore_term_handler()

    def run_forever(self, interval: float = 1.0) -> int:
        """Step once per `interval` until a stop completes or SIGTERM arrives. Returns 0.

        SIGTERM ends the daemon and nothing else: the step in progress finishes (and saves the
        state), what only this process remembers is handed back to the inbox, then the lock and
        the keep-awake hold are let go. No further step runs, so nothing is typed, launched or
        killed after the signal, and the next daemon finds the lanes where they were.
        `lanes stop --now` is what kills them.
        """
        old_hup = signal.signal(signal.SIGHUP, lambda *_: self._queue_command("reload"))
        try:
            while self.phase in _ACTIVE:
                try:
                    self.step()
                except Exception:
                    self._log.exception("step failed")
                if self.phase not in _ACTIVE:
                    break
                time.sleep(interval)
            if self.phase is Phase.EXITING:
                self._log.info("SIGTERM: the daemon exits and the lanes keep running")
                self._leave()
            return 0
        finally:
            if old_hup is not None:  # None: a handler installed outside Python
                signal.signal(signal.SIGHUP, old_hup)
            self.close()  # gives SIGTERM back too

    def _install_term_handler(self) -> None:
        if not self._term_installed:
            self._old_term = signal.signal(signal.SIGTERM, lambda *_: self._request_exit())
            self._term_installed = True

    def _restore_term_handler(self) -> None:
        if self._term_installed:
            self._term_installed = False
            if self._old_term is not None:  # None: a handler installed outside Python
                signal.signal(signal.SIGTERM, self._old_term)

    def _leave(self) -> None:
        """Before a SIGTERM exit: hand back what only this process remembers, and do nothing else.

        SIGTERM ends the daemon and changes nothing about the lanes, so no step runs here: a tick
        would type into a lane or launch a session. The late drain keeps what is not for a lane the
        tick touched in memory for the next step; commands waiting for tmux are in memory too. All
        of it goes back into the inbox, each item as its own file with its id intact, in the order
        the next step would have taken it: the deferred commands (the oldest), the carried items,
        then whatever arrived on disk since the last drain. The next daemon drains them in that
        order. The copies in `inbox/processing/` are acknowledged once that is done.

        The wakes that were only in memory are kept too (see `_hand_back`), and the state is saved.
        """
        pending = [*self._deferred, *self._carry, *inbox.drain(self.state_dir)]
        self._deferred, self._carry = [], []
        self._hand_back(pending)
        try:
            self._persist()
        except Exception:
            self._log.exception("cannot save the state")

    def _hand_back(self, bodies: list[dict[str, Any]]) -> None:
        """Write inbox items back as files, in order, and remember the wakes that were in memory.

        A run that ended in the late drain is a wake-up for the lanes that `wake_after` it, which
        the next tick would have turned into `wake_pending`. That is not an inbox item, so it is
        set on their records here, and the caller saves the state.
        """
        for body in bodies:
            try:
                inbox.write_body(self.state_dir, body)
            except OSError:
                self._log.exception("cannot hand an inbox item back; it is lost: %r", body)
        finished, self._carry_finished = self._carry_finished, set()
        for lane_id, rec in list(self._state.lanes.items()):
            lane = self._lane(lane_id)
            if lane is not None and finished.intersection(lane.wake_after):
                self._state.lanes[lane_id] = dataclasses.replace(rec, wake_pending=True)

    def _request_exit(self) -> None:
        """Called from a signal handler: only change the phase; the loop does the rest.

        A stop that has completed already handed back what it held, so it stays STOPPED.
        """
        if self.phase is not Phase.STOPPED:
            self.phase = Phase.EXITING

    def _queue_command(self, command: str) -> None:
        """Called from a signal handler: queue a command, with nobody to reply to."""
        self._signals.append(
            {"type": "command", "id": None, "command": command, "target": None, "text": None}
        )

    def _take_lock(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for sub in STATE_SUBDIRS:
            (self.state_dir / sub).mkdir(exist_ok=True)
        fd = os.open(self.state_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
        for attempt in range(_LOCK_ATTEMPTS):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == _LOCK_ATTEMPTS - 1:
                    os.close(fd)
                    raise AlreadyRunning("lanes daemon already running") from None
                time.sleep(_LOCK_RETRY_SECONDS)
        self._lock_fd = fd
        (self.state_dir / PID_FILE).write_text(f"{os.getpid()}\n")

    def _open_log(self) -> None:
        handler = logging.FileHandler(self.state_dir / LOG_FILE, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self._log.addHandler(handler)
        self._log.setLevel(logging.INFO)
        self._handler = handler

    # --- startup reconcile ---------------------------------------------------------------

    def _reconcile(self, now: float) -> None:
        """Make `state.json` agree with the sessions that are alive, launching what is missing."""
        cfg, state = self.cfg, self._state
        alive = self.tmux.sessions()
        pass_ = _Pass(now=now, alive=set(alive))

        for lane in cfg.lanes():
            rec = state.lanes.setdefault(lane.id, LaneRecord(lane.id, LaneState.STOPPED, now))
            if lane.id in alive:
                if rec.state is LaneState.STOPPED:
                    # An old run's message must not be saved as DROPPED by a later `lanes drop`.
                    state.lanes[lane.id] = dataclasses.replace(
                        rec,
                        state=LaneState.WAITING_ON_YOU,
                        since=now,
                        note=_FOUND_NOTE,
                        last_message="",
                    )
            elif rec.state in MID_RUN:
                # No session, but the run may have ended while the daemon was down, and its Stop
                # is in the inbox. The first step applies the backlog; only a lane that is still
                # mid-run after that is marked CRASHED, by the tick.
                continue
            elif rec.state is LaneState.OUTSIDE:
                # It has no session of its own and is not meant to: the developer's session holds
                # its place. The tick looks at that session; once it is gone the lane launches.
                continue
            elif rec.state not in (LaneState.PAUSED, LaneState.CRASHED):
                if lane.id in self._holds:
                    # The developer's own session is open where this lane would start.
                    self._hold(lane.id, rec, self._holds[lane.id], now)
                    continue
                # A new STARTING spell: an earlier spell's start-timeout report doesn't carry over.
                state.lanes[lane.id] = dataclasses.replace(
                    rec,
                    state=LaneState.STARTING,
                    since=now,
                    start_overdue=False,
                    note="" if rec.start_overdue else rec.note,
                )
                pass_.actions.append(Launch(lane.id))

        self._holds = {}  # each hold is for the start that was asked about it, and no later one

        configured = {lane.id for lane in cfg.lanes()}
        for lane_id in [name for name in state.lanes if name not in configured]:
            pass_.actions.append(Kill(lane_id))
            del state.lanes[lane_id]

        manager = state.manager
        if _MANAGER in alive:
            # A manager still STARTING stays so: its SessionStart is in the inbox if it came.
            if manager.state is ManagerState.STOPPED:
                state.manager = dataclasses.replace(manager, state=ManagerState.IDLE, since=now)
        else:
            state.manager = dataclasses.replace(
                manager, state=ManagerState.STARTING, since=now, last_launch=now, retry_at=None
            )
            pass_.actions.append(Launch(_MANAGER))

        self._execute(pass_)

    # --- the step ------------------------------------------------------------------------

    def step(self) -> None:
        """One iteration: inbox, ticks, actions, notifications, keep-awake, save, stop check."""
        now = self.clock()
        p = _Pass(now=now, alive=set(), finished=set(self._carry_finished))
        self._carry_finished.clear()
        try:
            p.alive = set(self.tmux.sessions())
        except TmuxError as exc:
            p.known = False
            self._log.error("cannot read the tmux sessions; no ticks this step: %s", exc)
        try:
            self._phase("inbox", self._handle_inbox, p)
            if p.known:
                self._phase("tick", self._tick, p)
            self._phase("project idle check", self._check_idle, p)
            self._phase("late events", self._take_late_events, p)
            self._phase("actions", self._execute, p)
            self._phase("hooks", self._reap_children, p)
            self._phase("notifications", self._flush_notifications, p)
            self._phase("keep-awake", self._update_keep_awake, now)
            self._phase("stop check", self._finish_stop, p)
        finally:
            try:
                self._persist()
            except Exception:
                self._log.exception("cannot save the state")
            self._send_replies(p)  # after the save: a reply means the state file is current

    def _phase(self, name: str, run: Callable[..., None], *args: Any) -> None:
        """Run one phase of the step. A failure is logged, and the other phases still run."""
        try:
            run(*args)
        except Exception:
            self._log.exception("the %s phase failed", name)

    # -- phase 1: the inbox

    def _handle_inbox(self, p: _Pass) -> None:
        """Apply every event, then every command, each in the order they were written.

        Items carried over from the last step's late drain come before the new ones, deferred
        commands before the other commands, and commands queued by a signal last.
        """
        items = [*self._carry, *inbox.drain(self.state_dir)]
        self._carry = []
        commands = [*self._deferred]
        self._deferred = []
        for body in items:
            kind = body.get("type")
            if kind == "event":
                self._guarded(f"event {body.get('kind')}", self._on_event_body, p, body)
            elif kind == "command":
                commands.append(body)
            else:
                self._log.warning("ignoring an inbox item of type %r", kind)
        while self._signals:
            commands.append(self._signals.popleft())
        for body in commands:
            self._guarded(f"command {body.get('command')}", self._on_command_body, p, body)

    def _guarded(self, what: str, handler: Callable[..., None], p: _Pass, body: dict) -> None:
        try:
            handler(p, body)
        except Exception:
            self._log.exception("failed to handle %s", what)

    def _on_event_body(self, p: _Pass, body: dict[str, Any]) -> None:
        try:
            event = Event.from_json(body)
        except (ValueError, TypeError) as exc:
            self._log.warning("dropping an unreadable event (%s): %r", exc, body)
            return
        if event.lane == _MANAGER:
            self._state.manager = manager_on_event(
                self._state.manager, event, p.now, self.cfg.manager.retry_api_errors
            )
            if event.kind in (EventKind.PROMPT_SUBMIT, EventKind.STOP, EventKind.STOP_FAILURE):
                self._manager_typed_at = None  # a turn ran: the line lanes typed was taken
            if event.kind is EventKind.PROMPT_SUBMIT and (event.prompt or "").startswith(
                _NOTIFY_PREFIX.strip()
            ):
                # The manager takes the notice now (it may have been queued behind a turn): its
                # wait before the push, and so the hold, count from here.
                self._state.manager = dataclasses.replace(self._state.manager, typed_at=p.now)
            return
        lane = self._lane(event.lane)
        rec = self._state.lanes.get(event.lane)
        if lane is None or rec is None:
            self._log.warning("dropping a %s event for %r, which is not a lane", event.kind, event.lane)
            return
        self._apply(p, event.lane, on_event(rec, event, lane, p.now), event=body)

    def _on_command_body(self, p: _Pass, body: dict[str, Any]) -> None:
        name, target, text = body.get("command"), body.get("target"), body.get("text")
        if not p.known and name in _NEEDS_ALIVE:
            self._deferred.append(body)  # it needs to know which sessions exist
            return
        command_id = body.get("id")
        p.command_id = command_id if isinstance(command_id, str) else None
        p.command = body
        try:
            ok, message = self._run_command(p, str(name), target, text)
        except Exception:
            self._log.exception("command %s failed", name)
            ok, message = False, f"{name} failed inside the daemon (see {self.state_dir}/daemon.log)"
        finally:
            p.command_id = None
            p.command = None
        if isinstance(command_id, str):
            p.replies.append((command_id, ok, message))
        elif not ok:  # a signal's command has nobody to reply to
            self._log.warning("%s did not work: %s", name, message)

    def _send_replies(self, p: _Pass) -> None:
        for command_id, ok, message in p.replies:
            try:
                inbox.write_reply(self.state_dir, command_id, ok, message)
            except OSError:
                self._log.exception("cannot write the reply to command %s", command_id)

    # -- commands

    def _run_command(
        self, p: _Pass, name: str, target: str | None, text: str | None
    ) -> tuple[bool, str]:
        match name:
            case "status-ping":
                return True, "ok"
            case "reload":
                return self._reload(p)
            case "start":
                return self._start(p, text)
        kind = _LANE_COMMANDS.get(name)
        if kind is None:
            return False, f"unknown command {name!r}"
        return self._lane_command(p, kind, target, text)

    def _lane_command(
        self, p: _Pass, kind: CommandKind, target: str | None, text: str | None
    ) -> tuple[bool, str]:
        if self.phase in _STOPPING and kind in (CommandKind.RESTART, CommandKind.RESUME):
            return False, "the daemon is stopping"
        whole = kind in _WHOLE_DAEMON and target is None
        if target is None and not whole:
            return False, f"{kind} needs a lane or project"
        if kind in _LANE_ONLY and (project := self._project_not_lane(target)) is not None:
            names = ", ".join(lane.id for lane in project.lanes)
            return False, f"{kind} takes a lane, not a project (lanes: {names})"
        # A stop reaches the lanes a reload removed too, if they are still finishing their run.
        lanes = [*self.cfg.lanes(), *self._retiring.values()] if whole else self._expand(target)
        if lanes is None:
            return False, f"no lane or project named {target}"
        replies = []
        for lane in lanes:
            rec = self._state.lanes.get(lane.id)
            if rec is None:
                continue
            command = Command(kind, text, alive=lane.id in p.alive)
            step = on_command(rec, command, lane, p.now)
            self._apply(p, lane.id, step, command=p.command)
            if p.command_id is not None and any(isinstance(a, Type) for a in step.actions):
                p.command_typed[lane.id] = (p.command_id, step.reply)
            replies.append(step.reply)
        if whole and self.phase in _ACTIVE:
            hurried = kind is CommandKind.STOP_NOW or self.phase is Phase.STOPPING_NOW
            self.phase = Phase.STOPPING_NOW if hurried else Phase.STOPPING
        if lanes and not replies:
            names = ", ".join(lane.id for lane in lanes)
            return False, f"no state is recorded for {names}; nothing was done"
        ok = not any(reply.startswith("error:") for reply in replies)
        return ok, "\n".join(reply for reply in replies if reply) or "ok"

    def _project_not_lane(self, target: str | None) -> Project | None:
        """The project `target` names, unless a lane has that id too (the lane wins, as in `_expand`)."""
        if any(lane.id == target for lane in self.cfg.lanes()):
            return None
        return next((project for project in self.cfg.projects if project.id == target), None)

    def _expand(self, target: str | None) -> list[Lane] | None:
        """The lanes a command's target names: a lane, or every lane of a project."""
        for lane in self.cfg.lanes():
            if lane.id == target:
                return [lane]
        for project in self.cfg.projects:
            if project.id == target:
                return list(project.lanes)
        # A lane a reload removed is still there until its run ends (a replayed command names it).
        if target in self._retiring:
            return [self._retiring[target]]
        return None

    def _start(self, p: _Pass, text: str | None) -> tuple[bool, str]:
        """Launch the stopped lanes. During a stop of the whole daemon, call the stop off first.

        `text` is the developer's open sessions as `holds_to_json` writes them, or none. A stopped
        lane with a hold is OUTSIDE instead of launched; a hold for any other lane is ignored. Holds
        that cannot be read refuse the whole start before anything is changed.
        """
        try:
            holds = holds_from_json(text) if text else {}
        except (ValueError, TypeError) as exc:  # json.JSONDecodeError is a ValueError
            return False, f"error: cannot read the open sessions, nothing was started: {exc}"
        cancelled = self.phase in _STOPPING
        carrying_on = self._cancel_stop(p) if cancelled else []
        started, held = [], []
        for lane in self.cfg.lanes():
            rec = self._state.lanes.get(lane.id)
            if rec is not None and rec.state is LaneState.STOPPED:
                if lane.id in holds:
                    self._hold(lane.id, rec, holds[lane.id], p.now)
                    held.append(lane.id)
                else:
                    self._begin(p, lane.id, rec)
                    started.append(lane.id)
        parts = []
        if cancelled:
            parts.append("the stop is cancelled")
            if carrying_on:
                parts[0] += f"; {', '.join(carrying_on)} carry on"
        if started:
            parts.append(f"started: {', '.join(started)}")
        if held:
            parts.append(f"held for your open sessions: {', '.join(held)}")
        return True, "; ".join(parts) or "no stopped lanes to start"

    def _cancel_stop(self, p: _Pass) -> list[str]:
        """End a stop of the whole daemon: its lanes go back to their runs. Returns their ids.

        A lane a reload removed is not one of them: it is still on its way out, so what it
        waits for is its removal again, not the stop.
        """
        self.phase = Phase.RUNNING
        self._settled_since = None
        back = []
        for lane_id, rec in list(self._state.lanes.items()):
            if rec.state is not LaneState.STOPPING or rec.stop_target is not StopTarget.STOP:
                continue
            if lane_id in self._retiring:
                self._state.lanes[lane_id] = dataclasses.replace(
                    rec, stop_target=StopTarget.REMOVE
                )
            else:
                self._state.lanes[lane_id] = _unstop(rec, p.now)
                back.append(lane_id)
            p.frozen.add(lane_id)  # a failed Type must not rewind the cancel
        return back

    def _begin(self, p: _Pass, lane_id: str, rec: LaneRecord) -> None:
        """Launch a lane's session: it is STARTING from now. A conversation a take-over was to
        carry on is carried on (see `Takeover`); otherwise it is a fresh one."""
        self._state.lanes[lane_id] = dataclasses.replace(
            rec, state=LaneState.STARTING, since=p.now
        )
        self._plan(p, [Launch(lane_id)])

    def _hold(self, lane_id: str, rec: LaneRecord, hold: OutsideHold, now: float) -> None:
        """A lane that would launch waits for the developer's open session instead: it is OUTSIDE.

        What the CLI knew is all that is taken: the daemon fills in `close` and `signalled_at` as it
        deals with the session. A conversation an earlier take-over was to carry on is let go: the
        developer's open session is the one that matters now.
        """
        hold = dataclasses.replace(hold, close=ClosePhase.OPEN, signalled_at=0.0)
        self._state.lanes[lane_id] = dataclasses.replace(
            rec,
            state=LaneState.OUTSIDE,
            since=now,
            note=outside_note(hold, ""),
            hold=hold,
            takeover=Takeover.NONE,
            takeover_id="",
            start_overdue=False,
            turn_open=False,
        )

    def _reload(self, p: _Pass) -> tuple[bool, str]:
        try:
            new = load_config(self.config_path)
        except ConfigError as exc:
            return False, f"config not reloaded, the old one stays: {exc}"
        old, state = self.cfg, self._state
        self._cfg = new
        new_ids = {lane.id for lane in new.lanes()}

        removed = []
        for lane in old.lanes():
            rec = state.lanes.get(lane.id)
            if lane.id in new_ids or rec is None or lane.id in self._retiring:
                continue
            removed.append(lane.id)
            step = on_command(rec, Command(CommandKind.REMOVE, alive=lane.id in p.alive), lane, p.now)
            if not step.remove:
                self._retiring[lane.id] = lane  # still finishing its run
            self._apply(p, lane.id, step)

        added, kept = [], []
        for lane in new.lanes():
            if lane.id in self._retiring:
                # Removed and added again before its run ended: it carries on, not removed.
                del self._retiring[lane.id]
                kept.append(lane.id)
                rec = state.lanes.get(lane.id)
                if (
                    rec is not None
                    and rec.state is LaneState.STOPPING
                    and rec.stop_target is StopTarget.REMOVE
                ):
                    state.lanes[lane.id] = _unstop(rec, p.now)
            elif lane.id not in state.lanes:
                added.append(lane.id)
                rec = LaneRecord(lane.id, LaneState.STOPPED, p.now)
                state.lanes[lane.id] = rec
                if self.phase not in _STOPPING:
                    self._begin(p, lane.id, rec)

        projects = {project.id for project in new.projects}
        for table in (state.heads, state.idle_notified, self._last_poll):
            for project_id in [name for name in table if name not in projects]:
                del table[project_id]
        parts = []
        if added:
            stopping = self.phase in _STOPPING
            kept = ", left stopped because the daemon is stopping" if stopping else ""
            parts.append(f"added: {', '.join(added)}{kept}")
        if removed:
            parts.append(f"removed: {', '.join(removed)}")
        if kept:
            parts.append(f"kept: {', '.join(kept)} (removed, then added again before its run ended)")
        return True, "config reloaded" + (f" ({'; '.join(parts)})" if parts else "")

    # -- applying a machine step

    def _lane(self, lane_id: str) -> Lane | None:
        try:
            return self.cfg.lane(lane_id)
        except KeyError:
            return self._retiring.get(lane_id)

    def _apply(
        self,
        p: _Pass,
        lane_id: str,
        step: Step,
        event: dict[str, Any] | None = None,
        command: dict[str, Any] | None = None,
    ) -> None:
        """Take a machine step's record and actions. A removed lane is gone from here on.

        `event` or `command` is the inbox body the step answers, if it answers one.
        """
        if step.remove:
            self._state.lanes.pop(lane_id, None)
            self._retiring.pop(lane_id, None)
        else:
            self._remember(p, lane_id, step, event, command)
            self._state.lanes[lane_id] = step.record
        if step.finished_run:
            (self._carry_finished if p.late else p.finished).add(lane_id)
        self._plan(p, step.actions)

    def _remember(
        self,
        p: _Pass,
        lane_id: str,
        step: Step,
        event: dict[str, Any] | None,
        command: dict[str, Any] | None,
    ) -> None:
        """Keep a lane's record from before a step that types into it, in case the Type fails.

        The events and commands applied to the lane after that are kept too: the restore rewinds
        them with the rest, so the next step applies them again. A command goes back for this lane
        alone, without its id (its reply went out already). One that queued a Type itself does not
        go back: its reply says it failed, and the lane is as it was.
        """
        if lane_id in p.undo:
            acted = (Kill, Launch, SaveReport, CloseOutside, JudgeLastTurn)
            if any(isinstance(a, acted) for a in step.actions):
                p.frozen.add(lane_id)  # already acted on; a replay would act a second time
            elif event is not None:
                p.replay[lane_id].append(event)
            elif command is not None and not any(isinstance(a, Type) for a in step.actions):
                p.replay[lane_id].append({**command, "id": None, "target": lane_id})
        elif any(isinstance(action, Type) for action in step.actions):
            before = self._state.lanes.get(lane_id)
            if before is not None:
                p.undo[lane_id] = before
                p.replay[lane_id] = [] if event is None else [event]

    def _plan(self, p: _Pass, actions: tuple[Action, ...] | list[Action]) -> None:
        """Queue actions for the execute phase, and keep `alive` as it will be once they ran."""
        for action in actions:
            if isinstance(action, Launch):
                p.alive.add(action.target)
            elif isinstance(action, Kill):
                p.alive.discard(action.target)
            p.actions.append(action)

    # -- phases 3 and 4: heads and ticks

    def _sweep_retiring(self, p: _Pass) -> None:
        """Forget lanes a reload removed once there is nothing left to wait for.

        That is when their session is gone (no crash notice: the developer removed them), or a
        stop ended their run. This runs before the ticks, so `on_tick` never sees them.
        """
        for lane_id in list(self._retiring):
            rec = self._state.lanes.get(lane_id)
            if rec is not None and lane_id in p.alive and rec.state not in _SETTLED:
                continue
            self._state.lanes.pop(lane_id, None)
            del self._retiring[lane_id]
            self._plan(p, [Kill(lane_id)])

    def _tick(self, p: _Pass) -> None:
        cfg, state = self.cfg, self._state
        self._sweep_retiring(p)
        changed = self._poll_heads(p.now)
        siblings = frozenset(p.finished)
        for lane_id, rec in list(state.lanes.items()):
            lane = self._lane(lane_id)
            if lane is None:
                continue
            try:
                ctx = TickContext(
                    alive=lane_id in p.alive,
                    head_changed=lane.project_id in changed,
                    siblings_done=siblings,
                    poll_interval=cfg.poll_interval_seconds,
                    outside=self._watch(rec),
                )
                step = on_tick(rec, lane, p.now, ctx)
                if any(isinstance(action, Type) for action in step.actions):
                    p.ticked[lane_id] = rec
                self._apply(p, lane_id, step)
            except Exception:
                self._log.exception("tick of %s failed", lane_id)

        manager = state.manager
        local = datetime.datetime.fromtimestamp(p.now)
        updated, actions = manager_on_tick(manager, cfg.manager, p.now, _MANAGER in p.alive, local)
        if any(isinstance(action, Type) for action in actions):
            p.ticked[_MANAGER] = manager
            p.undo.setdefault(_MANAGER, manager)
        state.manager = updated
        self._plan(p, actions)
        self._check_manager_start(p.now)
        self._check_manager_turn(p.now)
        self._check_manager_wait(p.now)

    def _watch(self, rec: LaneRecord) -> outside.Watched | None:
        """How the developer's session that holds an OUTSIDE lane's place is now.

        A session that is gone is not yet a conversation that is free: the developer may have
        reopened it (`claude -c`, or a second window) while lanes waited, and a take-over that
        resumed it would put two sessions on one conversation. Then lanes waits for that session
        to close too, and does not close it: it is no session the developer chose to hand over.
        """
        if rec.state is not LaneState.OUTSIDE or rec.hold is None:
            return None
        hold = rec.hold
        seen = outside.watch(hold, self._sessions_dir)
        if seen.status is OutsideStatus.GONE and hold.plan is OutsidePlan.TAKE_OVER:
            other = outside.open_elsewhere(
                hold.session_id, self._sessions_dir, exclude_pid=hold.pid
            )
            if other is not None:
                return outside.Watched(OutsideStatus.ELSEWHERE, "", hold.session_id)
        return seen

    def _check_manager_turn(self, now: float) -> None:
        """A manager that lanes typed into is BUSY on a guess; undo it if no turn ever started.

        The manager's PROMPT_SUBMIT clears `_manager_typed_at`, and its Stop makes it IDLE. If it
        is still BUSY `_MANAGER_TURN_SECONDS` after the last line lanes typed, with no
        PROMPT_SUBMIT, the line started no turn, and nothing else would ever say so.
        """
        typed = self._manager_typed_at
        if typed is None:
            return
        manager = self._state.manager
        if manager.state is not ManagerState.BUSY:
            self._manager_typed_at = None  # its Stop, or a relaunch, settled it
            return
        if now - typed < _MANAGER_TURN_SECONDS:
            return
        self._manager_typed_at = None
        self._log.warning(
            "the manager started no turn %d s after lanes typed into it; marking it idle",
            int(now - typed),
        )
        self._state.manager = dataclasses.replace(manager, state=ManagerState.IDLE, since=now)

    def _check_manager_wait(self, now: float) -> None:
        """A WAITING manager stops holding notices `_PUSH_HOLD_SECONDS` after lanes last typed.

        Within that, it is waiting to push what lanes told it (see the skill), and typing into it
        would lose the push. After it, whatever it still runs in the background is its own (a
        loop, a long job), and lanes treats it as idle again. That is said in daemon.log only when
        a hold actually ran out, not for each turn of a manager's own loop.
        """
        manager = self._state.manager
        if manager.state is not ManagerState.WAITING:
            return
        if now - manager.typed_at < _PUSH_HOLD_SECONDS:
            return
        if manager.since - manager.typed_at < _PUSH_HOLD_SECONDS:  # this wait began in the hold
            self._log.info(
                "the manager still has background work running %d s after it took lanes' last "
                "notice; treating it as idle",
                int(now - manager.typed_at),
            )
        self._state.manager = dataclasses.replace(manager, state=ManagerState.IDLE, since=now)

    def _check_manager_start(self, now: float) -> None:
        """Say once, in daemon.log, that the manager has been starting for too long.

        `lanes status` shows the manager row's state and age; this is the pointer to what usually
        holds it up: Claude Code waiting at a folder-trust prompt nobody has answered.
        """
        manager = self._state.manager
        if manager.state is not ManagerState.STARTING:
            return
        if now - manager.since <= _MANAGER_START_SECONDS or self._slow_start == manager.since:
            return
        self._slow_start = manager.since
        self._log.warning(
            "the manager session hasn't started: lanes attach manager (a folder-trust prompt?)"
        )

    def _poll_heads(self, now: float) -> set[str]:
        """The projects whose branch moved since the last poll. Each is polled once per interval."""
        cfg, state = self.cfg, self._state
        changed: set[str] = set()
        for project in cfg.projects:
            last = self._last_poll.get(project.id)
            if last is not None and now - last < cfg.poll_interval_seconds:
                continue
            self._last_poll[project.id] = now
            head = branch_head(project.path, project.branch)
            if head is None:
                continue
            previous = state.heads.get(project.id)
            state.heads[project.id] = head
            if previous is not None and previous != head:
                changed.add(project.id)
        return changed

    # -- phase 5: projects that ran out of work

    def _check_idle(self, p: _Pass) -> None:
        state = self._state
        for project in self.cfg.projects:
            idle, notice = project_idle(
                project, state.lanes, state.idle_notified.get(project.id, False)
            )
            state.idle_notified[project.id] = idle
            if notice is not None:
                self._plan(p, [notice])

    # -- the drain just before the Types

    def _take_late_events(self, p: _Pass) -> None:
        """Read the inbox once more before anything is typed.

        The developer may have typed into a finished lane just as its clear came due. If an event
        for a lane that a tick queued a Type for has arrived, that tick is undone: the event is
        applied to the lane as it was before the tick, and the Type is dropped. The next step ticks
        the lane again. Everything else read here waits for the next step.
        """
        if not p.ticked:
            return
        p.late = True
        restored: set[str] = set()
        for body in inbox.drain(self.state_dir):
            lane_id = body.get("lane") if body.get("type") == "event" else None
            if isinstance(lane_id, str) and lane_id in p.ticked:
                self._restore(lane_id, p.ticked.pop(lane_id))
                p.actions = [
                    action
                    for action in p.actions
                    if not (isinstance(action, Type) and action.target == lane_id)
                ]
                restored.add(lane_id)
            if isinstance(lane_id, str) and lane_id in restored:
                self._guarded(f"event {body.get('kind')}", self._on_event_body, p, body)
            else:
                self._carry.append(body)
        p.late = False

    def _restore(self, target: str, before: LaneRecord | ManagerRecord) -> None:
        """Put a record back as it was before a step that queued a Type for it.

        A wake the step took (`wake_pending`) is not given back with the rest: the trigger that
        set it, a branch that moved or a sibling that finished, is seen only once.
        """
        if target == _MANAGER:
            assert isinstance(before, ManagerRecord)
            self._state.manager = before
            return
        current = self._state.lanes.get(target)
        assert isinstance(before, LaneRecord)
        if current is None:  # removed since: nothing to give back
            return
        wake = before.wake_pending or current.wake_pending
        self._state.lanes[target] = dataclasses.replace(before, wake_pending=wake)

    # -- phase 6: executing actions

    def _execute(self, p: _Pass) -> None:
        failed: set[str] = set()  # sessions a Type failed for in this step
        replay: list[dict[str, Any]] = []
        for action in p.actions:
            if isinstance(action, Type) and action.target in failed:
                continue  # whatever else was going to be typed there would arrive without it
            try:
                self._run_action(action, p.now)
            except TmuxError as exc:
                if isinstance(action, Type):
                    failed.add(action.target)
                    replay += self._type_failed(p, action.target, exc)
                else:
                    self._log.error("%s failed: %s", action, exc)
            except Exception:
                self._log.exception("%s failed", action)
            else:
                if isinstance(action, Type):
                    self._type_notified.discard(action.target)
                    self._type_failures.pop(action.target, None)
        p.actions = []
        self._carry[:0] = replay  # before anything else: the next step applies them first

    def _type_failed(self, p: _Pass, target: str, exc: TmuxError) -> list[dict[str, Any]]:
        """A Type did not reach its session: undo what the step that queued it did to the record.

        The lane goes back to what it was, so the next step does the same work again (a tick asks
        for the same Type, and what was applied to the lane since is returned to be applied again).
        The manager is told once per spell of failures. Returns what to apply again.

        Two cases keep the record the step made instead, because putting it back would only repeat
        the step for ever: the session is gone (the tick has crashed the lane, or a stop has ended
        it; the next Type would fail the same way), and the Type has failed `_REPLAY_LIMIT` times
        in a row after being undone (the session is there but cannot be typed into).
        """
        error = _one_line(str(exc))
        self._log_throttled(f"type {target}", p.now, "typing into %s failed: %s", target, error)
        before = p.undo.pop(target, None)
        replay = p.replay.pop(target, [])
        lane = None if target == _MANAGER else self._lane(target)
        presence = self._presence(p, target)
        gone = presence is _Presence.GONE
        restored = False
        if gone:
            self._type_failures.pop(target, None)
        elif before is not None and target not in p.frozen:
            failures = self._type_failures.get(target, 0)
            if failures < _REPLAY_LIMIT:
                if presence is _Presence.PRESENT:  # tmux unreadable is not the session's fault
                    self._type_failures[target] = failures + 1
                self._restore(target, before)
                restored = True
            else:
                self._give_up(target, lane, error, failures)
        self._fail_reply(p, target, error, restored)
        if not gone and lane is not None and target not in self._type_notified:
            self._type_notified.add(target)
            self._notify(
                f"{lane.name}: lanes couldn't type into its session ({error}); "
                f"check it with lanes attach {lane.id}"
            )
        return replay if restored else []

    def _presence(self, p: _Pass, target: str) -> _Presence:
        """Whether the session is there: GONE when it is not in the sessions this step planned for
        or tmux says so now; UNKNOWN when tmux cannot be asked; PRESENT otherwise."""
        if p.known and target not in p.alive:
            return _Presence.GONE
        try:
            return _Presence.PRESENT if self.tmux.has(target) else _Presence.GONE
        except TmuxError:
            return _Presence.UNKNOWN

    def _give_up(self, target: str, lane: Lane | None, error: str, failures: int) -> None:
        """Stop undoing a Type that keeps failing, and say so once. The record stays as it is."""
        if failures > _REPLAY_LIMIT:
            return  # said already
        self._type_failures[target] = failures + 1
        self._log.warning(
            "typing into %s failed %d times in a row; not trying again: %s",
            target, failures + 1, error,
        )
        if lane is not None:
            self._notify(
                f"{lane.name}: lanes can't type into its session ({error}); "
                f"check it with lanes attach {lane.id}"
            )

    def _fail_reply(self, p: _Pass, target: str, error: str, restored: bool) -> None:
        """The command that queued a failed Type is answered not ok: what its reply said is not so.

        In a reply for a whole project, only the line of the lane that failed is replaced. The
        reply says the lane is as it was only when its record was put back.
        """
        queued = p.command_typed.pop(target, None)
        if queued is None:
            return
        command_id, line = queued
        as_it_was = "the lane is as it was. " if restored else ""
        failure = (
            f"{target}: lanes couldn't type into its session ({error}); {as_it_was}"
            f"Check it with lanes attach {target}"
        )
        for index, (replied_to, _, message) in enumerate(p.replies):
            if replied_to == command_id:
                lines = message.split("\n")
                lines = [failure if text == line else text for text in lines]
                if failure not in lines:
                    lines.append(failure)
                p.replies[index] = (command_id, False, "\n".join(lines))
                return

    def _notify(self, text: str) -> None:
        self._state.pending_notifications.append(_NOTIFY_PREFIX + text)

    def _log_throttled(
        self, key: str, now: float, message: str, *args: object, level: int = logging.ERROR
    ) -> None:
        """Log something that repeats every step, at most once a minute per `key`."""
        last = self._logged.get(key)
        if last is not None and now - last < _LOG_EVERY_SECONDS:
            return
        self._logged[key] = now
        self._log.log(level, message, *args)

    def _run_action(self, action: Action, now: float) -> None:
        match action:
            case Type(target, text):
                if self._type(target, text) and target == _MANAGER:
                    self._manager_is_busy(now)
            case SaveReport(lane, text, tag):
                save_report(self.state_dir, lane, text, tag, now)
            case Notify(text):
                self._notify(text)
            case Launch(target):
                self._launch(target)
            case Kill(target):
                self.tmux.kill(target)
            case CloseOutside(lane, pid, started, started_at, kind, job_id):
                self._close_outside(lane, pid, started, started_at, kind, job_id)
            case JudgeLastTurn(lane, transcript_path):
                self._judge_last_turn(lane, transcript_path)

    def _close_outside(
        self,
        lane_id: str,
        pid: int,
        started: str,
        started_at: float,
        kind: SessionKind = SessionKind.INTERACTIVE,
        job_id: str = "",
    ) -> None:
        """End the developer's session so the lane can take its conversation over: SIGTERM for an
        interactive one, `claude stop <job id>` (the config's claude command) for a background one.
        Either way only when the pid is still the process lanes saw."""
        if kind is SessionKind.BACKGROUND:
            self._stop_background(lane_id, pid, started, started_at, job_id)
        elif outside.close(pid, started, started_at=started_at):
            self._log.info("%s: sent SIGTERM to your session (pid %d)", lane_id, pid)
        else:
            self._log.warning(
                "%s: did not signal pid %d: it is not the session lanes saw (it has exited, "
                "or the pid is another process now)",
                lane_id, pid,
            )

    def _stop_background(
        self, lane_id: str, pid: int, started: str, started_at: float, job_id: str
    ) -> None:
        """End the developer's background session with `claude stop <job_id>` (the config's claude
        command), when `pid` is still the process lanes saw; log what happened either way."""
        try:
            claude = shlex.split(self.cfg.claude)
        except ValueError:  # an unbalanced quote: the lane could not have been launched either
            claude = []

        def stop(job: str) -> bool:
            return bool(claude) and outside.claude_stop(claude, job)

        closed = outside.close(
            pid, started, started_at=started_at, kind=SessionKind.BACKGROUND, job_id=job_id,
            stop=stop,
        )
        if closed:
            self._log.info("%s: stopped your background session %s (pid %d)", lane_id, job_id, pid)
        else:
            self._log.warning(
                "%s: did not stop your background session %s (pid %d): it is not the session "
                "lanes saw (it has exited, or the pid is another process now), or `claude stop` "
                "failed",
                lane_id, job_id, pid,
            )

    def _judge_last_turn(self, lane_id: str, transcript_path: str) -> None:
        """Have `lanes hook` classify how the conversation just resumed in the lane last ended.

        The hook is the one a lane's own Stop goes through, run with `LANES_TAKEOVER=1`: the judge,
        the done pattern and the markers apply as usual, and the event it writes is marked as a
        replay. It runs in the background (the judge is a model call) and the step reaps it.
        """
        lane = self._lane(lane_id)
        if lane is None:
            return
        turn = outside.last_turn(Path(transcript_path)) if transcript_path else None
        rec = self._state.lanes.get(lane_id)
        session_id = rec.session_id if rec else None
        if turn is None or turn.end in (outside.TurnEnd.NONE, outside.TurnEnd.UNANSWERED):
            self._replay_unanswered(lane_id, session_id, turn)
            return
        payload: dict[str, Any] = {"session_id": session_id}
        if turn.end is outside.TurnEnd.FAILURE:
            event = "StopFailure"
            payload |= {"error": turn.error, "last_assistant_message": turn.message}
        else:
            event = "Stop"
            payload |= {
                "last_assistant_message": turn.message,
                "stop_hook_active": False,
                "background_tasks": [],
                "session_crons": [],
            }
        # As in a lane: Claude Code's own variables and the daemon's `LANES_*` are not passed on, so
        # nothing of the daemon's own surroundings reaches the hook or its judge.
        env = {
            **clean_env(os.environ),
            **lane_env(self.cfg, lane, self.state_dir),
            "LANES_TAKEOVER": "1",
        }
        self._spawn([*self.lanes_cmd, "hook", event], env, json.dumps(payload))
        self._log.info("%s: replayed the last turn of the taken-over session (%s)", lane_id, event)

    def _replay_unanswered(
        self, lane_id: str, session_id: str | None, turn: outside.LastTurn | None
    ) -> None:
        """The conversation's last turn cannot be classified: it ends on a prompt nothing answered,
        or lanes could not read it. There is nothing to ask the judge, so the Stop is written to
        the inbox here, WAITING: the lane waits on the developer, who hears of it by push, and the
        note says why."""
        if turn is not None and turn.end is outside.TurnEnd.UNANSWERED:
            prompt = _one_line(turn.message)[:_PROMPT_MAX].rstrip()
            message = f"taken over; your last prompt in this session got no answer: {prompt}"
        else:
            message = "taken over; lanes could not read how this conversation last ended"
        stop = Event(
            kind=EventKind.STOP,
            lane=lane_id,
            ts=self.clock(),
            session_id=session_id,
            message=message,
            taken_over=True,
            verdict=Verdict.WAITING,
        )
        inbox.write_event(self.state_dir, stop)
        self._log.info("%s: the taken-over conversation waits on you: %s", lane_id, message)

    def _popen(self, argv: list[str], env: dict[str, str], stdin_text: str) -> None:
        """Start a process without waiting for it. Its input goes through a file, so a long
        message cannot block the daemon on a pipe; `_reap_children` collects it."""
        with tempfile.TemporaryFile() as stdin:
            stdin.write(stdin_text.encode("utf-8"))
            stdin.seek(0)
            self._children.append(
                subprocess.Popen(
                    argv,
                    env=env,
                    stdin=stdin,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            )

    def _reap_children(self, _: _Pass) -> None:
        """Collect the processes `_popen` started that have exited (no zombies)."""
        running = []
        for child in self._children:
            code = child.poll()
            if code is None:
                running.append(child)
            elif code != 0:
                self._log.warning("%s exited with %d", child.args, code)
        self._children = running

    def _type(self, target: str, text: str) -> bool:
        """Type one line into a session. True when it was typed, False when it was not."""
        line = _one_line(text)
        if not line:
            return False
        if target == _MANAGER and self._state.manager.state is ManagerState.STARTING:
            self._state.pending_notifications.append(line)  # typed once the manager is up
            return False
        try:
            self.tmux.type_line(target, line)
        except ValueError as exc:  # cannot happen after _one_line; never let it end a step
            self._log.error("not typing into %s: %s", target, exc)
            return False
        return True

    def _manager_is_busy(self, now: float) -> None:
        """The manager works on what was just typed to it, from now on.

        Its own PROMPT_SUBMIT event would say so a moment later; saying it here keeps a stop from
        killing it, and the flush from typing again, in the meantime. Its Stop sets it IDLE, or
        WAITING while a background command it started still runs (see `_check_manager_wait`). A line
        that starts no turn (a picker was open, Esc closed it) sends no event: `_check_manager_turn`
        takes the guess back.
        """
        manager = self._state.manager
        self._manager_typed_at = now
        if manager.state is not ManagerState.BUSY:
            manager = dataclasses.replace(manager, state=ManagerState.BUSY, since=now)
        # A retry that was waiting is what was just typed (or is overtaken by it): `retry_at` is
        # set only while RETRYING.
        self._state.manager = dataclasses.replace(manager, typed_at=now, retry_at=None)

    def _launch(self, target: str) -> None:
        if self.tmux.has(target):
            return
        cfg = self.cfg
        assert self._settings is not None
        if target == _MANAGER:
            self.tmux.new(
                _MANAGER,
                self._manager_cwd(),
                manager_argv(cfg, self._settings),
                manager_env(self.state_dir),
            )
            return
        lane = self._lane(target)
        if lane is None:
            self._log.warning("not launching %r: it is not a lane", target)
            return
        argv = lane_argv(cfg, lane, self._settings)
        rec = self._state.lanes.get(lane.id)
        if rec is not None and rec.takeover is Takeover.RESUMING:
            if not outside.resumable(rec.takeover_id, self._sessions_dir):
                # Nothing to carry on: the conversation was never written (the developer cleared
                # the session and typed nothing after), or was written but holds only the /clear
                # and its housekeeping. The lane starts fresh, and its SessionStart, with a new
                # id, starts its command.
                self._log.warning(
                    "%s: conversation %s has no prompt of yours on disk; starting the lane fresh",
                    lane.id, rec.takeover_id,
                )
            elif outside.open_elsewhere(rec.takeover_id, self._sessions_dir) is not None:
                # Another session has it open: a second writer on one conversation is worse than
                # a lane that starts fresh, which runs its own command the same way.
                self._log.warning(
                    "%s: conversation %s is open in another session; starting the lane fresh",
                    lane.id, rec.takeover_id,
                )
            else:
                # A take-over: the developer's conversation carries on in the lane.
                argv = [*argv, "--resume", rec.takeover_id]
        self.tmux.new(lane.id, lane.cwd, argv, lane_env(cfg, lane, self.state_dir))

    def _manager_cwd(self) -> Path:
        """Where the manager runs: `[manager] cwd`, else lanes' own folder, made if it is missing."""
        configured = self.cfg.manager.cwd
        if configured:
            return configured
        own = self.state_dir / "manager"
        own.mkdir(parents=True, exist_ok=True)
        return own

    # -- phase 7: notifications to the manager

    def _flush_notifications(self, p: _Pass) -> None:
        """Tell the manager what is pending, in one line, when it is idle and nothing else.

        A line typed while the manager works on a turn would land in the middle of it, so a BUSY
        manager waits. Everything pending goes in the same line; the next step takes what came in
        the meantime.
        """
        state = self._state
        if state.manager.state is not ManagerState.IDLE or _MANAGER not in p.alive:
            return
        pending = state.pending_notifications
        while pending:
            count, line = _notification_line(pending)
            if len(line) > _NOTIFY_MAX:
                self._log_throttled(
                    "cut", p.now, "a notification line of %d characters is cut to %d",
                    len(line), _NOTIFY_MAX, level=logging.WARNING,
                )
                line = line[:_NOTIFY_MAX]
            if line:
                try:
                    self.tmux.type_line(_MANAGER, line)
                except (TmuxError, ValueError) as exc:
                    self._log_throttled("flush", p.now, "cannot tell the manager: %s", exc)
                    return
                self._manager_is_busy(p.now)
            del pending[:count]
            if line:
                return  # one line per step

    # -- phase 8: keep awake

    def _update_keep_awake(self, now: float) -> None:
        cfg = self.cfg
        if cfg.keep_awake and (
            self._ac_read_at is None or now - self._ac_read_at >= _AC_REFRESH_SECONDS
        ):
            self._on_ac = on_ac_power()
            self._ac_read_at = now
        states = [rec.state for rec in self._state.lanes.values()]
        self.keep_awake.apply(desired_hold(states, self._on_ac, cfg.keep_awake))

    # -- phases 9 and 10: save, and finish a stop

    def _finish_stop(self, p: _Pass) -> None:
        """A stop is complete when every lane has settled and the manager has heard everything.

        That is: no notification is pending and the manager is idle (or gone), so a notice about
        the last lane to settle is not killed with it. A WAITING manager (its turn ended with a
        background command running: it waits to push) is not idle until its last Stop or the end of
        the hold (`_check_manager_wait`), so it is not killed while it waits to push. It is not
        waited for longer than `_STOP_GRACE_SECONDS` (four minutes) after the
        lanes settled or lanes last typed into it, whichever is later, and `stop --now` does not
        wait at all.
        """
        if self.phase not in _STOPPING:
            return
        if any(rec.state not in _SETTLED for rec in self._state.lanes.values()):
            self._settled_since = None
            return
        if self._settled_since is None:
            self._settled_since = p.now
        # A notice typed after the lanes settled (it waited for an earlier push) gets its own grace.
        since = max(self._settled_since, self._state.manager.typed_at)
        patient = self.phase is Phase.STOPPING and p.now - since < _STOP_GRACE_SECONDS
        if patient and not self._manager_has_heard_everything(p):
            return
        self._complete_stop(p)

    def _manager_has_heard_everything(self, p: _Pass) -> bool:
        if self._state.pending_notifications:
            return False
        gone = p.known and _MANAGER not in p.alive
        return gone or self._state.manager.state is ManagerState.IDLE

    def _complete_stop(self, p: _Pass) -> None:
        """Hand back what only this process holds, kill the manager and let go.

        Commands that were waiting for tmux are answered, since nobody will do them. The carried
        items go back into the inbox, in order, for the next daemon (see `_leave`).
        """
        for body in self._deferred:
            command_id = body.get("id")
            if isinstance(command_id, str):
                p.replies.append((command_id, False, "the daemon stopped"))
        pending = [*self._carry, *inbox.drain(self.state_dir)]
        self._deferred, self._carry = [], []
        self._hand_back(pending)
        try:
            self.tmux.kill(_MANAGER)
        except TmuxError as exc:
            self._log.error("cannot kill the manager session: %s", exc)
        self._state.manager = dataclasses.replace(
            self._state.manager, state=ManagerState.STOPPED, since=p.now, retry_at=None
        )
        self.keep_awake.release()
        self.phase = Phase.STOPPED
        self._log.info("stopped")

    def _persist(self) -> None:
        """Save the state, then acknowledge the inbox files it was built from.

        The files stay in `inbox/processing/` while an item is only carried in memory for the next
        step (the late drain keeps what is not for a lane it touched): a crash then still finds it.
        """
        self._save()
        if not self._carry:
            inbox.ack(self.state_dir)

    def _save(self) -> None:
        snapshot = json.dumps(dataclasses.asdict(self._state), sort_keys=True)
        if snapshot == self._saved:
            return
        self._store.save(self._state)
        self._saved = snapshot
