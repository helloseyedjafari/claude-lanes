"""The daemon end to end: real tmux, a fake `claude`, and the real hook command.

Each test builds its own project, config, state directory and tmux socket, and steps the daemon
itself with `wait_for`, so nothing depends on a background thread's timing. Stop events can be
held back (`hold_stops`) to look at a state that would otherwise last less than one step.
"""

from __future__ import annotations

import itertools
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from lanes import cli, daemon, inbox, protocol
from lanes.daemon import Daemon
from lanes.machine import Event, EventKind
from lanes.reports import list_reports
from lanes.state import DaemonState, LaneRecord, LaneState, ManagerState, StateStore
from lanes.tmux import Tmux, TmuxError
from support import with_src_on_path, write_config

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")

S = LaneState
FAKE = Path(__file__).resolve().parent / "fake_claude.py"
LANES_CMD = [sys.executable, "-m", "lanes"]
_counter = itertools.count()


def socket_file(socket: str) -> Path:
    return Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}" / socket


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.project = tmp_path / "project"
        self.project.mkdir()
        self.manager_dir = tmp_path / "manager"
        self.manager_dir.mkdir()
        self.state_dir = tmp_path / "state"
        self.scripts = tmp_path / "scripts"
        self.scripts.mkdir()
        self.config = tmp_path / "config.toml"
        self.tmux = Tmux(socket=f"lanes-test-{os.getpid()}-{next(_counter)}")
        self.daemons: list[Daemon] = []
        self.current: Daemon | None = None
        self.history: dict[str, list[LaneState]] = {}
        self.holding_stops = False
        self.held: list[dict] = []
        # The tmux server starts with this environment and hands it to every session.
        monkeypatch.setenv("FAKE_SCRIPT_DIR", str(self.scripts))
        monkeypatch.setenv("PYTHONPATH", with_src_on_path(dict(os.environ))["PYTHONPATH"])
        real_drain = inbox.drain

        def drain(state_dir: Path) -> list[dict]:
            bodies = real_drain(state_dir)
            if not self.holding_stops:
                bodies, self.held = [*self.held, *bodies], []
                return bodies
            self.held += [body for body in bodies if body.get("kind") == "stop"]
            return [body for body in bodies if body.get("kind") != "stop"]

        monkeypatch.setattr(inbox, "drain", drain)

    # -- setup

    def script(self, lane: str, replies: list[str]) -> None:
        (self.scripts / f"{lane}.json").write_text(json.dumps(replies))

    def write_config(self, lanes: list[dict], **kwargs) -> None:
        kwargs.setdefault("manager_cwd", self.manager_dir)
        write_config(
            self.config,
            project_path=self.project,
            lanes=[{"wake_on_commits": False, **lane} for lane in lanes],
            claude=shlex.join([sys.executable, str(FAKE)]),
            **kwargs,
        )

    def start(self) -> Daemon:
        made = Daemon(self.config, self.state_dir, self.tmux, LANES_CMD)
        self.daemons.append(made)
        made.startup()
        self.current = made
        self.observe()
        return made

    # -- driving

    def observe(self) -> None:
        for lane_id, record in self.state().lanes.items():
            seen = self.history.setdefault(lane_id, [])
            if not seen or seen[-1] is not record.state:
                seen.append(record.state)

    def step(self) -> None:
        assert self.current is not None
        self.current.step()
        self.observe()

    def wait_for(self, predicate: Callable[[], bool], what: str, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            self.step()
            if predicate():
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}\n{self.diagnostics()}")
            time.sleep(0.05)

    def settle(self, seconds: float) -> None:
        """Keep stepping for a while: for checking that nothing happens."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.step()
            time.sleep(0.05)

    def send(self, command: str, target: str | None = None, text: str | None = None) -> dict:
        command_id = inbox.write_command(self.state_dir, command, target, text)
        self.step()
        reply = inbox.wait_reply(self.state_dir, command_id, timeout=0)
        assert reply is not None, f"no reply to {command}\n{self.diagnostics()}"
        return reply

    def hold_stops(self) -> None:
        self.holding_stops = True

    def release_stops(self) -> None:
        self.holding_stops = False

    # -- reading

    def state(self) -> DaemonState:
        return StateStore(self.state_dir / "state.json").load()

    def lane(self, lane_id: str) -> LaneRecord:
        return self.state().lanes[lane_id]

    def is_in(self, lane_id: str, state: LaneState) -> Callable[[], bool]:
        return lambda: self.lane(lane_id).state is state

    def typed_into(self, name: str) -> list[str]:
        path = self.scripts / f"{name}.input.log"
        return path.read_text().splitlines() if path.exists() else []

    def diagnostics(self) -> str:
        parts = [f"history: {self.history}", f"state: {self.state()}"]
        log = self.state_dir / "daemon.log"
        if log.exists():
            parts.append("daemon.log:\n" + log.read_text()[-3000:])
        for path in sorted(self.scripts.glob("*.hooks.log")):
            parts.append(f"{path.name}:\n" + path.read_text()[-1500:])
        return "\n".join(parts)

    def close(self) -> None:
        for made in self.daemons:
            made.close()
        self.tmux.kill_server()
        socket_file(self.tmux.socket).unlink(missing_ok=True)
        log = self.state_dir / "daemon.log"
        if log.exists():  # a phase that failed is logged and carried on: do not let it pass quietly
            assert "Traceback" not in log.read_text(), log.read_text()


@pytest.fixture
def h(tmp_path, monkeypatch):
    for name in ("LANES_LANE", "LANES_CONFIG", "LANES_STATE_DIR", "LANES_TMUX_SOCKET", "TMUX"):
        monkeypatch.delenv(name, raising=False)
    harness = Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


LANE = "p-impl"


def test_done_saves_report_clears_and_runs_next(h):
    h.script(LANE, ["built it\nLANES: DONE", "No plan ready.\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE}])
    h.start()

    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the second run to end")

    record = h.lane(LANE)
    assert record.note == "No plan ready."
    assert record.runs == 2
    [report] = list_reports(h.state_dir, LANE)
    assert report.name.endswith("-DONE.md")
    assert report.read_text() == "built it\nLANES: DONE"
    typed = h.typed_into(LANE)
    assert len(typed) == 3
    assert typed[0].startswith("/work ") and protocol.PROTOCOL_NOTE in typed[0]
    assert typed[1] == "/clear"
    assert typed[2] == typed[0]  # the same command, in a fresh context


def stops_of(h, lane: str) -> list[str]:
    """The `Stop:` lines the fake logged for the lane: one per Stop hook run, blocked ones included."""
    hooks = h.scripts / f"{lane}.hooks.log"
    lines = hooks.read_text().splitlines() if hooks.exists() else []
    return [line for line in lines if line.startswith("Stop:")]


def wait_for_stops(h, lane: str, count: int) -> list[str]:
    """Wait until the fake has logged `count` Stops (it logs after the hook returns, which can be
    after the daemon has already acted on the event), then return them."""
    h.wait_for(lambda: len(stops_of(h, lane)) >= count, f"{count} Stop hook run(s) to be logged")
    return stops_of(h, lane)


def judged(h) -> list[str]:
    """The verdicts the fake judge gave, in order."""
    log = h.scripts / "judge.log"
    return log.read_text().splitlines() if log.exists() else []


def test_a_judged_done_needs_no_marker_and_no_block_turn(h, monkeypatch):
    monkeypatch.setenv("FAKE_JUDGE_VERDICT", "DONE")
    h.script(LANE, ["Committed 1.txt; all done."])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30"})
    h.start()

    h.wait_for(h.is_in(LANE, S.DONE), "the judge to call the run done")

    assert judged(h) == ["DONE"]
    [entry] = (h.state_dir / "judge.log").read_text().splitlines()
    assert entry.split(" ", 3)[1:3] == [LANE, "DONE"]  # time, lane, verdict, reason
    [stop] = wait_for_stops(h, LANE, 1)  # one Stop, and no blocked continuation after it
    assert "block" not in stop
    [report] = list_reports(h.state_dir, LANE)
    assert report.read_text() == "Committed 1.txt; all done."
    assert h.lane(LANE).runs == 1
    assert not (h.state_dir / "hook-errors.log").exists()


def test_a_judged_waiting_beats_a_done_marker(h, monkeypatch):
    monkeypatch.setenv("FAKE_JUDGE_VERDICT", "WAITING")
    h.script(LANE, ["Which colour?\nLANES: DONE"])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30"})
    h.start()

    h.wait_for(h.is_in(LANE, S.WAITING_ON_YOU), "the judge to say the run is waiting")

    # The block asked for a WAITING marker, the continued turn's Stop was judged too.
    [first, second] = wait_for_stops(h, LANE, 2)
    assert "block" in first and "block" not in second
    assert judged(h) == ["WAITING", "WAITING"]
    # The continuation was only the marker line; the run keeps what it said before the block.
    assert h.lane(LANE).last_message == "Which colour?\nLANES: DONE\n\nLANES: WAITING"
    assert h.lane(LANE).note == "Which colour?"
    assert list_reports(h.state_dir, LANE) == []  # a question is not a finished run
    assert S.DONE not in h.history[LANE]


def test_a_failing_judge_falls_back_to_the_markers(h, monkeypatch):
    monkeypatch.setenv("FAKE_JUDGE", "fail")
    h.script(LANE, ["built it\nLANES: DONE"])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30"})
    h.start()

    h.wait_for(h.is_in(LANE, S.DONE), "the marker to finish the run")

    assert judged(h) == []  # the fake failed before it logged anything
    [entry] = (h.state_dir / "judge.log").read_text().splitlines()  # but the hook did
    assert entry.split(" ", 3)[1:3] == [LANE, "UNJUDGED"]
    [stop] = wait_for_stops(h, LANE, 1)
    assert "block" not in stop
    log = (h.state_dir / "hook-errors.log").read_text()
    assert "the judge exited 1" in log


def test_a_failing_judge_still_blocks_a_stop_without_a_marker(h, monkeypatch):
    monkeypatch.setenv("FAKE_JUDGE", "fail")
    h.script(LANE, ["Which colour?"])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30"})
    h.start()

    h.wait_for(h.is_in(LANE, S.WAITING_ON_YOU), "the question to be blocked, then reported")

    [first, second] = wait_for_stops(h, LANE, 2)
    assert "block" in first
    assert "block" not in second
    assert "the judge exited 1" in (h.state_dir / "hook-errors.log").read_text()


REPORT = "Built it.\nDecisions: kept the old API.\nQueue: started with 0 open, closed 1, opened 0"


@pytest.mark.parametrize("judge", ["true", "false"])
def test_a_blocked_report_survives_into_the_saved_report(h, judge):
    # No marker: the Stop is blocked (by the judge's WAITING, or by the missing marker). The
    # continuation is only "LANES: DONE"; the report must still be the whole run's last words.
    h.script(LANE, [[REPORT, "LANES: DONE"]])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30", "judge": judge})
    h.start()

    h.wait_for(h.is_in(LANE, S.DONE), "the continued turn to finish the run")

    [first, second] = wait_for_stops(h, LANE, 2)
    assert "block" in first and "block" not in second
    [report] = list_reports(h.state_dir, LANE)
    assert report.name.endswith("-DONE.md")
    assert report.read_text() == f"{REPORT}\n\nLANES: DONE"
    assert not (h.state_dir / "blocked" / f"{LANE}.md").exists()
    assert not (h.state_dir / "hook-errors.log").exists()


def test_a_blocked_nothing_to_do_keeps_its_note(h):
    h.script(LANE, [["No plan ready.", "LANES: NOTHING TO DO"]])
    h.write_config([{"id": LANE}], defaults={"judge": "false"})
    h.start()

    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the continued turn to end the run")

    assert h.lane(LANE).note == "No plan ready."  # the note is the report's, not the marker line's
    assert h.lane(LANE).last_message == "No plan ready.\n\nLANES: NOTHING TO DO"


def test_judge_off_never_calls_the_judge(h, monkeypatch):
    monkeypatch.setenv("FAKE_JUDGE_VERDICT", "WAITING")  # would change the outcome if it were asked
    h.script(LANE, ["built it\nLANES: DONE"])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30", "judge": "false"})
    h.start()

    h.wait_for(h.is_in(LANE, S.DONE), "the marker to finish the run")

    assert judged(h) == []


def test_question_blocked_then_waiting_then_answer_resumes(h):
    h.script(LANE, ["Which colour?", "blue it is\nLANES: DONE"])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30"})
    h.start()

    h.wait_for(h.is_in(LANE, S.WAITING_ON_YOU), "the question")
    assert "Which colour?" in h.lane(LANE).note  # the continuation said only "LANES: WAITING"
    assert h.lane(LANE).last_message == "Which colour?\n\nLANES: WAITING"
    assert h.lane(LANE).runs == 1
    assert list_reports(h.state_dir, LANE) == []  # a question is not a finished run

    h.hold_stops()  # look at the lane while the answer is being worked on
    h.tmux.type_line(LANE, "blue")
    h.wait_for(h.is_in(LANE, S.RUNNING), "the answer to start a turn")
    assert h.lane(LANE).note == ""

    h.release_stops()
    h.wait_for(h.is_in(LANE, S.DONE), "the answer to finish the run")
    assert h.history[LANE][-3:] == [S.WAITING_ON_YOU, S.RUNNING, S.DONE]
    [report] = list_reports(h.state_dir, LANE)
    assert report.read_text() == "blue it is\nLANES: DONE"
    assert h.typed_into(LANE)[-1] == "blue"  # nothing else was typed into the lane


def test_usage_limit_types_continue_after_retry(h):
    h.script(LANE, ["!limit", "done\nLANES: DONE"])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30"})
    h.start()
    h.hold_stops()

    h.wait_for(h.is_in(LANE, S.LIMITED), "the usage limit")
    assert h.lane(LANE).note == "usage limit"
    assert "continue" not in h.typed_into(LANE)

    h.wait_for(lambda: "continue" in h.typed_into(LANE), "continue to be typed")
    h.wait_for(h.is_in(LANE, S.RUNNING), "the lane to run again")

    h.release_stops()
    h.wait_for(h.is_in(LANE, S.DONE), "the run to finish")
    history = h.history[LANE]
    assert S.RUNNING in history[history.index(S.LIMITED) + 1 :]
    assert history[-1] is S.DONE
    assert len(list_reports(h.state_dir, LANE)) == 1


def test_crash_then_restart(h, monkeypatch):
    h.script(LANE, ["!crash"])
    h.write_config([{"id": LANE}])
    real_new = h.tmux.new

    def new(name, *args, **kwargs):
        if name == "manager":  # the manager never starts (a [manager] cwd that is missing is now a config error)
            raise TmuxError("no manager session in this test")
        return real_new(name, *args, **kwargs)

    monkeypatch.setattr(h.tmux, "new", new)
    h.start()

    h.wait_for(h.is_in(LANE, S.CRASHED), "the crash")

    [note] = h.state().pending_notifications
    assert note.startswith("(lanes) notify:") and LANE in note and f"lanes restart {LANE}" in note
    assert LANE not in h.tmux.sessions()

    reply = h.send("restart", LANE)

    assert reply["ok"] is True
    assert h.lane(LANE).state is S.STARTING
    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the restarted lane to run")
    assert h.lane(LANE).note == "script exhausted"
    assert h.lane(LANE).runs == 2


def test_a_crash_notice_reaches_the_live_manager_as_one_line(h):
    h.script(LANE, ["!crash"])
    h.write_config([{"id": LANE}])
    h.start()

    h.wait_for(lambda: any("(lanes) notify:" in line for line in h.typed_into("manager")), "the notice")
    h.wait_for(lambda: h.state().manager.state is ManagerState.IDLE, "the manager to answer")

    [line] = h.typed_into("manager")
    assert LANE in line and f"lanes restart {LANE}" in line
    assert h.state().pending_notifications == []


def test_sibling_done_wakes_waiting_lane(h):
    planner, implementer = "p-plan", "p-impl"
    # The planner waits at a question until the test answers it, so the implementer is sure to
    # have found nothing to do first.
    h.script(planner, ["!ask", "plan written\nLANES: DONE", "No plan to write.\nLANES: NOTHING TO DO"])
    h.script(implementer, ["nothing\nLANES: NOTHING TO DO", "built\nLANES: DONE"])
    h.write_config([{"id": planner}, {"id": implementer, "wake_after": [planner]}])
    h.start()

    h.wait_for(h.is_in(implementer, S.NOTHING_TO_DO), "the implementer to find nothing")
    h.wait_for(lambda: h.lane(planner).note.startswith("asking:"), "the planner's question")
    h.settle(1.5)  # a poll interval passes: nothing wakes the implementer
    assert h.lane(implementer).state is S.NOTHING_TO_DO
    assert h.lane(implementer).runs == 1

    h.tmux.type_line(planner, "go ahead")
    h.wait_for(lambda: h.lane(implementer).runs == 2, "the implementer's second run")
    assert len(list_reports(h.state_dir, planner)) == 1  # the planner finished first

    h.wait_for(h.is_in(implementer, S.NOTHING_TO_DO), "the implementer's second run to end")
    [report] = list_reports(h.state_dir, implementer)
    assert report.read_text() == "built\nLANES: DONE"


def test_pause_while_running_pauses_after_run(h):
    h.script(LANE, ["!ask", "finished\nLANES: DONE", "next run\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE}])
    h.start()
    h.wait_for(lambda: h.lane(LANE).note.startswith("asking:"), "the run to be mid-turn")
    assert h.lane(LANE).state is S.RUNNING

    reply = h.send("pause", LANE)
    assert reply["ok"] is True
    assert f"{LANE} will pause when this run ends" in reply["message"]
    assert h.lane(LANE).state is S.STOPPING

    h.tmux.type_line(LANE, "carry on")
    h.wait_for(h.is_in(LANE, S.PAUSED), "the lane to pause at the end of its run")
    assert len(list_reports(h.state_dir, LANE)) == 1
    h.settle(1.5)
    assert h.lane(LANE).state is S.PAUSED  # no clear, no next run
    assert "/clear" not in h.typed_into(LANE)
    assert LANE in h.tmux.sessions()

    reply = h.send("resume", LANE)
    assert reply["ok"] is True
    assert h.lane(LANE).state is S.STARTING
    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the resumed lane to run again")
    assert h.typed_into(LANE).count("/clear") == 1


def test_daemon_restart_processes_backlog_in_order(h):
    h.script(LANE, ["!hang", "second run\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE}])
    first = h.start()
    h.wait_for(h.is_in(LANE, S.RUNNING), "the first run to start")
    hooks = h.scripts / f"{LANE}.hooks.log"
    h.wait_for(lambda: hooks.exists() and "UserPromptSubmit" in hooks.read_text(), "the prompt hook")
    h.step()
    first.close()  # the Mac slept, or the daemon was restarted; the lane's session lives on
    assert h.lane(LANE).state is S.RUNNING

    # While no daemon ran, the developer answered and the run finished.
    now = time.time()
    inbox.write_event(h.state_dir, Event(EventKind.PROMPT_SUBMIT, LANE, now, session_id="s", prompt="go"))
    inbox.write_event(
        h.state_dir, Event(EventKind.STOP, LANE, now, session_id="s", message="built\nLANES: DONE")
    )
    h.history.clear()
    h.start()

    assert h.lane(LANE).state is S.STARTING  # DONE was processed, then the clear began
    [report] = list_reports(h.state_dir, LANE)
    assert report.read_text() == "built\nLANES: DONE"
    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the second run to end")
    assert S.WAITING_ON_YOU not in h.history[LANE]
    assert h.lane(LANE).runs == 2
    assert h.typed_into(LANE).count("/clear") == 1


def test_second_daemon_refused(h):
    h.script(LANE, ["!hang"])
    h.write_config([{"id": LANE}])
    h.start()
    second = Daemon(h.config, h.state_dir, h.tmux, LANES_CMD)
    h.daemons.append(second)

    with pytest.raises(SystemExit, match="lanes daemon already running"):
        second.startup()

    assert daemon.lock_held(h.state_dir) is True
    assert daemon.read_pid(h.state_dir) == os.getpid()
    h.step()  # the first daemon is untouched
    assert h.lane(LANE).state in (S.STARTING, S.RUNNING)


def test_the_cli_starts_a_real_daemon_and_stops_it(h, monkeypatch, capsys):
    h.script(LANE, ["done\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE}])
    monkeypatch.setenv("LANES_CONFIG", str(h.config))
    monkeypatch.setenv("LANES_STATE_DIR", str(h.state_dir))
    monkeypatch.setenv("LANES_TMUX_SOCKET", h.tmux.socket)
    # `lanes start` looks for the developer's own sessions; here there are none to find.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(h.root / "claude"))
    monkeypatch.setattr(cli, "lanes_command", lambda: LANES_CMD)
    try:
        assert cli.main(["start"]) == 0
        out = capsys.readouterr().out
        assert LANE in out and "daemon: running (pid " in out
        assert daemon.lock_held(h.state_dir) is True

        deadline = time.monotonic() + 20
        while h.state().lanes[LANE].state is not S.NOTHING_TO_DO:
            assert time.monotonic() < deadline, h.diagnostics()
            time.sleep(0.1)

        assert cli.main(["status", "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["daemon"] == "running"
        assert data["lanes"][0]["state"] == "NOTHING_TO_DO"
        assert data["manager"]["state"] in ("STARTING", "IDLE", "BUSY")

        assert cli.main(["stop"]) == 0
        deadline = time.monotonic() + 20
        while daemon.lock_held(h.state_dir):
            assert time.monotonic() < deadline, h.diagnostics()
            time.sleep(0.1)

        assert h.tmux.sessions() == set()
        assert h.state().manager.state is ManagerState.STOPPED
        assert "Traceback" not in (h.state_dir / "daemon.log").read_text()
    finally:
        pid = daemon.read_pid(h.state_dir)
        if daemon.lock_held(h.state_dir) and pid:
            os.kill(pid, signal.SIGKILL)


NOTE = protocol.PROTOCOL_NOTE


def test_poke_starts_a_new_run_in_an_idle_lane(h):
    h.script(LANE, ["No work yet.\nLANES: NOTHING TO DO", "Found some after the poke.\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE}])
    h.start()
    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the first run to find nothing")
    h.settle(1.5)  # a poll interval passes, and nothing wakes the lane by itself
    assert h.lane(LANE).runs == 1
    assert h.lane(LANE).note == "No work yet."

    reply = h.send("poke", LANE)

    assert reply["ok"] is True
    assert f"{LANE} poked; starting a new run" in reply["message"]
    assert h.lane(LANE).state is S.STARTING
    h.wait_for(
        lambda: h.lane(LANE).runs == 2 and h.lane(LANE).state is S.NOTHING_TO_DO,
        "the poked run to start and end",
    )
    assert h.lane(LANE).note == "Found some after the poke."  # the second reply of the script
    assert h.typed_into(LANE) == [f"/work {NOTE}", "/clear", f"/work {NOTE}"]


def test_next_runs_the_one_off_command_then_the_lane_command(h):
    h.script(
        LANE,
        [
            "!ask",
            "first run\nLANES: DONE",
            "one-off run\nLANES: DONE",
            "back on the lane command\nLANES: NOTHING TO DO",
            "one-off from idle\nLANES: NOTHING TO DO",
        ],
    )
    h.write_config([{"id": LANE}])
    h.start()
    h.wait_for(lambda: h.lane(LANE).note.startswith("asking:"), "the run to be mid-turn")
    assert h.lane(LANE).state is S.RUNNING

    reply = h.send("next", LANE, "/one-off clean up the logs")

    assert reply["ok"] is True
    assert f"{LANE}: queued for the next run" in reply["message"]
    assert h.lane(LANE).next_command == "/one-off clean up the logs"
    assert h.lane(LANE).state is S.RUNNING  # queued, not typed into the running turn

    h.tmux.type_line(LANE, "carry on")
    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the run after the one-off to end")
    assert h.lane(LANE).runs == 3
    assert h.lane(LANE).next_command is None
    assert h.typed_into(LANE) == [
        f"/work {NOTE}",
        "carry on",
        "/clear",
        f"/one-off clean up the logs {NOTE}",  # the one-off command, with the protocol note
        "/clear",
        f"/work {NOTE}",  # and then the lane's own command again
    ]

    reply = h.send("next", LANE, "/one-off from idle")  # an idle lane starts it at once

    assert reply["ok"] is True
    assert "queued for the next run, which starts now" in reply["message"]
    assert h.lane(LANE).state is S.STARTING
    h.wait_for(
        lambda: h.lane(LANE).runs == 4 and h.lane(LANE).state is S.NOTHING_TO_DO,
        "the one-off run of the idle lane to end",
    )
    assert h.typed_into(LANE)[-2:] == ["/clear", f"/one-off from idle {NOTE}"]
    assert h.lane(LANE).note == "one-off from idle"


def test_drop_ends_a_waiting_run_and_starts_the_next(h):
    h.script(LANE, ["Which colour?", "second run\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30"})
    h.start()
    h.wait_for(h.is_in(LANE, S.WAITING_ON_YOU), "the question")
    asked, session = h.lane(LANE).last_message, h.lane(LANE).session_id
    assert "Which colour?" in asked and session
    assert list_reports(h.state_dir, LANE) == []  # a question is not a finished run

    reply = h.send("drop", LANE)

    assert reply["ok"] is True
    assert "dropped the run (its last message is saved as DROPPED)" in reply["message"]
    [report] = list_reports(h.state_dir, LANE)
    assert report.name.endswith("-DROPPED.md")
    assert report.read_text() == asked
    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the next run to start and end")
    assert h.lane(LANE).runs == 2
    assert h.lane(LANE).session_id != session  # the session was cleared
    assert h.lane(LANE).note == "second run"
    assert h.typed_into(LANE) == [f"/work {NOTE}", "/clear", f"/work {NOTE}"]
    assert S.DONE not in h.history[LANE]
    assert len(list_reports(h.state_dir, LANE)) == 1  # no second report for the dropped run


def test_reload_starts_an_added_lane(h):
    other = "p-two"
    h.script(LANE, ["!hang"])
    h.script(other, ["second lane ran\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE}])
    h.start()
    h.wait_for(h.is_in(LANE, S.RUNNING), "the first lane to be mid-run")
    session = h.lane(LANE).session_id
    assert other not in h.state().lanes
    assert other not in h.tmux.sessions()

    h.write_config([{"id": LANE}, {"id": other, "command": "/second"}])
    reply = h.send("reload")

    assert reply["ok"] is True
    assert f"added: {other}" in reply["message"]
    assert h.lane(other).state is S.STARTING
    h.wait_for(h.is_in(other, S.NOTHING_TO_DO), "the added lane to run")
    assert h.typed_into(other) == [f"/second {NOTE}"]
    assert h.lane(other).note == "second lane ran"
    assert other in h.tmux.sessions()
    # The lane that was already there did not notice.
    assert h.lane(LANE).state is S.RUNNING
    assert h.lane(LANE).session_id == session
    assert h.lane(LANE).runs == 1


def test_typing_into_a_finished_lane_cancels_its_clear(h):
    h.script(LANE, ["built it\nLANES: DONE", "and the follow-up\nLANES: DONE"])
    h.write_config([{"id": LANE}], defaults={"clear_delay_seconds": "30"})
    h.start()
    h.wait_for(h.is_in(LANE, S.DONE), "the run to finish")
    assert h.lane(LANE).until is not None  # a clear is waiting for its time

    h.hold_stops()  # look at the lane while the developer's turn runs
    h.tmux.type_line(LANE, "one more thing")
    h.wait_for(h.is_in(LANE, S.RUNNING), "the developer's turn to start")
    assert h.lane(LANE).until is None

    # The clear delay passes while that turn is still running.
    h.current.clock = lambda: time.time() + 60
    h.settle(1.0)
    assert h.lane(LANE).state is S.RUNNING
    assert "/clear" not in h.typed_into(LANE)

    h.release_stops()
    h.wait_for(h.is_in(LANE, S.DONE), "the turn to end")
    assert h.history[LANE][-3:] == [S.DONE, S.RUNNING, S.DONE]
    assert h.lane(LANE).until > time.time() + 60  # the clear is a whole delay away again
    assert h.lane(LANE).runs == 1  # the same run, not a new one
    assert h.typed_into(LANE) == [f"/work {NOTE}", "one more thing"]
    assert [report.read_text() for report in list_reports(h.state_dir, LANE)] == [
        "and the follow-up\nLANES: DONE",
        "built it\nLANES: DONE",
    ]


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "user.name=Lanes Test", "-c", "user.email=lanes-test@example.invalid",
            "-c", "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def test_new_commits_wake_an_idle_lane(h, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")  # git behaves the same on any machine
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git(h.project, "init", "-q")
    git(h.project, "symbolic-ref", "HEAD", "refs/heads/main")
    git(h.project, "commit", "-q", "--allow-empty", "-m", "first")
    h.script(LANE, ["No work.\nLANES: NOTHING TO DO", "Woke for the new commit.\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE, "wake_on_commits": True}])  # a one second poll
    h.start()
    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the first run to find nothing")
    h.wait_for(lambda: "p" in h.state().heads, "the first poll to read the branch")
    h.settle(2.5)  # several polls with no new commit: nothing wakes the lane
    assert h.lane(LANE).runs == 1
    assert h.lane(LANE).state is S.NOTHING_TO_DO

    git(h.project, "commit", "-q", "--allow-empty", "-m", "second")

    h.wait_for(
        lambda: h.lane(LANE).runs == 2 and h.lane(LANE).state is S.NOTHING_TO_DO,
        "the commit to wake the lane",
    )
    assert h.lane(LANE).note == "Woke for the new commit."
    assert h.typed_into(LANE) == [f"/work {NOTE}", "/clear", f"/work {NOTE}"]
    assert S.STARTING in h.history[LANE][h.history[LANE].index(S.NOTHING_TO_DO) :]


def test_out_of_work_notice_reaches_the_manager_once(h):
    planner, implementer = "p-plan", "p-impl"
    h.script(planner, ["Nothing to plan.\nLANES: NOTHING TO DO"])
    h.script(implementer, ["Nothing to build.\nLANES: NOTHING TO DO"])
    h.write_config([{"id": planner}, {"id": implementer}])
    h.start()

    h.wait_for(lambda: any("out of work" in line for line in h.typed_into("manager")), "the notice")
    h.wait_for(lambda: h.state().manager.state is ManagerState.IDLE, "the manager to answer")
    h.settle(2.5)  # later steps, several poll intervals: it is not said again

    assert h.typed_into("manager") == [
        "(lanes) notify: p: out of work. p-plan: Nothing to plan.; p-impl: Nothing to build."
    ]
    assert h.state().pending_notifications == []
    assert h.state().idle_notified == {"p": True}
    assert h.lane(planner).state is S.NOTHING_TO_DO and h.lane(implementer).state is S.NOTHING_TO_DO


def test_a_late_session_start_still_starts_the_run(h):
    (h.scripts / f"{LANE}.start_delay").write_text("4")  # the session comes up four seconds late
    h.script(LANE, ["Ran late, fine.\nLANES: NOTHING TO DO"])
    h.write_config([{"id": LANE}], defaults={"start_timeout_seconds": "1"})
    h.start()

    h.wait_for(lambda: h.lane(LANE).start_overdue, "the start timeout to be reported")
    overdue = h.lane(LANE)
    assert overdue.state is S.STARTING
    assert overdue.note.startswith("session didn't start") and f"lanes attach {LANE}" in overdue.note
    h.wait_for(
        lambda: any("session didn't start" in line for line in h.typed_into("manager")),
        "the manager to be told",
    )
    assert h.lane(LANE).state is S.STARTING  # nothing was typed into a session that has not started
    assert h.typed_into(LANE) == []

    h.wait_for(h.is_in(LANE, S.NOTHING_TO_DO), "the late session to start and the run to end")

    assert h.typed_into(LANE) == [f"/work {NOTE}"]  # typed once, right after the late SessionStart
    assert h.lane(LANE).runs == 1
    assert h.lane(LANE).note == "Ran late, fine."  # the overdue note went with the STARTING spell
    assert h.lane(LANE).start_overdue is False
    h.settle(1.5)
    told = " ".join(h.typed_into("manager"))
    assert told.count("session didn't start") == 1  # one notice, however long it was late
    assert f"lanes attach {LANE}" in told
