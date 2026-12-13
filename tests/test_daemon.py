"""The daemon against a fake tmux: startup reconcile, the step's phases, commands, failures, exits."""

from __future__ import annotations

import dataclasses
import datetime
import itertools
import json
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from lanes import daemon as daemon_module
from lanes import inbox, outside
from lanes.daemon import (
    _PUSH_HOLD_SECONDS,
    _STOP_GRACE_SECONDS,
    AlreadyRunning,
    Daemon,
    Phase,
    _Pass,
    lock_held,
    read_pid,
)
from lanes.keepawake import Hold
from lanes.machine import CloseOutside, Event, EventKind, Notify, SaveReport, Type
from lanes.reports import list_reports
from lanes.state import (
    ClosePhase,
    DaemonState,
    LaneRecord,
    LaneState,
    ManagerRecord,
    ManagerState,
    OutsideHold,
    OutsidePlan,
    SessionKind,
    StateStore,
    StopTarget,
    Takeover,
    holds_to_json,
)
from lanes.tmux import TmuxError
from support import write_config

S = LaneState
START = 1_000_000.0


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


class FakeTmux:
    """Records what the daemon does. `live` is the set of running sessions."""

    def __init__(self) -> None:
        self.live: set[str] = set()
        self.launched: list[tuple[str, Path, list[str], dict[str, str]]] = []
        self.typed: list[tuple[str, str]] = []
        self.killed: list[str] = []
        self.fail_sessions = False
        self.fail_new: set[str] = set()
        self.fail_type: set[str] = set()
        self.on_sessions: Callable[[], None] | None = None

    def sessions(self) -> set[str]:
        if self.on_sessions is not None:
            hook, self.on_sessions = self.on_sessions, None
            hook()
        if self.fail_sessions:
            raise TmuxError("tmux is not answering")
        return set(self.live)

    def has(self, name: str) -> bool:
        if self.fail_sessions:
            raise TmuxError("tmux is not answering")
        return name in self.live

    def new(self, name: str, cwd: Path, argv: list[str], env: dict[str, str], **_: int) -> None:
        if name in self.fail_new:
            raise TmuxError(f"cannot start {name}")
        if not Path(cwd).is_dir():
            raise TmuxError(f"working directory does not exist: {cwd}")
        self.live.add(name)
        self.launched.append((name, Path(cwd), argv, env))

    def type_line(self, name: str, text: str) -> None:
        if "\n" in text or "\r" in text:
            raise ValueError("lanes only types single lines")
        if name in self.fail_type:
            raise TmuxError(f"cannot type into {name}")
        self.typed.append((name, text))

    def kill(self, name: str) -> None:
        self.killed.append(name)
        self.live.discard(name)

    def launched_names(self) -> list[str]:
        return [name for name, *_ in self.launched]


class FakeKeepAwake:
    def __init__(self) -> None:
        self.applied: list[Hold] = []
        self.released = 0

    def apply(self, hold: Hold) -> None:
        self.applied.append(hold)

    def release(self) -> None:
        self.released += 1


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.project = tmp_path / "proj"
        self.project.mkdir()
        self.manager_dir = tmp_path / "mgr"
        self.manager_dir.mkdir()
        self.state_dir = tmp_path / "state"
        self.config = tmp_path / "config.toml"
        self.tmux = FakeTmux()
        self.clock = Clock()
        self.keep = FakeKeepAwake()
        self.sessions = tmp_path / "claude-sessions"  # Claude Code's open-session records
        self.sessions.mkdir()
        self.spawned: list[tuple[list[str], dict[str, str], str]] = []
        self.daemons: list[Daemon] = []
        self.expect_errors = False  # a test that makes the daemon log a traceback says so
        self.processes: dict[int, subprocess.Popen] = {}  # developer sessions `hold_on_child` made

    def write(self, lanes: list[dict], **kwargs) -> None:
        write_config(
            self.config,
            project_path=self.project,
            manager_cwd=self.manager_dir,
            lanes=lanes,
            **kwargs,
        )

    def spawn(self, argv: list[str], env: dict[str, str], stdin: str) -> None:
        self.spawned.append((argv, env, stdin))

    def daemon(self, holds: dict[str, OutsideHold] | None = None) -> Daemon:
        made = Daemon(
            self.config,
            self.state_dir,
            self.tmux,
            ["lanes"],
            clock=self.clock,
            keep_awake=self.keep,
            holds=holds,
            sessions_dir=self.sessions,
            spawn=self.spawn,
        )
        self.daemons.append(made)
        return made

    def started(self, holds: dict[str, OutsideHold] | None = None) -> Daemon:
        made = self.daemon(holds)
        made.startup()
        return made

    def state(self) -> DaemonState:
        return StateStore(self.state_dir / "state.json").load()

    def lane(self, lane_id: str) -> LaneRecord:
        return self.state().lanes[lane_id]

    def seed(
        self,
        lanes: dict[str, LaneState | LaneRecord],
        manager: ManagerState | ManagerRecord | None = None,
    ) -> None:
        state = DaemonState.empty()
        for lane_id, value in lanes.items():
            state.lanes[lane_id] = (
                value
                if isinstance(value, LaneRecord)
                else LaneRecord(lane_id, value, START - 1)
            )
        if isinstance(manager, ManagerRecord):
            state.manager = manager
        elif manager is not None:
            state.manager = ManagerRecord(manager, START - 100)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        StateStore(self.state_dir / "state.json").save(state)

    def send(self, daemon: Daemon, command: str, target: str | None = None, text: str | None = None):
        """Write a command, step once, and return its reply (None when none came)."""
        command_id = inbox.write_command(self.state_dir, command, target, text)
        daemon.step()
        return inbox.wait_reply(self.state_dir, command_id, timeout=0)

    def event(self, kind: EventKind, lane: str, **fields) -> None:
        inbox.write_event(self.state_dir, Event(kind, lane, self.clock.now, session_id="s", **fields))

    def log(self) -> str:
        return (self.state_dir / "daemon.log").read_text()

    def end_session(self, hold: OutsideHold) -> None:
        """The developer's session `hold` names exits: its process is gone and so is its record."""
        proc = self.processes[hold.pid]
        proc.kill()
        proc.wait()
        (self.sessions / f"{hold.pid}.json").unlink(missing_ok=True)

    def close(self) -> None:
        for proc in self.processes.values():
            proc.kill()
            proc.wait()
        for made in self.daemons:
            made.close()
        log = self.state_dir / "daemon.log"
        if not self.expect_errors and log.exists():
            assert "Traceback" not in log.read_text(), log.read_text()


@pytest.fixture
def rig(tmp_path):
    made = Rig(tmp_path)
    yield made
    made.close()


@pytest.fixture(autouse=True)
def signal_handlers_are_given_back():
    """A daemon takes SIGTERM at startup and SIGHUP in `run_forever`; `close` gives both back."""
    before = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP)}
    yield
    after = {number: signal.getsignal(number) for number in before}
    for number, handler in before.items():  # undo a leak, so one test cannot break the next
        signal.signal(number, handler)
    assert after == before


def lanes_ab(**extra) -> list[dict]:
    return [{"id": "a", "wake_on_commits": False, **extra}, {"id": "b", "wake_on_commits": False}]


# --- startup -----------------------------------------------------------------------------


def test_startup_launches_new_lanes_and_the_manager(rig):
    rig.write(lanes_ab())
    rig.started()

    assert sorted(rig.tmux.launched_names()) == ["a", "b", "manager"]
    state = rig.state()
    assert state.lanes["a"].state is S.STARTING
    assert state.lanes["a"].since == START
    assert state.lanes["b"].state is S.STARTING
    assert state.manager.state is ManagerState.STARTING
    assert state.manager.last_launch == START
    launched = {name: (argv, env) for name, _, argv, env in rig.tmux.launched}
    assert launched["a"][1]["LANES_LANE"] == "a"
    assert launched["a"][1]["LANES_STATE_DIR"] == str(rig.state_dir)
    assert launched["a"][1]["LANES_JUDGE"] == "1"  # the judge is on by default
    assert launched["a"][1]["LANES_JUDGE_MODEL"] == "haiku"
    assert launched["a"][1]["LANES_CLAUDE"]
    assert launched["manager"][1]["LANES_LANE"] == "manager"
    assert "LANES_JUDGE" not in launched["manager"][1]  # the manager's Stop is never judged
    hooks = json.loads((rig.state_dir / "hooks.json").read_text())
    assert hooks["hooks"]["Stop"][0]["hooks"][0]["command"] == "lanes hook Stop"
    assert hooks["hooks"]["Stop"][0]["hooks"][0]["timeout"] == 120  # room for the judge
    assert read_pid(rig.state_dir) == os.getpid()


def test_startup_live_session_with_a_stopped_record_needs_you(rig):
    rig.write(lanes_ab())
    rig.tmux.live = {"a", "manager"}
    rig.started()

    record = rig.lane("a")
    assert record.state is S.WAITING_ON_YOU
    assert record.note == "found a running session; state unknown"
    assert "a" not in rig.tmux.launched_names()


def test_startup_found_session_forgets_an_old_runs_message_so_drop_cannot_save_it(rig):
    rig.write(lanes_ab())
    rig.seed(
        {"a": LaneRecord("a", S.STOPPED, START - 1, last_message="an old run's message"), "b": S.PAUSED},
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    record = rig.lane("a")
    assert record.state is S.WAITING_ON_YOU
    assert record.last_message == ""

    reply = rig.send(daemon, "drop", "a")

    assert reply["ok"] is True
    # Whatever the machine saves as DROPPED, it is not the old run's message.
    for report in list_reports(rig.state_dir, "a"):
        assert "old run" not in report.read_text()


def test_startup_keeps_the_record_of_a_live_session(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.DONE}, manager=ManagerState.BUSY)
    rig.tmux.live = {"a", "b", "manager"}
    rig.started()

    assert rig.lane("a").state is S.RUNNING
    assert rig.state().manager.state is ManagerState.BUSY
    assert rig.tmux.launched == []


def test_startup_a_live_manager_that_was_stopped_becomes_idle(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.STOPPED)
    rig.tmux.live = {"manager"}
    rig.started()

    assert rig.state().manager.state is ManagerState.IDLE


def test_startup_a_live_manager_that_is_still_starting_stays_starting(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.STARTING)
    rig.tmux.live = {"manager"}
    rig.started()

    manager = rig.state().manager
    assert manager.state is ManagerState.STARTING  # its SessionStart has not come yet
    assert manager.since == START - 100  # and it has been starting since before the restart
    assert rig.tmux.launched == []


@pytest.mark.parametrize(
    "state", [S.RUNNING, S.WAITING_ON_YOU, S.LIMITED, S.RETRYING, S.STOPPING]
)
def test_startup_mid_run_without_a_session_is_crashed_and_notifies(rig, state):
    rig.write(lanes_ab())
    rig.seed({"a": state, "b": S.PAUSED})
    rig.started()

    assert rig.lane("a").state is S.CRASHED
    assert "a" not in rig.tmux.launched_names()
    notes = rig.state().pending_notifications
    assert len(notes) == 1
    assert notes[0].startswith("(lanes) notify: a stopped mid-run")
    assert "lanes restart a" in notes[0]


def test_startup_applies_the_backlog_before_a_dead_lane_can_be_marked_crashed(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}  # a's session is gone: the run ended while the daemon was down
    rig.event(EventKind.PROMPT_SUBMIT, "a", prompt="answer")
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    rig.started()

    [report] = list_reports(rig.state_dir, "a")
    assert report.read_text() == "built\nLANES: DONE"
    assert rig.lane("a").state is S.STARTING  # DONE, then relaunched: its session is gone
    assert "a" in rig.tmux.launched_names()
    # No "stopped mid-run" notice, queued or already typed to the (idle) manager.
    assert rig.state().pending_notifications == []
    assert [line for target, line in rig.tmux.typed if target == "manager"] == []


def test_startup_a_dead_mid_run_lane_with_nothing_in_the_backlog_is_crashed_by_the_first_tick(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    rig.started()

    assert rig.lane("a").state is S.CRASHED
    [(target, line)] = rig.tmux.typed  # the notice, typed to the idle manager in the same step
    assert target == "manager"
    assert "a stopped mid-run" in line and "lanes restart a" in line


def test_startup_a_prompt_in_the_backlog_cancels_a_clear_that_came_due_while_down(rig):
    rig.write(lanes_ab())
    rig.seed(
        {"a": LaneRecord("a", S.DONE, START - 500, until=START - 400), "b": S.PAUSED},
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "manager"}
    rig.event(EventKind.PROMPT_SUBMIT, "a", prompt="the developer typed")
    rig.started()

    assert rig.tmux.typed == []
    record = rig.lane("a")
    assert record.state is S.RUNNING
    assert record.until is None


def test_startup_paused_and_crashed_stay_as_they_are(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.CRASHED})
    rig.started()

    assert rig.lane("a").state is S.PAUSED
    assert rig.lane("b").state is S.CRASHED
    assert rig.state().pending_notifications == []


@pytest.mark.parametrize("state", [S.DONE, S.NOTHING_TO_DO, S.STARTING, S.STOPPED])
def test_startup_launches_every_other_state(rig, state):
    rig.write(lanes_ab())
    rig.seed({"a": state, "b": S.PAUSED})
    rig.started()

    assert "a" in rig.tmux.launched_names()
    assert rig.lane("a").state is S.STARTING
    assert rig.lane("a").since == START


def test_startup_relaunch_of_an_overdue_start_reports_its_own_timeout_again(rig):
    rig.write(lanes_ab())
    overdue = LaneRecord("a", S.STARTING, START - 500, note="old overdue note", start_overdue=True)
    rig.seed({"a": overdue, "b": S.PAUSED})
    rig.started()

    a = rig.lane("a")
    assert a.state is S.STARTING
    assert a.start_overdue is False
    assert a.note == ""
    assert "a" in rig.tmux.launched_names()


def test_startup_kills_and_drops_a_lane_that_is_no_longer_configured(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED, "ghost": S.RUNNING})
    rig.tmux.live = {"ghost", "manager"}
    rig.started()

    assert "ghost" in rig.tmux.killed
    assert "ghost" not in rig.state().lanes


def test_startup_drains_the_backlog_before_the_first_tick(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    rig.event(EventKind.PROMPT_SUBMIT, "a", prompt="x")
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    rig.started()

    # DONE was processed (a report), and the lane moved on: never WAITING_ON_YOU.
    assert len(list_reports(rig.state_dir, "a")) == 1
    assert rig.lane("a").state is S.STARTING
    assert rig.tmux.typed == [("a", "/clear")]


def test_a_second_daemon_is_refused_and_the_first_keeps_the_pid_file(rig):
    rig.write(lanes_ab())
    first = rig.started()
    second = rig.daemon()

    with pytest.raises(SystemExit, match="lanes daemon already running"):
        second.startup()
    second.close()

    assert lock_held(rig.state_dir) is True
    assert read_pid(rig.state_dir) == os.getpid()
    first.close()
    assert lock_held(rig.state_dir) is False
    rig.started()  # the lock is free again


def test_a_second_daemon_raises_already_running_which_is_a_system_exit(rig):
    rig.write(lanes_ab())
    rig.started()
    second = rig.daemon()

    with pytest.raises(AlreadyRunning) as refused:
        second.startup()

    assert isinstance(refused.value, SystemExit)  # callers that catch SystemExit still do
    assert str(refused.value) == "lanes daemon already running"
    assert refused.value.code == "lanes daemon already running"


def test_startup_failure_releases_the_lock(rig):
    rig.config.write_text("this is not toml [")
    made = rig.daemon()

    with pytest.raises(Exception, match="not valid TOML"):
        made.startup()

    assert lock_held(rig.state_dir) is False


# --- the step: events, ticks, failures ---------------------------------------------------


def test_an_event_for_an_unknown_lane_is_logged_and_dropped(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    rig.event(EventKind.STOP, "nobody", message="LANES: DONE")
    daemon.step()

    assert "nobody" in rig.log()
    assert "nobody" not in rig.state().lanes


def test_events_are_applied_in_the_order_they_were_written(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.STARTING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.event(EventKind.SESSION_START, "a", source="startup")
    rig.event(EventKind.STOP, "a", message="done\nLANES: NOTHING TO DO")
    daemon.step()

    record = rig.lane("a")
    assert record.state is S.NOTHING_TO_DO
    assert record.runs == 1
    assert rig.tmux.typed[0][0] == "a"
    assert rig.tmux.typed[0][1].startswith("/work ")


def test_a_tmux_read_failure_skips_the_ticks_and_never_marks_a_crash(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    rig.tmux.live = set()
    rig.tmux.fail_sessions = True
    daemon.step()
    assert rig.lane("a").state is S.RUNNING
    assert rig.state().pending_notifications == []
    assert "tmux is not answering" in rig.log()

    rig.tmux.fail_sessions = False
    daemon.step()
    assert rig.lane("a").state is S.CRASHED


def test_a_resume_is_kept_for_the_next_step_when_tmux_cannot_be_read(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    rig.tmux.fail_sessions = True
    command_id = inbox.write_command(rig.state_dir, "resume", "a", None)
    daemon.step()
    assert inbox.wait_reply(rig.state_dir, command_id, timeout=0) is None
    assert rig.lane("a").state is S.PAUSED

    rig.tmux.fail_sessions = False
    daemon.step()
    reply = inbox.wait_reply(rig.state_dir, command_id, timeout=0)
    assert reply is not None and reply["ok"] is True
    assert rig.lane("a").state is S.STARTING
    assert rig.tmux.typed == [("a", "/clear")]


def test_a_launch_that_fails_at_startup_crashes_the_lane_in_the_first_step(rig):
    rig.write(lanes_ab())
    rig.tmux.fail_new = {"a"}
    rig.started()

    assert rig.lane("a").state is S.CRASHED
    assert rig.lane("b").state is S.STARTING
    assert "cannot start a" in rig.log()
    assert any("a didn't start" in note for note in rig.state().pending_notifications)


def test_a_failed_launch_leaves_the_lane_starting_and_the_next_tick_crashes_it(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    rig.write([*lanes_ab(), {"id": "c", "wake_on_commits": False}])
    rig.tmux.fail_new = {"c"}

    reply = rig.send(daemon, "reload")

    assert reply["ok"] is True
    assert rig.lane("c").state is S.STARTING
    assert "cannot start c" in rig.log()
    daemon.step()
    assert rig.lane("c").state is S.CRASHED
    assert any("c didn't start" in note for note in rig.state().pending_notifications)


def test_a_failed_type_is_logged_and_the_step_goes_on(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.RUNNING}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    rig.event(EventKind.STOP, "a", message="x\nLANES: DONE")
    rig.event(EventKind.STOP, "b", message="y\nLANES: DONE")
    daemon.step()

    assert "cannot type into a" in rig.log()
    assert ("b", "/clear") in rig.tmux.typed
    assert len(list_reports(rig.state_dir, "a")) == 1
    assert len(list_reports(rig.state_dir, "b")) == 1


def couldnt_type(rig, lane: str = "a", error: str | None = None) -> str:
    """The notice the manager gets when lanes cannot type into a lane's session."""
    error = error or f"cannot type into {lane}"
    return (
        f"(lanes) notify: {lane}: lanes couldn't type into its session ({error}); "
        f"check it with lanes attach {lane}"
    )


def done_lane_with_a_clear_due(rig) -> Daemon:
    """a is DONE and its clear comes due at START + 11; the manager is idle."""
    rig.write(lanes_ab())
    rig.seed(
        {"a": LaneRecord("a", S.DONE, START - 5, until=START + 10), "b": S.PAUSED},
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.clock.now = START + 11
    return daemon


def test_a_type_that_fails_puts_the_lane_back_and_the_next_step_tries_again(rig):
    daemon = done_lane_with_a_clear_due(rig)
    rig.tmux.fail_type = {"a"}

    daemon.step()

    record = rig.lane("a")
    assert record.state is S.DONE  # not STARTING: nothing was typed
    assert record.until == START + 10  # and the clear is still due
    assert ("a", "/clear") not in rig.tmux.typed
    assert "cannot type into a" in rig.log()

    rig.tmux.fail_type = set()
    daemon.step()

    assert rig.lane("a").state is S.STARTING
    assert ("a", "/clear") in rig.tmux.typed


def test_a_type_that_fails_tells_the_manager_once(rig):
    daemon = done_lane_with_a_clear_due(rig)
    rig.tmux.fail_type = {"a"}

    for _ in range(3):
        daemon.step()

    told = [line for target, line in rig.tmux.typed if target == "manager"]
    assert told == [couldnt_type(rig)]  # three failed steps, one notice


def test_a_notice_for_a_failed_type_comes_again_after_a_type_worked(rig):
    daemon = done_lane_with_a_clear_due(rig)
    rig.tmux.fail_type = {"a"}
    daemon.step()
    rig.tmux.fail_type = set()
    daemon.step()  # the clear goes through; a is STARTING
    assert rig.lane("a").state is S.STARTING
    rig.event(EventKind.STOP, "manager", message="handled")  # the manager is done with the notice
    rig.tmux.fail_type = {"a"}
    daemon._state.lanes["a"] = LaneRecord("a", S.DONE, START, until=START)  # due again

    daemon.step()

    told = [line for target, line in rig.tmux.typed if target == "manager"]
    assert told == [couldnt_type(rig), couldnt_type(rig)]


def test_a_failed_type_is_logged_at_most_once_a_minute(rig):
    daemon = done_lane_with_a_clear_due(rig)
    rig.tmux.fail_type = {"a"}

    for _ in range(3):
        daemon.step()
    assert rig.log().count("typing into a failed:") == 1

    rig.clock.now += 61
    daemon.step()
    assert rig.log().count("typing into a failed:") == 2


FAILED_TYPE = "lanes couldn't type into its session (cannot type into a)"


@pytest.mark.parametrize(
    ("command", "state", "text"),
    [
        ("resume", S.PAUSED, None),
        ("poke", S.NOTHING_TO_DO, None),
        ("drop", S.WAITING_ON_YOU, None),
        ("next", S.NOTHING_TO_DO, "/work again"),
    ],
)
def test_a_command_whose_type_fails_is_answered_not_ok_and_the_lane_stays_as_it_was(
    rig, command, state, text
):
    rig.write(lanes_ab())
    rig.seed({"a": state, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    before = rig.lane("a")

    reply = rig.send(daemon, command, "a", text)

    assert reply["ok"] is False
    assert FAILED_TYPE in reply["message"]
    assert "lanes attach a" in reply["message"]
    assert rig.lane("a").state is state  # the record was restored
    assert rig.lane("a").next_command == before.next_command
    # and the manager is told too: now, or when it is idle again (a notice may be on its desk)
    told = [line for target, line in rig.tmux.typed if target == "manager"]
    assert any(couldnt_type(rig) in line for line in told) or (
        couldnt_type(rig) in rig.state().pending_notifications
    )


def test_only_the_lane_whose_type_failed_changes_a_projects_reply(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}

    reply = rig.send(daemon, "resume", "p")

    assert reply["ok"] is False
    lines = reply["message"].splitlines()
    assert len(lines) == 2
    assert FAILED_TYPE in lines[0] and lines[0].startswith("a: ")
    assert lines[1] == "b resumed; starting its next run"  # b's went through
    assert rig.lane("a").state is S.PAUSED and rig.lane("b").state is S.STARTING


def test_a_reply_stays_ok_when_the_type_it_queued_goes_through(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    reply = rig.send(daemon, "resume", "a")

    assert reply["ok"] is True and reply["message"] == "a resumed; starting its next run"


def test_a_failed_type_from_a_tick_changes_no_reply(rig):
    daemon = done_lane_with_a_clear_due(rig)
    rig.tmux.fail_type = {"a"}

    reply = rig.send(daemon, "status-ping")

    assert reply["ok"] is True and reply["message"] == "ok"


def test_a_failed_type_for_a_session_start_is_tried_again_with_the_same_event(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.STARTING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    rig.event(EventKind.SESSION_START, "a", source="startup")

    daemon.step()

    record = rig.lane("a")
    assert record.state is S.STARTING and record.runs == 0  # the run did not start
    assert rig.tmux.typed == [("manager", couldnt_type(rig))]

    rig.tmux.fail_type = set()
    daemon.step()  # the SessionStart is not lost: it is applied again

    record = rig.lane("a")
    assert record.state is S.RUNNING and record.runs == 1
    assert [line for target, line in rig.tmux.typed if target == "a"] == [
        rig.tmux.typed[-1][1]
    ]
    assert rig.tmux.typed[-1][1].startswith("/work ")


def test_a_failed_type_undoes_the_events_applied_after_the_one_that_queued_it(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.STARTING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    rig.event(EventKind.SESSION_START, "a", source="startup")
    rig.event(EventKind.PROMPT_SUBMIT, "a", prompt="/work")
    rig.event(EventKind.STOP, "a", message="all done\nLANES: NOTHING TO DO")

    daemon.step()

    assert rig.lane("a").state is S.STARTING  # none of the three happened
    rig.tmux.fail_type = set()
    daemon.step()  # all three are replayed, in order

    assert rig.lane("a").state is S.NOTHING_TO_DO
    assert rig.lane("a").runs == 1


def test_a_failed_type_drops_that_lanes_other_types_but_not_the_other_actions(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.DONE, "b": S.DONE}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    rig.tmux.typed.clear()
    rig.tmux.fail_type = {"a"}
    p = _Pass(now=START, alive={"a", "b", "manager"})
    p.actions = [
        Type("a", "/clear"),
        Type("b", "/clear"),
        Type("a", "second line"),
        SaveReport("a", "kept", "DONE"),
        Notify("something else"),
    ]

    daemon._execute(p)

    assert rig.tmux.typed == [("b", "/clear")]  # a's second Type was not even tried
    assert [r.read_text() for r in list_reports(rig.state_dir, "a")] == ["kept"]
    assert "(lanes) notify: something else" in daemon._state.pending_notifications
    assert couldnt_type(rig) in daemon._state.pending_notifications


def test_a_failed_type_does_not_bring_back_a_lane_that_was_removed_meanwhile(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.DONE, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    before = daemon._state.lanes["a"]
    p = _Pass(now=START, alive={"a", "manager"})
    p.undo["a"] = before
    p.actions = [Type("a", "/clear")]
    del daemon._state.lanes["a"]

    daemon._execute(p)

    assert "a" not in daemon._state.lanes


def test_a_failed_type_keeps_the_record_when_a_later_event_already_saved_a_report(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.STARTING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    rig.event(EventKind.SESSION_START, "a", source="startup")
    rig.event(EventKind.STOP, "a", message="built it\nLANES: DONE")

    daemon.step()  # the command Type fails, but the DONE report was already saved

    assert rig.lane("a").runs == 1  # not rewound to before the run started
    assert len(list_reports(rig.state_dir, "a")) == 1
    rig.tmux.fail_type = set()
    daemon.step()
    assert len(list_reports(rig.state_dir, "a")) == 1  # a replay would have saved it twice


def test_a_failed_type_does_not_rewind_a_cancelled_stop(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.STARTING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    rig.event(EventKind.SESSION_START, "a", source="startup")
    inbox.write_command(rig.state_dir, "stop", None, None)
    inbox.write_command(rig.state_dir, "start", None, None)

    daemon.step()
    rig.tmux.fail_type = set()
    daemon.step()
    daemon.step()

    assert daemon.phase is Phase.RUNNING
    assert rig.lane("a").state is not S.STOPPING  # no replayed `stop` comes back after the cancel


def test_steps_where_tmux_cannot_be_read_do_not_use_up_the_retries(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.STARTING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    rig.tmux.fail_sessions = True
    rig.event(EventKind.SESSION_START, "a", source="startup")

    for _ in range(6):  # more than the retry limit, all with tmux unreadable
        daemon.step()

    rig.tmux.fail_sessions = False
    rig.tmux.fail_type = set()
    daemon.step()

    assert rig.lane("a").state is S.RUNNING
    assert any(t == "a" and line.startswith("/work ") for t, line in rig.tmux.typed)


# --- a Type into a session that is gone is not retried; a Type that keeps failing is given up ---


def manager_notices(rig) -> str:
    """Everything the manager was told or will be told: typed lines, then what is still pending."""
    typed = [line for target, line in rig.tmux.typed if target == "manager"]
    return " ".join([*typed, *rig.state().pending_notifications])


def starting_lane_whose_session_dies(rig) -> Daemon:
    """a is STARTING and its SessionStart(clear) is in the inbox, but its session is already gone."""
    rig.write(lanes_ab())
    rig.seed({"a": S.STARTING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.event(EventKind.SESSION_START, "a", source="clear")
    rig.tmux.live.discard("a")  # it dies before the step
    rig.tmux.fail_type = {"a"}
    return daemon


def processing_files(rig) -> list[Path]:
    return list((rig.state_dir / "inbox" / "processing").glob("*"))


def test_a_session_that_died_before_its_start_ends_crashed_with_one_notice_and_the_inbox_acked(rig):
    daemon = starting_lane_whose_session_dies(rig)

    for _ in range(4):
        daemon.step()

    assert rig.lane("a").state is S.CRASHED
    told = manager_notices(rig)
    assert told.count("stopped mid-run (session gone)") == 1
    assert "couldn't type" not in told and "can't type" not in told
    assert daemon._carry == []
    assert processing_files(rig) == []  # the event was acknowledged
    assert rig.lane("a").runs == 1  # the start was applied once, not once a second


@pytest.mark.parametrize(("command", "wait"), [("stop_now", 0), ("stop", 61)])
def test_a_stop_completes_after_a_session_died_before_its_start(rig, command, wait):
    daemon = starting_lane_whose_session_dies(rig)
    daemon.step()

    assert rig.send(daemon, command)["ok"] is True
    rig.clock.now += wait  # a graceful stop gives the manager a minute to hear the crash notice
    daemon.step()

    assert daemon.phase is Phase.STOPPED
    assert processing_files(rig) == []


def test_a_type_that_fails_because_the_session_went_away_keeps_the_record_the_step_made(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.DONE, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    before = daemon._state.lanes["a"]
    after = dataclasses.replace(before, state=S.STARTING, since=START + 1)
    daemon._state.lanes["a"] = after
    rig.tmux.live.discard("a")  # it died after the sessions were read: `p.alive` still has it
    rig.tmux.fail_type = {"a"}
    p = _Pass(now=START, alive={"a", "manager"})
    p.undo["a"] = before
    p.replay["a"] = [{"type": "event", "kind": "session_start", "lane": "a"}]
    p.actions = [Type("a", "/clear")]

    daemon._execute(p)

    assert daemon._state.lanes["a"] == after
    assert daemon._carry == []
    assert daemon._state.pending_notifications == []


def test_a_session_that_is_not_in_the_alive_set_is_gone_even_if_tmux_has_it_again(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.DONE, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    before = daemon._state.lanes["a"]
    after = dataclasses.replace(before, state=S.CRASHED, since=START + 1)
    daemon._state.lanes["a"] = after
    rig.tmux.fail_type = {"a"}
    p = _Pass(now=START, alive={"manager"})  # the step saw it gone
    p.undo["a"] = before
    p.actions = [Type("a", "/clear")]

    daemon._execute(p)

    assert daemon._state.lanes["a"] == after


def test_when_tmux_cannot_be_read_a_failed_type_is_still_undone(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.DONE, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    before = daemon._state.lanes["a"]
    daemon._state.lanes["a"] = dataclasses.replace(before, state=S.STARTING, since=START + 1)
    rig.tmux.fail_sessions = True  # neither `sessions()` nor `has()` answers
    rig.tmux.fail_type = {"a"}
    p = _Pass(now=START, alive=set(), known=False)
    p.undo["a"] = before
    p.actions = [Type("a", "/clear")]

    daemon._execute(p)

    assert daemon._state.lanes["a"] == before  # not known to be gone: the old rule holds


def test_a_command_whose_type_failed_because_the_session_is_gone_is_still_answered_not_ok(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    command_id = inbox.write_command(rig.state_dir, "poke", "a", None)
    # the session goes away after the step read the sessions and before the Type
    original = rig.tmux.type_line

    def die_then_fail(name, text):
        rig.tmux.live.discard("a")
        return original(name, text)

    rig.tmux.type_line = die_then_fail
    daemon.step()

    reply = inbox.wait_reply(rig.state_dir, command_id, timeout=0)
    assert reply["ok"] is False
    assert FAILED_TYPE in reply["message"]
    assert "as it was" not in reply["message"]  # the record was not put back


def failing_start(rig) -> Daemon:
    """a is STARTING, its session is alive, and every Type into it fails."""
    rig.write(lanes_ab())
    rig.seed({"a": S.STARTING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    rig.event(EventKind.SESSION_START, "a", source="startup")
    return daemon


CANT_TYPE = (
    "(lanes) notify: a: lanes can't type into its session (cannot type into a); "
    "check it with lanes attach a"
)


def test_the_third_replay_of_a_failed_type_is_the_last(rig):
    daemon = failing_start(rig)

    for _ in range(3):
        daemon.step()
        assert rig.lane("a").state is S.STARTING  # undone, to be tried again
    assert "can't type" not in manager_notices(rig)

    daemon.step()  # the fourth failure: the record the step made stands

    assert rig.lane("a").state is S.RUNNING and rig.lane("a").runs == 1
    assert daemon._carry == []
    assert processing_files(rig) == []
    assert manager_notices(rig).count(CANT_TYPE.removeprefix("(lanes) notify: ")) == 1
    assert CANT_TYPE in rig.state().pending_notifications  # the manager is busy with the first notice


def test_the_give_up_notice_goes_out_once(rig):
    daemon = failing_start(rig)

    for _ in range(8):
        daemon.step()

    assert manager_notices(rig).count("can't type into its session") == 1
    assert rig.lane("a").runs == 1  # nothing was applied again


def test_the_failure_count_starts_over_after_a_type_went_through(rig):
    daemon = failing_start(rig)
    daemon.step()
    daemon.step()  # two failures
    rig.tmux.fail_type = set()
    daemon.step()  # the start is typed
    assert rig.lane("a").state is S.RUNNING and rig.lane("a").runs == 1

    # A second /clear starts a new run; its Type fails three times before it goes through.
    inbox.write_event(
        rig.state_dir,
        Event(EventKind.SESSION_START, "a", rig.clock.now, session_id="s2", source="clear"),
    )
    rig.tmux.fail_type = {"a"}
    for _ in range(3):
        daemon.step()
    assert rig.lane("a").runs == 1  # undone each time: the count was not 2 + 3
    assert "can't type" not in manager_notices(rig)

    rig.tmux.fail_type = set()
    daemon.step()
    assert rig.lane("a").runs == 2


# --- the restore keeps the commands applied after the snapshot ---


def test_a_command_applied_after_a_failed_type_is_applied_again_without_a_second_reply(rig):
    daemon = failing_start(rig)
    command_id = inbox.write_command(rig.state_dir, "pause", "a", None)

    daemon.step()

    reply = inbox.wait_reply(rig.state_dir, command_id, timeout=0)
    assert reply["ok"] is True and "will pause" in reply["message"]
    assert rig.lane("a").state is S.STARTING  # restored, with the pause undone for now

    rig.tmux.fail_type = set()
    daemon.step()

    record = rig.lane("a")
    assert record.state is S.STOPPING and record.stop_target is StopTarget.PAUSE
    assert record.runs == 1
    assert inbox.wait_reply(rig.state_dir, command_id, timeout=0) is None  # answered once
    assert [line for target, line in rig.tmux.typed if target == "a"][0].startswith("/work")


def test_a_replayed_command_is_for_the_lane_that_failed_not_the_whole_project(rig):
    daemon = failing_start(rig)
    inbox.write_command(rig.state_dir, "pause", "p", None)  # the project: a and b

    daemon.step()

    replayed = [body for body in daemon._carry if body.get("type") == "command"]
    assert [(body["command"], body["target"], body["id"]) for body in replayed] == [
        ("pause", "a", None)
    ]
    assert [body["type"] for body in daemon._carry] == ["event", "command"]  # in order


def test_a_command_whose_own_type_failed_is_not_replayed_but_the_one_after_it_is(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.WAITING_ON_YOU, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}
    drop_id = inbox.write_command(rig.state_dir, "drop", "a", None)
    pause_id = inbox.write_command(rig.state_dir, "pause", "a", None)

    daemon.step()

    assert inbox.wait_reply(rig.state_dir, drop_id, timeout=0)["ok"] is False  # told: not done
    assert inbox.wait_reply(rig.state_dir, pause_id, timeout=0)["ok"] is True
    assert [body["command"] for body in daemon._carry] == ["pause"]  # not the drop

    rig.tmux.fail_type = set()
    daemon.step()

    record = rig.lane("a")
    assert record.state is S.STOPPING and record.stop_target is StopTarget.PAUSE
    assert not [line for target, line in rig.tmux.typed if target == "a"]  # the drop never typed


def test_a_lane_that_is_still_finishing_its_run_after_a_reload_can_be_addressed(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.RUNNING}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    rig.write([{"id": "a", "wake_on_commits": False}])
    assert rig.send(daemon, "reload")["ok"] is True
    assert "b" in daemon._retiring

    assert [lane.id for lane in daemon._expand("b")] == ["b"]


def test_a_failed_nightly_clear_of_the_manager_is_tried_again(rig, monkeypatch):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        rig.clock.now = 1_800_000_000.0  # 2027-01-15 08:00 UTC, past 04:00 and long idle
        rig.tmux.fail_type = {"manager"}
        daemon.step()
        assert rig.state().manager.last_clear_day is None  # not marked as cleared today
        assert rig.state().manager.state is ManagerState.IDLE  # nothing was typed, so not busy
        assert rig.state().pending_notifications == []  # and no notice: it is the manager itself

        rig.tmux.fail_type = set()
        rig.clock.now += 1
        daemon.step()
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()

    assert ("manager", "/clear") in rig.tmux.typed
    assert rig.state().manager.last_clear_day == "2027-01-15"
    assert rig.state().manager.state is ManagerState.BUSY


def test_typed_text_is_collapsed_to_one_line_and_blank_text_is_not_typed(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    # `type_line` raises ValueError on a newline; the daemon collapses the text first.
    daemon._type("a", "one\ntwo\r\nthree")
    daemon._type("a", "   ")

    assert rig.tmux.typed == [("a", "one two three")]


def test_notifications_are_typed_to_the_manager_as_one_line_once_it_is_idle(rig):
    rig.write([{"id": "a", "name": "multi\nline", "wake_on_commits": False}, lanes_ab()[1]])
    rig.seed({"a": S.RUNNING, "b": S.PAUSED})  # a's session is gone; the manager gets launched
    daemon = rig.started()

    assert rig.lane("a").state is S.CRASHED
    assert rig.state().manager.state is ManagerState.STARTING
    assert len(rig.state().pending_notifications) == 1  # the manager is not up yet
    assert "\n" in rig.state().pending_notifications[0]
    assert rig.tmux.typed == []

    rig.event(EventKind.SESSION_START, "manager", source="startup")
    daemon.step()

    # Typed to an idle manager, which is working on it from now on: BUSY until its Stop.
    assert rig.state().manager.state is ManagerState.BUSY
    assert rig.state().manager.since == START
    assert rig.state().pending_notifications == []
    [(target, text)] = rig.tmux.typed
    assert target == "manager"
    assert text.startswith("(lanes) notify: multi line stopped mid-run")

    rig.event(EventKind.STOP, "manager", message="handled")
    daemon.step()
    assert rig.state().manager.state is ManagerState.IDLE


def manager_daemon(rig, manager: ManagerState) -> Daemon:
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=manager)
    rig.tmux.live = {"manager"}
    return rig.started()


def test_one_notification_is_typed_as_one_prefixed_line(rig):
    daemon = manager_daemon(rig, ManagerState.IDLE)
    daemon._state.pending_notifications.append("(lanes) notify: a stopped mid-run")

    daemon.step()

    assert rig.tmux.typed == [("manager", "(lanes) notify: a stopped mid-run")]
    assert rig.state().pending_notifications == []


def test_several_notifications_are_typed_as_one_line_joined_with_a_bar(rig):
    daemon = manager_daemon(rig, ManagerState.IDLE)
    daemon._state.pending_notifications.extend(
        [
            "(lanes) notify: a stopped mid-run",
            "(lanes) notify: b: out of work",
            "(lanes) notify: c   has\na  gap",
        ]
    )

    daemon.step()

    assert rig.tmux.typed == [
        ("manager", "(lanes) notify: a stopped mid-run | b: out of work | c has a gap")
    ]
    assert rig.state().pending_notifications == []


def test_the_notification_line_is_cut_to_a_thousand_characters(rig):
    daemon = manager_daemon(rig, ManagerState.IDLE)
    daemon._state.pending_notifications.extend(
        f"(lanes) notify: lane {number} {'x' * 200}" for number in range(8)
    )

    daemon.step()

    [(target, line)] = rig.tmux.typed
    assert target == "manager"
    assert len(line) == 1000
    assert line.startswith("(lanes) notify: lane 0 " + "x" * 200 + " | lane 1 ")
    assert rig.state().pending_notifications == []  # all of them went, the line is what was cut
    assert "is cut to 1000" in rig.log()


def test_notifications_wait_while_the_manager_is_busy_and_go_when_it_is_idle(rig):
    daemon = manager_daemon(rig, ManagerState.BUSY)
    daemon._state.pending_notifications.append("(lanes) notify: a stopped mid-run")

    daemon.step()
    assert rig.tmux.typed == []  # never into a turn that is running
    assert rig.state().pending_notifications == ["(lanes) notify: a stopped mid-run"]

    rig.event(EventKind.STOP, "manager", message="done")
    daemon.step()

    assert rig.tmux.typed == [("manager", "(lanes) notify: a stopped mid-run")]
    assert rig.state().pending_notifications == []


def test_notifications_wait_while_the_manager_is_starting(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    daemon = rig.started()  # no manager session: it is launched and STARTING
    rig.tmux.live.add("manager")
    daemon._state.pending_notifications.append("(lanes) notify: a stopped mid-run")

    daemon.step()

    assert rig.state().manager.state is ManagerState.STARTING
    assert rig.tmux.typed == []
    assert len(rig.state().pending_notifications) == 1


def test_a_line_that_is_not_a_notification_is_typed_alone_before_the_notifications(rig):
    daemon = manager_daemon(rig, ManagerState.IDLE)
    daemon._state.pending_notifications.extend(
        ["/clear", "(lanes) notify: a", "(lanes) notify: b"]
    )

    daemon.step()
    assert rig.tmux.typed == [("manager", "/clear")]  # one line per step, so /clear takes effect
    assert rig.state().manager.state is ManagerState.BUSY

    daemon.step()
    assert rig.tmux.typed == [("manager", "/clear")]  # not while the manager is on it

    rig.event(EventKind.SESSION_START, "manager", source="clear")  # the /clear has taken effect
    daemon.step()
    assert rig.tmux.typed[1:] == [("manager", "(lanes) notify: a | b")]
    assert rig.state().pending_notifications == []


def test_blank_notifications_are_dropped_without_typing(rig):
    daemon = manager_daemon(rig, ManagerState.IDLE)
    daemon._state.pending_notifications.extend(["(lanes) notify:  ", "  "])

    daemon.step()

    assert rig.tmux.typed == []
    assert rig.state().pending_notifications == []


def test_a_failed_flush_logs_at_most_once_a_minute_and_keeps_everything_pending(rig):
    daemon = manager_daemon(rig, ManagerState.IDLE)
    rig.tmux.fail_type = {"manager"}
    daemon._state.pending_notifications.extend(["(lanes) notify: a", "(lanes) notify: b"])

    for _ in range(5):
        daemon.step()

    assert rig.log().count("cannot tell the manager") == 1
    assert rig.state().pending_notifications == ["(lanes) notify: a", "(lanes) notify: b"]

    rig.clock.now += 61
    daemon.step()
    assert rig.log().count("cannot tell the manager") == 2

    rig.tmux.fail_type = set()
    daemon.step()
    assert rig.tmux.typed == [("manager", "(lanes) notify: a | b")]
    assert rig.state().pending_notifications == []


def test_a_notification_stays_pending_when_typing_it_fails(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    rig.tmux.fail_type = {"manager"}
    daemon = rig.started()

    assert len(rig.state().pending_notifications) == 1
    rig.tmux.fail_type = set()
    daemon.step()
    assert rig.state().pending_notifications == []
    assert len(rig.tmux.typed) == 1


def test_a_manager_type_waits_in_the_pending_list_while_it_is_starting(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    daemon = rig.started()  # no manager session: it is launched, and STARTING
    assert rig.state().manager.state is ManagerState.STARTING

    daemon._type("manager", "/clear")

    assert rig.tmux.typed == []
    assert daemon._state.pending_notifications == ["/clear"]


def configured_without_a_manager_cwd(monkeypatch) -> None:
    """Make `load_config` hand back a config with `[manager] cwd` unset (None)."""
    real = daemon_module.load_config

    def load(path):
        cfg = real(path)
        return dataclasses.replace(cfg, manager=dataclasses.replace(cfg.manager, cwd=None))

    monkeypatch.setattr(daemon_module, "load_config", load)


def test_the_manager_runs_in_lanes_own_folder_when_no_cwd_is_configured(rig, monkeypatch):
    configured_without_a_manager_cwd(monkeypatch)
    rig.write(lanes_ab())
    rig.started()

    [(_, cwd, _, _)] = [item for item in rig.tmux.launched if item[0] == "manager"]
    assert cwd == rig.state_dir / "manager"
    assert cwd.is_dir()  # the daemon made it


def test_a_relaunched_manager_goes_to_lanes_own_folder_too(rig, monkeypatch):
    configured_without_a_manager_cwd(monkeypatch)
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()
    assert rig.tmux.launched == []

    rig.tmux.live.clear()
    rig.clock.now += 400  # past the relaunch cooldown
    daemon.step()

    assert [(name, cwd) for name, cwd, _, _ in rig.tmux.launched] == [
        ("manager", rig.state_dir / "manager")
    ]


def test_a_configured_manager_cwd_is_used_as_it_is(rig):
    rig.write(lanes_ab())
    rig.started()

    [(_, cwd, _, _)] = [item for item in rig.tmux.launched if item[0] == "manager"]
    assert cwd == rig.manager_dir
    assert not (rig.state_dir / "manager").exists()


def starting_manager(rig, since: float) -> Daemon:
    """A daemon whose live manager session has been STARTING since `since`."""
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.STARTING)
    state = rig.state()
    state.manager = ManagerRecord(ManagerState.STARTING, since)
    StateStore(rig.state_dir / "state.json").save(state)
    rig.tmux.live = {"manager"}
    return rig.started()


SLOW_START = "the manager session hasn't started: lanes attach manager (a folder-trust prompt?)"


def test_a_manager_still_starting_after_ninety_seconds_is_logged_once(rig):
    daemon = starting_manager(rig, START - 10)
    assert SLOW_START not in rig.log()

    rig.clock.now = START + 79  # 89 seconds since it began
    daemon.step()
    assert SLOW_START not in rig.log()

    rig.clock.now = START + 81
    daemon.step()
    assert rig.log().count(SLOW_START) == 1

    for _ in range(3):
        rig.clock.now += 30
        daemon.step()
    assert rig.log().count(SLOW_START) == 1  # once, not every step
    assert rig.state().manager.state is ManagerState.STARTING  # lanes status still says so


def test_a_manager_that_started_is_not_reported_and_a_later_slow_start_is(rig):
    daemon = starting_manager(rig, START - 10)
    rig.event(EventKind.SESSION_START, "manager", source="startup")
    rig.clock.now = START + 200
    daemon.step()
    assert rig.state().manager.state is ManagerState.IDLE
    assert SLOW_START not in rig.log()

    daemon._state.manager = ManagerRecord(ManagerState.STARTING, rig.clock.now)  # it restarted
    rig.clock.now += 95
    daemon.step()
    assert rig.log().count(SLOW_START) == 1


def test_a_dead_manager_is_relaunched_after_the_cooldown(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    daemon = rig.started()
    assert rig.tmux.launched_names() == ["manager"]

    rig.tmux.live.clear()
    rig.clock.now += 100
    daemon.step()
    assert rig.tmux.launched_names() == ["manager"]
    rig.clock.now += 300
    daemon.step()
    assert rig.tmux.launched_names() == ["manager", "manager"]


def test_the_manager_is_cleared_at_night_when_idle(rig, monkeypatch):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        rig.clock.now = 1_800_000_000.0  # 2027-01-15 08:00 UTC, past 04:00 and long idle
        daemon.step()
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()

    assert ("manager", "/clear") in rig.tmux.typed
    assert rig.state().manager.state is ManagerState.BUSY  # until the cleared session starts


def test_head_changes_wake_an_idle_lane_but_the_first_read_only_records(rig):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
            cwd=rig.project,
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "one")
    rig.write([{"id": "a"}, {"id": "b", "wake_on_commits": False}])
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    assert rig.state().heads["p"]
    assert rig.lane("a").state is S.NOTHING_TO_DO

    rig.clock.now += 2
    daemon.step()
    assert rig.lane("a").state is S.NOTHING_TO_DO  # same head

    git("commit", "-q", "--allow-empty", "-m", "two")
    rig.clock.now += 2
    daemon.step()
    assert rig.lane("a").state is S.STARTING
    assert [line for line in rig.tmux.typed if line[0] == "a"] == [("a", "/clear")]


def test_a_finished_run_wakes_the_lane_that_waits_after_it(rig):
    rig.write(
        [
            {"id": "plan", "wake_on_commits": False},
            {"id": "impl", "wake_on_commits": False, "wake_after": ["plan"]},
        ]
    )
    rig.seed({"plan": S.RUNNING, "impl": S.NOTHING_TO_DO}, manager=ManagerState.IDLE)
    rig.tmux.live = {"plan", "impl", "manager"}
    daemon = rig.started()
    rig.event(EventKind.STOP, "plan", message="plan written\nLANES: DONE")
    daemon.step()

    assert rig.lane("impl").state is S.STARTING
    assert ("impl", "/clear") in rig.tmux.typed


def settle_to_nothing_to_do(rig, daemon, lane_id: str) -> None:
    """Drive a woken lane through its next run, which finds nothing to do."""
    rig.event(EventKind.SESSION_START, lane_id, source="clear")
    rig.event(EventKind.STOP, lane_id, message="again nothing\nLANES: NOTHING TO DO")
    rig.clock.now += 0.1  # no poll is due in this step
    daemon.step()
    assert rig.lane(lane_id).state is S.NOTHING_TO_DO


def test_a_head_change_wakes_a_lane_once_not_on_every_later_step(rig):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
            cwd=rig.project,
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "one")
    rig.write([{"id": "a"}, {"id": "b", "wake_on_commits": False}])
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    git("commit", "-q", "--allow-empty", "-m", "two")
    rig.clock.now += 2
    daemon.step()
    assert rig.lane("a").state is S.STARTING  # the poll saw the head move

    settle_to_nothing_to_do(rig, daemon, "a")
    for _ in range(4):  # steps between polls, and polls that see the same head
        rig.clock.now += 0.5
        daemon.step()
        rig.clock.now += 2
        daemon.step()

    assert rig.lane("a").state is S.NOTHING_TO_DO
    assert [line for line in rig.tmux.typed if line[0] == "a" and line[1] == "/clear"] == [
        ("a", "/clear")
    ]


def test_a_finished_run_wakes_its_sibling_once_not_on_every_later_step(rig):
    rig.write(
        [
            {"id": "plan"},
            {"id": "impl", "wake_after": ["plan"]},
        ]
    )
    rig.seed({"plan": S.RUNNING, "impl": S.NOTHING_TO_DO}, manager=ManagerState.IDLE)
    rig.tmux.live = {"plan", "impl", "manager"}
    daemon = rig.started()

    rig.event(EventKind.STOP, "plan", message="plan written\nLANES: DONE")
    daemon.step()
    assert rig.lane("impl").state is S.STARTING  # woken by the plan's DONE

    settle_to_nothing_to_do(rig, daemon, "impl")
    for _ in range(4):
        rig.clock.now += 2
        daemon.step()

    assert rig.lane("impl").state is S.NOTHING_TO_DO
    assert [line for line in rig.tmux.typed if line == ("impl", "/clear")] == [("impl", "/clear")]


# --- the inbox is at-least-once ----------------------------------------------------------


def processing_files(rig) -> list[str]:
    folder = rig.state_dir / "inbox" / "processing"
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def test_what_a_step_drained_is_acknowledged_once_the_state_is_saved(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")

    daemon.step()

    assert rig.lane("a").state is S.STARTING
    assert list((rig.state_dir / "inbox").glob("*.json")) == []
    assert processing_files(rig) == []  # applied, saved, acknowledged


def test_a_step_that_cannot_save_leaves_what_it_drained_in_processing(rig, monkeypatch):
    rig.expect_errors = True
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")

    def disk_full(state):
        raise OSError("disk full")

    monkeypatch.setattr(daemon._store, "save", disk_full)
    daemon.step()

    assert len(processing_files(rig)) == 1  # not acknowledged: the state it changed is not on disk
    monkeypatch.undo()
    daemon.step()
    assert rig.lane("a").state is S.STARTING
    assert processing_files(rig) == []  # the next save acknowledges it


def test_the_next_daemon_applies_what_a_crashed_one_drained_before_the_inbox(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    drained = inbox.drain(rig.state_dir)  # the daemon read the Stop, then died before it saved
    assert len(drained) == 1 and len(processing_files(rig)) == 1
    rig.event(EventKind.PROMPT_SUBMIT, "a", prompt="the developer typed")  # arrived afterwards

    rig.started()

    # The Stop came first and the prompt second, so the developer's turn cancelled the clear.
    assert len(list_reports(rig.state_dir, "a")) == 1
    assert rig.lane("a").state is S.RUNNING
    assert rig.tmux.typed == []
    assert processing_files(rig) == []


def test_a_carried_item_stays_in_processing_until_the_step_that_applies_it(rig, monkeypatch):
    rig.write(lanes_ab())
    rig.seed(
        {"a": LaneRecord("a", S.DONE, START - 5, until=START + 10), "b": S.RUNNING},
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    real_drain = inbox.drain
    calls: list[int] = []

    def drain_with_a_late_stop(state_dir):
        calls.append(1)
        if len(calls) == 2:  # the late drain: b's Stop is not for a lane the tick touched
            rig.event(EventKind.STOP, "b", message="y\nLANES: DONE")
        return real_drain(state_dir)

    monkeypatch.setattr(inbox, "drain", drain_with_a_late_stop)
    rig.clock.now = START + 11
    daemon.step()

    assert rig.lane("b").state is S.RUNNING  # carried, not applied
    assert len(processing_files(rig)) == 1  # so a crash now would still find it

    monkeypatch.setattr(inbox, "drain", real_drain)
    daemon.step()
    assert rig.lane("b").state is S.STARTING
    assert processing_files(rig) == []


def test_what_sigterm_hands_back_is_not_left_in_processing_too(rig, monkeypatch):
    daemon = carried_stop_rig(rig, monkeypatch)

    assert daemon.run_forever(interval=0.01) == 0

    assert len(list((rig.state_dir / "inbox").glob("*.json"))) == 1  # the handed-back Stop
    assert processing_files(rig) == []  # the copy that was being worked on is gone


# --- the two ordering contracts ----------------------------------------------------------


def test_events_are_applied_before_commands_whatever_order_they_were_written(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    command_id = inbox.write_command(rig.state_dir, "pause", "a", None)
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()

    # The Stop was applied first, so the lane was DONE (not mid-run) when the pause came.
    reply = inbox.wait_reply(rig.state_dir, command_id, timeout=0)
    assert reply == {"id": command_id, "ok": True, "message": "a paused"}
    assert rig.lane("a").state is S.PAUSED


def test_an_event_that_lands_just_before_the_types_cancels_the_pending_clear(rig, monkeypatch):
    rig.write(lanes_ab())
    rig.seed(
        {"a": LaneRecord("a", S.DONE, START - 5, until=START + 10), "b": S.PAUSED},
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    real_drain = inbox.drain
    calls: list[int] = []

    def drain_with_a_late_prompt(state_dir):
        calls.append(1)
        if len(calls) == 2:  # the drain just before the Types
            rig.event(EventKind.PROMPT_SUBMIT, "a", prompt="the developer typed")
        return real_drain(state_dir)

    monkeypatch.setattr(inbox, "drain", drain_with_a_late_prompt)
    rig.clock.now = START + 11  # the clear is due
    daemon.step()

    assert len(calls) == 2
    assert rig.tmux.typed == []  # no /clear into a lane the developer is typing into
    record = rig.lane("a")
    assert record.state is S.RUNNING
    assert record.until is None

    monkeypatch.setattr(inbox, "drain", real_drain)
    daemon.step()
    assert rig.tmux.typed == []


def test_a_late_event_for_a_lane_with_no_pending_type_waits_for_the_next_step(rig, monkeypatch):
    rig.write(lanes_ab())
    rig.seed(
        {"a": LaneRecord("a", S.DONE, START - 5, until=START + 10), "b": S.RUNNING},
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    real_drain = inbox.drain
    calls: list[int] = []

    def drain_with_a_late_stop(state_dir):
        calls.append(1)
        if len(calls) == 2:
            rig.event(EventKind.STOP, "b", message="y\nLANES: DONE")
        return real_drain(state_dir)

    monkeypatch.setattr(inbox, "drain", drain_with_a_late_stop)
    rig.clock.now = START + 11
    daemon.step()

    assert rig.tmux.typed == [("a", "/clear")]  # a's clear goes ahead
    assert rig.lane("b").state is S.RUNNING  # b's Stop is not lost, only later

    monkeypatch.setattr(inbox, "drain", real_drain)
    daemon.step()
    assert rig.lane("b").state is S.STARTING
    assert len(list_reports(rig.state_dir, "b")) == 1


@pytest.mark.parametrize(
    "state, typed", [(S.LIMITED, "continue"), (S.RETRYING, "try again")]
)
def test_a_run_that_finishes_in_the_late_drain_still_wakes_its_siblings(
    rig, monkeypatch, state, typed
):
    rig.write(
        [
            {"id": "plan", "wake_on_commits": False},
            {"id": "impl", "wake_on_commits": False, "wake_after": ["plan"]},
        ]
    )
    rig.seed(
        {
            "plan": LaneRecord("plan", state, START - 5, until=START + 10),
            "impl": S.NOTHING_TO_DO,
        },
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"plan", "impl", "manager"}
    daemon = rig.started()
    real_drain = inbox.drain
    calls: list[int] = []

    def drain_with_a_late_stop(state_dir):
        calls.append(1)
        if len(calls) == 2:
            rig.event(EventKind.STOP, "plan", message="plan\nLANES: DONE")
        return real_drain(state_dir)

    monkeypatch.setattr(inbox, "drain", drain_with_a_late_stop)
    rig.clock.now = START + 11  # the retry is due: `continue` or `try again` would be typed
    daemon.step()

    assert ("plan", typed) not in rig.tmux.typed
    assert len(list_reports(rig.state_dir, "plan")) == 1
    assert rig.lane("impl").state is S.NOTHING_TO_DO  # the wake comes with the next step

    monkeypatch.setattr(inbox, "drain", real_drain)
    daemon.step()
    assert rig.lane("impl").state is S.STARTING


def test_undoing_a_tick_for_a_late_event_keeps_the_wake_the_tick_took(rig, monkeypatch):
    rig.write(
        [
            {"id": "plan", "wake_on_commits": False},
            {"id": "impl", "wake_on_commits": False, "wake_after": ["plan"]},
        ]
    )
    rig.seed(
        {
            "plan": S.RUNNING,
            "impl": LaneRecord("impl", S.DONE, START - 5, until=START + 10),
        },
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"plan", "impl", "manager"}
    daemon = rig.started()
    rig.event(EventKind.STOP, "plan", message="plan\nLANES: DONE")  # wakes impl in this step's tick
    real_drain = inbox.drain
    calls: list[int] = []

    def drain_with_a_late_prompt(state_dir):
        calls.append(1)
        if len(calls) == 2:  # the drain just before the Types
            rig.event(EventKind.PROMPT_SUBMIT, "impl", prompt="the developer typed")
        return real_drain(state_dir)

    monkeypatch.setattr(inbox, "drain", drain_with_a_late_prompt)
    rig.clock.now = START + 11  # impl's clear is due
    daemon.step()

    assert ("impl", "/clear") not in rig.tmux.typed  # the tick was undone for the developer's turn
    record = rig.lane("impl")
    assert record.state is S.RUNNING
    assert record.wake_pending is True  # but the wake the tick consumed is not forgotten


def test_a_removed_lane_is_gone_in_the_same_step_even_with_a_session_to_kill(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    rig.write([lanes_ab()[1]])
    reply = rig.send(daemon, "reload")

    assert reply["ok"] is True
    assert "a" not in rig.state().lanes
    assert "a" in rig.tmux.killed
    assert "a" not in rig.tmux.launched_names()  # no relaunch of a lane that was just removed
    assert rig.state().pending_notifications == []


def test_a_lane_removed_by_the_end_of_its_run_is_dropped_without_a_false_crash(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    rig.write([lanes_ab()[1]])
    reply = rig.send(daemon, "reload")
    assert reply["ok"] is True
    assert rig.lane("a").state is S.STOPPING  # still finishing its run

    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()

    assert "a" not in rig.state().lanes
    assert "a" in rig.tmux.killed
    assert len(list_reports(rig.state_dir, "a")) == 1
    assert rig.state().pending_notifications == []
    daemon.step()
    assert "a" not in rig.tmux.launched_names()


# --- commands ----------------------------------------------------------------------------


def test_a_command_for_an_unknown_target_is_answered_not_ok(rig):
    rig.write(lanes_ab())
    daemon = rig.started()

    reply = rig.send(daemon, "pause", "nope")

    assert reply["ok"] is False
    assert reply["message"] == "no lane or project named nope"


def test_a_reply_is_written_only_after_the_state_it_describes_is_saved(rig, monkeypatch):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    real_write_reply = inbox.write_reply
    seen: list[LaneState] = []

    def write_reply(state_dir, command_id, ok, message):
        seen.append(rig.lane("a").state)  # what `lanes status` would read right now
        real_write_reply(state_dir, command_id, ok, message)

    monkeypatch.setattr(inbox, "write_reply", write_reply)
    reply = rig.send(daemon, "pause", "a")

    assert reply["ok"] is True
    assert seen == [S.PAUSED]


def test_startup_saves_the_reconciled_state_before_answering_anything(rig):
    rig.write(lanes_ab())
    rig.started()

    state = StateStore(rig.state_dir / "state.json").load()
    assert state.lanes["a"].state is S.STARTING
    assert state.manager.state is ManagerState.STARTING


def test_a_lane_command_with_no_target_is_answered_not_ok(rig):
    rig.write(lanes_ab())
    daemon = rig.started()

    reply = rig.send(daemon, "pause")

    assert reply["ok"] is False


def test_an_unknown_command_is_answered_not_ok(rig):
    rig.write(lanes_ab())
    daemon = rig.started()

    reply = rig.send(daemon, "explode", "a")

    assert reply["ok"] is False
    assert "explode" in reply["message"]


def test_a_project_target_expands_to_every_lane_and_the_replies_are_joined(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.NOTHING_TO_DO}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()

    reply = rig.send(daemon, "pause", "p")

    assert reply["ok"] is True
    assert reply["message"].splitlines() == ["a paused", "b paused"]
    assert rig.lane("a").state is S.PAUSED and rig.lane("b").state is S.PAUSED


@pytest.mark.parametrize("command", ["drop", "next", "poke", "restart"])
def test_lane_only_commands_refuse_a_project_id(rig, command):
    rig.write(lanes_ab())
    rig.seed({"a": S.CRASHED, "b": S.CRASHED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()

    reply = rig.send(daemon, command, "p", "/work again")

    assert reply["ok"] is False
    assert reply["message"] == f"{command} takes a lane, not a project (lanes: a, b)"
    assert rig.lane("a").state is S.CRASHED and rig.lane("b").state is S.CRASHED
    assert rig.lane("a").next_command is None
    assert rig.tmux.launched == []


def test_lane_only_commands_still_take_a_lane_and_the_others_still_take_a_project(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.NOTHING_TO_DO}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()

    assert rig.send(daemon, "next", "a", "/work again")["ok"] is True
    assert rig.lane("a").next_command == "/work again"
    assert rig.lane("a").state is S.STARTING  # nothing to do, so the queued run starts now
    assert rig.send(daemon, "pause", "p")["ok"] is True  # pause takes projects
    assert rig.lane("b").state is S.PAUSED
    assert rig.send(daemon, "resume", "p")["ok"] is True  # so does resume
    assert rig.send(daemon, "stop", "p")["ok"] is True  # and stop
    assert rig.lane("b").state is S.STOPPED


def test_next_queues_the_text_and_a_machine_error_is_not_ok(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    queued = rig.send(daemon, "next", "a", "/implement docs/plan.md")
    assert queued["ok"] is True
    assert rig.lane("a").next_command == "/implement docs/plan.md"

    failed = rig.send(daemon, "next", "a", "two\nlines")
    assert failed["ok"] is False
    assert failed["message"] == "error: one line only"


def test_restart_of_a_live_crashed_lane_kills_then_launches(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.CRASHED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    reply = rig.send(daemon, "restart", "a")

    assert reply["ok"] is True
    assert rig.tmux.killed == ["a"]
    assert rig.tmux.launched_names() == ["a"]
    assert rig.lane("a").state is S.STARTING


def test_restart_of_a_dead_crashed_lane_launches_and_is_not_crashed_again_in_the_same_step(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.CRASHED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()
    reply = rig.send(daemon, "restart", "a")

    assert reply["ok"] is True
    assert rig.tmux.launched_names() == ["a"]
    assert rig.lane("a").state is S.STARTING
    assert rig.state().pending_notifications == []


def test_status_ping_answers_ok(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    command_id = inbox.write_command(rig.state_dir, "status-ping", None, None)
    daemon.step()

    assert inbox.wait_reply(rig.state_dir, command_id, timeout=0) == {
        "id": command_id,
        "ok": True,
        "message": "ok",
    }


def test_start_launches_every_stopped_lane(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.send(daemon, "stop", "a")
    assert rig.lane("a").state is S.STOPPED
    assert rig.tmux.launched == []

    reply = rig.send(daemon, "start")

    assert reply["ok"] is True
    assert rig.tmux.launched_names() == ["a"]
    assert rig.lane("a").state is S.STARTING
    assert rig.lane("b").state is S.PAUSED


def test_a_command_string_the_daemon_does_not_know_is_refused_including_the_internal_remove(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    for name in ("remove", "explode", ""):
        reply = rig.send(daemon, name, "a")
        assert reply["ok"] is False
        assert "unknown command" in reply["message"]
    assert rig.lane("a").state is S.NOTHING_TO_DO
    assert "a" not in rig.tmux.killed


def test_a_lane_command_when_no_matching_lane_has_a_record_says_so(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    daemon._state.lanes.clear()

    reply = rig.send(daemon, "pause", "p")

    assert reply["ok"] is False
    assert "no state is recorded" in reply["message"]


def test_a_signal_queued_command_that_fails_is_logged(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    rig.config.write_text("not [ toml")

    daemon._queue_command("reload")  # what SIGHUP does
    daemon.step()

    log = rig.log()
    assert "reload did not work" in log and "not valid TOML" in log


# --- reload ------------------------------------------------------------------------------


def test_reload_with_a_bad_config_keeps_the_old_one(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    rig.config.write_text("not [ toml")

    reply = rig.send(daemon, "reload")

    assert reply["ok"] is False
    assert "not valid TOML" in reply["message"]
    assert sorted(rig.state().lanes) == ["a", "b"]


def test_reload_adds_new_lanes_stopped_then_launched(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    rig.write([*lanes_ab(), {"id": "c", "wake_on_commits": False}])

    reply = rig.send(daemon, "reload")

    assert reply["ok"] is True
    assert "c" in reply["message"]
    assert rig.lane("c").state is S.STARTING
    assert rig.tmux.launched_names().count("c") == 1


# --- stopping and exits ------------------------------------------------------------------


def test_stop_waits_for_the_runs_to_end_then_kills_the_manager_and_finishes(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()

    reply = rig.send(daemon, "stop")

    assert reply["ok"] is True
    assert "a will stop when this run ends" in reply["message"]
    assert daemon.phase is Phase.STOPPING
    assert rig.lane("a").state is S.STOPPING

    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()

    assert rig.lane("a").state is S.STOPPED
    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed
    assert rig.state().manager.state is ManagerState.STOPPED
    assert rig.keep.released >= 1


def running_lane_and_a_manager(rig, manager: ManagerState, last_launch: float | None = None) -> Daemon:
    """a is RUNNING, b is paused; the manager session is live in `manager`'s state."""
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=manager)
    if last_launch is not None:
        state = rig.state()
        state.manager = ManagerRecord(manager, START - 100, last_launch=last_launch)
        StateStore(rig.state_dir / "state.json").save(state)
    rig.tmux.live = {"a", "b", "manager"}
    return rig.started()


def test_a_stop_waits_for_a_busy_manager_to_finish_its_turn(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    assert rig.send(daemon, "stop")["ok"] is True
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")

    daemon.step()

    assert rig.lane("a").state is S.STOPPED  # every lane has settled
    assert daemon.phase is Phase.STOPPING  # but the manager is still working on something
    assert "manager" not in rig.tmux.killed

    rig.event(EventKind.STOP, "manager", message="handled")
    daemon.step()

    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed


def test_a_stop_waits_for_the_notifications_the_manager_has_not_been_told(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.STARTING)  # live, but not up yet
    daemon._state.pending_notifications.append("(lanes) notify: b stopped mid-run")
    assert rig.send(daemon, "stop")["ok"] is True
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()
    assert rig.lane("a").state is S.STOPPED
    assert daemon.phase is Phase.STOPPING  # the manager cannot be told yet
    assert rig.tmux.typed == []

    rig.event(EventKind.SESSION_START, "manager", source="startup")
    daemon.step()

    assert rig.tmux.typed == [("manager", "(lanes) notify: b stopped mid-run")]  # told first
    assert daemon.phase is Phase.STOPPING  # and the manager is on it now
    assert "manager" not in rig.tmux.killed

    rig.event(EventKind.STOP, "manager", message="told the developer")
    daemon.step()

    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed


def test_a_stop_gives_up_waiting_for_the_manager_after_the_grace_once_the_lanes_settled(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    assert rig.send(daemon, "stop")["ok"] is True
    rig.clock.now = START + 5
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()  # settled at START + 5
    assert daemon.phase is Phase.STOPPING

    rig.clock.now = START + 5 + _STOP_GRACE_SECONDS - 1
    daemon.step()
    assert daemon.phase is Phase.STOPPING

    rig.clock.now = START + 5 + _STOP_GRACE_SECONDS
    daemon.step()
    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed
    assert rig.state().manager.state is ManagerState.STOPPED


def test_the_minute_counts_from_when_the_lanes_settled_not_from_the_stop(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    assert rig.send(daemon, "stop")["ok"] is True  # at START, a is still running
    rig.clock.now = START + 100  # a long run
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()

    assert daemon.phase is Phase.STOPPING  # not a minute since the lanes settled


def test_a_stop_does_not_wait_for_a_manager_that_is_gone(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.IDLE, last_launch=START)
    assert rig.send(daemon, "stop")["ok"] is True
    rig.tmux.live.discard("manager")  # the manager's session died; the relaunch is on cooldown
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")

    daemon.step()

    assert daemon.phase is Phase.STOPPED


def test_stop_now_does_not_wait_for_a_busy_manager(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    daemon._state.pending_notifications.append("(lanes) notify: a note")

    reply = rig.send(daemon, "stop_now")

    assert reply["ok"] is True
    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed


def test_an_escalated_stop_now_ends_a_stop_that_was_waiting_for_the_manager(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    assert rig.send(daemon, "stop")["ok"] is True
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()
    assert daemon.phase is Phase.STOPPING

    rig.send(daemon, "stop_now")

    assert daemon.phase is Phase.STOPPED


def hold_the_stop_open(daemon: Daemon) -> None:
    """Keep `_finish_stop` from completing, so a test can look at the phase of a stop under way."""
    daemon._finish_stop = lambda p: None  # type: ignore[method-assign]


def test_stop_now_is_a_phase_of_its_own(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    hold_the_stop_open(daemon)

    assert rig.send(daemon, "stop_now")["ok"] is True

    assert daemon.phase is Phase.STOPPING_NOW


def test_a_stop_after_stop_now_does_not_make_it_graceful_again(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    hold_the_stop_open(daemon)
    rig.send(daemon, "stop_now")

    rig.send(daemon, "stop")

    assert daemon.phase is Phase.STOPPING_NOW


def test_stop_now_turns_a_graceful_stop_into_the_hurried_one(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    hold_the_stop_open(daemon)
    rig.send(daemon, "stop")
    assert daemon.phase is Phase.STOPPING

    rig.send(daemon, "stop_now")

    assert daemon.phase is Phase.STOPPING_NOW


def test_restart_and_resume_are_refused_while_stopping_now_too(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    hold_the_stop_open(daemon)
    rig.send(daemon, "stop_now")

    for command in ("restart", "resume"):
        reply = rig.send(daemon, command, "b")
        assert reply["ok"] is False and reply["message"] == "the daemon is stopping"


def test_start_cancels_a_stop_now_that_has_not_completed_too(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    hold_the_stop_open(daemon)
    rig.send(daemon, "stop_now")  # a is STOPPED and killed

    reply = rig.send(daemon, "start")

    assert reply["ok"] is True and "the stop is cancelled" in reply["message"]
    assert "started: a" in reply["message"]
    assert daemon.phase is Phase.RUNNING
    assert rig.lane("a").state is S.STARTING


def test_a_reload_while_stopping_now_keeps_new_lanes_stopped(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.BUSY)
    hold_the_stop_open(daemon)
    rig.send(daemon, "stop_now")
    rig.write([*lanes_ab(), {"id": "c", "wake_on_commits": False}])

    reply = rig.send(daemon, "reload")

    assert "stopping" in reply["message"]
    assert rig.lane("c").state is S.STOPPED


def late_item_carried_in(daemon: Daemon, body: dict, then: Callable[[], None] = lambda: None) -> None:
    """Make the late drain of the next step keep `body` for the step after, as it keeps what is
    not for a lane the tick touched. `then` runs after it: something arriving on disk."""

    def late(p) -> None:
        daemon._carry.append(body)
        then()

    daemon._take_late_events = late  # type: ignore[method-assign]


STOP_B = {"type": "event", **Event(EventKind.STOP, "b", START, session_id="s", message="x\nLANES: DONE").to_json()}


def test_a_stop_that_finishes_hands_back_what_it_carried_and_answers_deferred_commands(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.IDLE)
    late_item_carried_in(daemon, STOP_B)
    rig.tmux.fail_sessions = True  # tmux cannot be read, so `drop` has to wait
    drop_id = inbox.write_command(rig.state_dir, "drop", "a", None)
    inbox.write_command(rig.state_dir, "stop_now", None, None)  # and the stop completes anyway

    daemon.step()

    assert daemon.phase is Phase.STOPPED
    reply = inbox.wait_reply(rig.state_dir, drop_id, timeout=0)
    assert reply == {"id": drop_id, "ok": False, "message": "the daemon stopped"}
    [file] = (rig.state_dir / "inbox").glob("*.json")  # the carried Stop is back on disk
    assert json.loads(file.read_text()) == STOP_B
    assert daemon._carry == [] and daemon._deferred == []
    assert processing_files(rig) == []


def test_a_stop_that_finishes_keeps_the_order_of_what_it_hands_back(rig, monkeypatch):
    counter = itertools.count(1_000_000_000_000_000_000)
    monkeypatch.setattr(inbox.time, "time_ns", lambda: next(counter))
    daemon = running_lane_and_a_manager(rig, ManagerState.IDLE)
    late_item_carried_in(
        daemon, STOP_B, then=lambda: inbox.write_command(rig.state_dir, "poke", "b", None)
    )  # the poke arrives on disk after the late drain, so after what was carried
    rig.tmux.fail_sessions = True
    inbox.write_command(rig.state_dir, "stop_now", None, None)

    daemon.step()

    assert daemon.phase is Phase.STOPPED
    drained = inbox.drain(rig.state_dir)
    assert [body.get("kind") or body.get("command") for body in drained] == ["stop", "poke"]


def test_a_sigterm_in_the_step_that_would_finish_the_stop_still_hands_back(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.IDLE)
    late_item_carried_in(daemon, STOP_B)
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGTERM)
    inbox.write_command(rig.state_dir, "stop_now", None, None)

    assert daemon.run_forever(interval=0.01) == 0

    assert daemon.phase is Phase.EXITING
    bodies = [json.loads(file.read_text()) for file in (rig.state_dir / "inbox").glob("*.json")]
    assert STOP_B in bodies  # handed back, whichever way the daemon went out
    assert lock_held(rig.state_dir) is False


def test_typing_into_the_manager_makes_it_busy_and_keeps_an_earlier_busy_since(rig):
    daemon = manager_daemon(rig, ManagerState.IDLE)
    rig.clock.now = START + 50

    daemon._run_action(Type("manager", "hello"), rig.clock.now)
    assert daemon._state.manager.state is ManagerState.BUSY
    assert daemon._state.manager.since == START + 50

    daemon._run_action(Type("manager", "hello again"), START + 70)  # it was BUSY already
    assert daemon._state.manager.since == START + 50

    rig.tmux.fail_type = {"manager"}
    daemon._state.manager = ManagerRecord(ManagerState.IDLE, START)
    with pytest.raises(TmuxError):
        daemon._run_action(Type("manager", "lost"), START + 80)
    assert daemon._state.manager.state is ManagerState.IDLE  # nothing was typed


def test_a_notice_flushed_in_the_step_the_lanes_settle_is_waited_for(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.IDLE)
    assert rig.send(daemon, "stop")["ok"] is True
    daemon._state.pending_notifications.append("(lanes) notify: b stopped mid-run")
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")

    daemon.step()  # a settles; the notice is typed to the idle manager in this very step

    assert rig.lane("a").state is S.STOPPED
    assert rig.tmux.typed == [("manager", "(lanes) notify: b stopped mid-run")]
    assert rig.state().manager.state is ManagerState.BUSY
    assert daemon.phase is Phase.STOPPING  # the manager is still reading it
    assert "manager" not in rig.tmux.killed

    rig.event(EventKind.STOP, "manager", message="told the developer")
    daemon.step()

    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed


def test_a_notice_flushed_in_the_step_the_lanes_settle_is_waited_for_the_grace_at_most(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.IDLE)
    assert rig.send(daemon, "stop")["ok"] is True
    daemon._state.pending_notifications.append("(lanes) notify: b stopped mid-run")
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()
    assert daemon.phase is Phase.STOPPING
    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="(lanes) notify: b stopped mid-run")
    daemon.step()  # the manager takes it at once (START)

    rig.clock.now = START + _STOP_GRACE_SECONDS - 1  # its turn started: not a line that did nothing
    daemon.step()
    assert daemon.phase is Phase.STOPPING

    rig.clock.now = START + _STOP_GRACE_SECONDS  # the manager never finished its turn
    daemon.step()
    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed


def test_stop_now_kills_everything_and_finishes_at_once(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.WAITING_ON_YOU}, manager=ManagerState.BUSY)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()

    reply = rig.send(daemon, "stop_now")

    assert reply["ok"] is True
    assert daemon.phase is Phase.STOPPED
    assert set(rig.tmux.killed) == {"a", "b", "manager"}
    assert rig.lane("a").state is S.STOPPED


def test_stop_of_one_lane_does_not_stop_the_daemon(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.NOTHING_TO_DO}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()

    reply = rig.send(daemon, "stop", "a")

    assert reply["ok"] is True
    assert daemon.phase is Phase.RUNNING
    assert rig.lane("a").state is S.STOPPED
    assert rig.lane("b").state is S.NOTHING_TO_DO


def test_the_phase_is_one_value_that_starts_running(rig):
    rig.write(lanes_ab())
    daemon = rig.started()

    assert daemon.phase is Phase.RUNNING
    assert [phase.value for phase in Phase] == [
        "RUNNING",
        "STOPPING",
        "STOPPING_NOW",
        "STOPPED",
        "EXITING",
    ]


def test_a_sigterm_while_stopping_makes_the_phase_exiting(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    assert rig.send(daemon, "stop")["ok"] is True
    assert daemon.phase is Phase.STOPPING

    signal.raise_signal(signal.SIGTERM)

    assert daemon.phase is Phase.EXITING


def test_a_sigterm_after_a_completed_stop_leaves_the_phase_stopped(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.send(daemon, "stop_now")
    assert daemon.phase is Phase.STOPPED

    signal.raise_signal(signal.SIGTERM)

    assert daemon.phase is Phase.STOPPED  # the stop is over; there is nothing left to hand back


def stopping_daemon(rig) -> Daemon:
    """A daemon that is stopping but not finished: a is mid-run, b is crashed."""
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.CRASHED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    assert rig.send(daemon, "stop")["ok"] is True
    assert daemon.phase is Phase.STOPPING
    return daemon


def test_start_during_a_stop_cancels_it_and_the_lanes_carry_on(rig):
    daemon = stopping_daemon(rig)  # a is RUNNING and STOPPING, b is CRASHED

    reply = rig.send(daemon, "start")

    assert reply["ok"] is True
    assert "the stop is cancelled" in reply["message"]
    assert "a carry on" in reply["message"]
    assert daemon.phase is Phase.RUNNING
    record = rig.lane("a")
    assert record.state is S.RUNNING
    assert record.stop_target is None and record.run_state is None
    assert rig.lane("b").state is S.CRASHED  # start does not restart a crash
    assert "manager" not in rig.tmux.killed

    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()
    assert rig.lane("a").state is S.STARTING  # a finished its run and went on: no stop completed
    assert daemon.phase is Phase.RUNNING


@pytest.mark.parametrize("state", [S.LIMITED, S.RETRYING])
def test_start_during_a_stop_keeps_what_the_run_was_doing_including_a_retry(rig, state):
    rig.write(lanes_ab())
    limited = LaneRecord("a", state, START - 5, until=START + 500, note="usage limit")
    rig.seed({"a": limited, "b": S.WAITING_ON_YOU}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    assert rig.send(daemon, "stop")["ok"] is True
    assert rig.lane("a").state is S.STOPPING and rig.lane("b").state is S.STOPPING

    reply = rig.send(daemon, "start")

    assert reply["ok"] is True
    a, b = rig.lane("a"), rig.lane("b")
    assert (a.state, a.until) == (state, START + 500)  # the retry is not lost
    assert b.state is S.WAITING_ON_YOU
    assert a.stop_target is None and b.stop_target is None


def test_start_during_a_stop_launches_the_lanes_the_stop_already_stopped(rig):
    rig.write([*lanes_ab(), {"id": "c", "wake_on_commits": False}])
    rig.seed(
        {"a": S.RUNNING, "b": S.PAUSED, "c": S.NOTHING_TO_DO}, manager=ManagerState.IDLE
    )
    rig.tmux.live = {"a", "c", "manager"}
    daemon = rig.started()
    assert rig.send(daemon, "stop")["ok"] is True
    assert rig.lane("c").state is S.STOPPED and "c" in rig.tmux.killed

    reply = rig.send(daemon, "start")

    assert reply["ok"] is True
    assert "the stop is cancelled" in reply["message"]
    assert "started: c" in reply["message"]
    assert rig.lane("c").state is S.STARTING
    assert rig.tmux.launched_names() == ["c"]
    assert rig.lane("a").state is S.RUNNING
    assert rig.lane("b").state is S.PAUSED
    assert daemon.phase is Phase.RUNNING


def test_start_during_a_stop_leaves_a_pending_pause_and_a_pending_removal_alone(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.RUNNING}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    rig.write([lanes_ab()[0]])  # b is removed from the config while it runs
    assert rig.send(daemon, "reload")["ok"] is True
    assert rig.send(daemon, "stop")["ok"] is True  # the stop reaches b, which is retiring
    assert rig.lane("b").stop_target.value == "STOP"
    assert rig.send(daemon, "pause", "a")["ok"] is True  # a will pause rather than stop

    rig.send(daemon, "start")

    a, b = rig.lane("a"), rig.lane("b")
    assert a.state is S.STOPPING and a.stop_target.value == "PAUSE"  # still pausing
    assert b.state is S.STOPPING and b.stop_target.value == "REMOVE"  # still on its way out
    rig.event(EventKind.STOP, "b", message="built\nLANES: DONE")
    daemon.step()
    assert "b" not in rig.state().lanes


def test_start_with_no_stop_in_progress_still_only_starts_stopped_lanes(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    reply = rig.send(daemon, "start")

    assert reply == {"id": reply["id"], "ok": True, "message": "no stopped lanes to start"}
    assert daemon.phase is Phase.RUNNING


def test_restart_is_refused_while_the_daemon_is_stopping(rig):
    daemon = stopping_daemon(rig)

    reply = rig.send(daemon, "restart", "b")

    assert reply == {"id": reply["id"], "ok": False, "message": "the daemon is stopping"}
    assert rig.lane("b").state is S.CRASHED
    assert rig.tmux.launched == []


def test_resume_is_refused_while_the_daemon_is_stopping(rig):
    daemon = stopping_daemon(rig)

    reply = rig.send(daemon, "resume", "b")

    assert reply == {"id": reply["id"], "ok": False, "message": "the daemon is stopping"}
    assert rig.tmux.launched == []


def test_reload_while_stopping_keeps_new_lanes_stopped_and_says_so(rig):
    daemon = stopping_daemon(rig)
    rig.write([*lanes_ab(), {"id": "c", "wake_on_commits": False}])

    reply = rig.send(daemon, "reload")

    assert reply["ok"] is True
    assert "c" in reply["message"] and "stopping" in reply["message"]
    assert rig.lane("c").state is S.STOPPED
    assert "c" not in rig.tmux.launched_names()


def removed_while_running(rig) -> Daemon:
    """A daemon where lane a was removed by a reload while its run goes on (it is retiring)."""
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.write([lanes_ab()[1]])
    assert rig.send(daemon, "reload")["ok"] is True
    assert rig.lane("a").state is S.STOPPING
    return daemon


def test_a_lane_added_back_before_its_run_ends_is_kept(rig):
    daemon = removed_while_running(rig)  # a is STOPPING (to be removed) and retiring

    rig.write(lanes_ab())
    reply = rig.send(daemon, "reload")

    assert reply["ok"] is True
    assert "kept: a" in reply["message"]
    assert "added: a" not in reply["message"]  # it is not a new lane
    record = rig.lane("a")
    assert record.state is S.RUNNING
    assert record.stop_target is None and record.run_state is None
    assert "a" not in daemon._retiring

    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()
    assert rig.lane("a").state is S.STARTING  # it went on to its next run: it was not removed
    assert "a" in rig.state().lanes
    assert "a" not in rig.tmux.killed


@pytest.mark.parametrize("state", [S.LIMITED, S.RETRYING])
def test_a_lane_added_back_keeps_its_retry(rig, state):
    rig.write(lanes_ab())
    limited = LaneRecord("a", state, START - 5, until=START + 500)
    rig.seed({"a": limited, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.write([lanes_ab()[1]])
    assert rig.send(daemon, "reload")["ok"] is True
    assert rig.lane("a").state is S.STOPPING

    rig.write(lanes_ab())
    assert rig.send(daemon, "reload")["ok"] is True

    record = rig.lane("a")
    assert (record.state, record.until) == (state, START + 500)


def test_a_lane_added_back_while_the_whole_daemon_stops_stays_stopping(rig):
    daemon = removed_while_running(rig)
    assert rig.send(daemon, "stop")["ok"] is True  # a is STOPPING with target STOP now
    assert daemon.phase is Phase.STOPPING

    rig.write(lanes_ab())
    reply = rig.send(daemon, "reload")

    assert "kept: a" in reply["message"]
    assert "a" not in daemon._retiring
    assert rig.lane("a").state is S.STOPPING  # the stop of the daemon still waits for it


def test_stop_now_reaches_a_lane_that_a_reload_removed_while_it_ran(rig):
    daemon = removed_while_running(rig)

    reply = rig.send(daemon, "stop_now")

    assert "a killed" in reply["message"]
    assert "a" in rig.tmux.killed
    assert daemon.phase is Phase.STOPPED
    assert "a" not in rig.state().lanes


def test_stop_waits_for_a_lane_that_a_reload_removed_while_it_ran(rig):
    daemon = removed_while_running(rig)

    reply = rig.send(daemon, "stop")

    assert "a will stop when this run ends" in reply["message"]
    assert daemon.phase is Phase.STOPPING

    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()

    assert len(list_reports(rig.state_dir, "a")) == 1
    assert daemon.phase is Phase.STOPPED
    assert "a" not in rig.state().lanes
    assert rig.state().pending_notifications == []


def test_a_removed_lane_whose_session_dies_is_dropped_without_a_crash_notice(rig):
    daemon = removed_while_running(rig)

    rig.tmux.live.discard("a")
    daemon.step()

    assert "a" not in rig.state().lanes
    assert rig.state().pending_notifications == []
    assert rig.tmux.typed == []  # nothing told to the manager either
    assert "a" not in rig.tmux.launched_names()
    daemon.step()
    assert rig.tmux.typed == []


# --- a phase that fails ------------------------------------------------------------------


def test_a_failing_phase_is_logged_and_the_other_phases_still_run(rig, monkeypatch):
    rig.expect_errors = True
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    def broken(*_):
        raise RuntimeError("the idle check broke")

    monkeypatch.setattr(daemon, "_check_idle", broken)
    applied = len(rig.keep.applied)
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()  # does not raise

    log = rig.log()
    assert "the project idle check phase failed" in log and "the idle check broke" in log
    assert "Traceback" in log
    assert rig.tmux.typed == [("a", "/clear")]  # the actions phase ran
    assert len(rig.keep.applied) == applied + 1  # and keep-awake
    assert rig.lane("a").state is S.STARTING  # and the state was saved


def test_a_failing_save_is_logged_and_the_reply_still_goes_out(rig, monkeypatch):
    rig.expect_errors = True
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    def disk_full(state):
        raise OSError("disk full")

    monkeypatch.setattr(daemon._store, "save", disk_full)
    reply = rig.send(daemon, "pause", "a")

    assert reply["ok"] is True
    assert "cannot save the state" in rig.log() and "disk full" in rig.log()


def sigterm_daemon(rig) -> Daemon:
    """A daemon with a RUNNING lane (live session), a DONE lane and an idle manager, started.

    The DONE lane is still waiting out its clear delay when SIGTERM comes.
    """
    rig.write(lanes_ab())
    waiting = LaneRecord("b", S.DONE, START - 1, until=START + 120)
    rig.seed({"a": S.RUNNING, "b": waiting}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    return rig.started()


def test_run_forever_returns_zero_on_sigterm_and_kills_nothing(rig):
    previous = signal.getsignal(signal.SIGTERM)  # before startup, which installs the handler
    daemon = sigterm_daemon(rig)
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGTERM)

    assert daemon.run_forever(interval=0.01) == 0

    assert rig.tmux.killed == []
    assert rig.tmux.typed == []
    assert rig.tmux.live == {"a", "b", "manager"}
    assert lock_held(rig.state_dir) is False
    assert not (rig.state_dir / "daemon.pid").exists()
    assert rig.keep.released >= 1
    assert signal.getsignal(signal.SIGTERM) == previous
    assert daemon.phase is Phase.EXITING  # it did not stop the lanes, it only left


def test_sigterm_finishes_the_step_in_progress_and_does_not_sleep_again(rig):
    daemon = sigterm_daemon(rig)
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGTERM)  # in the middle of a step
    command_id = inbox.write_command(rig.state_dir, "status-ping", None, None)

    started = time.monotonic()
    assert daemon.run_forever(interval=30) == 0
    assert time.monotonic() - started < 10

    # The step that was running went through: it answered the command and saved the state.
    assert inbox.wait_reply(rig.state_dir, command_id, timeout=0)["ok"] is True
    assert rig.lane("a").state is S.RUNNING


def test_sigterm_leaves_the_state_as_it_was_and_a_new_daemon_reattaches(rig):
    daemon = sigterm_daemon(rig)
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGTERM)
    assert daemon.run_forever(interval=0.01) == 0
    before = rig.state()

    again = rig.started()  # the next daemon on the same folders, the same live sessions

    after = rig.state()
    assert after.lanes["a"] == before.lanes["a"] and after.lanes["a"].state is S.RUNNING
    assert after.lanes["b"] == before.lanes["b"] and after.lanes["b"].state is S.DONE
    assert after.manager.state is ManagerState.IDLE
    assert rig.tmux.killed == []
    assert rig.tmux.launched == []
    assert lock_held(rig.state_dir) is True
    again.close()


def test_a_sigterm_while_the_daemon_is_stopping_still_just_leaves(rig):
    daemon = stopping_daemon(rig)
    killed_by_the_stop = list(rig.tmux.killed)  # the stop closed the sessions of settled lanes
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGTERM)

    assert daemon.run_forever(interval=0.01) == 0

    assert rig.tmux.killed == killed_by_the_stop
    assert "a" not in rig.tmux.killed and "manager" not in rig.tmux.killed
    assert rig.lane("a").state is S.STOPPING  # the stop was under way; a is still finishing its run


def carried_stop_rig(rig, monkeypatch, sibling: bool = False) -> Daemon:
    """b is RUNNING and its Stop arrives in the late drain of the step that SIGTERM interrupts.

    The late drain keeps an item that is not for a lane the tick touched (a was due for its clear)
    in memory for the next step; the file is already deleted. With `sibling`, lane c has nothing to
    do and wakes after b.
    """
    lanes = lanes_ab()
    seeded: dict[str, LaneState | LaneRecord] = {
        "a": LaneRecord("a", S.DONE, START - 5, until=START + 10),
        "b": S.RUNNING,
    }
    live = {"a", "b", "manager"}
    if sibling:
        lanes.append({"id": "c", "wake_on_commits": False, "wake_after": ["b"]})
        seeded["c"] = S.NOTHING_TO_DO
        live.add("c")
    rig.write(lanes)
    rig.seed(seeded, manager=ManagerState.IDLE)
    rig.tmux.live = live
    daemon = rig.started()
    real_drain = inbox.drain
    calls: list[int] = []

    def drain_with_a_late_stop(state_dir):
        calls.append(1)
        if len(calls) == 2:  # the late drain of the first step
            rig.event(EventKind.STOP, "b", message="y\nLANES: DONE")
        return real_drain(state_dir)

    monkeypatch.setattr(inbox, "drain", drain_with_a_late_stop)
    rig.clock.now = START + 11
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGTERM)
    return daemon


def test_sigterm_hands_the_carried_stop_back_and_does_nothing_else(rig, monkeypatch):
    daemon = carried_stop_rig(rig, monkeypatch)

    assert daemon.run_forever(interval=0.01) == 0

    # Only the step SIGTERM interrupted ran, and a's clear was due in it. After that, nothing was
    # typed, launched or killed: the exit changes nothing about the lanes.
    assert rig.tmux.typed == [("a", "/clear")]
    assert rig.tmux.launched == []
    assert rig.tmux.killed == []
    assert rig.lane("b").state is S.RUNNING  # b's Stop is not applied by the exiting daemon
    [file] = (rig.state_dir / "inbox").glob("*.json")  # it is back on disk instead
    body = json.loads(file.read_text())
    assert body["type"] == "event" and body["kind"] == "stop" and body["lane"] == "b"
    assert daemon._carry == []

    monkeypatch.undo()
    rig.tmux.on_sessions = None
    rig.started()  # the next daemon applies the backlog
    assert rig.lane("b").state is not S.RUNNING
    assert len(list_reports(rig.state_dir, "b")) == 1
    assert list((rig.state_dir / "inbox").glob("*.json")) == []


def test_the_exiting_daemon_types_nothing_into_a_sibling_that_waits_for_the_carried_run(
    rig, monkeypatch
):
    daemon = carried_stop_rig(rig, monkeypatch, sibling=True)

    assert daemon.run_forever(interval=0.01) == 0

    assert rig.tmux.typed == [("a", "/clear")]  # not b's, and not c's wake-up clear
    assert rig.lane("c").state is S.NOTHING_TO_DO

    monkeypatch.undo()
    rig.tmux.on_sessions = None
    rig.started()
    assert ("c", "/clear") in rig.tmux.typed  # the next daemon wakes c, once b's Stop is applied


def test_sigterm_turns_a_pending_wake_up_into_wake_pending_in_the_saved_state(rig):
    rig.write([*lanes_ab(), {"id": "c", "wake_on_commits": False, "wake_after": ["b"]}])
    rig.seed(
        {"a": S.NOTHING_TO_DO, "b": S.PAUSED, "c": S.NOTHING_TO_DO}, manager=ManagerState.IDLE
    )
    rig.tmux.live = {"a", "c", "manager"}
    daemon = rig.started()
    typed_at_startup = list(rig.tmux.typed)  # the manager is told the project is out of work
    daemon._carry_finished.add("b")  # b's run ended in the late drain; the next tick would wake c
    daemon.phase = Phase.EXITING

    assert daemon.run_forever(interval=0.01) == 0

    assert rig.lane("c").wake_pending is True
    assert rig.lane("a").wake_pending is False  # it does not wait for b
    assert rig.lane("c").state is S.NOTHING_TO_DO  # remembered, not acted on
    assert rig.tmux.typed == typed_at_startup
    assert rig.tmux.launched == [] and rig.tmux.killed == []
    assert daemon._carry_finished == set()

    rig.started()  # the next daemon's first tick wakes c
    assert ("c", "/clear") in rig.tmux.typed


def test_what_sigterm_hands_back_drains_in_the_order_the_next_step_would_have_used(
    rig, monkeypatch
):
    counter = itertools.count(1_000_000_000_000_000_000)
    monkeypatch.setattr(inbox.time, "time_ns", lambda: next(counter))  # names sort in write order
    rig.write(lanes_ab())
    daemon = rig.started()
    resume = {"type": "command", "id": "older", "command": "resume", "target": "a", "text": None}
    stop = {"type": "event", **Event(EventKind.STOP, "b", START, session_id="s").to_json()}
    daemon._deferred = [resume]  # waiting for tmux: the oldest
    daemon._carry = [stop]  # read in the late drain of the last step
    inbox.write_command(rig.state_dir, "pause", "a", None)  # written during the last sleep
    daemon.phase = Phase.EXITING

    assert daemon.run_forever(interval=0.01) == 0

    drained = inbox.drain(rig.state_dir)  # what the next daemon reads
    assert [body.get("command") or body.get("kind") for body in drained] == [
        "resume",
        "stop",
        "pause",
    ]
    assert drained[0] == resume and drained[1] == stop  # as they were, ids and all


def test_sigterm_hands_a_deferred_command_back_and_the_next_daemon_answers_it(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()
    rig.tmux.fail_sessions = True  # tmux cannot be read, so `resume` has to wait
    command_id = inbox.write_command(rig.state_dir, "resume", "a", None)
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGTERM)

    assert daemon.run_forever(interval=0.01) == 0

    assert inbox.wait_reply(rig.state_dir, command_id, timeout=0) is None  # nobody answered yet
    [file] = (rig.state_dir / "inbox").glob("*.json")
    assert json.loads(file.read_text())["id"] == command_id  # the id stays, so the CLI is answered
    assert lock_held(rig.state_dir) is False
    rig.tmux.fail_sessions = False
    rig.tmux.on_sessions = None
    rig.started()  # the next daemon

    reply = inbox.wait_reply(rig.state_dir, command_id, timeout=0)
    assert reply is not None and reply["ok"] is True
    assert rig.lane("a").state is S.STARTING
    assert "a" in rig.tmux.launched_names()


def test_sigterm_during_startup_takes_the_clean_path_too(rig):
    rig.write(lanes_ab())
    original = signal.getsignal(signal.SIGTERM)
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGTERM)  # inside the reconcile
    daemon = rig.daemon()

    daemon.startup()
    assert daemon.phase is Phase.EXITING
    started = time.monotonic()
    assert daemon.run_forever(interval=30) == 0

    assert time.monotonic() - started < 10  # it did not step or sleep again
    assert rig.tmux.killed == []
    assert lock_held(rig.state_dir) is False
    assert signal.getsignal(signal.SIGTERM) == original


def test_a_failed_startup_gives_the_sigterm_handler_back(rig):
    original = signal.getsignal(signal.SIGTERM)
    rig.config.write_text("this is not toml [")
    broken = rig.daemon()
    with pytest.raises(Exception, match="not valid TOML"):
        broken.startup()
    assert signal.getsignal(signal.SIGTERM) == original

    rig.write(lanes_ab())
    first = rig.started()
    during = signal.getsignal(signal.SIGTERM)
    with pytest.raises(AlreadyRunning):
        rig.daemon().startup()
    assert signal.getsignal(signal.SIGTERM) == during  # the first daemon's handler is still there
    first.close()
    assert signal.getsignal(signal.SIGTERM) == original


def test_close_gives_the_sigterm_handler_back_without_run_forever(rig):
    original = signal.getsignal(signal.SIGTERM)
    rig.write(lanes_ab())
    daemon = rig.started()
    assert signal.getsignal(signal.SIGTERM) != original

    daemon.close()
    daemon.close()

    assert signal.getsignal(signal.SIGTERM) == original


def test_sighup_queues_a_reload(rig):
    rig.write(lanes_ab())
    daemon = rig.started()
    rig.write([*lanes_ab(), {"id": "c", "wake_on_commits": False}])
    rig.tmux.on_sessions = lambda: signal.raise_signal(signal.SIGHUP)
    previous = signal.getsignal(signal.SIGHUP)
    real_step = daemon.step

    def step_once():
        real_step()
        daemon.phase = Phase.STOPPED

    daemon.step = step_once

    assert daemon.run_forever(interval=0.01) == 0
    assert rig.lane("c").state is S.STARTING
    assert signal.getsignal(signal.SIGHUP) == previous


def test_run_forever_logs_a_step_error_with_its_traceback_and_carries_on(rig):
    rig.expect_errors = True
    rig.write(lanes_ab())
    daemon = rig.started()
    real_step = daemon.step
    calls: list[int] = []

    def flaky_step():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom in a step")
        daemon.phase = Phase.STOPPED
        real_step()

    daemon.step = flaky_step

    assert daemon.run_forever(interval=0.01) == 0
    assert len(calls) == 2
    log = rig.log()
    assert "boom in a step" in log and "Traceback" in log


def test_close_releases_the_hold_and_the_lock_and_is_safe_twice(rig):
    rig.write(lanes_ab())
    daemon = rig.started()

    daemon.close()
    daemon.close()

    assert rig.keep.released >= 1
    assert lock_held(rig.state_dir) is False
    assert not (rig.state_dir / "daemon.pid").exists()


def test_the_hold_follows_the_lane_states_on_ac_power(rig, monkeypatch):
    rig.write(lanes_ab(), defaults={"keep_awake": "true"})
    monkeypatch.setattr("lanes.daemon.on_ac_power", lambda: True)
    daemon = rig.started()
    assert rig.keep.applied[-1] is Hold.SYSTEM_SLEEP  # lanes are starting

    rig.send(daemon, "pause", "p")
    assert rig.keep.applied[-1] is Hold.NONE  # every lane paused


def test_a_config_with_keep_awake_off_asks_for_no_hold_and_never_reads_the_power(rig, monkeypatch):
    rig.write(lanes_ab())

    def fail() -> bool:
        raise AssertionError("the power source must not be read")

    monkeypatch.setattr("lanes.daemon.on_ac_power", fail)
    rig.started()

    assert rig.keep.applied == [Hold.NONE]


def test_the_ac_power_reading_is_refreshed_at_most_once_a_minute(rig, monkeypatch):
    rig.write(lanes_ab(), defaults={"keep_awake": "true"})
    reads: list[int] = []
    monkeypatch.setattr("lanes.daemon.on_ac_power", lambda: reads.append(1) or True)
    daemon = rig.started()
    assert len(reads) == 1
    for _ in range(5):
        rig.clock.now += 5
        daemon.step()
    assert len(reads) == 1
    rig.clock.now += 60
    daemon.step()
    assert len(reads) == 2


# --- a manager that lanes typed into, and that started no turn, is not BUSY for ever ---


def manager_with_a_notice_typed(rig) -> Daemon:
    """The manager is idle, a notice is pending, and the first step types it (the manager is BUSY)."""
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()
    daemon._state.pending_notifications.append("(lanes) notify: something happened")
    daemon.step()
    assert rig.state().manager.state is ManagerState.BUSY
    assert [target for target, _ in rig.tmux.typed] == ["manager"]
    return daemon


def test_a_manager_lanes_typed_into_that_starts_no_turn_is_idle_again_after_30_seconds(rig):
    daemon = manager_with_a_notice_typed(rig)  # typed at START

    rig.clock.now = START + 29
    daemon.step()
    assert rig.state().manager.state is ManagerState.BUSY

    rig.clock.now = START + 30
    daemon.step()

    assert rig.state().manager.state is ManagerState.IDLE
    assert rig.state().manager.since == START + 30
    assert "started no turn" in rig.log()
    assert "Traceback" not in rig.log()


def test_an_idle_again_manager_is_told_what_came_in_since(rig):
    daemon = manager_with_a_notice_typed(rig)
    daemon._state.pending_notifications.append("(lanes) notify: and another thing")
    daemon.step()
    assert len(rig.tmux.typed) == 1  # it is busy: the second notice waits

    rig.clock.now = START + 30
    daemon.step()  # idle again, so the notice goes out, and it is busy again
    daemon.step()

    assert [text for _, text in rig.tmux.typed][-1] == "(lanes) notify: and another thing"
    assert rig.state().manager.state is ManagerState.BUSY


def test_a_prompt_submit_from_the_manager_says_the_turn_started_so_it_stays_busy(rig):
    daemon = manager_with_a_notice_typed(rig)
    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="(lanes) notify: something happened")
    daemon.step()
    assert rig.state().manager.state is ManagerState.BUSY

    rig.clock.now = START + 300  # a long turn is not undone
    daemon.step()

    assert rig.state().manager.state is ManagerState.BUSY
    assert "started no turn" not in rig.log()


def test_the_managers_stop_before_the_timeout_leaves_it_idle_and_nothing_is_logged(rig):
    daemon = manager_with_a_notice_typed(rig)
    rig.event(EventKind.STOP, "manager", message="handled")
    daemon.step()
    assert rig.state().manager.state is ManagerState.IDLE

    rig.clock.now = START + 60
    daemon.step()

    assert rig.state().manager.state is ManagerState.IDLE
    assert "started no turn" not in rig.log()


def test_the_timeout_counts_from_the_last_time_lanes_typed(rig):
    daemon = manager_with_a_notice_typed(rig)  # typed at START
    rig.event(EventKind.STOP, "manager", message="handled")
    daemon.step()
    rig.clock.now = START + 20
    daemon._state.pending_notifications.append("(lanes) notify: later")
    daemon.step()  # typed again at START + 20
    assert rig.state().manager.state is ManagerState.BUSY

    rig.clock.now = START + 45  # 45 s after the first typing, 25 s after the second
    daemon.step()
    assert rig.state().manager.state is ManagerState.BUSY

    rig.clock.now = START + 50
    daemon.step()
    assert rig.state().manager.state is ManagerState.IDLE


# --- the manager waits before it pushes: lanes counts it as busy until its last Stop ---


def test_a_second_notice_waits_while_the_manager_waits_to_push_the_first(rig):
    daemon = manager_with_a_notice_typed(rig)  # typed at START
    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="(lanes) notify: something happened")
    rig.event(EventKind.STOP, "manager", message="waiting, then pushing", background_tasks=1)
    rig.clock.now = START + 5
    daemon.step()
    assert rig.state().manager.state is ManagerState.WAITING  # its sleep is still running

    rig.clock.now = START + 40
    daemon._state.pending_notifications.append("(lanes) notify: another thing")
    daemon.step()
    assert len(rig.tmux.typed) == 1  # typing now would reset Claude Code's window: push 1 lost

    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="<task-notification>")  # the sleep ended
    rig.event(EventKind.STOP, "manager", message="sent", background_tasks=0)
    rig.clock.now = START + 95
    daemon.step()
    daemon.step()
    assert rig.tmux.typed[-1] == ("manager", "(lanes) notify: another thing")


def test_a_stop_does_not_kill_the_manager_while_it_waits_to_push(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.IDLE)
    assert rig.send(daemon, "stop")["ok"] is True
    daemon._state.pending_notifications.append("(lanes) notify: b stopped mid-run")
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()  # a settles; the notice is typed
    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="(lanes) notify: b stopped mid-run")
    rig.event(EventKind.STOP, "manager", message="waiting, then pushing", background_tasks=1)
    rig.clock.now = START + 5
    daemon.step()
    assert daemon.phase is Phase.STOPPING
    assert "manager" not in rig.tmux.killed

    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="<task-notification>")
    rig.event(EventKind.STOP, "manager", message="sent", background_tasks=0)
    rig.clock.now = START + 95
    daemon.step()
    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed


def test_a_stops_grace_counts_from_the_last_notice_typed_after_the_lanes_settled(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.IDLE)
    daemon._state.pending_notifications.append("(lanes) notify: first")
    daemon.step()  # typed at START
    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="(lanes) notify: first")
    rig.event(EventKind.STOP, "manager", message="waiting", background_tasks=1)
    assert rig.send(daemon, "stop")["ok"] is True
    rig.clock.now = START + 40
    daemon._state.pending_notifications.append("(lanes) notify: second")
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()  # a settles at START + 40; the second notice waits for the first push

    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="<task-notification>")
    rig.event(EventKind.STOP, "manager", message="sent", background_tasks=0)
    rig.clock.now = START + 95
    daemon.step()  # the second notice is typed at START + 95
    assert rig.tmux.typed[-1] == ("manager", "(lanes) notify: second")
    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="(lanes) notify: second")
    rig.event(EventKind.STOP, "manager", message="waiting", background_tasks=1)
    rig.clock.now = START + 100
    daemon.step()  # it waits to push the second one

    rig.clock.now = START + 40 + _STOP_GRACE_SECONDS  # the grace from settling has passed
    daemon.step()
    assert daemon.phase is Phase.STOPPING  # but the second notice gets its own
    assert "manager" not in rig.tmux.killed

    rig.clock.now = START + 100 + _STOP_GRACE_SECONDS  # it took the second notice at +100
    daemon.step()
    assert daemon.phase is Phase.STOPPED


def test_a_manager_with_a_long_background_job_of_its_own_does_not_hold_notices_for_ever(rig):
    daemon = manager_with_a_notice_typed(rig)  # typed at START
    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="(lanes) notify: something happened")
    rig.event(EventKind.STOP, "manager", message="pushed; my /loop keeps running", background_tasks=1)
    rig.clock.now = START + 5
    daemon.step()
    assert rig.state().manager.state is ManagerState.WAITING

    daemon._state.pending_notifications.append("(lanes) notify: a crashed")
    rig.clock.now = START + 5 + _PUSH_HOLD_SECONDS - 1  # it took the notice at START + 5
    daemon.step()
    assert len(rig.tmux.typed) == 1  # still within the hold for the push lanes asked for

    rig.clock.now = START + 5 + _PUSH_HOLD_SECONDS
    daemon.step()  # the hold is over: what still runs is its own; it counts as idle
    daemon.step()
    assert rig.tmux.typed[-1] == ("manager", "(lanes) notify: a crashed")
    assert "treating it as idle" in rig.log()


def test_a_stop_after_the_hold_does_not_wait_for_a_managers_own_background_job(rig):
    daemon = running_lane_and_a_manager(rig, ManagerState.WAITING)  # lanes never typed into it
    assert rig.send(daemon, "stop")["ok"] is True
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()
    daemon.step()
    assert daemon.phase is Phase.STOPPED


def test_a_manager_stop_clears_the_no_turn_timer(rig):
    daemon = manager_with_a_notice_typed(rig)  # typed at START; its PROMPT_SUBMIT was lost
    rig.event(EventKind.STOP, "manager", message="waiting", background_tasks=1)
    rig.clock.now = START + 31
    daemon.step()
    assert rig.state().manager.state is ManagerState.WAITING  # not taken for a line that did nothing
    assert "started no turn" not in rig.log()


def test_the_hold_counts_from_when_the_manager_took_the_notice(rig):
    daemon = manager_with_a_notice_typed(rig)  # typed at START, but queued behind a turn
    rig.clock.now = START + 190
    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="(lanes) notify: something happened")
    daemon.step()
    rig.event(EventKind.STOP, "manager", message="waiting, then pushing", background_tasks=1)
    rig.clock.now = START + 200
    daemon.step()
    daemon._state.pending_notifications.append("(lanes) notify: another thing")

    rig.clock.now = START + _PUSH_HOLD_SECONDS + 10  # past the hold counted from the typing
    daemon.step()
    assert len(rig.tmux.typed) == 1  # but not from when the manager took it: its push is ahead


def test_a_managers_own_loop_turns_are_not_logged_each_time(rig):
    daemon = manager_daemon(rig, ManagerState.IDLE)  # lanes never typed into it
    for turn in range(3):
        rig.clock.now = START + 100 * turn
        rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="/loop tick")
        rig.event(EventKind.STOP, "manager", message="next tick later", background_tasks=1)
        daemon.step()
        daemon.step()
    assert "treating it as idle" not in rig.log()


# --- a lane that stops on an API error is retried ----------------------------------------


def retrying_daemon(rig, *, lane_state: S = S.RUNNING, **defaults) -> Daemon:
    rig.write(lanes_ab(), defaults=defaults or None)
    rig.seed({"a": lane_state, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    return rig.started()


def test_a_lane_that_stops_on_an_api_error_gets_try_again_when_it_is_due(rig):
    daemon = retrying_daemon(rig)
    rig.event(
        EventKind.STOP_FAILURE, "a", error="server_error", message="API Error: Connection lost"
    )
    daemon.step()

    a = rig.lane("a")
    assert (a.state, a.until, a.failures) == (S.RETRYING, START + 60, 1)
    at = datetime.datetime.fromtimestamp(START + 60).strftime("%H:%M")
    assert a.note == f"retry 1 at {at} · API error (server_error): Connection lost"
    assert rig.state().pending_notifications == []  # one failure is not worth a notice

    rig.clock.now = START + 59
    daemon.step()
    assert rig.tmux.typed == []
    rig.clock.now = START + 60
    daemon.step()

    assert rig.tmux.typed == [("a", "try again")]
    a = rig.lane("a")
    assert (a.state, a.until, a.retried_at, a.failures) == (S.RUNNING, None, START + 60, 1)
    rig.clock.now = START + 90
    daemon.step()
    assert rig.tmux.typed == [("a", "try again")]  # typed once


def test_a_lane_that_keeps_failing_backs_off_and_the_third_failure_notifies_once(rig):
    daemon = retrying_daemon(rig)
    waits = []
    for _ in range(4):
        rig.event(EventKind.STOP_FAILURE, "a", error="server_error")
        daemon.step()
        until = rig.lane("a").until
        waits.append(until - rig.clock.now)
        rig.clock.now = until
        daemon.step()  # the retry is typed
        rig.clock.now += 10  # and the next error comes soon after it

    assert waits == [60, 120, 300, 600]
    assert rig.tmux.typed.count(("a", "try again")) == 4
    told = [text for target, text in rig.tmux.typed if target == "manager"]  # an idle manager hears it at once
    assert told == [
        "(lanes) notify: a: keeps stopping on API errors (server_error); "
        "lanes keeps retrying, next try in 5 min"
    ]


def test_a_retrying_lane_is_still_retried_after_the_daemon_restarts(rig):
    first = retrying_daemon(rig)
    rig.event(EventKind.STOP_FAILURE, "a", error="server_error")
    first.step()
    before = rig.lane("a")
    assert before.state is S.RETRYING
    first.close()

    rig.clock.now = START + 20
    second = rig.started()
    after = rig.lane("a")
    assert (after.state, after.until, after.failures, after.retried_at) == (
        S.RETRYING,
        before.until,
        before.failures,
        before.retried_at,
    )
    assert rig.tmux.typed == []

    rig.clock.now = START + 60
    second.step()
    assert rig.tmux.typed == [("a", "try again")]
    assert rig.lane("a").state is S.RUNNING


def test_a_pause_of_a_retrying_lane_still_gets_its_retry_so_the_pause_completes(rig):
    daemon = retrying_daemon(rig)
    rig.event(EventKind.STOP_FAILURE, "a", error="server_error")
    daemon.step()
    assert rig.send(daemon, "pause", "a")["ok"] is True
    a = rig.lane("a")
    assert (a.state, a.run_state, a.until) == (S.STOPPING, S.RETRYING, START + 60)

    rig.clock.now = START + 60
    daemon.step()
    assert rig.tmux.typed == [("a", "try again")]
    a = rig.lane("a")
    assert (a.state, a.run_state) == (S.STOPPING, S.RUNNING)

    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()
    a = rig.lane("a")
    assert a.state is S.PAUSED and a.failures == 0
    assert len(list_reports(rig.state_dir, "a")) == 1


def test_a_stop_of_the_daemon_waits_for_a_retrying_lane_to_retry_and_end(rig):
    daemon = retrying_daemon(rig)
    rig.event(EventKind.STOP_FAILURE, "a", error="server_error")
    daemon.step()
    assert rig.send(daemon, "stop")["ok"] is True
    assert rig.lane("a").state is S.STOPPING
    assert daemon.phase is Phase.STOPPING

    rig.clock.now = START + 60
    daemon.step()
    assert ("a", "try again") in rig.tmux.typed
    assert daemon.phase is Phase.STOPPING  # the run has not ended yet

    rig.event(EventKind.STOP, "a", message="built\nLANES: NOTHING TO DO")
    daemon.step()
    daemon.step()
    assert rig.lane("a").state is S.STOPPED


def test_with_retry_off_an_api_error_waits_for_you(rig):
    daemon = retrying_daemon(rig, retry_api_errors="false")
    rig.event(EventKind.STOP_FAILURE, "a", error="server_error")
    daemon.step()

    a = rig.lane("a")
    assert a.state is S.WAITING_ON_YOU and a.note == "API error: server_error"
    assert rig.tmux.typed == [
        ("manager", "(lanes) notify: a: stopped on an API error (server_error)")
    ]
    rig.clock.now = START + 10_000
    daemon.step()
    assert ("a", "try again") not in rig.tmux.typed


def test_a_try_again_that_fails_to_type_is_undone_and_tried_again(rig):
    rig.write(lanes_ab())
    due = LaneRecord("a", S.RETRYING, START, until=START + 5, failures=1, retried_at=START - 100)
    rig.seed({"a": due, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.tmux.fail_type = {"a"}

    rig.clock.now = START + 5
    daemon.step()
    a = rig.lane("a")
    assert (a.state, a.until, a.retried_at) == (S.RETRYING, START + 5, START - 100)  # as it was

    rig.tmux.fail_type = set()
    rig.clock.now = START + 6
    daemon.step()
    assert rig.tmux.typed.count(("a", "try again")) == 1
    a = rig.lane("a")
    assert (a.state, a.until, a.retried_at) == (S.RUNNING, None, START + 6)


# --- the manager stops on an API error and is retried ------------------------------------


def retrying_manager(rig, *, retry_at: float | None = START + 60, **defaults) -> Daemon:
    """The manager is RETRYING (its first failure, a try due at `retry_at`); both lanes are paused."""
    rig.write(lanes_ab(), defaults=defaults or None)
    record = ManagerRecord(ManagerState.RETRYING, START - 5, retry_at=retry_at, failures=1)
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=record)
    rig.tmux.live = {"manager"}
    return rig.started()


def test_a_manager_that_stops_on_an_api_error_is_retrying(rig):
    daemon = manager_daemon(rig, ManagerState.BUSY)
    rig.event(
        EventKind.STOP_FAILURE, "manager", error="server_error", message="API Error: Connection lost"
    )
    daemon.step()

    manager = rig.state().manager
    assert (manager.state, manager.retry_at, manager.failures) == (
        ManagerState.RETRYING,
        START + 60,
        1,
    )
    assert rig.tmux.typed == []


def test_notices_wait_while_the_manager_is_retrying(rig):
    daemon = retrying_manager(rig)
    daemon._state.pending_notifications.append("(lanes) notify: a stopped mid-run")

    daemon.step()
    rig.clock.now = START + 59
    daemon.step()

    assert rig.tmux.typed == []  # only an idle manager is told anything
    assert rig.state().pending_notifications == ["(lanes) notify: a stopped mid-run"]
    assert rig.state().manager.state is ManagerState.RETRYING


def test_daemon_types_try_again_into_a_retrying_manager_when_due(rig):
    daemon = retrying_manager(rig)

    rig.clock.now = START + 59
    daemon.step()
    assert rig.tmux.typed == []

    rig.clock.now = START + 60
    daemon.step()

    assert rig.tmux.typed == [("manager", "try again")]
    manager = rig.state().manager
    assert manager.state is ManagerState.BUSY
    assert manager.retry_at is None
    assert manager.retried_at == START + 60
    assert manager.typed_at == START + 60  # the push hold covers the retried turn
    assert manager.failures == 1

    rig.clock.now = START + 70
    daemon.step()
    assert rig.tmux.typed == [("manager", "try again")]  # once


def test_the_notices_that_waited_go_once_the_retried_turn_ends(rig):
    daemon = retrying_manager(rig)
    daemon._state.pending_notifications.append("(lanes) notify: a stopped mid-run")
    rig.clock.now = START + 60
    daemon.step()
    assert rig.tmux.typed == [("manager", "try again")]

    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="try again")
    rig.event(EventKind.STOP, "manager", message="handled")
    daemon.step()

    assert rig.tmux.typed[-1] == ("manager", "(lanes) notify: a stopped mid-run")
    assert rig.state().manager.failures == 0


def test_a_manager_that_keeps_failing_backs_off(rig):
    daemon = manager_daemon(rig, ManagerState.BUSY)
    # Today's nightly /clear is done, so it does not take over from the third retry.
    today = datetime.date.fromtimestamp(rig.clock.now).isoformat()
    daemon._state.manager = dataclasses.replace(daemon._state.manager, last_clear_day=today)
    waits = []
    for _ in range(3):
        rig.event(EventKind.STOP_FAILURE, "manager", error="server_error")
        daemon.step()
        retry_at = rig.state().manager.retry_at
        waits.append(retry_at - rig.clock.now)
        rig.clock.now = retry_at
        daemon.step()  # try again
        rig.clock.now += 10

    assert waits == [60, 120, 300]
    assert rig.tmux.typed.count(("manager", "try again")) == 3
    assert rig.state().pending_notifications == []  # no streak notice for the manager


def test_a_retrying_manager_survives_a_daemon_restart_and_is_still_retried(rig):
    first = manager_daemon(rig, ManagerState.BUSY)
    rig.event(EventKind.STOP_FAILURE, "manager", error="server_error")
    first.step()
    before = rig.state().manager
    assert before.state is ManagerState.RETRYING
    first.close()

    rig.clock.now = START + 20
    second = rig.started()
    after = rig.state().manager
    assert (after.state, after.retry_at, after.failures) == (
        ManagerState.RETRYING,
        before.retry_at,
        before.failures,
    )

    rig.clock.now = START + 60
    second.step()
    assert rig.tmux.typed == [("manager", "try again")]
    assert rig.state().manager.state is ManagerState.BUSY


def test_a_retrying_manager_whose_session_died_is_relaunched_not_typed_into(rig):
    daemon = retrying_manager(rig, retry_at=START + 60)
    rig.tmux.live.discard("manager")  # its session died while it waited

    rig.clock.now = START + 100  # the retry is due, and so is the relaunch
    daemon.step()

    manager = rig.state().manager
    assert manager.state is ManagerState.STARTING
    assert manager.retry_at is None
    assert "manager" in rig.tmux.launched_names()
    assert rig.tmux.typed == []


def test_startup_relaunches_a_retrying_manager_whose_session_is_gone(rig):
    rig.write(lanes_ab())
    record = ManagerRecord(ManagerState.RETRYING, START - 5, retry_at=START + 60, failures=2)
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=record)
    rig.started()  # no manager session

    manager = rig.state().manager
    assert manager.state is ManagerState.STARTING
    assert manager.retry_at is None
    assert "manager" in rig.tmux.launched_names()
    assert rig.tmux.typed == []


def test_startup_keeps_a_retrying_manager_whose_session_is_alive_retrying(rig):
    retrying_manager(rig)
    manager = rig.state().manager
    assert (manager.state, manager.retry_at, manager.failures) == (
        ManagerState.RETRYING,
        START + 60,
        1,
    )
    assert rig.tmux.launched == []


def test_with_retry_off_a_manager_api_error_leaves_it_idle_and_notices_go(rig):
    rig.write(lanes_ab(), defaults={"retry_api_errors": "false"})
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=ManagerState.BUSY)
    rig.tmux.live = {"manager"}
    daemon = rig.started()
    rig.event(EventKind.STOP_FAILURE, "manager", error="server_error")
    daemon._state.pending_notifications.append("(lanes) notify: a stopped mid-run")

    daemon.step()

    manager = rig.state().manager
    assert manager.retry_at is None and manager.failures == 0
    assert rig.tmux.typed == [("manager", "(lanes) notify: a stopped mid-run")]  # it was idle


def test_another_error_leaves_the_manager_idle_as_before(rig):
    daemon = manager_daemon(rig, ManagerState.BUSY)
    rig.event(EventKind.STOP_FAILURE, "manager", error="authentication_failed")
    daemon.step()
    assert rig.state().manager.state is ManagerState.IDLE


def lane_running_and_manager_retrying(rig, retry_at: float) -> Daemon:
    rig.write(lanes_ab())
    record = ManagerRecord(ManagerState.RETRYING, START - 5, retry_at=retry_at, failures=1)
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=record)
    rig.tmux.live = {"a", "manager"}
    return rig.started()


def test_a_stop_waits_for_a_retrying_manager_to_retry_and_finish(rig):
    daemon = lane_running_and_manager_retrying(rig, START + 60)
    assert rig.send(daemon, "stop")["ok"] is True
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()

    assert rig.lane("a").state is S.STOPPED
    assert daemon.phase is Phase.STOPPING  # a retrying manager has not heard everything
    assert "manager" not in rig.tmux.killed

    rig.clock.now = START + 60
    daemon.step()
    assert rig.tmux.typed == [("manager", "try again")]
    assert daemon.phase is Phase.STOPPING

    rig.event(EventKind.STOP, "manager", message="handled")
    daemon.step()
    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed


def test_a_stop_gives_up_waiting_for_a_retrying_manager_after_the_grace(rig):
    daemon = lane_running_and_manager_retrying(rig, START + 1_800)
    assert rig.send(daemon, "stop")["ok"] is True
    rig.clock.now = START + 5
    rig.event(EventKind.STOP, "a", message="built\nLANES: DONE")
    daemon.step()
    assert daemon.phase is Phase.STOPPING

    rig.clock.now = START + 5 + _STOP_GRACE_SECONDS
    daemon.step()
    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed
    assert ("manager", "try again") not in rig.tmux.typed
    manager = rig.state().manager
    assert manager.state is ManagerState.STOPPED and manager.retry_at is None


def test_stop_now_does_not_wait_for_a_retrying_manager(rig):
    daemon = retrying_manager(rig, retry_at=START + 1_800)
    reply = rig.send(daemon, "stop_now")
    assert reply["ok"] is True
    assert daemon.phase is Phase.STOPPED
    assert "manager" in rig.tmux.killed


# --- a RETRYING manager whose typing fails, and its nightly /clear ---------------------------


def started_with_manager_record(rig, record: ManagerRecord) -> Daemon:
    """A daemon whose startup step types nothing (today's clear is done), then `record`."""
    today = datetime.date.fromtimestamp(START).isoformat()
    rig.write(lanes_ab())
    quiet = dataclasses.replace(
        record, state=ManagerState.RETRYING, retry_at=START + 10_000, last_clear_day=today
    )
    rig.seed({"a": S.PAUSED, "b": S.PAUSED}, manager=quiet)
    rig.tmux.live = {"manager"}
    daemon = rig.started()
    assert rig.tmux.typed == []
    daemon._state.manager = record
    return daemon


def test_a_given_up_try_again_is_tried_again_later_and_the_notices_follow(rig):
    rig.expect_errors = True
    today = datetime.date.fromtimestamp(START).isoformat()
    daemon = started_with_manager_record(
        rig,
        ManagerRecord(
            ManagerState.RETRYING, START - 5, retry_at=START + 1, failures=1, last_clear_day=today
        ),
    )
    rig.tmux.fail_type = {"manager"}
    for second in range(1, 7):
        rig.clock.now = START + second
        daemon.step()
    given_up = rig.state().manager
    assert given_up.state is ManagerState.RETRYING  # not stranded BUSY
    assert given_up.retry_at is not None and given_up.retry_at > rig.clock.now

    rig.tmux.fail_type = set()
    daemon._state.pending_notifications.append("(lanes) notify: x")
    rig.clock.now = given_up.retry_at - 1
    daemon.step()
    assert rig.tmux.typed == []  # notices wait while it is RETRYING
    rig.clock.now = given_up.retry_at
    daemon.step()
    assert rig.tmux.typed == [("manager", "try again")]
    typed = rig.state().manager
    assert (typed.state, typed.retry_at) == (ManagerState.BUSY, None)

    rig.event(EventKind.PROMPT_SUBMIT, "manager", prompt="try again")
    rig.event(EventKind.STOP, "manager", message="ok")
    rig.clock.now += 5
    daemon.step()
    assert rig.tmux.typed[-1][1].startswith("(lanes) notify")


def test_a_given_up_clear_of_a_failing_manager_leaves_it_retrying(rig):
    rig.expect_errors = True
    daemon = started_with_manager_record(
        rig, ManagerRecord(ManagerState.RETRYING, START - 5, retry_at=START + 300, failures=3)
    )
    rig.tmux.fail_type = {"manager"}
    for second in range(1, 7):
        rig.clock.now = START + second
        daemon.step()
    manager = rig.state().manager
    assert manager.state is ManagerState.RETRYING
    assert manager.last_clear_day == datetime.date.fromtimestamp(START).isoformat()

    rig.tmux.fail_type = set()
    rig.clock.now = START + 300
    daemon.step()
    assert rig.tmux.typed == [("manager", "try again")]


def test_the_clear_of_a_failing_manager_lets_the_notices_out(rig):
    daemon = started_with_manager_record(
        rig, ManagerRecord(ManagerState.RETRYING, START - 5, retry_at=START + 300, failures=3)
    )
    daemon._state.pending_notifications.append("(lanes) notify: x")
    rig.clock.now = START + 1
    daemon.step()
    assert rig.tmux.typed == [("manager", "/clear")]
    cleared = rig.state().manager
    assert (cleared.state, cleared.retry_at) == (ManagerState.BUSY, None)

    rig.event(EventKind.SESSION_START, "manager", source="clear")
    rig.clock.now = START + 2
    daemon.step()
    assert rig.state().manager.failures == 0
    assert rig.tmux.typed[-1][1].startswith("(lanes) notify")


# --- OUTSIDE: the developer's own session holds a lane's place ----------------------------

SESSION_ID = "11111111-2222-3333-4444-555555555555"
TAKING_OVER_NOTICE = (
    '(lanes) notify: a: lanes is taking over your session "my session"; '
    "it carries on in lanes (lanes attach a)"
)


def hold_of(plan: OutsidePlan = OutsidePlan.TAKE_OVER, **fields) -> OutsideHold:
    """A hold on this very process: a session record for it passes every check `outside` makes."""
    values = dict(
        plan=plan,
        pid=os.getpid(),
        proc_start=outside.proc_start(os.getpid()),
        session_id=SESSION_ID,
        name="my session",
    )
    values.update(fields)
    return OutsideHold(**values)


def hold_on_child(rig, plan: OutsidePlan = OutsidePlan.TAKE_OVER, **fields) -> OutsideHold:
    """A hold on a process of its own, which `rig.end_session` ends: a session that can exit."""
    proc = subprocess.Popen(["sleep", "300"])
    rig.processes[proc.pid] = proc
    return hold_of(plan, pid=proc.pid, proc_start=outside.proc_start(proc.pid), **fields)


def write_record(rig, hold: OutsideHold, status: str, session_id: str | None = None) -> Path:
    """Claude Code's record of the open session `hold` names (deleted when it exits)."""
    path = rig.sessions / f"{hold.pid}.json"
    record = {
        "pid": hold.pid,
        "sessionId": session_id or hold.session_id,
        "cwd": str(rig.project),
        "name": hold.name,
        "kind": hold.kind.value,
        "procStart": hold.proc_start,
        "status": status,
    }
    if hold.job_id:
        record["jobId"] = hold.job_id
    path.write_text(json.dumps(record))
    return path


def write_transcript(rig, *entries: dict) -> Path:
    path = rig.project / f"{SESSION_ID}.jsonl"
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    return path


def keep_conversation(rig, session_id: str = SESSION_ID, *entries: dict) -> Path:
    """Claude Code's transcript of a conversation, where `claude --resume` finds it: next to the
    session records, under `projects/<folder>/`. Without `entries` it holds a prompt and its
    answer, a conversation worth carrying on."""
    path = rig.sessions.parent / "projects" / "-some-folder" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = entries or (user_entry("do the thing"), assistant_entry("earlier"))
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    return path


def cleared_conversation(rig, session_id: str = SESSION_ID) -> Path:
    """The transcript of a conversation that was /clear'd and typed into no more: the command's
    caveat and echo, a pointer to where it carried on, and housekeeping. No prompt."""
    return keep_conversation(
        rig,
        session_id,
        {"type": "mode", "mode": "default"},
        user_entry("<local-command-caveat>Caveat: run directly.</local-command-caveat>", meta=True),
        user_entry("<command-name>/clear</command-name>\n<command-message>clear</command-message>"),
        user_entry("<local-command-stdout></local-command-stdout>"),
        {"type": "system", "subtype": "stop_hook_summary"},
        {"type": "continued-in", "continuedInSessionId": "90d1e6e9-3af2-4eab-910b-56f8b8611c43"},
    )


def user_entry(text: str, meta: bool = False) -> dict:
    return {
        "type": "user",
        "isMeta": meta,
        "isSidechain": False,
        "message": {"role": "user", "content": text},
    }


def assistant_entry(text: str, **fields) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}, **fields}


@pytest.fixture
def stopped(monkeypatch):
    """Stands in for running `claude stop`: the runner `outside` uses answers it as the real
    command does (`stopped <job id>`, exit 0), and every other command it runs goes through.
    Returns the commands that were run, and a `fail` switch for a `claude stop` that exits
    non-zero."""

    class Stopped(list):
        fail = False

    ran = Stopped()
    real_run = outside._run

    def run(argv):
        if argv[-2:-1] != ["stop"]:
            return real_run(argv)
        ran.append(argv)
        return None if ran.fail else f"stopped {argv[-1]}\n"

    monkeypatch.setattr(outside, "_run", run)
    return ran


@pytest.fixture
def closed(monkeypatch):
    """Stands in for ending the developer's session: `outside.close` as it is, but its SIGTERM goes
    to a list instead of to this process. Returns the (pid, signal) pairs sent."""
    sent: list[tuple[int, int]] = []
    real_close = outside.close
    monkeypatch.setattr(
        outside,
        "close",
        lambda pid, started, **kw: real_close(
            pid, started, kill=lambda p, sig: sent.append((p, sig)), **kw
        ),
    )
    return sent


def one_lane() -> list[dict]:
    return [{"id": "a", "wake_on_commits": False}]


def test_reconcile_holds_lane_outside_instead_of_launching(rig):
    rig.write(lanes_ab())
    hold = hold_of()
    write_record(rig, hold, "busy")

    rig.started({"a": hold})

    assert rig.tmux.launched_names() == ["b", "manager"]
    record = rig.lane("a")
    assert record.state is S.OUTSIDE
    assert record.since == START
    assert record.hold == hold
    # The first step has already looked at the session: it is working.
    assert record.note == 'taking over "my session" when its turn ends (working)'
    assert rig.lane("b").state is S.STARTING


def test_reconcile_holds_a_waiting_lane_with_its_own_note(rig):
    rig.write(lanes_ab())
    hold = hold_of(OutsidePlan.WAIT)
    write_record(rig, hold, "waiting")

    rig.started({"a": hold})

    assert rig.lane("a").state is S.OUTSIDE
    assert rig.lane("a").note == 'waiting for you to close "my session" (asking you something)'
    assert "a" not in rig.tmux.launched_names()


def test_reconcile_notes_the_hold_before_the_first_look(rig):
    rig.write(lanes_ab())
    hold = hold_of()
    write_record(rig, hold, "busy")
    daemon = rig.daemon({"a": hold})
    daemon.step = lambda: None  # startup's own first step is not what is under test

    daemon.startup()

    assert rig.lane("a").note == 'taking over "my session" when its turn ends'


def test_reconcile_uses_holds_once(rig):
    rig.write(lanes_ab())
    hold = hold_of()
    write_record(rig, hold, "busy")
    daemon = rig.started({"a": hold})
    assert rig.lane("a").state is S.OUTSIDE

    rig.send(daemon, "stop", "a")
    rig.send(daemon, "start")

    assert rig.lane("a").state is S.STARTING  # not held again: the hold was used at startup
    assert "a" in rig.tmux.launched_names()


def test_reconcile_ignores_a_hold_for_a_lane_it_does_not_launch(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.PAUSED})
    hold = hold_of()
    write_record(rig, hold, "busy")

    rig.started({"a": hold, "nope": hold})

    assert rig.lane("a").state is S.PAUSED
    assert rig.lane("a").hold is None
    assert "nope" not in rig.state().lanes


def test_reconcile_ignores_a_hold_for_a_lane_whose_session_is_already_running(rig):
    rig.write(lanes_ab())
    rig.tmux.live = {"a", "manager"}
    hold = hold_of()
    write_record(rig, hold, "busy")

    rig.started({"a": hold})

    assert rig.lane("a").state is S.WAITING_ON_YOU  # found, as without a hold
    assert rig.lane("a").hold is None


def test_start_command_with_holds(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.NOTHING_TO_DO}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    rig.send(daemon, "stop", "a")
    rig.send(daemon, "stop", "b")
    assert rig.lane("a").state is S.STOPPED and rig.lane("b").state is S.STOPPED
    hold = hold_of()
    write_record(rig, hold, "busy")

    reply = rig.send(daemon, "start", text=holds_to_json({"a": hold}))

    assert reply["ok"] is True
    assert reply["message"] == "started: b; held for your open sessions: a"
    assert rig.tmux.launched_names() == ["b"]
    assert rig.lane("a").state is S.OUTSIDE
    assert rig.lane("a").hold == hold
    assert rig.lane("a").since == START
    assert rig.lane("b").state is S.STARTING


def test_start_command_with_holds_ignores_lanes_it_does_not_start(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.PAUSED, "b": S.NOTHING_TO_DO}, manager=ManagerState.IDLE)
    rig.tmux.live = {"b", "manager"}
    daemon = rig.started()
    rig.send(daemon, "stop", "b")
    hold = hold_of()
    write_record(rig, hold, "busy")

    reply = rig.send(daemon, "start", text=holds_to_json({"a": hold, "zzz": hold}))

    assert reply["ok"] is True
    assert reply["message"] == "started: b"
    assert rig.lane("a").state is S.PAUSED
    assert rig.lane("a").hold is None
    assert "zzz" not in rig.state().lanes


@pytest.mark.parametrize("text", ["{not json", "[]", '{"a": {"plan": "TAKE_OVER"}}', '{"a": 1}'])
def test_start_command_rejects_bad_holds(rig, text):
    rig.write(lanes_ab())
    rig.seed({"a": S.NOTHING_TO_DO, "b": S.NOTHING_TO_DO}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "b", "manager"}
    daemon = rig.started()
    rig.send(daemon, "stop", "a")
    rig.send(daemon, "stop", "b")
    rig.tmux.launched.clear()

    reply = rig.send(daemon, "start", text=text)

    assert reply["ok"] is False
    assert reply["message"].startswith("error: ")
    assert rig.lane("a").state is S.STOPPED  # nothing was started
    assert rig.lane("b").state is S.STOPPED
    assert rig.tmux.launched == []


def test_start_command_with_bad_holds_does_not_call_off_a_stop(rig):
    rig.write(lanes_ab())
    rig.seed({"a": S.RUNNING, "b": S.PAUSED}, manager=ManagerState.IDLE)
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()
    rig.send(daemon, "stop")
    assert daemon.phase is Phase.STOPPING  # a is still finishing its run

    reply = rig.send(daemon, "start", text="{not json")

    assert reply["ok"] is False
    assert daemon.phase is Phase.STOPPING


def test_outside_lane_taken_over_end_to_end(rig, closed):
    rig.write(one_lane())
    keep_conversation(rig)
    hold = hold_on_child(rig)
    write_record(rig, hold, "busy")
    transcript = write_transcript(
        rig,
        assistant_entry("early"),
        assistant_entry("Built the thing.\nLANES: DONE"),
    )
    daemon = rig.started({"a": hold})
    assert rig.lane("a").state is S.OUTSIDE
    assert closed == []

    # Its turn ends: lanes closes it, once, and tells the developer.
    write_record(rig, hold, "idle")
    rig.clock.now += 1
    daemon.step()
    assert closed == [(hold.pid, signal.SIGTERM)]
    outside_a = rig.lane("a")
    assert outside_a.state is S.OUTSIDE
    assert outside_a.note == 'closing "my session" to take it over'
    assert outside_a.hold.close is ClosePhase.SIGNALLED
    assert outside_a.hold.signalled_at == START + 1
    assert rig.state().pending_notifications == [TAKING_OVER_NOTICE]
    rig.clock.now += 1
    daemon.step()
    assert closed == [(hold.pid, signal.SIGTERM)]  # once

    # The session has exited: the lane resumes its conversation.
    rig.end_session(hold)
    rig.clock.now += 1
    daemon.step()
    name, cwd, argv, env = rig.tmux.launched[-1]
    assert name == "a"
    assert argv[-2:] == ["--resume", SESSION_ID]
    assert rig.lane("a").state is S.STARTING
    assert rig.lane("a").takeover is Takeover.RESUMING
    assert rig.lane("a").takeover_id == SESSION_ID
    assert rig.lane("a").hold is None

    # Claude Code reports the resumed session: the lane runs, and the last turn is replayed.
    inbox.write_event(
        rig.state_dir,
        Event(
            EventKind.SESSION_START, "a", rig.clock.now, session_id=SESSION_ID, source="resume",
            transcript_path=str(transcript),
        ),
    )
    rig.clock.now += 1
    daemon.step()
    running = rig.lane("a")
    assert running.state is S.RUNNING
    assert running.note == "taken over from your session"
    assert running.runs == 1
    assert running.takeover is Takeover.REPLAY_PENDING
    assert running.takeover_id == SESSION_ID
    assert rig.tmux.typed == []  # nothing is typed into a resumed conversation
    assert len(rig.spawned) == 1
    spawn_argv, spawn_env, stdin = rig.spawned[0]
    assert spawn_argv == ["lanes", "hook", "Stop"]
    assert spawn_env["LANES_TAKEOVER"] == "1"
    assert spawn_env["LANES_LANE"] == "a"
    assert spawn_env["LANES_STATE_DIR"] == str(rig.state_dir)
    assert json.loads(stdin) == {
        "session_id": SESSION_ID,
        "last_assistant_message": "Built the thing.\nLANES: DONE",
        "stop_hook_active": False,
        "background_tasks": [],
        "session_crons": [],
    }

    # The replayed Stop lands like any Stop: the run is DONE.
    inbox.write_event(
        rig.state_dir,
        Event(
            EventKind.STOP, "a", rig.clock.now, message="Built the thing.\nLANES: DONE",
            taken_over=True,
        ),
    )
    rig.clock.now += 1
    daemon.step()
    # DONE, and the config's clear delay is 0: the lane's next run is already being started.
    assert rig.lane("a").state is S.STARTING
    assert rig.tmux.typed == [("a", "/clear")]
    assert rig.lane("a").takeover is Takeover.NONE
    assert len(list_reports(rig.state_dir, "a")) == 1


def test_the_replayed_stop_goes_through_the_real_hook(rig, closed, monkeypatch):
    """What `spawn` runs is `lanes hook Stop`: with the hook in this process, the take-over ends
    in the usual classification."""
    from lanes.hook import run_hook

    rig.write(one_lane())
    hold = hold_on_child(rig)
    transcript = write_transcript(rig, assistant_entry("All finished.\nLANES: DONE"))
    daemon = rig.started({"a": hold})
    write_record(rig, hold, "idle")
    rig.clock.now += 1
    daemon.step()
    rig.end_session(hold)
    rig.clock.now += 1
    daemon.step()

    def spawn_hook(argv, env, stdin):
        assert argv[-2] == "hook"
        run_hook(argv[-1], stdin, {**env, "LANES_JUDGE": "0"})

    daemon._spawn = spawn_hook
    inbox.write_event(
        rig.state_dir,
        Event(
            EventKind.SESSION_START, "a", rig.clock.now, session_id=SESSION_ID, source="resume",
            transcript_path=str(transcript),
        ),
    )
    rig.clock.now += 1
    daemon.step()  # RUNNING; the hook has written the replayed Stop to the inbox
    assert rig.lane("a").state is S.RUNNING
    rig.clock.now += 1
    daemon.step()
    assert rig.lane("a").state is S.STARTING  # DONE, then its clear (the delay is 0)
    assert rig.tmux.typed == [("a", "/clear")]
    assert rig.lane("a").takeover is Takeover.NONE
    assert len(list_reports(rig.state_dir, "a")) == 1


def test_takeover_api_error_spawns_stop_failure(rig, closed):
    rig.write(one_lane())
    hold = hold_of()
    transcript = write_transcript(
        rig,
        assistant_entry("Working on it."),
        assistant_entry(
            "API Error: 500 internal server error", isApiErrorMessage=True, error="server_error"
        ),
    )
    daemon = rig.started({"a": hold})
    rig.lane("a")
    daemon._state.lanes["a"] = dataclasses.replace(
        rig.lane("a"), state=S.STARTING, hold=None, takeover=Takeover.RESUMING,
        takeover_id=SESSION_ID,
    )
    inbox.write_event(
        rig.state_dir,
        Event(
            EventKind.SESSION_START, "a", rig.clock.now, session_id=SESSION_ID, source="resume",
            transcript_path=str(transcript),
        ),
    )
    rig.clock.now += 1
    daemon.step()

    assert len(rig.spawned) == 1
    argv, env, stdin = rig.spawned[0]
    assert argv == ["lanes", "hook", "StopFailure"]
    assert env["LANES_TAKEOVER"] == "1"
    assert json.loads(stdin) == {
        "session_id": SESSION_ID,
        "error": "server_error",
        "last_assistant_message": "API Error: 500 internal server error",
    }


def test_the_replayed_hook_gets_the_lanes_environment_and_nothing_of_the_daemons(rig, monkeypatch):
    monkeypatch.setenv("LANES_DONE_PATTERN", "leaked from the daemon's surroundings")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("KEEP_ME", "yes")
    transcript = write_transcript(rig, assistant_entry("All done.\nLANES: DONE"))
    daemon = resuming_lane(rig)
    report_session_start(rig, transcript)
    daemon.step()

    env = rig.spawned[0][1]
    assert env["KEEP_ME"] == "yes"
    assert "CLAUDECODE" not in env
    assert "LANES_DONE_PATTERN" not in env  # this lane has none
    assert env["LANES_PROTOCOL"] == "1" and env["LANES_JUDGE"] == "1"
    assert env["LANES_TAKEOVER"] == "1"


def resuming_lane(rig) -> Daemon:
    """A started daemon whose lane `a` is STARTING, launched to resume the developer's conversation."""
    rig.write(one_lane())
    rig.seed(
        {
            "a": LaneRecord(
                "a", S.STARTING, START - 1, takeover=Takeover.RESUMING, takeover_id=SESSION_ID
            )
        },
        ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "manager"}
    return rig.started()


def inbox_events(rig) -> list[dict]:
    """What is waiting in the inbox, in order, without taking it."""
    return [json.loads(path.read_text()) for path in sorted((rig.state_dir / "inbox").glob("*.json"))]


def report_session_start(rig, transcript: Path | None) -> None:
    inbox.write_event(
        rig.state_dir,
        Event(
            EventKind.SESSION_START, "a", rig.clock.now, session_id=SESSION_ID, source="resume",
            transcript_path=str(transcript) if transcript is not None else None,
        ),
    )
    rig.clock.now += 1


UNREADABLE = "taken over; lanes could not read how this conversation last ended"


@pytest.mark.parametrize("transcript", ["missing", "empty", "no path", "no entries"])
def test_takeover_without_a_last_turn_replays_a_waiting_stop_itself(rig, transcript):
    daemon = resuming_lane(rig)
    path = rig.project / "t.jsonl"
    if transcript == "empty":
        path.write_text("")
    if transcript == "no entries":
        path.write_text(json.dumps({"type": "custom-title", "customTitle": "t"}) + "\n")
    report_session_start(rig, None if transcript == "no path" else path)
    daemon.step()

    assert rig.spawned == []  # nothing to judge: no hook, no judge
    (replay,) = inbox_events(rig)
    assert replay["type"] == "event" and replay["kind"] == "stop"
    assert replay["lane"] == "a"
    assert replay["session_id"] == SESSION_ID
    assert replay["taken_over"] is True
    assert replay["verdict"] == "WAITING"
    assert replay["message"] == UNREADABLE
    assert replay["ts"] == rig.clock.now

    rig.clock.now += 1
    daemon.step()
    waiting = rig.lane("a")
    assert waiting.state is S.WAITING_ON_YOU
    assert waiting.note == UNREADABLE
    assert waiting.takeover is Takeover.NONE
    assert rig.tmux.typed == [("manager", f"(lanes) notify: a: waiting on you ({UNREADABLE})")]


def test_takeover_whose_last_prompt_got_no_answer_replays_a_waiting_stop_itself(rig):
    daemon = resuming_lane(rig)
    prompt = "now also fix the second bug,\nand add a test " + "x" * 300
    transcript = write_transcript(
        rig,
        assistant_entry("Built the thing.\nLANES: DONE"),
        {"type": "user", "isSidechain": False, "message": {"role": "user", "content": prompt}},
        {"type": "custom-title", "customTitle": "t"},
    )
    report_session_start(rig, transcript)
    daemon.step()

    assert rig.spawned == []
    (replay,) = inbox_events(rig)
    one_line = " ".join(prompt.split())[:200]
    message = f"taken over; your last prompt in this session got no answer: {one_line}"
    assert replay["message"] == message
    assert replay["verdict"] == "WAITING" and replay["taken_over"] is True

    rig.clock.now += 1
    daemon.step()
    waiting = rig.lane("a")
    assert waiting.state is S.WAITING_ON_YOU
    assert waiting.note == message[:160].rstrip()
    assert rig.tmux.typed == [("manager", f"(lanes) notify: a: waiting on you ({waiting.note})")]
    assert list_reports(rig.state_dir, "a") == []  # the old turn's DONE is not reported again


def test_outside_wait_lane_launches_fresh_once_the_session_is_closed(rig, closed):
    rig.write(one_lane())
    hold = hold_on_child(rig, OutsidePlan.WAIT)
    write_record(rig, hold, "idle")
    daemon = rig.started({"a": hold})

    for _ in range(3):
        rig.clock.now += 5
        daemon.step()
    assert closed == []  # never closed
    assert rig.lane("a").state is S.OUTSIDE
    assert rig.lane("a").note == 'waiting for you to close "my session" (idle)'

    rig.end_session(hold)
    rig.clock.now += 1
    daemon.step()
    assert rig.lane("a").state is S.STARTING
    assert rig.lane("a").takeover is Takeover.NONE
    assert rig.tmux.launched[-1][2][-2:] != ["--resume", SESSION_ID]
    assert "--resume" not in rig.tmux.launched[-1][2]


def test_close_outside_background_runs_claude_stop(rig, closed, stopped):
    rig.write(one_lane(), claude='"/opt/my tools/claude" --verbose')
    hold = hold_on_child(rig, kind=SessionKind.BACKGROUND, job_id="90d1e6e9")
    write_record(rig, hold, "busy")
    daemon = rig.started({"a": hold})
    assert rig.lane("a").state is S.OUTSIDE
    assert stopped == []

    write_record(rig, hold, "idle")
    rig.clock.now += 1
    daemon.step()

    assert stopped == [["/opt/my tools/claude", "--verbose", "stop", "90d1e6e9"]]
    assert closed == []  # no SIGTERM: `claude stop` is how a background session is ended
    assert f"a: stopped your background session 90d1e6e9 (pid {hold.pid})" in rig.log()
    assert rig.lane("a").hold.close is ClosePhase.SIGNALLED
    assert rig.lane("a").hold.kind is SessionKind.BACKGROUND
    assert rig.state().pending_notifications == [TAKING_OVER_NOTICE]

    # `claude stop` removed the record and ended the process: the lane resumes the conversation.
    keep_conversation(rig)
    rig.end_session(hold)
    rig.clock.now += 1
    daemon.step()
    assert rig.lane("a").state is S.STARTING
    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]
    assert len(stopped) == 1  # once


def test_close_outside_background_that_could_not_stop_is_warned(rig, closed, stopped):
    rig.write(one_lane())
    hold = hold_on_child(rig, kind=SessionKind.BACKGROUND, job_id="90d1e6e9")
    write_record(rig, hold, "idle")
    stopped.fail = True
    daemon = rig.started({"a": hold})

    rig.clock.now += 1
    daemon.step()

    assert stopped == [["claude", "stop", "90d1e6e9"]]
    assert closed == []
    assert f"a: did not stop your background session 90d1e6e9 (pid {hold.pid})" in rig.log()
    assert "stopped your background session" not in rig.log()
    assert rig.lane("a").state is S.OUTSIDE  # still waiting: its own timeout reports it


def test_close_outside_background_never_stops_a_reused_pid(rig, closed, stopped):
    # The watch saw the session idle, and by the time the action runs the pid belongs to another
    # process: lanes must not run `claude stop` for it.
    rig.write(one_lane())
    daemon = rig.started()
    other = hold_on_child(rig)

    daemon._run_action(
        CloseOutside(
            "a", other.pid, "Mon Dec 14 10:00:00 2026", 0.0, SessionKind.BACKGROUND, "90d1e6e9"
        ),
        START,
    )

    assert stopped == []
    assert closed == []
    assert f"a: did not stop your background session 90d1e6e9 (pid {other.pid})" in rig.log()


def test_a_session_that_does_not_close_is_reported_once(rig, closed):
    rig.write(one_lane())
    hold = hold_of()
    write_record(rig, hold, "idle")
    daemon = rig.started({"a": hold})
    rig.clock.now += 1
    daemon.step()
    assert closed == [(hold.pid, signal.SIGTERM)]

    for _ in range(4):
        rig.clock.now += 10
        daemon.step()

    assert closed == [(hold.pid, signal.SIGTERM)]
    assert rig.lane("a").note == 'could not close "my session": close it yourself and lanes takes it over'
    assert rig.lane("a").hold.close is ClosePhase.OVERDUE
    pending = rig.state().pending_notifications
    assert pending == [
        TAKING_OVER_NOTICE,
        '(lanes) notify: a: could not close your session "my session"; '
        "close it yourself and lanes takes it over",
    ]


def test_the_session_is_followed_to_the_conversation_it_has_open(rig, closed):
    rig.write(one_lane())
    keep_conversation(rig, "another-conversation")
    hold = hold_on_child(rig)
    write_record(rig, hold, "busy")
    daemon = rig.started({"a": hold})
    write_record(rig, hold, "busy", session_id="another-conversation")
    rig.clock.now += 1
    daemon.step()
    assert rig.lane("a").hold.session_id == "another-conversation"

    rig.end_session(hold)
    rig.clock.now += 1
    daemon.step()
    assert rig.tmux.launched[-1][2][-2:] == ["--resume", "another-conversation"]


def test_a_session_whose_pid_was_reused_is_not_signalled(rig, closed):
    rig.write(one_lane())
    hold = hold_of(proc_start="Mon Jan  1 00:00:00 2001")  # not when this process started
    write_record(rig, hold, "idle")
    daemon = rig.started({"a": hold})
    for _ in range(3):
        rig.clock.now += 1
        daemon.step()

    assert closed == []
    assert rig.lane("a").state is S.OUTSIDE  # lanes cannot tell it is the session: it waits


def test_a_close_that_raises_is_logged_and_the_lane_waits_on(rig, monkeypatch):
    rig.expect_errors = True
    rig.write(one_lane())
    hold = hold_of()
    write_record(rig, hold, "idle")

    def explode(pid, started, **_):
        raise RuntimeError("ps is gone")

    monkeypatch.setattr(outside, "close", explode)
    daemon = rig.started({"a": hold})
    rig.clock.now += 1
    daemon.step()

    assert rig.lane("a").state is S.OUTSIDE
    assert "ps is gone" in rig.log()


def test_outside_survives_daemon_restart(rig):
    rig.write(one_lane())
    hold = hold_of()
    write_record(rig, hold, "busy")
    rig.seed(
        {"a": LaneRecord("a", S.OUTSIDE, START - 20, note="old note", hold=hold)},
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"manager"}

    rig.started()  # no holds: the CLI does not ask again

    assert rig.tmux.launched == []
    record = rig.lane("a")
    assert record.state is S.OUTSIDE
    assert record.since == START - 20
    assert record.hold == hold
    assert record.note == 'taking over "my session" when its turn ends (working)'


def test_outside_that_was_closing_when_the_daemon_restarted_does_not_signal_again(rig, closed):
    rig.write(one_lane())
    hold = hold_of(close=ClosePhase.SIGNALLED, signalled_at=START - 10)
    write_record(rig, hold, "idle")
    closing_note = 'closing "my session" to take it over'
    rig.seed(
        {"a": LaneRecord("a", S.OUTSIDE, START - 20, note=closing_note, hold=hold)},
        manager=ManagerState.IDLE,
    )
    rig.tmux.live = {"manager"}

    rig.started()

    assert closed == []
    assert rig.tmux.launched == []
    assert rig.lane("a").hold == hold
    assert rig.lane("a").note == closing_note


def test_outside_whose_session_went_while_the_daemon_was_down_launches_the_resume(rig):
    rig.write(one_lane())
    keep_conversation(rig)
    hold = hold_on_child(rig)
    rig.end_session(hold)  # the session exited while the daemon was down
    rig.seed({"a": LaneRecord("a", S.OUTSIDE, START - 20, hold=hold)}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}

    rig.started()

    assert rig.tmux.launched[-1][0] == "a"
    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]


def test_pause_of_an_outside_lane_leaves_the_session_alone(rig, closed):
    rig.write(one_lane())
    hold = hold_of()
    write_record(rig, hold, "busy")
    daemon = rig.started({"a": hold})

    reply = rig.send(daemon, "pause", "a")

    assert reply["message"] == "a paused; your session is left alone"
    assert rig.lane("a").state is S.PAUSED
    assert rig.lane("a").hold is None
    write_record(rig, hold, "idle")  # its turn ends, but the lane no longer waits for it
    rig.clock.now += 5
    daemon.step()
    assert closed == []
    assert rig.lane("a").state is S.PAUSED


def test_stop_of_an_outside_lane_forgets_the_hold(rig):
    rig.write(one_lane())
    hold = hold_of(OutsidePlan.WAIT)
    write_record(rig, hold, "busy")
    daemon = rig.started({"a": hold})

    reply = rig.send(daemon, "stop", "a")

    assert reply["ok"] is True
    assert rig.lane("a").state is S.STOPPED
    assert rig.lane("a").hold is None
    assert rig.lane("a").note == ""


def test_a_whole_daemon_stop_with_outside_lanes_completes(rig):
    rig.write(one_lane())
    hold = hold_of(OutsidePlan.WAIT)
    write_record(rig, hold, "busy")
    rig.seed({"a": LaneRecord("a", S.OUTSIDE, START - 20, hold=hold)}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()

    rig.send(daemon, "stop")

    assert rig.lane("a").state is S.STOPPED
    assert rig.lane("a").hold is None
    assert daemon.phase is Phase.STOPPED


def test_outside_does_not_hold_the_machine_awake(rig):
    rig.write(one_lane(), defaults={"keep_awake": "true"})
    hold = hold_of(OutsidePlan.WAIT)
    write_record(rig, hold, "busy")
    rig.started({"a": hold})

    assert rig.lane("a").state is S.OUTSIDE
    assert rig.keep.applied
    assert rig.keep.applied[-1] is Hold.NONE


def test_the_default_spawn_does_not_wait_for_the_hook_and_the_step_reaps_it(rig):
    rig.write(one_lane())
    daemon = Daemon(
        rig.config, rig.state_dir, rig.tmux, ["lanes"], clock=rig.clock, keep_awake=rig.keep
    )
    rig.daemons.append(daemon)
    daemon.startup()
    out = rig.state_dir / "spawned.txt"
    argv = [
        "python3", "-c", "import sys; open(sys.argv[1], 'w').write(sys.stdin.read())", str(out),
    ]

    daemon._spawn(argv, dict(os.environ), '{"x": 1}')

    assert len(daemon._children) == 1
    daemon._children[0].wait(timeout=30)
    assert out.read_text() == '{"x": 1}'
    daemon.step()
    assert daemon._children == []




def test_a_take_over_with_no_conversation_on_disk_starts_the_lane_fresh(rig):
    # The developer cleared their session and closed it without typing: the conversation it had
    # open was never written, so `claude --resume` would fail. The lane starts fresh instead, and
    # its new session runs the lane's command.
    rig.write(one_lane())
    hold = hold_on_child(rig)
    rig.end_session(hold)  # the session exited
    rig.seed({"a": LaneRecord("a", S.OUTSIDE, START - 20, hold=hold)}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()

    assert rig.tmux.launched[-1][0] == "a"
    assert "--resume" not in rig.tmux.launched[-1][2]

    rig.tmux.live.add("a")
    rig.event(EventKind.SESSION_START, "a", source="startup")
    daemon.step()
    record = rig.lane("a")
    assert record.state is S.RUNNING
    assert record.takeover is Takeover.NONE
    assert rig.spawned == []  # no replay: there was no old turn to classify
    assert rig.tmux.typed[-1][0] == "a"  # the lane's command



def test_takeover_of_empty_conversation_launches_fresh(rig):
    # The developer's session was /clear'd and its work went on elsewhere: the conversation lanes
    # held is on disk, but only as a /clear and housekeeping. Resuming it would open nothing, and
    # "could not read how this conversation last ended" is all the lane would say. It starts
    # fresh with its own command, as it does when there is no transcript at all.
    rig.write(one_lane())
    cleared_conversation(rig)
    hold = hold_on_child(rig)
    rig.end_session(hold)  # the session exited
    rig.seed({"a": LaneRecord("a", S.OUTSIDE, START - 20, hold=hold)}, manager=ManagerState.IDLE)
    rig.tmux.live = {"manager"}
    daemon = rig.started()

    assert rig.tmux.launched[-1][0] == "a"
    assert "--resume" not in rig.tmux.launched[-1][2]
    assert f"conversation {SESSION_ID} has no prompt of yours on disk" in rig.log()

    rig.tmux.live.add("a")
    rig.event(EventKind.SESSION_START, "a", source="startup")
    daemon.step()
    record = rig.lane("a")
    assert record.state is S.RUNNING
    assert record.takeover is Takeover.NONE
    assert rig.spawned == []  # nothing to replay
    assert rig.tmux.typed[-1][0] == "a"  # the lane's command
    assert "could not read how" not in rig.log()


# --- a take-over that asks something, through the real hook -----------------------------------


def test_a_taken_over_conversation_that_asks_something_pushes(rig, monkeypatch):
    from lanes.hook import run_hook

    rig.write(one_lane())
    transcript = write_transcript(
        rig, assistant_entry("I changed the schema. Should I also migrate the old rows?")
    )
    daemon = resuming_lane(rig)

    def spawn_hook(argv, env, stdin):
        run_hook(argv[-1], stdin, {**env, "LANES_JUDGE": "0"})  # no judge: no marker, no verdict

    daemon._spawn = spawn_hook
    report_session_start(rig, transcript)
    daemon.step()
    rig.clock.now += 1
    daemon.step()

    waiting = rig.lane("a")
    assert waiting.state is S.WAITING_ON_YOU
    assert waiting.note == "I changed the schema. Should I also migrate the old rows?"
    assert rig.tmux.typed == [("manager", f"(lanes) notify: a: waiting on you ({waiting.note})")]


# --- a replay that never comes ----------------------------------------------------------------


def test_a_replay_that_never_comes_ends_the_run_waiting_on_the_developer(rig):
    rig.write(one_lane())
    rig.seed(
        {
            "a": LaneRecord(
                "a", S.RUNNING, START - 301, takeover=Takeover.REPLAY_PENDING, takeover_id=SESSION_ID
            )
        },
        ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "manager"}

    rig.started()

    waiting = rig.lane("a")
    assert waiting.state is S.WAITING_ON_YOU
    assert waiting.takeover is Takeover.NONE
    note = "taken over; lanes could not read how its last turn ended (lanes attach a)"
    assert waiting.note == note
    assert rig.tmux.typed[-1][1] == f"(lanes) notify: a: waiting on you ({note})"


def test_a_stop_waits_no_longer_than_the_replay_does(rig):
    rig.write(one_lane())
    rig.seed(
        {
            "a": LaneRecord(
                "a",
                S.STOPPING,
                START - 301,
                stop_target=StopTarget.STOP,
                run_state=S.RUNNING,
                takeover=Takeover.REPLAY_PENDING,
                takeover_id=SESSION_ID,
            )
        },
        ManagerState.IDLE,
    )
    rig.tmux.live = {"a", "manager"}
    daemon = rig.started()

    rig.clock.now += 1
    daemon.step()

    assert rig.lane("a").state is S.STOPPED
    assert rig.lane("a").takeover is Takeover.NONE
    assert "a" in rig.tmux.killed


# --- a pending resume carries on, whichever path launches the lane ----------------------------


def resuming_lane_that_is(rig, how: str) -> Daemon:
    """`resuming_lane`, then `pause` or `stop` ends its starting spell, with its session gone."""
    keep_conversation(rig)
    daemon = resuming_lane(rig)
    reply = rig.send(daemon, how, "a")
    assert reply["ok"] is True
    assert rig.lane("a").state is (S.PAUSED if how == "pause" else S.STOPPED)
    assert rig.lane("a").takeover is Takeover.RESUMING
    assert rig.lane("a").takeover_id == SESSION_ID
    rig.tmux.live.discard("a")
    rig.tmux.launched.clear()
    return daemon


def test_resume_after_a_pause_in_a_starting_take_over_resumes_the_conversation(rig):
    daemon = resuming_lane_that_is(rig, "pause")

    rig.send(daemon, "resume", "a")

    assert rig.tmux.launched[-1][0] == "a"
    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]
    assert rig.lane("a").takeover is Takeover.RESUMING


def test_start_after_a_stop_in_a_starting_take_over_resumes_the_conversation(rig):
    daemon = resuming_lane_that_is(rig, "stop")

    rig.send(daemon, "start")

    assert rig.tmux.launched[-1][0] == "a"
    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]
    assert rig.lane("a").state is S.STARTING
    assert rig.lane("a").takeover is Takeover.RESUMING


def test_a_new_daemon_after_a_stop_in_a_starting_take_over_resumes_the_conversation(rig):
    resuming_lane_that_is(rig, "stop")
    for made in rig.daemons:
        made.close()
    rig.tmux.live = {"manager"}

    rig.started()

    assert rig.tmux.launched[-1][0] == "a"
    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]
    assert rig.lane("a").takeover is Takeover.RESUMING


def test_a_hold_lets_go_of_a_pending_resume(rig):
    # The developer's own session is open where the lane would start: that one is the conversation
    # that matters now, not the one a stopped take-over left behind.
    rig.write(one_lane())
    rig.seed(
        {
            "a": LaneRecord(
                "a", S.STOPPED, START - 5, takeover=Takeover.RESUMING, takeover_id="old-conversation"
            )
        },
        ManagerState.IDLE,
    )
    rig.tmux.live = {"manager"}
    hold = hold_of()
    write_record(rig, hold, "busy")

    rig.started({"a": hold})

    assert rig.lane("a").state is S.OUTSIDE
    assert rig.lane("a").takeover is Takeover.NONE
    assert rig.lane("a").takeover_id == ""


# --- pause or stop once lanes has closed the session --------------------------------------------


def signalled_lane(rig, closed) -> tuple[Daemon, OutsideHold]:
    rig.write(one_lane())
    keep_conversation(rig)
    hold = hold_on_child(rig)
    write_record(rig, hold, "idle")
    daemon = rig.started({"a": hold})
    rig.clock.now += 1
    daemon.step()
    assert closed == [(hold.pid, signal.SIGTERM)]
    assert rig.lane("a").hold.close is ClosePhase.SIGNALLED
    return daemon, hold


def test_pause_after_the_session_was_signalled_carries_the_conversation_on(rig, closed):
    daemon, hold = signalled_lane(rig, closed)

    reply = rig.send(daemon, "pause", "a")

    assert reply["message"] == (
        'a paused; lanes had already closed your session "my session", '
        "so resuming the lane carries its conversation on"
    )
    assert rig.lane("a").state is S.PAUSED
    assert rig.lane("a").hold is None
    assert rig.lane("a").takeover is Takeover.RESUMING
    rig.end_session(hold)  # the session exits, as it was told to

    rig.send(daemon, "resume", "a")

    assert rig.tmux.launched[-1][0] == "a"
    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]


def test_stop_after_the_session_was_signalled_carries_the_conversation_on(rig, closed):
    daemon, hold = signalled_lane(rig, closed)

    reply = rig.send(daemon, "stop", "a")

    assert reply["message"] == (
        'a stopped; lanes had already closed your session "my session": '
        "the next start carries its conversation on"
    )
    assert rig.lane("a").state is S.STOPPED
    assert rig.lane("a").takeover is Takeover.RESUMING
    rig.end_session(hold)

    rig.send(daemon, "start")

    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]


# --- never two sessions on one conversation -----------------------------------------------------


def test_a_conversation_open_in_another_session_is_not_resumed(rig, closed):
    rig.write(one_lane())
    keep_conversation(rig)
    first = hold_on_child(rig)
    second = hold_on_child(rig)  # the developer restarted the conversation in a second window
    write_record(rig, first, "busy")
    write_record(rig, second, "idle")
    daemon = rig.started({"a": first})
    rig.end_session(first)
    rig.clock.now += 1
    daemon.step()

    # The first session is gone, but the second has the conversation open: lanes waits for it too.
    waiting = rig.lane("a")
    assert waiting.state is S.OUTSIDE
    assert waiting.note == (
        '"my session" is open in another session; lanes takes it over once that one is closed'
    )
    assert "a" not in rig.tmux.launched_names()
    assert closed == []  # and it does not close that one: the developer's own window

    rig.end_session(second)
    rig.clock.now += 1
    daemon.step()

    assert rig.lane("a").state is S.STARTING
    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]


def test_a_wait_hold_does_not_care_what_else_has_the_conversation_open(rig):
    rig.write(one_lane())
    first = hold_on_child(rig, OutsidePlan.WAIT)
    second = hold_on_child(rig)
    write_record(rig, first, "idle")
    write_record(rig, second, "idle")
    daemon = rig.started({"a": first})
    rig.end_session(first)
    rig.clock.now += 1
    daemon.step()

    assert rig.lane("a").state is S.STARTING
    assert "--resume" not in rig.tmux.launched[-1][2]


def test_a_launch_that_would_resume_an_open_conversation_starts_fresh(rig, caplog):
    rig.write(one_lane())
    keep_conversation(rig)
    rig.seed(
        {
            "a": LaneRecord(
                "a", S.STOPPED, START - 5, takeover=Takeover.RESUMING, takeover_id=SESSION_ID
            )
        },
        ManagerState.IDLE,
    )
    rig.tmux.live = {"manager"}
    window = hold_on_child(rig)
    write_record(rig, window, "idle")

    daemon = rig.started()

    assert rig.tmux.launched[-1][0] == "a"
    assert "--resume" not in rig.tmux.launched[-1][2]
    assert f"conversation {SESSION_ID} is open in another session" in rig.log()

    # Its SessionStart carries a new conversation: the lane's own command runs.
    rig.tmux.live.add("a")
    rig.event(EventKind.SESSION_START, "a", source="startup")
    daemon.step()
    assert rig.lane("a").state is S.RUNNING
    assert rig.lane("a").takeover is Takeover.NONE
    assert rig.spawned == []
    assert rig.tmux.typed[-1][0] == "a"


def test_a_launch_resumes_the_conversation_when_nothing_else_has_it_open(rig):
    rig.write(one_lane())
    keep_conversation(rig)
    rig.seed(
        {
            "a": LaneRecord(
                "a", S.STOPPED, START - 5, takeover=Takeover.RESUMING, takeover_id=SESSION_ID
            )
        },
        ManagerState.IDLE,
    )
    rig.tmux.live = {"manager"}
    other = hold_on_child(rig)
    write_record(rig, other, "idle", session_id="a-different-conversation")

    rig.started()

    assert rig.tmux.launched[-1][2][-2:] == ["--resume", SESSION_ID]
