import datetime
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lanes import outside
from lanes.config import Config, Lane, Manager, Project
from lanes.outside import (
    LastTurn,
    OpenSession,
    OutsideStatus,
    Watched,
    Pairing,
    TurnEnd,
)
from lanes.state import OutsideHold, OutsidePlan, SessionKind
from lanes.tmux import TMUX

STARTED = "Sat Dec  5 09:23:37 2026"  # the record's text, as ps prints it
STARTED_COLLAPSED = "Sat Dec 5 09:23:37 2026"  # what `proc_start` and `ps` stubs give


def _record(sessions_dir: Path, file_pid: int, **over) -> Path:
    fields = {
        "pid": file_pid,
        "sessionId": f"sid-{file_pid}",
        "cwd": "/work/projects/shop",
        "startedAt": 1796462618805,
        "procStart": STARTED,
        "version": "2.1.337",
        "kind": "interactive",
        "entrypoint": "cli",
        "name": f"session {file_pid}",
        "status": "busy",
        "statusUpdatedAt": 1797116991028,
    }
    fields.update(over)
    fields = {k: v for k, v in fields.items() if v is not None}
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"{file_pid}.json"
    path.write_text(json.dumps(fields))
    return path


def _ps(table: dict[int, str]):
    return lambda pid: table.get(pid)


# --- finding the open sessions ---


def test_open_sessions_keeps_live_interactive_sessions(tmp_path):
    _record(tmp_path, 300, name="late one")
    _record(tmp_path, 100, name="Shop Planner", status="idle", cwd="/work/projects/shop")
    _record(tmp_path, 101, kind="print")
    _record(tmp_path, 102)  # its process is gone
    _record(tmp_path, 103, procStart="Mon Dec  7 10:00:00 2026")  # the pid was reused
    (tmp_path / "104.json").write_text("not json at all")
    (tmp_path / "105.json").write_text("[1, 2]")
    _record(tmp_path, 106, sessionId=None)  # a record without its id is no record
    _record(tmp_path, 107, pid=None)
    (tmp_path / "100.0123abcd.key").write_text("not a record")
    (tmp_path / "notes.txt").write_text("{}")
    ps = _ps(
        {100: STARTED_COLLAPSED, 101: STARTED_COLLAPSED, 103: STARTED_COLLAPSED}
        | {106: STARTED_COLLAPSED, 107: STARTED_COLLAPSED, 300: STARTED_COLLAPSED}
    )

    sessions = outside.open_sessions(tmp_path, ps=ps)

    assert sessions == [
        OpenSession(
            pid=100,
            proc_start=STARTED_COLLAPSED,
            session_id="sid-100",
            cwd=Path("/work/projects/shop"),
            name="Shop Planner",
            status="idle",
            started_at=1796462618.805,
        ),
        OpenSession(
            pid=300,
            proc_start=STARTED_COLLAPSED,
            session_id="sid-300",
            cwd=Path("/work/projects/shop"),
            name="late one",
            status="busy",
            started_at=1796462618.805,
        ),
    ]


BG_SESSION_ID = "90d1e6e9-3af2-4eab-910b-56f8b8611c43"
BG_STARTED = "Sun Dec 13 16:31:48 2026"


def _background_record(sessions_dir: Path, **over) -> Path:
    """The record Claude Code kept for a real background session (2026-12-13)."""
    fields = {
        "pid": 37547,
        "sessionId": BG_SESSION_ID,
        "cwd": "/work/projects/blog_app",
        "startedAt": 1797179508456,
        "procStart": BG_STARTED,
        "version": "2.1.346",
        "kind": "bg",
        "entrypoint": "cli",
        "name": "clear-conversation",
        "nameSince": 1797179508532,
        "jobId": "90d1e6e9",
        "status": "shell",
        "nameSource": "auto",
        "unwatched": True,
    }
    fields.update(over)
    return _record(sessions_dir, fields.pop("pid"), **fields)


def test_open_sessions_includes_background_records(tmp_path):
    _background_record(tmp_path)
    _record(tmp_path, 100, name="Shop Planner")

    sessions = outside.open_sessions(
        tmp_path, ps=_ps({37547: BG_STARTED, 100: STARTED_COLLAPSED})
    )

    assert sessions == [
        OpenSession(
            pid=100,
            proc_start=STARTED_COLLAPSED,
            session_id="sid-100",
            cwd=Path("/work/projects/shop"),
            name="Shop Planner",
            status="busy",
            started_at=1796462618.805,
        ),
        OpenSession(
            pid=37547,
            proc_start=BG_STARTED,
            session_id=BG_SESSION_ID,
            cwd=Path("/work/projects/blog_app"),
            name="clear-conversation",
            status="shell",
            started_at=1797179508.456,
            kind=SessionKind.BACKGROUND,
            job_id="90d1e6e9",
        ),
    ]
    assert sessions[0].kind is SessionKind.INTERACTIVE
    assert sessions[0].job_id == ""


def test_a_background_session_started_in_a_pre_spawned_process_still_matches(tmp_path):
    # The process was spawned minutes before the session began: `startedAt` is far from `procStart`,
    # and the match is by the `procStart` text alone.
    _background_record(tmp_path, procStart="Sun Dec 13 16:11:02 2026")

    (session,) = outside.open_sessions(tmp_path, ps=_ps({37547: "Sun Dec 13 16:11:02 2026"}))

    assert session.kind is SessionKind.BACKGROUND
    assert session.proc_start == "Sun Dec 13 16:11:02 2026"


@pytest.mark.parametrize("job_id", [None, "", 7, ["90d1e6e9"], "--help", "-x", "a b", "9;rm"])
def test_background_record_without_job_id_is_skipped(tmp_path, job_id):
    # `claude stop` takes the job id: without one lanes could not end the session, so it must not
    # be offered for a take-over.
    _background_record(tmp_path, jobId=job_id)

    assert outside.open_sessions(tmp_path, ps=_ps({37547: BG_STARTED})) == []


def test_an_interactive_record_ignores_a_job_id(tmp_path):
    _record(tmp_path, 100, jobId="abcd1234")

    (session,) = outside.open_sessions(tmp_path, ps=_ps({100: STARTED_COLLAPSED}))

    assert (session.kind, session.job_id) == (SessionKind.INTERACTIVE, "")


def _custom_title(sessions_dir: Path, session_id: str, text: str, folder: str = "p") -> Path:
    """Where Claude Code keeps a conversation's custom title: next to the `sessions` folder."""
    path = sessions_dir.parent / "projects" / folder / session_id / "custom-title.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_auto_named_session_takes_its_custom_title(tmp_path):
    sessions = tmp_path / "sessions"
    _background_record(sessions)
    _custom_title(
        sessions,
        BG_SESSION_ID,
        json.dumps({"customTitle": "blog basket implementer", "by": "carried"}),
    )

    (session,) = outside.open_sessions(sessions, ps=_ps({37547: BG_STARTED}))

    assert session.name == "blog basket implementer"


def test_named_session_keeps_its_own_name(tmp_path):
    sessions = tmp_path / "sessions"
    _background_record(sessions, name="Shop Planner", nameSource="user")
    _record(sessions, 100, name="typed name")  # an interactive record has no nameSource at all
    _custom_title(sessions, BG_SESSION_ID, json.dumps({"customTitle": "something else"}))
    _custom_title(sessions, "sid-100", json.dumps({"customTitle": "something else"}))

    found = outside.open_sessions(sessions, ps=_ps({37547: BG_STARTED, 100: STARTED_COLLAPSED}))

    assert [s.name for s in found] == ["typed name", "Shop Planner"]


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        "{}",
        json.dumps({"customTitle": ""}),
        json.dumps({"customTitle": "   "}),
        json.dumps({"customTitle": 7}),
        json.dumps({"customTitle": None}),
    ],
)
def test_an_auto_name_stays_when_the_custom_title_cannot_be_used(tmp_path, text):
    sessions = tmp_path / "sessions"
    _background_record(sessions)
    _custom_title(sessions, BG_SESSION_ID, text)

    (session,) = outside.open_sessions(sessions, ps=_ps({37547: BG_STARTED}))

    assert session.name == "clear-conversation"


def test_an_auto_name_stays_without_a_custom_title_or_for_an_unsafe_id(tmp_path):
    sessions = tmp_path / "sessions"
    _background_record(sessions)
    assert outside.open_sessions(sessions, ps=_ps({37547: BG_STARTED}))[0].name == (
        "clear-conversation"
    )

    # An id is never a pattern: only letters, digits and dashes are looked up.
    _background_record(sessions, sessionId="../x")
    _custom_title(sessions, "x", json.dumps({"customTitle": "elsewhere"}), folder="")
    (tmp_path / "projects" / "p").mkdir(exist_ok=True)
    assert outside.open_sessions(sessions, ps=_ps({37547: BG_STARTED}))[0].name == (
        "clear-conversation"
    )


def test_open_sessions_of_a_missing_folder_is_empty(tmp_path):
    assert outside.open_sessions(tmp_path / "nope", ps=_ps({})) == []


def test_open_sessions_skips_excluded_pids(tmp_path):
    _record(tmp_path, 100)
    _record(tmp_path, 200)
    ps = _ps({100: STARTED_COLLAPSED, 200: STARTED_COLLAPSED})

    sessions = outside.open_sessions(tmp_path, excluded_pids=frozenset({200, 999}), ps=ps)

    assert [s.pid for s in sessions] == [100]


def test_open_sessions_without_a_name_has_an_empty_one(tmp_path):
    _record(tmp_path, 100, name=None, status=None)

    (session,) = outside.open_sessions(tmp_path, ps=_ps({100: STARTED_COLLAPSED}))

    assert (session.name, session.status) == ("", "")


def test_proc_start_matches_ignoring_spacing():
    assert outside.same_process(1, STARTED, ps=_ps({1: STARTED_COLLAPSED}))
    assert outside.same_process(1, STARTED_COLLAPSED, ps=_ps({1: STARTED_COLLAPSED}))
    assert not outside.same_process(1, STARTED, ps=_ps({1: "Mon Dec 7 10:00:00 2026"}))
    assert not outside.same_process(1, STARTED, ps=_ps({}))


def test_proc_start_reads_ps_for_a_live_process_and_none_for_a_dead_one():
    mine = outside.proc_start(os.getpid())
    assert mine and mine == " ".join(mine.split())
    done = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert outside.proc_start(int(done.stdout)) is None


def test_claude_sessions_dir_honours_claude_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    home_default = tmp_path / ".claude" / "sessions"

    assert outside.claude_sessions_dir({"CLAUDE_CONFIG_DIR": "/opt/claude"}) == Path(
        "/opt/claude/sessions"
    )
    assert outside.claude_sessions_dir({"CLAUDE_CONFIG_DIR": ""}) == home_default
    assert outside.claude_sessions_dir({}) == home_default


def test_claude_sessions_dir_reads_the_process_environment_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))

    assert outside.claude_sessions_dir() == tmp_path / "cfg" / "sessions"


def test_lanes_pids_is_the_server_and_its_descendants():
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == TMUX:
            return "100\n"
        return "  PID  PPID\n100 1\n200 100\n300 200\n400 1\nbroken line\n"

    pids = outside.lanes_pids("lanes-test", run)

    assert pids == frozenset({100, 200, 300})
    assert calls[0] == [TMUX, "-L", "lanes-test", "display-message", "-p", "#{pid}"]
    assert calls[1] == ["ps", "-A", "-o", "pid=,ppid="]


def test_lanes_pids_is_empty_without_a_server():
    assert outside.lanes_pids("lanes-test", lambda argv: None) == frozenset()
    assert outside.lanes_pids("lanes-test", lambda argv: "not a pid\n") == frozenset()


def test_lanes_pids_without_a_process_table_is_the_server_alone():
    def run(argv):
        return "100\n" if argv[0] == TMUX else None

    assert outside.lanes_pids("lanes-test", run) == frozenset({100})


def test_the_default_runner_gives_none_for_a_failing_or_missing_command():
    assert outside._run([sys.executable, "-c", "print('hi')"]) == "hi\n"
    assert outside._run([sys.executable, "-c", "import sys; sys.exit(1)"]) is None
    assert outside._run(["/no/such/command"]) is None


# --- pairing with the lanes ---


def _cfg(*projects: tuple[str, Path, list[tuple[str, str]]]) -> Config:
    """Projects as (id, path, [(lane id, lane name), ...])."""
    return Config(
        projects=tuple(
            Project(
                id=project_id,
                path=path,
                branch=None,
                lanes=tuple(
                    Lane(id=lane_id, name=name, project_id=project_id, cwd=path, command="/work")
                    for lane_id, name in lanes
                ),
            )
            for project_id, path, lanes in projects
        ),
        manager=Manager(
            name="session manager",
            cwd=None,
            clear_at=datetime.time(3, 0),
            idle_minutes=30,
            claude_args=(),
        ),
        claude="claude",
        keep_awake=False,
        remote_control=False,
        poll_interval_seconds=1,
    )


def _session(pid: int, name: str, cwd: Path, status: str = "idle") -> OpenSession:
    return OpenSession(
        pid=pid,
        proc_start=STARTED_COLLAPSED,
        session_id=f"sid-{pid}",
        cwd=cwd,
        name=name,
        status=status,
    )


@pytest.fixture
def repos(tmp_path):
    shop = tmp_path / "shop-app"
    blog = tmp_path / "blog"
    other = tmp_path / "other"
    for repo in (shop, blog, other):
        repo.mkdir()
    return shop, blog, other


def test_pair_by_name_case_and_spacing(repos):
    shop, _, _ = repos
    cfg = _cfg(
        (
            "shop",
            shop,
            [("shop-planner", "shop planner"), ("shop-implementer", "shop implementer")],
        )
    )
    planner = _session(1, "Shop  Planner", shop)
    implementer = _session(2, "shop implementer", shop)

    result = outside.pair(cfg, ["shop-planner", "shop-implementer"], [planner, implementer])

    assert result == Pairing(
        pairs={"shop-planner": planner, "shop-implementer": implementer}, unpaired=[]
    )


def test_pair_by_lane_id(repos):
    shop, _, _ = repos
    cfg = _cfg(("shop", shop, [("shop-planner", "Planner"), ("shop-impl", "Implementer")]))
    session = _session(1, "Shop-Planner", shop)

    result = outside.pair(cfg, ["shop-planner", "shop-impl"], [session])

    assert result.pairs == {"shop-planner": session}
    assert result.unpaired == []


def test_pair_single_leftover_in_a_project(repos):
    shop, blog, _ = repos
    cfg = _cfg(
        ("shop", shop, [("shop-planner", "shop planner")]),
        ("blog", blog, [("blog-implementer", "blog implementer")]),
    )
    named = _session(1, "shop planner", shop)
    leftover = _session(2, "blog basket implementer", blog)

    result = outside.pair(cfg, ["shop-planner", "blog-implementer"], [named, leftover])

    assert result.pairs == {"shop-planner": named, "blog-implementer": leftover}
    assert result.unpaired == []


def test_pair_leftover_needs_exactly_one_lane_and_one_session(repos):
    shop, _, _ = repos
    cfg = _cfg(("shop", shop, [("shop-planner", "shop planner")]))
    first = _session(1, "scratch", shop)
    second = _session(2, "another", shop)

    result = outside.pair(cfg, ["shop-planner"], [first, second])

    assert result.pairs == {}
    assert result.unpaired == [first, second]


def test_pair_ambiguous_leftovers_stay_unpaired(repos):
    shop, _, _ = repos
    cfg = _cfg(
        (
            "shop",
            shop,
            [("shop-planner", "shop planner"), ("shop-implementer", "shop implementer")],
        )
    )
    session = _session(1, "misc", shop)

    result = outside.pair(cfg, ["shop-planner", "shop-implementer"], [session])

    assert result.pairs == {}
    assert result.unpaired == [session]


def test_pair_a_name_taken_by_two_sessions_pairs_the_first(repos):
    shop, _, _ = repos
    lanes = [("shop-planner", "shop planner"), ("shop-a", "shop a"), ("shop-b", "shop b")]
    cfg = _cfg(("shop", shop, lanes))
    first = _session(1, "shop planner", shop)
    second = _session(2, "Shop Planner", shop)

    result = outside.pair(cfg, ["shop-planner", "shop-a", "shop-b"], [first, second])

    assert result.pairs == {"shop-planner": first}
    assert result.unpaired == [second]


def test_pair_only_considers_given_lanes(repos):
    shop, _, _ = repos
    cfg = _cfg(
        (
            "shop",
            shop,
            [
                ("shop-planner", "shop planner"),
                ("shop-implementer", "shop implementer"),
                ("shop-reviewer", "shop reviewer"),
            ],
        )
    )
    namesake = _session(1, "shop reviewer", shop)

    result = outside.pair(cfg, ["shop-planner", "shop-implementer"], [namesake])

    assert "shop-reviewer" not in result.pairs
    assert result.pairs == {}
    assert result.unpaired == [namesake]


def test_pair_leaves_out_projects_with_no_lane_starting(repos):
    # No lane of blog starts now, so its sessions are none of this start's business: not even a
    # warning about them.
    shop, blog, _ = repos
    cfg = _cfg(
        ("shop", shop, [("shop-planner", "shop planner")]),
        ("blog", blog, [("blog-implementer", "blog implementer")]),
    )
    session = _session(1, "blog implementer", blog)

    result = outside.pair(cfg, ["shop-planner"], [session])

    assert result.pairs == {}
    assert result.unpaired == []


def test_pair_a_namesake_of_a_lane_not_starting_is_not_a_leftover(repos):
    # The planner is paused; its namesake session must not be handed to the implementer as the
    # project's one left-over session. The implementer starts next to it, with a warning.
    shop, _, _ = repos
    cfg = _cfg(
        (
            "shop",
            shop,
            [("shop-planner", "shop planner"), ("shop-implementer", "shop implementer")],
        )
    )
    planner_session = _session(1, "Shop Planner", shop)

    result = outside.pair(cfg, ["shop-implementer"], [planner_session])

    assert result.pairs == {}
    assert result.unpaired == [planner_session]


def test_pair_ignores_other_folders(repos):
    shop, _, other = repos
    cfg = _cfg(("shop", shop, [("shop-planner", "shop planner")]))
    subfolder = shop / "docs"
    subfolder.mkdir()

    result = outside.pair(
        cfg,
        ["shop-planner"],
        [
            _session(1, "shop planner", subfolder),
            _session(2, "shop planner", other),
            _session(3, "shop planner", shop.parent / "shop-app-2"),
        ],
    )

    assert result == Pairing(pairs={}, unpaired=[])


def test_pair_compares_resolved_paths(repos, tmp_path):
    shop, _, _ = repos
    link = tmp_path / "link-to-shop"
    link.symlink_to(shop)
    cfg = _cfg(("shop", shop, [("shop-planner", "shop planner")]))
    session = _session(1, "shop planner", link)

    result = outside.pair(cfg, ["shop-planner"], [session])

    assert result.pairs == {"shop-planner": session}


# --- what a session is doing ---


@pytest.mark.parametrize(
    ("status", "label"),
    [
        ("busy", "working"),
        ("shell", "running a background command"),
        ("waiting", "asking you something"),
        ("idle", "idle"),
        ("compacting", "compacting"),
        ("", ""),
    ],
)
def test_status_label_words(status, label):
    assert outside.status_label(status) == label


def _hold(**over) -> OutsideHold:
    fields = {
        "plan": OutsidePlan.TAKE_OVER,
        "pid": 100,
        "proc_start": STARTED_COLLAPSED,
        "session_id": "sid-100",
        "name": "shop planner",
    }
    return OutsideHold(**{**fields, **over})


def _watch(hold, sessions_dir, ps, alive=True):
    return outside.watch(hold, sessions_dir, ps, lambda pid: alive)


def test_watch(tmp_path):
    same = _ps({100: STARTED_COLLAPSED})
    hold = _hold()
    gone = Watched(OutsideStatus.GONE, "", hold.session_id)

    # No record and no process with the pid: the session has exited.
    assert _watch(hold, tmp_path, _ps({}), alive=False) == gone
    # No record, and the pid is another process now (reused after the exit): it has exited.
    assert _watch(hold, tmp_path, _ps({100: "Mon Dec 7 10:00:00 2026"})) == gone

    # The record is still there but no process has the pid: it crashed.
    _record(tmp_path, 100, status="idle")
    assert _watch(hold, tmp_path, _ps({}), alive=False) == gone

    assert _watch(hold, tmp_path, same) == Watched(OutsideStatus.IDLE, "idle", hold.session_id)
    _record(tmp_path, 100, status="shell")
    assert _watch(hold, tmp_path, same) == Watched(
        OutsideStatus.BUSY, "running a background command", hold.session_id
    )
    _record(tmp_path, 100, status="waiting")
    assert _watch(hold, tmp_path, same) == Watched(
        OutsideStatus.BUSY, "asking you something", hold.session_id
    )
    _record(tmp_path, 100, status="busy")
    assert _watch(hold, tmp_path, same) == Watched(OutsideStatus.BUSY, "working", hold.session_id)


def test_watch_follows_the_conversation_the_session_has_open(tmp_path):
    # A /clear or /resume in the developer's session opens another conversation in the same
    # process: still the same session, and the take-over resumes the conversation open now.
    _record(tmp_path, 100, sessionId="after-clear", status="busy")
    seen = _watch(_hold(), tmp_path, _ps({100: STARTED_COLLAPSED}))
    assert seen == Watched(OutsideStatus.BUSY, "working", "after-clear")


def test_watch_a_live_pid_that_does_not_match_is_not_gone(tmp_path):
    # Another locale, or a pid reused after a crash: lanes cannot tell, so it keeps waiting.
    _record(tmp_path, 100, status="idle")
    seen = _watch(_hold(), tmp_path, _ps({100: "Mon Dec 7 10:00:00 2026"}))
    assert seen == Watched(OutsideStatus.BUSY, "", _hold().session_id)


def test_watch_a_record_caught_mid_write_is_not_gone(tmp_path):
    # A half-written record must not make lanes resume a conversation that is still open.
    (tmp_path / "100.json").write_text('{"pid": 100, "sessio')

    unsure = Watched(OutsideStatus.BUSY, "", _hold().session_id)
    assert _watch(_hold(), tmp_path, _ps({100: STARTED_COLLAPSED})) == unsure
    assert _watch(_hold(), tmp_path, _ps({}), alive=False) == Watched(
        OutsideStatus.GONE, "", _hold().session_id
    )


def test_pid_alive_for_this_process_and_not_for_a_free_pid():
    assert outside.pid_alive(os.getpid()) is True
    assert outside.pid_alive(2**22 + 12345) is False


# --- closing a session ---


def test_close_sends_sigterm_only_to_the_same_process():
    sent = []

    def kill(pid, sig):
        sent.append((pid, sig))

    assert outside.close(100, STARTED, _ps({100: STARTED_COLLAPSED}), kill) is True
    assert sent == [(100, signal.SIGTERM)]

    sent.clear()
    assert outside.close(100, STARTED, _ps({100: "Mon Dec 7 10:00:00 2026"}), kill) is False
    assert outside.close(100, STARTED, _ps({}), kill) is False
    assert sent == []


def test_close_that_loses_the_race_sends_nothing():
    def kill(pid, sig):
        raise ProcessLookupError(pid)

    assert outside.close(100, STARTED, _ps({100: STARTED_COLLAPSED}), kill) is False


def test_close_background_session_uses_stop():
    sent, stopped = [], []

    def stop(job_id):
        stopped.append(job_id)
        return True

    closed = outside.close(
        37547,
        BG_STARTED,
        _ps({37547: BG_STARTED}),
        lambda pid, sig: sent.append((pid, sig)),
        kind=SessionKind.BACKGROUND,
        job_id="90d1e6e9",
        stop=stop,
    )

    assert closed is True
    assert stopped == ["90d1e6e9"]
    assert sent == []  # no signal: `claude stop` is how a background session is ended


def test_close_background_session_reports_a_stop_that_failed():
    closed = outside.close(
        37547,
        BG_STARTED,
        _ps({37547: BG_STARTED}),
        kind=SessionKind.BACKGROUND,
        job_id="90d1e6e9",
        stop=lambda job_id: False,
    )

    assert closed is False


def test_close_background_session_refuses_a_reused_pid():
    stopped, sent = [], []

    closed = outside.close(
        37547,
        BG_STARTED,
        _ps({37547: "Mon Dec 14 10:00:00 2026"}),
        lambda pid, sig: sent.append((pid, sig)),
        kind=SessionKind.BACKGROUND,
        job_id="90d1e6e9",
        stop=lambda job_id: stopped.append(job_id) or True,
    )

    assert closed is False
    assert stopped == []
    assert sent == []
    # Nor is a process that has gone.
    gone = outside.close(
        37547,
        BG_STARTED,
        _ps({}),
        kind=SessionKind.BACKGROUND,
        job_id="90d1e6e9",
        stop=lambda job_id: stopped.append(job_id) or True,
    )
    assert gone is False
    assert stopped == []


def test_close_background_session_needs_a_stop_and_a_job_id():
    ps = _ps({37547: BG_STARTED})
    sent = []

    def kill(pid, sig):
        sent.append((pid, sig))

    background = SessionKind.BACKGROUND
    assert outside.close(37547, BG_STARTED, ps, kill, kind=background, job_id="j") is False
    no_job = outside.close(
        37547, BG_STARTED, ps, kill, kind=background, job_id="", stop=lambda job_id: True
    )
    assert no_job is False
    assert sent == []  # a background session is never SIGTERMed


def test_claude_stop_runs_stop_with_the_job_id_and_reads_the_exit_status():
    # Python as the claude command: `python -c <code> stop <job id>` sees ["-c", "stop", job id].
    claude = [sys.executable, "-c", "import sys; sys.exit(0 if sys.argv[2] == 'good' else 1)"]

    assert outside.claude_stop(claude, "good") is True
    assert outside.claude_stop(claude, "other") is False
    assert outside.claude_stop(["/no/such/command"], "good") is False


# --- the last turn of a transcript ---


def _write(path: Path, entries: list[dict | str]) -> Path:
    lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _user(content) -> dict:
    return {"type": "user", "isSidechain": False, "message": {"role": "user", "content": content}}


def _assistant(blocks, sidechain=False, **extra) -> dict:
    return {
        "type": "assistant",
        "isSidechain": sidechain,
        "message": {"role": "assistant", "content": blocks, "stop_reason": "end_turn"},
        **extra,
    }


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def test_last_turn_text(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl",
        [
            _user("build it"),
            _assistant([_text("starting"), {"type": "tool_use", "id": "t1", "name": "Bash"}]),
            _user([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]),
            _assistant(
                [
                    {"type": "thinking", "thinking": "hm"},
                    _text("built it"),
                    {"type": "tool_use", "id": "t2", "name": "Bash"},
                    _text("all green\nLANES: DONE"),
                ]
            ),
            _assistant([_text("a subagent's words")], sidechain=True),
            _user("a subagent's prompt") | {"isSidechain": True},
            {"type": "data-flow-records", "records": []},
            {"type": "custom-title", "customTitle": "shop planner"},
            {"type": "last-prompt", "lastPrompt": "build it"},
            {"type": "cost-state", "cost": 1.5},
        ],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.STOP, message="built it\nall green\nLANES: DONE"
    )


def test_last_turn_with_text_content_as_a_string(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [_assistant("just words")])

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.STOP, message="just words")


def test_last_turn_without_text_blocks_is_a_stop_with_no_message(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl", [_user("go"), _assistant([{"type": "tool_use", "id": "t"}])]
    )

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.STOP, message="")


def test_last_turn_api_error(tmp_path):
    text = "API Error: 500 Internal server error. This is a server-side issue."
    transcript = _write(
        tmp_path / "t.jsonl",
        [
            _user("go"),
            _assistant([_text("working on it")]),
            _assistant([_text(text)], isApiErrorMessage=True, error="server_error"),
            {"type": "custom-title", "customTitle": "x"},
        ],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.FAILURE, message=text, error="server_error"
    )


def test_last_turn_after_an_api_error_that_was_retried_is_a_stop(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl",
        [
            _assistant([_text("API Error: 500")], isApiErrorMessage=True, error="server_error"),
            _user("try again"),
            _assistant([_text("done\nLANES: DONE")]),
        ],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.STOP, message="done\nLANES: DONE"
    )


def test_last_turn_api_error_without_a_named_error(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl",
        [_assistant([_text("API Error: ?")], isApiErrorMessage=True)],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.FAILURE, message="API Error: ?", error=None
    )


# Tool results fill a transcript between its turns; they are no prompt, so the scan goes past them.
PADDING = (
    json.dumps(
        {
            "type": "user",
            "isSidechain": False,
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "t", "content": "x" * 900}]
            },
        }
    )
    + "\n"
).encode()


def _big_transcript(path: Path, padding_bytes: int, head: dict | None, tail: list[dict | str]):
    with open(path, "wb") as f:
        if head is not None:
            f.write((json.dumps(head) + "\n").encode())
        f.write(PADDING * (padding_bytes // len(PADDING)))
        for entry in tail:
            line = entry if isinstance(entry, str) else json.dumps(entry)
            f.write(line.encode() + b"\n")
    return path


class _Counting:
    """A file object that adds up how many bytes were read from it."""

    def __init__(self, f, total: list[int]) -> None:
        self._f = f
        self._total = total

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._f.close()

    def read(self, n=-1):
        data = self._f.read(n)
        self._total.append(len(data))
        return data

    def __getattr__(self, name):
        return getattr(self._f, name)


def test_last_turn_reads_only_the_end(tmp_path, monkeypatch):
    transcript = _big_transcript(
        tmp_path / "t.jsonl",
        5 * 1024 * 1024,
        head=_assistant([_text("the first words")]),
        tail=[_assistant([_text("the last words")]), {"type": "custom-title", "customTitle": "t"}],
    )
    assert transcript.stat().st_size > 5_000_000
    read = []
    monkeypatch.setattr(
        outside, "open", lambda *a, **k: _Counting(open(*a, **k), read), raising=False
    )

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.STOP, message="the last words")
    assert 0 < sum(read) <= 512 * 1024


def test_last_turn_with_a_truncated_final_line_finds_the_previous_entry(tmp_path):
    transcript = _big_transcript(
        tmp_path / "t.jsonl",
        1024 * 1024,
        head=None,
        tail=[
            _assistant([_text("the real last words")]),
            '{"type":"assistant","isSidechain":false,"message":{"content":[{"type":"text","te',
        ],
    )
    transcript.write_bytes(transcript.read_bytes().rstrip(b"\n"))  # no newline after the cut

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.STOP, message="the real last words"
    )


def test_last_turn_entry_longer_than_a_chunk_with_multibyte_text(tmp_path):
    words = "é" * 300_000  # two bytes each: the entry spans chunks and a letter straddles a cut
    transcript = _big_transcript(
        tmp_path / "t.jsonl",
        300_000,
        head=None,
        tail=[_assistant([_text(words)]), {"type": "custom-title", "customTitle": "t"}],
    )

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.STOP, message=words)


def test_last_turn_gives_up_after_sixteen_mebibytes(tmp_path):
    transcript = _big_transcript(
        tmp_path / "t.jsonl",
        17 * 1024 * 1024,
        head=_assistant([_text("far too early")]),
        tail=[{"type": "custom-title", "customTitle": "t"}],
    )

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.NONE)


def test_last_turn_missing_or_empty(tmp_path):
    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(b"")
    nothing = _write(
        tmp_path / "nothing.jsonl",
        [_user([{"type": "tool_result", "tool_use_id": "t"}]), "garbage", {"type": "x"}],
    )

    assert outside.last_turn(tmp_path / "missing.jsonl") == LastTurn(end=TurnEnd.NONE)
    assert outside.last_turn(empty) == LastTurn(end=TurnEnd.NONE)
    assert outside.last_turn(nothing) == LastTurn(end=TurnEnd.NONE)
    assert outside.last_turn(tmp_path) == LastTurn(end=TurnEnd.NONE)  # a folder cannot be read


def _conversation(tmp_path: Path, session_id: str, entries: list[dict | str]) -> Path:
    """A conversation's transcript where Claude Code keeps it, next to the `sessions` folder.
    Returns the `sessions` folder."""
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    folder = tmp_path / "projects" / "-Users-me-repo"
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / f"{session_id}.jsonl", entries)
    return sessions


def _cleared_conversation(session_id: str = "a13f") -> list[dict]:
    """What Claude Code wrote for the iTerm session that was /clear'd on 2026-12-13: the command's
    caveat and echo, a pointer to the conversation that carried on, and housekeeping."""
    return [
        {"type": "mode", "mode": "default", "sessionId": session_id},
        {
            "type": "user",
            "isMeta": True,
            "isSidechain": False,
            "message": {
                "role": "user",
                "content": "<local-command-caveat>The command below was run directly in Claude "
                "Code, not sent to you as a request.</local-command-caveat>",
            },
            "sessionId": session_id,
        },
        {
            "type": "user",
            "isSidechain": False,
            "message": {
                "role": "user",
                "content": "<command-name>/clear</command-name>\n"
                "            <command-message>clear</command-message>\n"
                "            <command-args></command-args>",
            },
            "sessionId": session_id,
        },
        {
            "type": "user",
            "isSidechain": False,
            "message": {"role": "user", "content": "<local-command-stdout></local-command-stdout>"},
            "sessionId": session_id,
        },
        {"type": "attachment", "attachment": {"type": "hook_success"}, "sessionId": session_id},
        {"type": "system", "subtype": "stop_hook_summary", "sessionId": session_id},
        {"type": "custom-title", "customTitle": "blog basket implementer"},
        {
            "type": "continued-in",
            "timestamp": "2026-12-13T16:31:44.070Z",
            "sessionId": session_id,
            "continuedInSessionId": "90d1e6e9-3af2-4eab-910b-56f8b8611c43",
        },
    ]


def test_has_prompt_false_for_cleared_conversation(tmp_path):
    sessions = _conversation(tmp_path, "a13f", _cleared_conversation())

    assert outside.has_prompt("a13f", sessions) is False


def test_has_prompt_true_after_clear(tmp_path):
    sessions = _conversation(
        tmp_path, "a13f", [*_cleared_conversation(), _user("now fix the basket total")]
    )

    assert outside.has_prompt("a13f", sessions) is True


def test_has_prompt_false_without_transcript(tmp_path):
    sessions = _conversation(tmp_path, "a13f", [_user("hello")])

    assert outside.has_prompt("other-id", sessions) is False
    assert outside.has_prompt("a13f", tmp_path / "no-such-claude-dir" / "sessions") is False


def test_has_prompt_reads_a_prompt_the_session_may_not_have_answered(tmp_path):
    # Whether the developer's last prompt got an answer does not matter: it is a conversation.
    sessions = _conversation(tmp_path, "s1", [_user("do the thing")])

    assert outside.has_prompt("s1", sessions) is True


def test_has_prompt_skips_what_is_no_prompt(tmp_path):
    sessions = _conversation(
        tmp_path,
        "s1",
        [
            _user([{"type": "tool_result", "tool_use_id": "t"}]),
            _user("   "),
            _user("<bash-input>git status</bash-input>"),
            _user("<task-notification>done</task-notification>"),
            _user("a subagent's prompt") | {"isSidechain": True},
            _assistant([_text("a subagent's words")], sidechain=True),
            _user("a summary") | {"isCompactSummary": True},
            "garbage that is not json",
            '{"type": "user", "message": ',  # cut off mid-write
        ],
    )

    assert outside.has_prompt("s1", sessions) is False


def test_has_prompt_true_for_a_conversation_a_slash_command_started(tmp_path):
    # `/clear`, then `/implement-and-ship plan.md`: the only thing the developer sent is a command,
    # whose text is not a prompt to read, and the model answered it. That is a conversation.
    sessions = _conversation(
        tmp_path,
        "s1",
        [
            *_cleared_conversation("s1")[:4],
            _user(
                "<command-message>implement-and-ship</command-message>\n"
                "<command-name>/implement-and-ship</command-name>\n"
                "<command-args>docs/plans/x.md</command-args>"
            ),
            _user("Base directory for this skill: ...") | {"isMeta": True},
            _assistant([_text("Reading the plan.")]),
        ],
    )

    assert outside.has_prompt("s1", sessions) is True


def test_has_prompt_looks_for_the_id_in_every_project_folder(tmp_path):
    sessions = _conversation(tmp_path, "s1", [{"type": "mode"}])
    other = tmp_path / "projects" / "-Users-me-other"
    other.mkdir()
    _write(other / "s1.jsonl", [_user("typed here")])

    assert outside.has_prompt("s1", sessions) is True


def test_has_prompt_never_treats_an_id_as_a_pattern(tmp_path):
    sessions = _conversation(tmp_path, "abc-123", [_user("hello")])

    assert outside.has_prompt("abc-123", sessions) is True
    assert outside.has_prompt("*", sessions) is False
    assert outside.has_prompt("abc-*", sessions) is False
    assert outside.has_prompt("../x", sessions) is False
    assert outside.has_prompt("", sessions) is False


def test_has_prompt_false_for_an_unreadable_transcript(tmp_path):
    sessions = _conversation(tmp_path, "s1", [_user("hello")])
    transcript = tmp_path / "projects" / "-Users-me-repo" / "s1.jsonl"
    transcript.unlink()
    transcript.mkdir()  # a folder where the file should be: reading it fails

    assert outside.has_prompt("s1", sessions) is False


def test_has_prompt_finds_a_prompt_that_spans_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(outside, "CHUNK_BYTES", 16)
    sessions = _conversation(
        tmp_path, "s1", [{"type": "mode", "mode": "default"}, _user("a prompt longer than a chunk")]
    )

    assert outside.has_prompt("s1", sessions) is True


def test_has_prompt_stops_at_the_scan_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(outside, "CHUNK_BYTES", 64)
    monkeypatch.setattr(outside, "SCAN_LIMIT_BYTES", 512)
    housekeeping = [{"type": "attachment", "padding": "x" * 80}] * 20  # well past the limit
    late = _conversation(tmp_path, "late", [*housekeeping, _user("too far in")])
    early = _conversation(tmp_path, "early", [_user("first thing"), *housekeeping])

    assert outside.has_prompt("late", late) is False
    assert outside.has_prompt("early", early) is True


def test_resumable_needs_a_prompt(tmp_path):
    sessions = _conversation(tmp_path, "abc-123", [_user("hello"), _assistant([_text("hi")])])
    _conversation(tmp_path, "cleared", _cleared_conversation("cleared"))
    _conversation(tmp_path, "bare", [{"type": "custom-title", "customTitle": "t"}])

    assert outside.resumable("abc-123", sessions) is True
    assert outside.resumable("cleared", sessions) is False  # nothing in it to carry on
    assert outside.resumable("bare", sessions) is False
    assert outside.resumable("other-id", sessions) is False  # no transcript at all
    assert not hasattr(outside, "has_conversation")
    # An id is never a pattern: nothing but letters, digits and dashes is looked up.
    assert outside.resumable("*", sessions) is False
    assert outside.resumable("../x", sessions) is False


# --- an unanswered prompt is not a finished turn ---


def test_last_turn_a_prompt_after_the_last_answer_is_unanswered(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl",
        [
            _user("build it"),
            _assistant([_text("built it\nLANES: DONE")]),
            _user("now do the docs too"),
            {"type": "custom-title", "customTitle": "t"},
        ],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.UNANSWERED, message="now do the docs too"
    )


def test_last_turn_an_interrupted_prompt_is_unanswered(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl",
        [
            _assistant([_text("built it\nLANES: DONE")]),
            _user("do something else"),
            _user([_text("[Request interrupted by user]")]),
        ],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.UNANSWERED, message="[Request interrupted by user]"
    )


def test_last_turn_a_prompt_with_text_blocks_beside_a_tool_result_is_a_prompt(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl",
        [
            _assistant([_text("working")]),
            _user([{"type": "tool_result", "tool_use_id": "t"}, _text("stop, do this instead")]),
        ],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.UNANSWERED, message="stop, do this instead"
    )


def test_last_turn_a_tool_result_after_the_last_answer_is_no_prompt(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl",
        [
            _user("go"),
            _assistant([_text("running it"), {"type": "tool_use", "id": "t"}]),
            _user([{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]),
        ],
    )

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.STOP, message="running it")


@pytest.mark.parametrize(
    "entry",
    [
        _user("<command-name>/clear</command-name>"),
        _user("<local-command-stdout>Compacted</local-command-stdout>"),
        _user("<local-command-caveat>Caveat: these were run by the user</local-command-caveat>"),
        _user("the skill's own instructions") | {"isMeta": True},
        _user("This session is being continued from a previous conversation") | {"isCompactSummary": True},
        _user("a subagent's prompt") | {"isSidechain": True},
        _user(""),
        _user("   \n"),
        _user([]),
    ],
)
def test_last_turn_entries_that_are_not_a_prompt_are_skipped(tmp_path, entry):
    transcript = _write(
        tmp_path / "t.jsonl", [_user("go"), _assistant([_text("all done")]), entry]
    )

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.STOP, message="all done")


def test_last_turn_a_prompt_before_the_last_answer_does_not_matter(tmp_path):
    transcript = _write(
        tmp_path / "t.jsonl",
        [_assistant([_text("first")]), _user("go on"), _assistant([_text("second")])],
    )

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.STOP, message="second")


def test_last_turn_a_prompt_with_nothing_else_is_unanswered(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [_user("hi"), "garbage", {"type": "x"}])

    assert outside.last_turn(transcript) == LastTurn(end=TurnEnd.UNANSWERED, message="hi")


def test_last_turn_unanswered_found_across_chunks(tmp_path):
    transcript = _big_transcript(
        tmp_path / "t.jsonl",
        1024 * 1024,
        head=_assistant([_text("long ago")]),
        tail=[_user("the newest prompt"), {"type": "custom-title", "customTitle": "t"}],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.UNANSWERED, message="the newest prompt"
    )


# --- never two sessions on one conversation ---


def test_open_elsewhere_finds_a_live_session_with_the_conversation(tmp_path):
    _record(tmp_path, 100, sessionId="conv-1")  # the held session itself
    _record(tmp_path, 200, sessionId="conv-1", name="second window")
    _record(tmp_path, 300, sessionId="conv-2")
    ps = _ps({100: STARTED_COLLAPSED, 200: STARTED_COLLAPSED, 300: STARTED_COLLAPSED})

    other = outside.open_elsewhere("conv-1", tmp_path, exclude_pid=100, ps=ps)

    assert other is not None and (other.pid, other.session_id, other.name) == (
        200,
        "conv-1",
        "second window",
    )
    assert outside.open_elsewhere("conv-1", tmp_path, ps=ps).pid == 100  # nothing excluded
    assert outside.open_elsewhere("conv-3", tmp_path, ps=ps) is None


def test_open_elsewhere_ignores_what_is_not_a_live_interactive_session(tmp_path):
    _record(tmp_path, 100, sessionId="conv-1")
    _record(tmp_path, 200, sessionId="conv-1", kind="print")  # a `claude -p` run
    _record(tmp_path, 300, sessionId="conv-1")  # its process is gone
    _record(tmp_path, 400, sessionId="conv-1", procStart="Mon Dec  7 10:00:00 2026")  # pid reused
    ps = _ps({100: STARTED_COLLAPSED, 200: STARTED_COLLAPSED, 400: STARTED_COLLAPSED})

    assert outside.open_elsewhere("conv-1", tmp_path, exclude_pid=100, ps=ps) is None


def test_open_elsewhere_without_a_sessions_folder_is_none(tmp_path):
    assert outside.open_elsewhere("conv-1", tmp_path / "nope", ps=_ps({})) is None


# --- pairing never hands a lane another lane's namesake ---


def test_pair_a_second_namesake_is_not_the_other_starting_lanes(repos):
    # Two windows are named for the planner, which starts now with the implementer. The planner
    # takes the first; the second is the planner's too, not the implementer's.
    shop, _, _ = repos
    cfg = _cfg(
        (
            "shop",
            shop,
            [("shop-planner", "shop planner"), ("shop-implementer", "shop implementer")],
        )
    )
    first = _session(100, "shop planner", shop)
    second = _session(200, "shop planner", shop)

    result = outside.pair(cfg, ["shop-planner", "shop-implementer"], [first, second])

    assert result.pairs == {"shop-planner": first}
    assert result.unpaired == [second]


def test_pair_a_namesake_by_id_and_a_namesake_by_name_are_both_the_planners(repos):
    shop, _, _ = repos
    cfg = _cfg(
        (
            "shop",
            shop,
            [("shop-planner", "shop planner"), ("shop-implementer", "shop implementer")],
        )
    )
    by_id = _session(100, "SHOP-PLANNER", shop)
    by_name = _session(200, "shop planner", shop)

    result = outside.pair(cfg, ["shop-planner", "shop-implementer"], [by_id, by_name])

    assert result.pairs == {"shop-planner": by_id}
    assert result.unpaired == [by_name]


def test_pair_a_stranger_still_pairs_with_the_free_lane_beside_a_starting_namesake(repos):
    shop, _, _ = repos
    cfg = _cfg(
        (
            "shop",
            shop,
            [("shop-planner", "shop planner"), ("shop-implementer", "shop implementer")],
        )
    )
    planner = _session(100, "shop planner", shop)
    stranger = _session(200, "scratch work", shop)

    result = outside.pair(cfg, ["shop-planner", "shop-implementer"], [planner, stranger])

    assert result.pairs == {"shop-planner": planner, "shop-implementer": stranger}
    assert result.unpaired == []


# --- a start-time check that does not depend on the locale ---

OTHER_LOCALE = "Sat  5 Dec 09:23:37 2026"  # a record's text as an en_GB `ps` would print it


@pytest.fixture
def child():
    """A live process that lanes did not start, and the time just after it did (epoch seconds)."""
    proc = subprocess.Popen(["sleep", "60"])
    started = time.time()
    try:
        yield proc, started
    finally:
        proc.kill()
        proc.wait()


def test_lstart_epoch_reads_the_c_locale_format_as_local_time():
    want = datetime.datetime(2026, 12, 5, 9, 23, 37).timestamp()

    assert outside._lstart_epoch("Sat Dec 5 09:23:37 2026") == want
    assert outside._lstart_epoch("Sat Dec  5 09:23:37 2026") == want
    assert outside._lstart_epoch("Sat Dec 15 09:23:37 2026") == datetime.datetime(
        2026, 12, 15, 9, 23, 37
    ).timestamp()


@pytest.mark.parametrize("text", ["", "Sat  5 Dec 09:23:37 2026", "yesterday", "Sat Dec 5 2026"])
def test_lstart_epoch_of_anything_else_is_none(text):
    assert outside._lstart_epoch(text) is None


def test_same_process_by_start_time_when_the_text_is_in_another_locale(child):
    proc, started = child

    assert not outside.same_process(proc.pid, OTHER_LOCALE)  # the text alone cannot match
    assert not outside.same_process(proc.pid, OTHER_LOCALE, started_at=0.0)
    assert outside.same_process(proc.pid, OTHER_LOCALE, started_at=started)
    assert outside.same_process(proc.pid, OTHER_LOCALE, started_at=started + 4)
    assert not outside.same_process(proc.pid, OTHER_LOCALE, started_at=started + 3600)
    assert not outside.same_process(proc.pid, OTHER_LOCALE, started_at=started - 3600)


def test_same_process_start_time_only_adds_matches(child):
    proc, started = child
    text = outside.proc_start(proc.pid)

    assert outside.same_process(proc.pid, text, started_at=started + 3600)  # the text matches
    # A stand-in for `ps` is the whole answer: the real one is not asked.
    assert not outside.same_process(proc.pid, OTHER_LOCALE, ps=_ps({}), started_at=started)
    assert not outside.same_process(2**22 + 12345, OTHER_LOCALE, started_at=started)  # no process


def test_open_sessions_carries_the_start_time_and_trusts_it_over_the_locale(tmp_path, child):
    proc, started = child
    _record(tmp_path, proc.pid, procStart=OTHER_LOCALE, startedAt=int((started + 2) * 1000))
    _record(tmp_path, 2**22 + 12345, startedAt=None)  # no process
    _record(tmp_path, os.getpid(), procStart=OTHER_LOCALE, startedAt=int((started - 3600) * 1000))

    (session,) = outside.open_sessions(tmp_path)

    assert session.pid == proc.pid
    assert session.proc_start == "Sat 5 Dec 09:23:37 2026"
    assert session.started_at == pytest.approx(started + 2)


@pytest.mark.parametrize("started_at", [None, "soon", True])
def test_open_session_without_a_usable_start_time_has_zero(tmp_path, started_at):
    _record(tmp_path, 100, startedAt=started_at)

    (session,) = outside.open_sessions(tmp_path, ps=_ps({100: STARTED_COLLAPSED}))

    assert session.started_at == 0.0


def test_watch_trusts_the_records_start_time_over_the_locale(tmp_path, child):
    proc, started = child
    hold = _hold(pid=proc.pid, proc_start="Sat 5 Dec 09:23:37 2026")
    _record(
        tmp_path, proc.pid, procStart=OTHER_LOCALE, status="idle", startedAt=int((started + 2) * 1000)
    )

    seen = outside.watch(hold, tmp_path)

    assert seen == Watched(OutsideStatus.IDLE, "idle", "sid-" + str(proc.pid))


def test_watch_a_record_of_another_process_is_not_gone(tmp_path, child):
    # A stale record whose pid another process has now: lanes cannot tell it is the session (the
    # record itself says another start time), so it waits rather than resumes.
    proc, started = child
    hold = _hold(pid=proc.pid, proc_start="Sat 5 Dec 09:23:37 2026", started_at=started)
    _record(
        tmp_path, proc.pid, procStart=OTHER_LOCALE, startedAt=int((started - 3600) * 1000)
    )

    assert outside.watch(hold, tmp_path) == Watched(OutsideStatus.BUSY, "", hold.session_id)


def test_watch_without_a_record_uses_the_holds_start_time(tmp_path, child):
    proc, started = child
    same = _hold(pid=proc.pid, proc_start=OTHER_LOCALE, started_at=started + 2)
    reused = _hold(pid=proc.pid, proc_start=OTHER_LOCALE, started_at=started - 3600)
    unknown = _hold(pid=proc.pid, proc_start=OTHER_LOCALE)

    # The record is gone but the very process is alive: it is exiting, or lanes looks in the wrong
    # folder. Either way the conversation is not free.
    assert outside.watch(same, tmp_path) == Watched(OutsideStatus.BUSY, "", same.session_id)
    # The pid is another process now: the session has exited.
    assert outside.watch(reused, tmp_path) == Watched(OutsideStatus.GONE, "", reused.session_id)
    assert outside.watch(unknown, tmp_path) == Watched(OutsideStatus.GONE, "", unknown.session_id)


def test_watch_a_missing_record_of_the_same_live_process_is_not_gone(tmp_path):
    hold = _hold()

    seen = _watch(hold, tmp_path, _ps({100: STARTED_COLLAPSED}))

    assert seen == Watched(OutsideStatus.BUSY, "", hold.session_id)


def test_close_signals_by_start_time_when_the_text_is_in_another_locale(child):
    proc, started = child
    sent = []

    def kill(pid, sig):
        sent.append((pid, sig))

    assert outside.close(proc.pid, OTHER_LOCALE, kill=kill) is False
    assert sent == []
    assert outside.close(proc.pid, OTHER_LOCALE, kill=kill, started_at=started) is True
    assert sent == [(proc.pid, signal.SIGTERM)]


def test_last_turn_skips_shell_commands_and_task_notices(tmp_path):
    # A `!` shell command the developer ran after the turn, and a background task's notice, are
    # not prompts: the finished turn before them is the last turn.
    transcript = _write(
        tmp_path / "t.jsonl",
        [
            _assistant([_text("built it\nLANES: DONE")]),
            _user("<bash-input>git status</bash-input>"),
            _user("<bash-stdout>nothing to commit</bash-stdout><bash-stderr></bash-stderr>"),
            _user("<task-notification>\n<task-id>b1</task-id>\n</task-notification>"),
        ],
    )

    assert outside.last_turn(transcript) == LastTurn(
        end=TurnEnd.STOP, message="built it\nLANES: DONE"
    )
