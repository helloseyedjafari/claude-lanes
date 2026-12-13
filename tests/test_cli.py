"""The command line: argument handling and output, with the daemon stood in for."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lanes import asking, cli, daemon, inbox, outside, picker
from lanes.config import EXAMPLE_CONFIG
from lanes.outside import OpenSession
from lanes.reports import save_report
from lanes.state import (
    DaemonState,
    LaneRecord,
    LaneState,
    ManagerRecord,
    ManagerState,
    OutsideHold,
    OutsidePlan,
    SessionKind,
    StateStore,
    holds_from_json,
    holds_to_json,
)
from support import with_src_on_path, write_config


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.config = tmp_path / "config" / "config.toml"
        self.state_dir = tmp_path / "state"
        self.project = tmp_path / "proj"
        self.project.mkdir()
        (tmp_path / "mgr").mkdir()

    def write_config(self) -> None:
        write_config(
            self.config,
            project_path=self.project,
            manager_cwd=self.root / "mgr",
            lanes=[
                {"id": "p-plan", "name": "the planner"},
                {"id": "p-impl", "name": "the implementer"},
            ],
        )


@pytest.fixture
def env(tmp_path, monkeypatch):
    made = Env(tmp_path)
    monkeypatch.setenv("LANES_CONFIG", str(made.config))
    monkeypatch.setenv("LANES_STATE_DIR", str(made.state_dir))
    for name in ("LANES_LANE", "LANES_PROTOCOL", "LANES_DONE_PATTERN", "TMUX"):
        monkeypatch.delenv(name, raising=False)
    # `lanes start` looks for the developer's own sessions and asks tmux what is running. A test
    # never reads the real ones: it says what is open and alive through `open_sessions`.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(outside, "open_sessions", lambda *args, **kwargs: [])
    monkeypatch.setattr(outside, "lanes_pids", lambda *args, **kwargs: frozenset())
    monkeypatch.setattr(cli, "make_tmux", lambda: StubTmux(set()))
    return made


class Answers:
    """Stands in for a running daemon: records the commands sent, answers as told."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str | None, str | None]] = []
        self.reply: dict | None = {"ok": True, "message": "all good"}


@pytest.fixture
def running(env, monkeypatch):
    answers = Answers()
    monkeypatch.setattr(daemon, "lock_held", lambda state_dir: True)
    monkeypatch.setattr(daemon, "read_pid", lambda state_dir: 4242)

    def write_command(state_dir, command, target, text):
        answers.sent.append((command, target, text))
        return f"id{len(answers.sent)}"

    def wait_reply(state_dir, command_id, timeout=10.0):
        return None if answers.reply is None else {"id": command_id, **answers.reply}

    monkeypatch.setattr(inbox, "write_command", write_command)
    monkeypatch.setattr(inbox, "wait_reply", wait_reply)
    return answers


def run(*argv: str) -> int:
    return cli.main(list(argv))


# --- init and check-config ---------------------------------------------------------------


def test_init_writes_the_example_config_and_refuses_to_overwrite(env, capsys):
    assert run("init") == 0
    assert env.config.read_text() == EXAMPLE_CONFIG
    assert str(env.config) in capsys.readouterr().out

    env.config.write_text("# mine\n")
    assert run("init") == 1
    assert "already exists" in capsys.readouterr().err
    assert env.config.read_text() == "# mine\n"

    assert run("init", "--force") == 0
    assert env.config.read_text() == EXAMPLE_CONFIG


def test_check_config_reports_error_exit_1(env, capsys):
    env.config.parent.mkdir(parents=True)
    env.config.write_text("[defaults]\nbogus = 1\n")

    assert run("check-config") == 1

    assert "bogus" in capsys.readouterr().err


def test_check_config_with_no_file_says_how_to_make_one(env, capsys):
    assert run("check-config") == 1
    assert "lanes init" in capsys.readouterr().err


def test_check_config_lists_projects_and_lanes(env, capsys):
    env.write_config()

    assert run("check-config") == 0

    out = capsys.readouterr().out
    assert "p" in out and str(env.project) in out
    assert "p-plan" in out and "p-impl" in out and "the implementer" in out


def test_check_config_shows_the_manager_folder_it_was_given(env, capsys):
    env.write_config()

    assert run("check-config") == 0

    assert f"manager: session manager (in {env.root / 'mgr'})" in capsys.readouterr().out


def test_check_config_says_the_manager_uses_lanes_own_folder_when_no_cwd_is_set(
    env, capsys, monkeypatch
):
    import dataclasses

    env.write_config()
    real = cli.load_config

    def load(path):
        cfg = real(path)
        return dataclasses.replace(cfg, manager=dataclasses.replace(cfg.manager, cwd=None))

    monkeypatch.setattr(cli, "load_config", load)

    assert run("check-config") == 0

    out = capsys.readouterr().out
    assert f"manager: session manager (in lanes' own folder: {env.state_dir / 'manager'})" in out
    assert "None" not in out


# --- status ------------------------------------------------------------------------------


def test_status_json_shape_when_stopped(env, capsys):
    env.write_config()

    assert run("status", "--json") == 0

    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"daemon", "lanes", "manager"}
    assert data["daemon"] == "stopped"
    assert [lane["id"] for lane in data["lanes"]] == ["p-plan", "p-impl"]
    for lane in data["lanes"]:
        assert set(lane) == {
            "id", "name", "project", "state", "since", "note", "next_command",
            "context", "last_activity", "activity", "doing",
        }
        assert lane["state"] == "STOPPED"
        assert lane["since"] is None
        assert lane["project"] == "p"
        assert lane["context"] is None
        assert lane["last_activity"] is None
        assert lane["activity"] == "NOT_RUNNING"
        assert lane["doing"] == ""
    assert data["lanes"][1]["name"] == "the implementer"
    assert set(data["manager"]) == {
        "name", "state", "since", "note", "context", "last_activity", "activity", "doing",
    }
    assert data["manager"]["state"] == "STOPPED"
    assert data["manager"]["note"] == ""
    assert data["manager"]["context"] is None
    assert data["manager"]["last_activity"] is None
    assert data["manager"]["activity"] == "NOT_RUNNING"
    assert data["manager"]["doing"] == ""


def seed_state(env: Env, now: float) -> None:
    state = DaemonState.empty()
    state.lanes["p-plan"] = LaneRecord(
        "p-plan", LaneState.RUNNING, now - 125, note="asking: which colour?", next_command="/x"
    )
    state.lanes["p-impl"] = LaneRecord("p-impl", LaneState.NOTHING_TO_DO, now - 7300, note="no plan")
    state.manager = ManagerRecord(ManagerState.IDLE, now - 30)
    env.state_dir.mkdir(parents=True, exist_ok=True)
    StateStore(env.state_dir / "state.json").save(state)


def test_status_json_carries_the_state_and_whether_the_daemon_runs(env, running, capsys):
    env.write_config()
    now = time.time()
    seed_state(env, now)

    assert run("status", "--json") == 0

    data = json.loads(capsys.readouterr().out)
    assert data["daemon"] == "running"
    plan = data["lanes"][0]
    assert plan["state"] == "RUNNING"
    assert plan["note"] == "asking: which colour?"
    assert plan["next_command"] == "/x"
    assert plan["since"] == pytest.approx(now - 125, abs=1)
    assert data["manager"]["state"] == "IDLE"


def test_status_table_has_the_columns_the_manager_row_and_the_daemon_line(env, running, capsys):
    env.write_config()
    seed_state(env, time.time())

    assert run("status") == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "2 lanes: 1 running, 1 nothing to do · manager idle"
    assert lines[1].split() == ["LANE", "STATE", "FOR", "CONTEXT", "ACTIVITY", "NOTE"]
    plan = lines[2].split(None, 5)
    assert plan[:3] == ["p-plan", "RUNNING", "2m"]
    assert plan[3:] == ["-", "-", "asking: which colour?"]  # no context figure, no transcript
    assert lines[3].split()[:3] == ["p-impl", "NOTHING_TO_DO", "2h"]
    assert lines[4].split()[:2] == ["manager", "IDLE"]
    assert lines[-1] == "daemon: running (pid 4242)"


def test_status_table_when_the_daemon_is_stopped(env, capsys):
    env.write_config()

    assert run("status") == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0] == "2 lanes: 2 stopped · manager stopped"
    assert out[-1] == "daemon: stopped"
    assert "STOPPED" in out[2]


def write_transcript(env: Env, session_id: str, mtime: float, *, subagent: str | None = None):
    """A transcript of `session_id` last written at `mtime`, where Claude Code keeps it."""
    folder = env.root / "claude" / "projects" / "-proj"
    path = folder / (f"{session_id}/subagents/{subagent}.jsonl" if subagent else f"{session_id}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    os.utime(path, (mtime, mtime))


DEAD_PID = 2_000_000_000  # above any pid the system hands out


def write_session_record(env: Env, pid: int, session_id: str, status: str) -> None:
    sessions = env.root / "claude" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{pid}.json").write_text(
        json.dumps({"pid": pid, "sessionId": session_id, "status": status, "kind": "interactive"})
    )


def write_context(env: Env, lane_id: str, session_id: str, percent: float | None, at: float):
    path = env.state_dir / "context" / f"{lane_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "session_id": session_id,
                "used_percentage": percent,
                "context_window_size": 200000,
                "at": at,
            }
        )
    )


def seed_overview(env: Env, now: float) -> None:
    """p-plan RUNNING in session s1 (quiet for 20 minutes, 34% full, working), p-impl RUNNING in
    s2 (its context figure belongs to an earlier session), the manager IDLE in session m1."""
    state = DaemonState.empty()
    state.lanes["p-plan"] = LaneRecord(
        "p-plan", LaneState.RUNNING, now - 3600, note="building", session_id="s1"
    )
    state.lanes["p-impl"] = LaneRecord(
        "p-impl", LaneState.RUNNING, now - 400, note="testing", session_id="s2"
    )
    state.manager = ManagerRecord(ManagerState.IDLE, now - 30, last_launch=now - 7200)
    env.state_dir.mkdir(parents=True, exist_ok=True)
    StateStore(env.state_dir / daemon.STATE_FILE).save(state)

    write_transcript(env, "s1", now - 1200)
    write_context(env, "p-plan", "s1", 33.6, now - 5)
    write_session_record(env, os.getpid(), "s1", "busy")  # a live process: the session is open

    write_transcript(env, "s2", now - 3000)
    write_transcript(env, "s2", now - 120, subagent="agent-a")  # a subagent is still working
    write_context(env, "p-impl", "earlier-session", 90.0, now - 3000)

    write_transcript(env, "m1", now - 60)
    write_context(env, "manager", "m1", 12.2, now - 90)
    write_session_record(env, os.getppid(), "m1", "idle")  # the parent process is alive too


def test_status_json_has_overview_fields(env, capsys):
    env.write_config()
    now = time.time()
    seed_overview(env, now)

    assert run("status", "--json") == 0

    data = json.loads(capsys.readouterr().out)
    plan, impl = data["lanes"]
    assert plan["context"] == 34
    assert plan["activity"] == "QUIET"
    assert plan["last_activity"] == pytest.approx(now - 1200, abs=2)
    assert plan["doing"] == "working"
    # The lane keeps what it had: the shape Task C reads is only added to.
    assert (plan["id"], plan["name"], plan["project"], plan["state"]) == (
        "p-plan", "the planner", "p", "RUNNING"
    )
    assert plan["note"] == "building"
    assert plan["next_command"] is None
    # A context figure written by an earlier session is never shown for this one, and a subagent
    # that keeps writing keeps the lane active although its own transcript is old.
    assert impl["context"] is None
    assert impl["activity"] == "ACTIVE"
    assert impl["last_activity"] == pytest.approx(now - 120, abs=2)
    assert impl["doing"] == ""  # no session record: Claude Code removes it when a session exits
    manager = data["manager"]
    assert manager["context"] == 12
    assert manager["activity"] == "NOT_RUNNING"
    assert manager["last_activity"] == pytest.approx(now - 60, abs=2)
    assert manager["doing"] == "idle"
    assert manager["name"] == "session manager"
    assert manager["state"] == "IDLE"


def test_status_json_ignores_a_manager_figure_from_before_its_launch(env, capsys):
    env.write_config()
    now = time.time()
    seed_overview(env, now)
    write_context(env, "manager", "m0", 80.0, now - 9000)  # written before the launch 2h ago

    assert run("status", "--json") == 0

    manager = json.loads(capsys.readouterr().out)["manager"]
    assert manager["context"] is None
    assert manager["last_activity"] is None
    assert manager["doing"] == ""


def test_status_json_reads_the_claude_folder_it_is_told(env, capsys, monkeypatch):
    env.write_config()
    now = time.time()
    seed_overview(env, now)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env.root / "elsewhere"))

    assert run("status", "--json") == 0

    plan = json.loads(capsys.readouterr().out)["lanes"][0]
    assert plan["last_activity"] is None
    assert plan["activity"] == "UNREAD"  # running, but its transcript cannot be found
    assert plan["doing"] == ""


def save_one_lane(
    env: Env, lane_state: LaneState, now: float, *, note: str = "", session_id: str = "s1"
) -> None:
    """p-plan alone in `lane_state`, with a session id, a transcript and a context figure for
    that session (so only whether the session is open decides what `lanes status` shows)."""
    state = DaemonState.empty()
    state.lanes["p-plan"] = LaneRecord(
        "p-plan", lane_state, now - 600, note=note, session_id=session_id
    )
    state.manager = ManagerRecord(ManagerState.IDLE, now - 30, last_launch=now - 7200)
    env.state_dir.mkdir(parents=True, exist_ok=True)
    StateStore(env.state_dir / daemon.STATE_FILE).save(state)
    write_transcript(env, session_id, now - 60)
    write_context(env, "p-plan", session_id, 33.6, now - 5)


def plan_entry(capsys) -> dict:
    return json.loads(capsys.readouterr().out)["lanes"][0]


def test_status_json_shows_no_context_for_a_stopped_lane(env, capsys):
    env.write_config()
    now = time.time()
    save_one_lane(env, LaneState.STOPPED, now)  # the session id and figure are its old session's

    assert run("status", "--json") == 0

    plan = plan_entry(capsys)
    assert plan["context"] is None
    assert plan["doing"] == ""
    # Only the figure and what it is doing are tied to an open session.
    assert plan["last_activity"] == pytest.approx(now - 60, abs=2)
    assert plan["activity"] == "NOT_RUNNING"


def test_status_json_shows_no_context_or_doing_for_a_crashed_lanes_leftover_record(env, capsys):
    env.write_config()
    now = time.time()
    save_one_lane(env, LaneState.CRASHED, now)
    write_session_record(env, DEAD_PID, "s1", "busy")  # Claude Code never got to remove it

    assert run("status", "--json") == 0

    plan = plan_entry(capsys)
    assert plan["context"] is None
    assert plan["doing"] == ""


@pytest.mark.parametrize("lane_state", [LaneState.STOPPED, LaneState.OUTSIDE])
def test_status_json_a_lane_without_its_own_session_shows_nothing_of_one_with_its_old_id(
    env, capsys, lane_state
):
    env.write_config()
    now = time.time()
    save_one_lane(env, lane_state, now)
    write_session_record(env, os.getpid(), "s1", "busy")  # the developer reopened the conversation

    assert run("status", "--json") == 0

    plan = plan_entry(capsys)
    assert plan["context"] is None
    assert plan["doing"] == ""


def test_status_json_shows_the_figure_of_a_running_lane_with_a_live_record(env, capsys):
    env.write_config()
    now = time.time()
    save_one_lane(env, LaneState.RUNNING, now)
    write_session_record(env, os.getpid(), "s1", "busy")

    assert run("status", "--json") == 0

    plan = plan_entry(capsys)
    assert plan["context"] == 34
    assert plan["doing"] == "working"


@pytest.mark.parametrize(
    "record",
    [
        {"sessionId": "s1", "status": "busy"},  # no pid
        {"sessionId": "s1", "status": "busy", "pid": str(os.getpid())},  # a pid that is text
        {"sessionId": "s1", "status": "busy", "pid": True},  # a pid that is not a number
    ],
    ids=["no pid", "text pid", "bool pid"],
)
def test_status_json_a_record_without_a_usable_pid_is_not_an_open_session(env, capsys, record):
    env.write_config()
    now = time.time()
    save_one_lane(env, LaneState.RUNNING, now)
    sessions = env.root / "claude" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "x.json").write_text(json.dumps(record))

    assert run("status", "--json") == 0

    plan = plan_entry(capsys)
    assert plan["context"] is None
    assert plan["doing"] == ""


def test_status_json_shows_no_context_for_a_manager_whose_session_is_gone(env, capsys):
    env.write_config()
    now = time.time()
    seed_overview(env, now)
    # The manager's live record is swapped for a leftover one of a process that has gone.
    (env.root / "claude" / "sessions" / f"{os.getppid()}.json").unlink()
    write_session_record(env, DEAD_PID, "m1", "idle")

    assert run("status", "--json") == 0

    manager = json.loads(capsys.readouterr().out)["manager"]
    assert manager["context"] is None
    assert manager["doing"] == ""
    assert manager["last_activity"] == pytest.approx(now - 60, abs=2)

    # With no record at all (Claude Code removed it on exit) it is the same.
    (env.root / "claude" / "sessions" / f"{DEAD_PID}.json").unlink()
    assert run("status", "--json") == 0
    manager = json.loads(capsys.readouterr().out)["manager"]
    assert manager["context"] is None
    assert manager["doing"] == ""


@pytest.mark.parametrize(
    ("lane_state", "note", "status", "shown"),
    [
        # Answered: the session is open and is not waiting, so the note is stale.
        (LaneState.RUNNING, "asking: Claude needs your permission", "busy", ""),
        (LaneState.RUNNING, "asking: Claude needs your permission", "shell", ""),
        (LaneState.RUNNING, "asking: Claude needs your permission", "idle", ""),
        (LaneState.STOPPING, "asking: Claude needs your permission", "busy", ""),
        # Still asking.
        (LaneState.RUNNING, "asking: Claude needs your permission", "waiting",
         "asking: Claude needs your permission"),
        # Not asking-notes, or not what the Notification handler wrote.
        (LaneState.RUNNING, "building the app", "busy", "building the app"),
        (LaneState.RUNNING, "Asking: x", "busy", "Asking: x"),
        (LaneState.WAITING_ON_YOU, "asking: which colour?", "idle", "asking: which colour?"),
    ],
)
def test_status_json_a_stale_asking_note_is_dropped_only_for_an_open_session_not_waiting(
    env, capsys, lane_state, note, status, shown
):
    env.write_config()
    save_one_lane(env, lane_state, time.time(), note=note)
    write_session_record(env, os.getpid(), "s1", status)

    assert run("status", "--json") == 0

    assert plan_entry(capsys)["note"] == shown


@pytest.mark.parametrize("record_pid", [None, DEAD_PID], ids=["no record", "dead process"])
def test_status_json_keeps_an_asking_note_when_the_session_is_not_open(env, capsys, record_pid):
    env.write_config()
    save_one_lane(env, LaneState.RUNNING, time.time(), note="asking: which colour?")
    if record_pid is not None:
        write_session_record(env, record_pid, "s1", "busy")

    assert run("status", "--json") == 0

    assert plan_entry(capsys)["note"] == "asking: which colour?"


def test_status_table_does_not_show_a_stale_asking_note(env, capsys):
    env.write_config()
    save_one_lane(env, LaneState.RUNNING, time.time(), note="asking: Claude needs your permission")
    write_session_record(env, os.getpid(), "s1", "busy")

    assert run("status") == 0

    assert "asking" not in capsys.readouterr().out


def test_status_lists_the_project_folders_once_however_many_lanes(env, capsys, monkeypatch):
    from lanes import overview

    env.write_config()
    seed_overview(env, time.time())
    listed = []
    real = overview.project_folders
    monkeypatch.setattr(
        overview, "project_folders", lambda projects_dir: listed.append(projects_dir) or real(projects_dir)
    )

    assert run("status", "--json") == 0

    assert len(listed) == 1  # two lanes and the manager, one listing of `projects/`
    data = json.loads(capsys.readouterr().out)
    assert data["lanes"][0]["last_activity"] is not None  # and every one still found its transcript
    assert data["lanes"][1]["last_activity"] is not None
    assert data["manager"]["last_activity"] is not None


def test_status_table_has_summary_and_columns(env, capsys):
    env.write_config()
    seed_overview(env, time.time())

    assert run("status") == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "2 lanes: 2 running · manager idle"
    assert lines[1].split() == ["LANE", "STATE", "FOR", "CONTEXT", "ACTIVITY", "NOTE"]
    plan, impl, manager = lines[2:5]
    assert plan.split()[:3] == ["p-plan", "RUNNING", "1h"]
    assert "34%" in plan
    assert "⚠ quiet 20m" in plan
    assert plan.rstrip().endswith("building")
    assert impl.split()[:3] == ["p-impl", "RUNNING", "6m"]
    assert "2m ago" in impl
    assert impl.rstrip().endswith("testing")
    assert manager.split()[:2] == ["manager", "IDLE"]
    assert "12%" in manager
    assert lines[-1] == "daemon: stopped"
    # The columns line up: each header starts where its cells start.
    for line in (plan, impl, manager):
        assert line.index(line.split()[1]) == lines[1].index("STATE")
    assert plan.index("34%") == lines[1].index("CONTEXT")
    assert impl.index("2m ago") == lines[1].index("ACTIVITY")


def test_status_table_summary_counts_states_in_table_order(env, capsys):
    env.write_config()
    now = time.time()
    state = DaemonState.empty()
    state.lanes["p-plan"] = LaneRecord("p-plan", LaneState.WAITING_ON_YOU, now - 10)
    state.lanes["p-impl"] = LaneRecord("p-impl", LaneState.WAITING_ON_YOU, now - 10)
    state.manager = ManagerRecord(ManagerState.BUSY, now - 10)
    env.state_dir.mkdir(parents=True, exist_ok=True)
    StateStore(env.state_dir / daemon.STATE_FILE).save(state)

    assert run("status") == 0

    assert capsys.readouterr().out.splitlines()[0] == "2 lanes: 2 waiting on you · manager busy"


def test_status_table_summary_with_one_lane_and_none(env, capsys):
    state = DaemonState.empty()
    state.lanes["solo"] = LaneRecord("solo", LaneState.PAUSED, time.time() - 10)
    env.state_dir.mkdir(parents=True, exist_ok=True)
    StateStore(env.state_dir / daemon.STATE_FILE).save(state)  # no config: the state's lanes

    assert run("status") == 0
    assert capsys.readouterr().out.splitlines()[0] == "1 lane: 1 paused · manager stopped"


def test_statusline_fast_path_never_fails(env, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("this is {not json"))
    monkeypatch.setenv("LANES_LANE", "p-plan")

    assert run("statusline") == 0

    assert capsys.readouterr().out == ""
    assert not (env.state_dir / "context").exists()


def test_statusline_fast_path_writes_the_figure_and_prints_the_line(env, monkeypatch, capsys):
    payload = {"session_id": "s1", "context_window": {"used_percentage": 41.2}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setenv("LANES_LANE", "p-plan")

    assert run("statusline") == 0

    assert capsys.readouterr().out == "lanes · p-plan · context 41%\n"
    written = json.loads((env.state_dir / "context" / "p-plan.json").read_text())
    assert written["session_id"] == "s1"


def test_statusline_fast_path_survives_a_failure_it_did_not_expect(env, monkeypatch, capsys):
    from lanes import statusline

    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(statusline, "run_statusline", explode)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))

    assert run("statusline") == 0
    assert capsys.readouterr().out == ""


def test_status_without_a_config_still_reads_the_state(env, capsys):
    seed_state(env, time.time())

    assert run("status", "--json") == 0

    captured = capsys.readouterr()
    # state.json is written with sorted keys, so with no config the lanes come back sorted.
    assert [lane["id"] for lane in json.loads(captured.out)["lanes"]] == ["p-impl", "p-plan"]
    assert "config" in captured.err


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (59, "59s"), (60, "1m"), (3599, "59m"), (3600, "1h"), (86399, "23h"), (86400, "1d")],
)
def test_humanise(seconds, text):
    assert cli.humanise(seconds) == text


# --- commands that need the daemon -------------------------------------------------------

NEEDS_DAEMON = [
    ["stop"],
    ["stop", "--now"],
    ["pause", "p"],
    ["resume", "p"],
    ["poke", "p-impl"],
    ["next", "p-impl", "do", "it"],
    ["drop", "p-impl", "--yes"],
    ["restart", "p-impl"],
    ["reload"],
]


@pytest.mark.parametrize("argv", NEEDS_DAEMON, ids=lambda argv: " ".join(argv))
def test_commands_fail_cleanly_without_daemon(env, capsys, argv):
    env.write_config()

    assert run(*argv) == 1

    captured = capsys.readouterr()
    assert "lanes daemon isn't running (lanes start)" in captured.err
    assert captured.out == ""
    assert list((env.state_dir / "inbox").glob("*")) == []  # nothing was queued for nobody


def test_drop_requires_yes(env, running, capsys):
    assert run("drop", "p-impl") == 1

    captured = capsys.readouterr()
    assert "--yes" in captured.out
    assert "DROPPED" in captured.out
    assert running.sent == []


def test_drop_requires_yes_even_when_the_daemon_is_down(env, capsys):
    assert run("drop", "p-impl") == 1
    assert "--yes" in capsys.readouterr().out


def test_drop_with_yes_sends_the_command(env, running, capsys):
    assert run("drop", "p-impl", "--yes") == 0
    assert running.sent == [("drop", "p-impl", None)]
    assert "all good" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "sent"),
    [
        (["pause", "p"], ("pause", "p", None)),
        (["resume", "p-impl"], ("resume", "p-impl", None)),
        (["poke", "p-impl"], ("poke", "p-impl", None)),
        (["restart", "p-impl"], ("restart", "p-impl", None)),
        (["reload"], ("reload", None, None)),
        (["stop"], ("stop", None, None)),
        (["stop", "--now"], ("stop_now", None, None)),
        (["next", "p-impl", "/implement", "docs/x.md", "now"], ("next", "p-impl", "/implement docs/x.md now")),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else "",
)
def test_each_command_sends_its_command_and_prints_the_reply(env, running, capsys, argv, sent):
    assert run(*argv) == 0

    assert running.sent == [sent]
    assert capsys.readouterr().out.strip() == "all good"


def test_a_reply_that_is_not_ok_is_printed_and_exits_1(env, running, capsys):
    running.reply = {"ok": False, "message": "no lane or project named nope"}

    assert run("pause", "nope") == 1

    assert "no lane or project named nope" in capsys.readouterr().err


def test_no_reply_says_where_to_look_and_exits_1(env, running, capsys):
    running.reply = None

    assert run("poke", "p-impl") == 1

    assert f"no reply from the lanes daemon (see {env.state_dir}/daemon.log)" in capsys.readouterr().err


def test_start_with_a_broken_config_does_not_start_a_daemon(env, monkeypatch, capsys):
    env.config.parent.mkdir(parents=True)
    env.config.write_text("not [ toml")

    def no_spawn(*args, **kwargs):
        raise AssertionError("a daemon must not be started on a broken config")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)

    assert run("start") == 1
    assert "not valid TOML" in capsys.readouterr().err


def test_start_when_a_daemon_is_running_sends_start_and_prints_the_status(env, running, capsys):
    env.write_config()

    assert run("start") == 0

    assert running.sent == [("start", None, None)]
    out = capsys.readouterr().out
    assert "all good" in out
    assert "daemon: running (pid 4242)" in out


# --- start: the developer's own open sessions -------------------------------------------

STARTED = "Sat Dec 5 09:23:37 2026"


class OpenOnes:
    """What `lanes start` finds when it looks for the developer's own sessions."""

    def __init__(self, project: Path) -> None:
        self.project = project
        self.found: list[OpenSession] = []
        self.lookups: list[tuple[Path, frozenset[int]]] = []
        self.sockets: list[str] = []
        self.empty: set[str] = set()  # ids of conversations that hold no prompt

    def add(
        self,
        pid: int,
        name: str,
        status: str = "idle",
        cwd: Path | None = None,
        kind: SessionKind = SessionKind.INTERACTIVE,
        job_id: str = "",
        empty: bool = False,
    ) -> OpenSession:
        """A session that is open. `empty` is one whose conversation holds no prompt (a /clear
        and nothing typed after it)."""
        found = OpenSession(
            pid=pid,
            proc_start=STARTED,
            session_id=f"sid-{pid}",
            cwd=self.project if cwd is None else cwd,
            name=name,
            status=status,
            kind=kind,
            job_id=job_id,
        )
        self.found.append(found)
        if empty:
            self.empty.add(found.session_id)
        return found


@pytest.fixture
def open_ones(env, monkeypatch):
    seen = OpenOnes(env.project)

    def open_sessions(sessions_dir, excluded_pids=frozenset(), *args, **kwargs):
        seen.lookups.append((sessions_dir, excluded_pids))
        return [found for found in seen.found if found.pid not in excluded_pids]

    def lanes_pids(socket, *args, **kwargs):
        seen.sockets.append(socket)
        return frozenset({4001, 4002})

    monkeypatch.setattr(outside, "open_sessions", open_sessions)
    monkeypatch.setattr(outside, "lanes_pids", lanes_pids)
    monkeypatch.setattr(
        outside, "has_prompt", lambda session_id, sessions_dir: session_id not in seen.empty
    )
    return seen


@pytest.fixture
def no_questions(monkeypatch):
    """A start that must not ask anything, whichever way."""

    def refuse(*args, **kwargs):
        raise AssertionError("lanes must not ask here")

    monkeypatch.setattr(asking, "ask_tty", refuse)
    monkeypatch.setattr(asking, "ask_dialog", refuse)


class Typing:
    """A stdin that is (or is not) a terminal. `input` reads its `answers` one line at a time: an
    exception class is raised instead, and when they run out it is the end of input."""

    def __init__(self, tty: bool, answers: list | None = None) -> None:
        self.tty = tty
        self.answers = [] if answers is None else answers

    def isatty(self) -> bool:
        return self.tty

    def readline(self) -> str:
        if not self.answers:
            return ""
        answer = self.answers.pop(0)
        if isinstance(answer, type) and issubclass(answer, BaseException):
            raise answer()
        return answer + "\n"


@pytest.fixture
def terminal(monkeypatch):
    """`lanes start` run on a terminal: `typing(*answers)` is what the developer types. What they
    are asked comes out on stdout."""

    def typing(*answers) -> None:
        monkeypatch.setattr(sys, "stdin", Typing(tty=True, answers=list(answers)))

    return typing


@pytest.fixture
def starting(env, monkeypatch):
    """Nothing runs, so `lanes start` starts a daemon: `.spawned` has the command lines of the
    daemons it started, and the daemon is "up" from then on."""

    class Starting:
        spawned: list[list[str]] = []

    seen = Starting()
    seen.spawned = []

    class FakePopen:
        def __init__(self, argv, **kwargs):
            seen.spawned.append(list(argv))

        def poll(self):
            return None

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(cli, "lanes_command", lambda: ["lanes"])
    monkeypatch.setattr(daemon, "lock_held", lambda state_dir: bool(seen.spawned))
    monkeypatch.setattr(daemon, "read_pid", lambda state_dir: 4242)
    monkeypatch.setattr(inbox, "write_command", lambda *args: "id1")
    monkeypatch.setattr(
        inbox, "wait_reply", lambda state_dir, command_id, timeout=10.0: {"id": command_id, "ok": True}
    )
    return seen


def save_lane_states(env: Env, states: dict[str, LaneState]) -> None:
    state = DaemonState.empty()
    state.lanes = {lane_id: LaneRecord(lane_id, lane, 1.0) for lane_id, lane in states.items()}
    StateStore(env.state_dir / daemon.STATE_FILE).save(state)


def save_outside_lane(env: Env, lane_id: str, session: OpenSession, **others: LaneState) -> None:
    """state.json as a daemon left it: `lane_id` OUTSIDE, held for `session`, the others as given."""
    state = DaemonState.empty()
    state.lanes = {
        other: LaneRecord(other, lane_state, 1.0) for other, lane_state in others.items()
    }
    state.lanes[lane_id] = LaneRecord(
        lane_id, LaneState.OUTSIDE, 1.0, hold=hold_of(session, OutsidePlan.WAIT)
    )
    StateStore(env.state_dir / daemon.STATE_FILE).save(state)


def hold_of(session: OpenSession, plan: OutsidePlan) -> OutsideHold:
    return OutsideHold(
        plan=plan,
        pid=session.pid,
        proc_start=session.proc_start,
        session_id=session.session_id,
        name=session.name,
        kind=session.kind,
        job_id=session.job_id,
    )


def test_start_passes_holds_to_a_new_daemon(env, starting, open_ones, no_questions, capsys):
    env.write_config()
    planner = open_ones.add(501, "the planner", status="busy")

    assert run("start", "--outside", "take-over") == 0

    assert starting.spawned == [
        ["lanes", "daemon", "--holds", holds_to_json({"p-plan": hold_of(planner, OutsidePlan.TAKE_OVER)})]
    ]
    out = capsys.readouterr().out.splitlines()
    assert out[0] == 'the planner: taking over your session "the planner" as soon as its turn ends'
    assert "daemon: running (pid 4242)" in out[-1]


def test_start_looks_where_claude_keeps_its_sessions_and_leaves_lanes_own_out(
    env, starting, open_ones, no_questions, monkeypatch, tmp_path
):
    env.write_config()
    monkeypatch.setenv("LANES_TMUX_SOCKET", "test-socket")
    open_ones.add(501, "the planner")

    assert run("start", "--outside", "wait") == 0

    assert open_ones.lookups == [(tmp_path / "claude" / "sessions", frozenset({4001, 4002}))]
    assert open_ones.sockets == ["test-socket"]


def test_start_uses_the_default_tmux_socket_when_none_is_set(env, starting, open_ones, monkeypatch):
    env.write_config()
    monkeypatch.delenv(cli.SOCKET_ENV, raising=False)
    open_ones.add(501, "the planner")

    run("start", "--outside", "wait")

    assert open_ones.sockets == ["lanes"]


def test_start_with_no_open_sessions_says_nothing_extra_and_passes_no_holds(
    env, starting, open_ones, no_questions, capsys
):
    env.write_config()

    assert run("start") == 0

    assert starting.spawned == [["lanes", "daemon"]]
    assert "your session" not in capsys.readouterr().out


def test_start_outside_flag_answers_all(env, starting, open_ones, no_questions, capsys):
    env.write_config()
    planner = open_ones.add(501, "the planner")
    builder = open_ones.add(502, "the implementer")

    assert run("start", "--outside", "wait") == 0

    holds = holds_from_json(starting.spawned[0][-1])
    assert holds == {
        "p-plan": hold_of(planner, OutsidePlan.WAIT),
        "p-impl": hold_of(builder, OutsidePlan.WAIT),
    }
    out = capsys.readouterr().out
    assert 'the planner: waiting for you to close "the planner"' in out
    assert 'the implementer: waiting for you to close "the implementer"' in out


def test_start_outside_alongside_starts_plain_and_says_so(
    env, starting, open_ones, no_questions, capsys
):
    env.write_config()
    open_ones.add(501, "the planner")

    assert run("start", "--outside", "alongside") == 0

    assert starting.spawned == [["lanes", "daemon"]]
    assert 'the planner: starting alongside your session "the planner"' in capsys.readouterr().out


def test_start_warns_about_a_session_it_cannot_pair_and_leaves_it_alone(
    env, starting, open_ones, no_questions, capsys
):
    env.write_config()
    open_ones.add(501, "the planner")
    open_ones.add(502, "scratch")
    open_ones.add(503, "notes")  # two left over for one lane: lanes cannot tell which is its
    open_ones.add(504, "elsewhere", cwd=env.root)  # not in a project: not mentioned

    assert run("start", "--outside", "take-over") == 0

    assert sorted(holds_from_json(starting.spawned[0][-1])) == ["p-plan"]
    out = capsys.readouterr().out
    assert 'also open in proj: "scratch"; lanes leaves it alone' in out
    assert 'also open in proj: "notes"; lanes leaves it alone' in out
    assert "elsewhere" not in out


def test_start_ignores_sessions_without_a_prompt(env, starting, open_ones, no_questions, capsys):
    # The iTerm session was /clear'd and its work went on in a background session: the empty one
    # has nothing to take over or wait for, and must not stand between the lane and the session
    # that has the work. It is not mentioned either.
    write_config(
        env.config,
        project_path=env.project,
        manager_cwd=env.root / "mgr",
        lanes=[{"id": "p-impl", "name": "the implementer"}],
    )
    open_ones.add(501, "scratch", empty=True)
    background = open_ones.add(
        502, "clear-conversation", kind=SessionKind.BACKGROUND, job_id="90d1e6e9", status="shell"
    )

    assert run("start", "--outside", "take-over") == 0

    holds = holds_from_json(starting.spawned[0][-1])
    assert holds == {"p-impl": hold_of(background, OutsidePlan.TAKE_OVER)}
    assert (holds["p-impl"].kind, holds["p-impl"].job_id) == (SessionKind.BACKGROUND, "90d1e6e9")
    out = capsys.readouterr().out
    assert 'the implementer: taking over your session "clear-conversation"' in out
    assert "scratch" not in out


def test_start_with_only_empty_sessions_asks_nothing_and_holds_nothing(
    env, starting, open_ones, no_questions, capsys
):
    env.write_config()
    open_ones.add(501, "the planner", empty=True)
    open_ones.add(502, "scratch", empty=True)

    assert run("start") == 0

    assert starting.spawned == [["lanes", "daemon"]]
    out = capsys.readouterr().out
    assert "your session" not in out
    assert "also open" not in out


def test_start_without_tty_waits(env, starting, open_ones, no_questions, monkeypatch, capsys):
    env.write_config()
    monkeypatch.setattr(sys, "stdin", Typing(tty=False))
    planner = open_ones.add(501, "the planner")

    assert run("start") == 0

    assert holds_from_json(starting.spawned[0][-1]) == {"p-plan": hold_of(planner, OutsidePlan.WAIT)}
    assert 'the planner: waiting for you to close "the planner"' in capsys.readouterr().out


def test_start_on_a_terminal_asks_each_lane(env, starting, open_ones, terminal, capsys):
    env.write_config()
    planner = open_ones.add(501, "the planner", status="shell")
    open_ones.add(502, "the implementer")
    terminal("", "n")

    assert run("start") == 0

    assert holds_from_json(starting.spawned[0][-1]) == {"p-plan": hold_of(planner, OutsidePlan.TAKE_OVER)}
    out = capsys.readouterr().out
    prompt = "Take it over [t], start new alongside [n], or wait for me [w]? [T/n/w] "
    assert out.count(prompt) == 2
    assert (
        'Your session "the planner" is open in proj (running a background command). '
        'What should the lane "the planner" do?\n' + prompt
    ) in out
    assert 'the planner: taking over your session "the planner" as soon as its turn ends' in out
    assert 'the implementer: starting alongside your session "the implementer"' in out


def test_start_on_a_terminal_that_ends_waits(env, starting, open_ones, terminal, capsys):
    env.write_config()
    planner = open_ones.add(501, "the planner")
    terminal()  # nothing is typed: the end of input

    assert run("start") == 0

    assert holds_from_json(starting.spawned[0][-1]) == {"p-plan": hold_of(planner, OutsidePlan.WAIT)}


def test_start_with_dialog_asks_in_a_dialog_even_on_a_terminal(
    env, starting, open_ones, terminal, monkeypatch, capsys
):
    env.write_config()
    planner = open_ones.add(501, "the planner")
    terminal("n")
    asked = []

    def dialog(pairs, cfg):
        asked.append(dict(pairs))
        return {lane_id: asking.Choice.TAKE_OVER for lane_id in pairs}

    monkeypatch.setattr(asking, "ask_dialog", dialog)

    assert run("start", "--dialog") == 0

    assert asked == [{"p-plan": planner}]
    assert "Take it over [t]" not in capsys.readouterr().out
    assert holds_from_json(starting.spawned[0][-1]) == {"p-plan": hold_of(planner, OutsidePlan.TAKE_OVER)}


def test_start_outside_flag_wins_over_dialog(env, starting, open_ones, no_questions):
    env.write_config()
    planner = open_ones.add(501, "the planner")

    assert run("start", "--dialog", "--outside", "wait") == 0

    assert holds_from_json(starting.spawned[0][-1]) == {"p-plan": hold_of(planner, OutsidePlan.WAIT)}


def test_start_cancelled_at_the_question_starts_nothing(env, starting, open_ones, terminal, capsys):
    env.write_config()
    open_ones.add(501, "the planner")
    terminal(KeyboardInterrupt)

    assert run("start") == 130

    assert starting.spawned == []
    assert "cancelled" in capsys.readouterr().err


def test_start_sends_holds_to_running_daemon(env, running, open_ones, no_questions, capsys):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED, "p-impl": LaneState.RUNNING})
    planner = open_ones.add(501, "the planner")

    assert run("start", "--outside", "take-over") == 0

    [(command, target, text)] = running.sent
    assert (command, target) == ("start", None)
    assert holds_from_json(text) == {"p-plan": hold_of(planner, OutsidePlan.TAKE_OVER)}
    assert text == holds_to_json({"p-plan": hold_of(planner, OutsidePlan.TAKE_OVER)})
    out = capsys.readouterr().out
    assert 'the planner: taking over your session "the planner" as soon as its turn ends' in out
    assert "all good" in out


def test_start_sends_no_text_to_a_running_daemon_when_nothing_is_held(
    env, running, open_ones, no_questions
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED})
    open_ones.add(501, "the planner")

    assert run("start", "--outside", "alongside") == 0

    assert running.sent == [("start", None, None)]


def test_start_with_a_running_daemon_does_not_look_when_no_lane_is_stopped(
    env, running, open_ones, no_questions, capsys
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.RUNNING, "p-impl": LaneState.PAUSED})
    open_ones.add(501, "the planner")

    assert run("start") == 0

    assert open_ones.lookups == []
    assert running.sent == [("start", None, None)]
    assert "your session" not in capsys.readouterr().out


NEEDS_A_CONFIG = (
    "lanes start needs a config it can read to look for your open Claude sessions first; "
    "fix it (lanes check-config), then start again"
)


def test_start_with_a_running_daemon_and_a_broken_config_starts_nothing(env, running, capsys):
    # Without the config there is no way to look for the open sessions, and a stopped lane started
    # unasked would sit next to one. The daemon has its own copy of the config, but that is no
    # reason to start blind.
    env.config.parent.mkdir(parents=True)
    env.config.write_text("not [ toml")

    assert run("start") == 1

    assert running.sent == []
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("error: ") and "not valid TOML" in lines[0]
    assert lines[1] == NEEDS_A_CONFIG


def test_start_with_a_running_daemon_and_no_config_starts_nothing(env, running, capsys):
    assert not env.config.exists()

    assert run("start") == 1

    assert running.sent == []
    err = capsys.readouterr().err
    assert err.startswith("error: ") and err.splitlines()[-1] == NEEDS_A_CONFIG


def test_start_without_a_daemon_and_with_a_broken_config_says_only_the_config_error(
    env, monkeypatch, capsys
):
    env.config.parent.mkdir(parents=True)
    env.config.write_text("not [ toml")
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **k: pytest.fail("a daemon must not be started")
    )

    assert run("start") == 1

    err = capsys.readouterr().err
    assert "not valid TOML" in err and NEEDS_A_CONFIG not in err


@pytest.mark.parametrize("name", ["the implementer", "scratch"])  # named for the other lane, or no lane
def test_start_does_not_offer_a_session_another_lane_already_holds(
    env, starting, open_ones, no_questions, capsys, name
):
    env.write_config()
    held = open_ones.add(100, name)
    save_outside_lane(env, "p-plan", held)  # p-impl has no record: a new daemon launches it

    assert run("start", "--outside", "take-over") == 0

    assert starting.spawned == [["lanes", "daemon"]]  # nothing held, so no --holds
    assert open_ones.lookups[0][1] == frozenset({4001, 4002, held.pid})  # lanes' own, and the held
    out = capsys.readouterr().out
    assert "taking over" not in out and "alongside" not in out and "leaves it alone" not in out


def test_start_with_a_running_daemon_does_not_offer_a_session_another_lane_already_holds(
    env, running, open_ones, no_questions, capsys
):
    env.write_config()
    held = open_ones.add(100, "the implementer")
    save_outside_lane(env, "p-plan", held, **{"p-impl": LaneState.STOPPED})

    assert run("start", "--outside", "take-over") == 0

    assert running.sent == [("start", None, None)]
    assert open_ones.lookups[0][1] == frozenset({4001, 4002, 100})


def test_start_still_offers_a_session_nobody_holds_next_to_one_that_is_held(
    env, starting, open_ones, no_questions
):
    env.write_config()
    held = open_ones.add(100, "the planner")
    free = open_ones.add(101, "the implementer")
    save_outside_lane(env, "p-plan", held)

    assert run("start", "--outside", "take-over") == 0

    assert holds_from_json(starting.spawned[0][-1]) == {"p-impl": hold_of(free, OutsidePlan.TAKE_OVER)}


def test_start_with_nothing_held_excludes_only_lanes_own_sessions(
    env, starting, open_ones, no_questions
):
    env.write_config()
    open_ones.add(100, "the planner")
    save_lane_states(env, {"p-plan": LaneState.STOPPED, "p-impl": LaneState.STOPPED})

    assert run("start", "--outside", "wait") == 0

    assert open_ones.lookups[0][1] == frozenset({4001, 4002})


OLD_DAEMON = (
    'warning: p-plan was not held for your session "the planner" (state STARTING); a lanes daemon '
    "from an older version may be running: lanes stop, then lanes start"
)


def daemon_leaves(
    monkeypatch,
    env: Env,
    records: dict[str, LaneRecord],
    reply_ok: bool = True,
    message: str = "all good",
) -> None:
    """The daemon's reply comes with state.json saved as `records`, as the real one saves it first."""

    def wait_reply(state_dir, command_id, timeout=10.0):
        state = DaemonState.empty()
        state.lanes = dict(records)
        StateStore(env.state_dir / daemon.STATE_FILE).save(state)
        return {"id": command_id, "ok": reply_ok, "message": message}

    monkeypatch.setattr(inbox, "wait_reply", wait_reply)


def left_as(session: OpenSession | None, lane_state: LaneState, lane_id: str = "p-plan") -> LaneRecord:
    hold = None if session is None else hold_of(session, OutsidePlan.WAIT)
    return LaneRecord(lane_id, lane_state, 1.0, hold=hold)


def test_start_warns_when_a_running_daemon_did_not_hold_a_lane(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    monkeypatch.setattr(outside, "pid_alive", lambda pid: True)  # still open
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED})
    planner = open_ones.add(501, "the planner")
    # an older daemon takes the start, ignores the sessions and launches the lane next to them
    daemon_leaves(monkeypatch, env, {"p-plan": left_as(None, LaneState.STARTING)})

    assert run("start", "--outside", "take-over") == 0  # the exit status is the start's

    assert running.sent[0][2] == holds_to_json({"p-plan": hold_of(planner, OutsidePlan.TAKE_OVER)})
    assert capsys.readouterr().err.splitlines() == [OLD_DAEMON]


def test_start_warns_when_a_new_daemon_did_not_hold_a_lane(
    env, starting, open_ones, no_questions, monkeypatch, capsys
):
    monkeypatch.setattr(outside, "pid_alive", lambda pid: True)  # still open
    env.write_config()
    open_ones.add(501, "the planner")
    # launchd's agent took the lock first: the daemon `lanes start` made exited, holds and all
    daemon_leaves(monkeypatch, env, {"p-plan": left_as(None, LaneState.STARTING)})

    assert run("start", "--outside", "wait") == 0

    assert capsys.readouterr().err.splitlines() == [OLD_DAEMON]


def test_start_hints_at_an_older_daemon_that_refused_the_holds(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED})
    open_ones.add(501, "the planner")
    # A daemon from before background sessions checks for exactly the old keys of a hold.
    refusal = (
        "error: cannot read the open sessions, nothing was started: hold for 'p-plan' must have "
        "exactly the keys plan, pid, proc_start, session_id, name, started_at"
    )
    daemon_leaves(
        monkeypatch, env, {"p-plan": left_as(None, LaneState.STOPPED)}, reply_ok=False, message=refusal
    )

    assert run("start", "--outside", "take-over") == 1

    err = capsys.readouterr().err.splitlines()
    assert err[0] == refusal
    assert err[-1] == (
        "a lanes daemon from an older version may be running: lanes stop, then lanes start"
    )


def test_start_says_nothing_when_the_daemon_held_the_lane(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED})
    planner = open_ones.add(501, "the planner")
    daemon_leaves(monkeypatch, env, {"p-plan": left_as(planner, LaneState.OUTSIDE)})

    assert run("start", "--outside", "take-over") == 0

    assert capsys.readouterr().err == ""


def test_start_names_every_lane_the_daemon_did_not_hold(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    monkeypatch.setattr(outside, "pid_alive", lambda pid: True)  # still open
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED, "p-impl": LaneState.STOPPED})
    open_ones.add(501, "the planner")
    open_ones.add(502, "the implementer")
    daemon_leaves(
        monkeypatch,
        env,
        {
            "p-plan": left_as(None, LaneState.STARTING),
            "p-impl": left_as(None, LaneState.RUNNING, "p-impl"),
        },
    )

    assert run("start", "--outside", "wait") == 0

    assert capsys.readouterr().err.splitlines() == [
        OLD_DAEMON,
        'warning: p-impl was not held for your session "the implementer" (state RUNNING); a lanes '
        "daemon from an older version may be running: lanes stop, then lanes start",
    ]


def test_start_only_checks_the_lanes_it_held(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED, "p-impl": LaneState.STOPPED})
    planner = open_ones.add(501, "the planner")
    open_ones.add(502, "the implementer")
    # p-impl starts alongside, as asked: it is rightly STARTING, and nothing is said about it
    daemon_leaves(
        monkeypatch,
        env,
        {
            "p-plan": left_as(planner, LaneState.OUTSIDE),
            "p-impl": left_as(None, LaneState.STARTING, "p-impl"),
        },
    )
    answers = {"p-plan": asking.Choice.WAIT, "p-impl": asking.Choice.ALONGSIDE}
    monkeypatch.setattr(asking, "ask_dialog", lambda pairs, cfg: answers)

    assert run("start", "--dialog") == 0

    assert capsys.readouterr().err == ""


def test_start_says_nothing_when_it_held_no_lane(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED})
    open_ones.add(501, "the planner")
    daemon_leaves(monkeypatch, env, {"p-plan": left_as(None, LaneState.STARTING)})

    assert run("start", "--outside", "alongside") == 0

    assert capsys.readouterr().err == ""


def test_start_does_not_check_the_holds_of_a_start_that_failed(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED})
    open_ones.add(501, "the planner")
    daemon_leaves(monkeypatch, env, {"p-plan": left_as(None, LaneState.STARTING)}, reply_ok=False)

    assert run("start", "--outside", "wait") == 1

    assert "was not held" not in capsys.readouterr().err


def test_start_with_an_unreadable_state_file_cannot_check_the_holds_and_says_nothing(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED})
    open_ones.add(501, "the planner")
    monkeypatch.setattr(cli, "_print_status", lambda state_dir: None)

    def wait_reply(state_dir, command_id, timeout=10.0):
        (env.state_dir / daemon.STATE_FILE).write_text("{ not json")
        return {"id": command_id, "ok": True, "message": "all good"}

    monkeypatch.setattr(inbox, "wait_reply", wait_reply)

    assert run("start", "--outside", "wait") == 0

    assert capsys.readouterr().err == ""


def test_start_skips_paused_lanes(env, starting, open_ones, no_questions, capsys):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.PAUSED})
    open_ones.add(501, "the planner")
    builder = open_ones.add(502, "the implementer")

    assert run("start", "--outside", "take-over") == 0

    # The planner is paused: its session is not the lane's to take, and lanes leaves it alone.
    assert holds_from_json(starting.spawned[0][-1]) == {"p-impl": hold_of(builder, OutsidePlan.TAKE_OVER)}
    out = capsys.readouterr().out
    assert 'also open in proj: "the planner"; lanes leaves it alone' in out
    assert 'the planner: taking over' not in out


@pytest.mark.parametrize(
    ("lane_state", "asked"),
    [
        (None, True),  # no record yet
        (LaneState.STOPPED, True),
        (LaneState.STARTING, True),
        (LaneState.DONE, True),
        (LaneState.NOTHING_TO_DO, True),
        (LaneState.PAUSED, False),
        (LaneState.CRASHED, False),
        (LaneState.RUNNING, False),
        (LaneState.WAITING_ON_YOU, False),
        (LaneState.LIMITED, False),
        (LaneState.RETRYING, False),
        (LaneState.STOPPING, False),
        (LaneState.OUTSIDE, False),  # already held: a new daemon keeps it and does not ask again
    ],
)
def test_a_new_daemon_launches_these_lanes_so_these_are_asked_about(
    env, starting, open_ones, no_questions, lane_state, asked
):
    env.write_config()
    if lane_state is not None:
        save_lane_states(env, {"p-plan": lane_state, "p-impl": lane_state})
    open_ones.add(501, "the planner")

    assert run("start", "--outside", "wait") == 0

    assert ("--holds" in starting.spawned[0]) is asked


def test_a_lane_with_a_live_tmux_session_is_not_launched_so_it_is_not_asked_about(
    env, starting, open_ones, no_questions, monkeypatch
):
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.DONE, "p-impl": LaneState.DONE})
    monkeypatch.setattr(cli, "make_tmux", lambda: StubTmux({"p-plan", "p-impl"}))
    open_ones.add(501, "the planner")

    assert run("start", "--outside", "wait") == 0

    assert starting.spawned == [["lanes", "daemon"]]


def test_start_asks_even_when_tmux_cannot_be_read(env, starting, open_ones, no_questions, monkeypatch):
    from lanes.tmux import TmuxError

    class Broken:
        def sessions(self):
            raise TmuxError("tmux failed")

    env.write_config()
    monkeypatch.setattr(cli, "make_tmux", lambda: Broken())
    open_ones.add(501, "the planner")

    assert run("start", "--outside", "wait") == 0

    assert "--holds" in starting.spawned[0]


def test_start_with_an_unreadable_state_file_treats_every_lane_as_new(
    env, starting, open_ones, no_questions, monkeypatch
):
    env.write_config()
    # The new daemon is the one to report that file; the table `start` prints afterwards reads it too.
    monkeypatch.setattr(cli, "_print_status", lambda state_dir: None)
    env.state_dir.mkdir(parents=True, exist_ok=True)
    (env.state_dir / daemon.STATE_FILE).write_text("{ not json")
    open_ones.add(501, "the planner")

    assert run("start", "--outside", "wait") == 0

    assert "--holds" in starting.spawned[0]


def test_start_outside_takes_only_the_three_choices(env, capsys):
    with pytest.raises(SystemExit) as caught:
        run("start", "--outside", "sideways")

    assert caught.value.code == 2
    assert "take-over" in capsys.readouterr().err


def test_the_outside_choices_are_the_choices_asking_knows():
    parser = cli.build_parser()
    start = next(
        action.choices["start"]
        for action in parser._actions
        if hasattr(action, "choices") and action.choices and "start" in action.choices
    )
    outside_option = next(a for a in start._actions if "--outside" in a.option_strings)

    assert list(outside_option.choices) == [choice.value for choice in asking.Choice]


# --- reports -----------------------------------------------------------------------------


def test_reports_last_is_the_default_and_list_gives_paths_newest_first(env, capsys):
    older = save_report(env.state_dir, "p-impl", "the first run", "DONE", 1_700_000_000)
    newer = save_report(env.state_dir, "p-impl", "the second run", "DONE", 1_700_000_100)

    assert run("reports", "p-impl") == 0
    assert capsys.readouterr().out.strip() == "the second run"

    assert run("reports", "p-impl", "--last") == 0
    assert capsys.readouterr().out.strip() == "the second run"

    assert run("reports", "p-impl", "--list") == 0
    assert capsys.readouterr().out.splitlines() == [str(newer), str(older)]


def test_reports_for_a_lane_with_none_exits_1(env, capsys):
    assert run("reports", "p-impl") == 1
    assert "no reports for p-impl" in capsys.readouterr().err


# --- attach ------------------------------------------------------------------------------


class StubTmux:
    def __init__(self, live: set[str]) -> None:
        self.live = live

    def has(self, name: str) -> bool:
        return name in self.live

    def sessions(self) -> set[str]:
        return set(self.live)

    def attach_argv(self, name: str) -> list[str]:
        return ["tmux", "-L", "stub", "attach-session", "-t", f"={name}"]


def test_attach_execs_tmux_without_the_callers_tmux_variable(env, monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,123,0")
    monkeypatch.setattr(cli, "make_tmux", lambda: StubTmux({"p-impl"}))
    seen = []
    monkeypatch.setattr(os, "execvp", lambda file, args: seen.append((file, args, "TMUX" in os.environ)))

    run("attach", "p-impl")

    assert seen == [("tmux", ["tmux", "-L", "stub", "attach-session", "-t", "=p-impl"], False)]


def test_attach_to_a_session_that_is_not_running_says_so(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_tmux", lambda: StubTmux(set()))
    monkeypatch.setattr(os, "execvp", lambda *a: pytest.fail("must not exec"))

    assert run("attach", "manager") == 1
    assert "manager" in capsys.readouterr().err


STATUS_HEADER = ["LANE", "STATE", "FOR", "CONTEXT", "ACTIVITY", "NOTE"]
PICKER_HINT = "\u2191/\u2193 choose \u00b7 enter attach \u00b7 q cancel"


class PickerStub:
    """Stands in for the picker: records what it was shown, answers with the index it is told."""

    def __init__(self, answer: int | None) -> None:
        self.answer = answer
        self.shown: list[tuple[str, list[str], str]] = []

    def __call__(self, header: str, rows, hint: str) -> int | None:
        self.shown.append((header, list(rows), hint))
        return self.answer


@pytest.fixture
def chooser(env, monkeypatch):
    """`lanes attach` on a terminal, with a picker that answers as told: `chooser(running, answer)`
    gives back the stub, and exec calls land in `.execs`."""

    def set_up(running: set[str], answer: int | None) -> PickerStub:
        stub = PickerStub(answer)
        monkeypatch.setattr(cli, "make_tmux", lambda: StubTmux(running))
        monkeypatch.setattr(cli, "_on_a_terminal", lambda: True)
        monkeypatch.setattr(picker, "pick", stub)
        stub.execs = []  # type: ignore[attr-defined]
        monkeypatch.setattr(
            os, "execvp", lambda file, args: stub.execs.append((file, args, "TMUX" in os.environ))  # type: ignore[attr-defined]
        )
        return stub

    return set_up


def test_attach_takes_no_name_to_mean_pick_one():
    assert cli.build_parser().parse_args(["attach"]).name is None
    assert cli.build_parser().parse_args(["attach", "p-impl"]).name == "p-impl"


def test_attach_without_a_name_attaches_to_the_row_that_was_picked(env, chooser, monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,123,0")
    env.write_config()
    picked = chooser({"p-plan", "p-impl", "manager"}, answer=1)

    assert run("attach") == 0

    assert picked.execs == [
        ("tmux", ["tmux", "-L", "stub", "attach-session", "-t", "=p-impl"], False)
    ]


def test_attach_without_a_name_offers_the_running_sessions_in_status_order(env, chooser):
    env.write_config()
    # p-plan is not running, so it is not offered. "stray" is a session the status does not know.
    picked = chooser({"stray", "manager", "p-impl", "alpha"}, answer=0)

    run("attach")

    [(header, rows, hint)] = picked.shown
    assert header.split() == STATUS_HEADER
    assert [row.split()[0] for row in rows] == ["p-impl", "manager", "alpha", "stray"]
    assert hint == PICKER_HINT


def test_attach_without_a_name_attaches_to_the_session_not_the_row_position(env, chooser):
    env.write_config()
    picked = chooser({"stray", "manager", "p-impl", "alpha"}, answer=3)

    run("attach")

    assert picked.execs[0][1][-1] == "=stray"


def test_a_session_the_status_does_not_know_shows_its_name_and_dashes(env, chooser):
    env.write_config()
    picked = chooser({"stray"}, answer=0)

    run("attach")

    [(header, rows, _)] = picked.shown
    assert rows[0].split() == ["stray", "-", "-", "-", "-", "-"]
    assert rows[0].index("-") == header.index("STATE")


def test_the_picker_rows_are_the_status_rows_of_the_same_sessions(env, running, chooser, capsys):
    env.write_config()
    seed_overview(env, time.time())
    assert run("status") == 0
    status = capsys.readouterr().out.splitlines()
    picked = chooser({"p-plan", "p-impl", "manager"}, answer=0)

    run("attach")

    [(header, rows, _)] = picked.shown
    assert [header, *rows] == status[1:-1]  # the table lines: the header, the lanes, the manager
    assert "\u26a0 quiet 20m" in rows[0] and "34%" in rows[0]


def test_the_columns_are_padded_for_the_listed_sessions_only(env, chooser):
    env.write_config()
    picked = chooser({"p-impl"}, answer=0)  # not the longer "manager": the first column is 6 wide

    run("attach")

    [(header, rows, _)] = picked.shown
    assert header.startswith("LANE    STATE")
    assert rows[0].startswith("p-impl  STOPPED")


def test_attach_without_a_name_and_nothing_chosen_does_nothing(env, chooser, capsys):
    env.write_config()
    picked = chooser({"p-plan", "manager"}, answer=None)

    assert run("attach") == 0

    assert picked.execs == []
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_attach_without_a_name_and_nothing_running_says_so(env, chooser, capsys):
    env.write_config()
    picked = chooser(set(), answer=0)

    assert run("attach") == 1

    assert capsys.readouterr().err == "no lanes are running (lanes status shows what is)\n"
    assert picked.shown == [] and picked.execs == []


def test_attach_without_a_name_off_a_terminal_lists_the_names_and_draws_nothing(
    env, chooser, monkeypatch, capsys
):
    env.write_config()
    picked = chooser({"stray", "manager", "p-impl", "p-plan"}, answer=0)
    monkeypatch.setattr(cli, "_on_a_terminal", lambda: False)

    assert run("attach") == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        "name the session to attach to: lanes attach <name>",
        "  p-plan",
        "  p-impl",
        "  manager",
        "  stray",
    ]
    assert picked.shown == [] and picked.execs == []


def test_attach_without_a_name_when_tmux_fails_reports_it(env, monkeypatch, capsys):
    from lanes.tmux import TmuxError

    class Broken(StubTmux):
        def sessions(self) -> set[str]:
            raise TmuxError("tmux -L lanes list-sessions failed: boom")

    monkeypatch.setattr(cli, "make_tmux", lambda: Broken(set()))
    monkeypatch.setattr(os, "execvp", lambda *a: pytest.fail("must not exec"))

    assert run("attach") == 1

    assert capsys.readouterr().err == "error: tmux -L lanes list-sessions failed: boom\n"


def test_attach_with_a_name_never_opens_the_picker(env, chooser):
    picked = chooser({"p-impl"}, answer=0)

    run("attach", "p-impl")

    assert picked.shown == []
    assert picked.execs[0][1][-1] == "=p-impl"


class FakeStream:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@pytest.mark.parametrize(
    ("stdin", "stdout", "expected"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
def test_the_picker_needs_both_input_and_output_on_a_terminal(monkeypatch, stdin, stdout, expected):
    monkeypatch.setattr(sys, "stdin", FakeStream(stdin))
    monkeypatch.setattr(sys, "stdout", FakeStream(stdout))

    assert cli._on_a_terminal() is expected


# --- install-raycast ---------------------------------------------------------------------


def test_install_raycast_command_prints_the_raycast_step(env, tmp_path, monkeypatch, capsys):
    fake = tmp_path / "bin" / "lanes"
    fake.parent.mkdir()
    fake.write_text("#!/bin/bash\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent))
    folder = tmp_path / "raycast scripts"

    assert run("install-raycast", "--dir", str(folder)) == 0

    assert capsys.readouterr().out.splitlines() == [
        str(folder),
        f"In Raycast: Settings \u2192 Extensions \u2192 + \u2192 Add Script Directory \u2192 {folder}. "
        "Then give each lanes command a hotkey.",
        "Re-run this after moving lanes or changing PATH.",
    ]
    assert sorted(path.name for path in folder.iterdir()) == sorted(
        f"lanes-{name}.sh"
        for name in ("start", "stop", "stop-now", "status", "attach", "pause", "resume")
    )


def test_install_raycast_command_writes_next_to_the_config_by_default(
    env, tmp_path, monkeypatch, capsys
):
    fake = tmp_path / "bin" / "lanes"
    fake.parent.mkdir()
    fake.write_text("#!/bin/bash\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent))

    assert run("install-raycast") == 0

    assert capsys.readouterr().out.splitlines()[0] == str(env.config.parent / "raycast")
    assert (env.config.parent / "raycast" / "lanes-start.sh").is_file()


def test_install_raycast_command_says_how_to_install_lanes_first(
    env, tmp_path, monkeypatch, capsys
):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    folder = tmp_path / "raycast"

    assert run("install-raycast", "--dir", str(folder)) == 1

    captured = capsys.readouterr()
    assert "uv tool install ." in captured.err
    assert captured.out == ""
    assert not folder.exists()


# --- daemon ------------------------------------------------------------------------------


def hold_the_daemon_lock(state_dir: Path) -> int:
    """Take the lock the way a running daemon does. Returns the descriptor to close."""
    import fcntl

    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / daemon.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_a_second_daemon_exits_0_so_launchd_and_systemd_do_not_restart_it(env, capsys):
    fd = hold_the_daemon_lock(env.state_dir)
    try:
        assert run("daemon") == 0
    finally:
        os.close(fd)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == "lanes daemon already running"


def test_the_daemon_command_returns_what_run_forever_returns(env, monkeypatch):
    seen = []

    class Stub:
        def __init__(self, *args):
            seen.append(args)

        def startup(self):
            seen.append("startup")

        def run_forever(self):
            seen.append("run_forever")
            return 7  # not 0, so a command that returned a constant would fail

    monkeypatch.setattr(daemon, "Daemon", Stub)

    assert run("daemon") == 7
    assert seen[1:] == ["startup", "run_forever"]


def test_daemon_holds_argument_parsed():
    held = {"p-plan": OutsideHold(OutsidePlan.WAIT, 7, STARTED, "sid", "plan")}
    text = holds_to_json(held)

    args = cli.build_parser().parse_args(["daemon", "--holds", text])

    assert args.holds == text
    assert cli.build_parser().parse_args(["daemon"]).holds is None


def test_the_daemon_command_hands_its_holds_to_the_daemon(env, monkeypatch):
    held = {"p-plan": OutsideHold(OutsidePlan.TAKE_OVER, 7, STARTED, "sid", "plan")}
    made = []

    class Stub:
        def __init__(self, *args, **kwargs):
            made.append((args, kwargs))

        def startup(self):
            pass

        def run_forever(self):
            return 0

    monkeypatch.setattr(daemon, "Daemon", Stub)

    assert run("daemon", "--holds", holds_to_json(held)) == 0

    [(_, kwargs)] = made
    assert kwargs == {"holds": held}


def test_the_daemon_command_without_holds_passes_none(env, monkeypatch):
    made = []

    class Stub:
        def __init__(self, *args, **kwargs):
            made.append(kwargs)

        def startup(self):
            pass

        def run_forever(self):
            return 0

    monkeypatch.setattr(daemon, "Daemon", Stub)

    assert run("daemon") == 0

    assert made == [{}]


@pytest.mark.parametrize("bad", ["not json", "[]", '{"p-plan": {"plan": "SIDEWAYS"}}'])
def test_the_daemon_command_refuses_holds_it_cannot_trust(env, monkeypatch, capsys, bad):
    class Stub:
        def __init__(self, *args, **kwargs):
            raise AssertionError("no daemon may start on a hold it cannot read")

    monkeypatch.setattr(daemon, "Daemon", Stub)

    assert run("daemon", "--holds", bad) == 1

    assert "--holds" in capsys.readouterr().err


# --- hook --------------------------------------------------------------------------------


def hook_env(env: Env, monkeypatch, lane: str = "p-impl") -> None:
    monkeypatch.setenv("LANES_LANE", lane)
    monkeypatch.setenv("LANES_STATE_DIR", str(env.state_dir))
    monkeypatch.setenv("LANES_PROTOCOL", "1")


def test_hook_records_an_event_and_prints_nothing(env, monkeypatch, capsys):
    hook_env(env, monkeypatch)
    stdin = json.dumps({"session_id": "s1", "last_assistant_message": "built\nLANES: DONE"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))

    assert run("hook", "Stop") == 0

    assert capsys.readouterr().out == ""
    [body] = inbox.drain(env.state_dir)
    assert body["type"] == "event" and body["kind"] == "stop" and body["lane"] == "p-impl"


def test_hook_prints_the_block_decision_for_a_stop_without_a_marker(env, monkeypatch, capsys):
    hook_env(env, monkeypatch)
    stdin = json.dumps({"session_id": "s1", "last_assistant_message": "Which colour?"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))

    assert run("hook", "Stop") == 0

    assert json.loads(capsys.readouterr().out)["decision"] == "block"
    assert inbox.drain(env.state_dir) == []


def test_hook_outside_a_lane_or_with_bad_input_exits_0_quietly(env, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert run("hook", "Stop") == 0

    hook_env(env, monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert run("hook", "Stop") == 0

    assert capsys.readouterr().out == ""
    assert inbox.drain(env.state_dir) == []


def test_hook_with_no_event_name_or_a_failing_hook_still_exits_0_quietly(env, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert run("hook") == 0

    def broken(*_):
        raise RuntimeError("the hook broke")

    monkeypatch.setattr("lanes.hook.run_hook", broken)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert run("hook", "Stop") == 0

    assert capsys.readouterr().out == ""
    assert "the hook broke" in (env.state_dir / "hook-errors.log").read_text()


def test_the_hook_path_does_not_import_the_daemon_or_tmux(env):
    done = subprocess.run(
        [sys.executable, "-X", "importtime", "-m", "lanes", "hook", "Stop"],
        input="{}",
        capture_output=True,
        text=True,
        check=True,
        env=with_src_on_path(dict(os.environ)),
    )

    imported = {
        line.rsplit("|", 1)[1].strip()
        for line in done.stderr.splitlines()
        if line.startswith("import time:") and "|" in line
    }
    assert "lanes.hook" in imported  # the check sees imports at all
    heavy = {
        "lanes.daemon", "lanes.keepawake", "lanes.launcher", "lanes.tmux",
        "lanes.gitwatch", "lanes.reports", "argparse", "subprocess",
    }
    assert imported & heavy == set()
    assert done.stdout == ""


# --- the program -------------------------------------------------------------------------


def test_lanes_command_prefers_the_installed_executable(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/opt/bin/lanes")
    assert cli.lanes_command() == ["/opt/bin/lanes"]

    monkeypatch.setattr("shutil.which", lambda name: None)
    assert cli.lanes_command() == [sys.executable, "-m", "lanes"]


def test_python_dash_m_lanes_runs_the_cli(env):
    done = subprocess.run(
        [sys.executable, "-m", "lanes", "--help"],
        capture_output=True,
        text=True,
        check=True,
        env=with_src_on_path(dict(os.environ)),
    )
    for name in ("init", "check-config", "start", "stop", "status", "pause", "attach", "hook"):
        assert name in done.stdout


def test_a_command_is_required():
    with pytest.raises(SystemExit) as caught:
        cli.main([])
    assert caught.value.code != 0


def test_start_says_nothing_when_the_held_session_closed_meanwhile(
    env, running, open_ones, no_questions, monkeypatch, capsys
):
    # The session closed while lanes was asking, so the daemon started the held lane at once: the
    # hold worked, and there is nothing to warn about.
    env.write_config()
    save_lane_states(env, {"p-plan": LaneState.STOPPED})
    open_ones.add(501, "the planner")
    daemon_leaves(monkeypatch, env, {"p-plan": left_as(None, LaneState.STARTING)})
    monkeypatch.setattr(outside, "pid_alive", lambda pid: False)

    assert run("start", "--outside", "take-over") == 0

    assert capsys.readouterr().err == ""
