"""What `lanes status` knows beyond the saved state: activity, context and what a session is doing."""

import json
import os

import pytest

from lanes import overview
from lanes.overview import Activity

NOW = 1_797_183_000.0


def _touch(path, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    os.utime(path, (mtime, mtime))


# --- last_activity ------------------------------------------------------------------------


def test_last_activity_takes_newest_of_transcript_and_subagents(tmp_path):
    projects = tmp_path / "projects"
    _touch(projects / "-repo" / "s1.jsonl", NOW - 600)
    _touch(projects / "-repo" / "s1" / "subagents" / "agent-a.jsonl", NOW - 100)
    _touch(projects / "-repo" / "s1" / "subagents" / "nested" / "agent-b.jsonl", NOW - 300)
    # Another session's files, and a file that is not a transcript, never count.
    _touch(projects / "-repo" / "s2.jsonl", NOW - 1)
    _touch(projects / "-repo" / "s2" / "subagents" / "agent-c.jsonl", NOW - 2)
    _touch(projects / "-repo" / "s1" / "subagents" / "notes.txt", NOW - 3)

    assert overview.last_activity("s1", projects) == pytest.approx(NOW - 100)

    # The transcript itself can be the newest.
    _touch(projects / "-repo" / "s1.jsonl", NOW - 10)
    assert overview.last_activity("s1", projects) == pytest.approx(NOW - 10)


def test_last_activity_counts_subagents_when_the_transcript_is_old(tmp_path):
    projects = tmp_path / "projects"
    _touch(projects / "-repo" / "s1.jsonl", NOW - 3600)
    _touch(projects / "-repo" / "s1" / "subagents" / "agent-a.jsonl", NOW - 20)

    assert overview.last_activity("s1", projects) == pytest.approx(NOW - 20)


def test_last_activity_finds_the_transcript_in_any_project_folder(tmp_path):
    projects = tmp_path / "projects"
    _touch(projects / "-other" / "s0.jsonl", NOW - 5)
    _touch(projects / "-repo" / "s1.jsonl", NOW - 50)

    assert overview.last_activity("s1", projects) == pytest.approx(NOW - 50)


def test_project_folders_lists_only_the_folders(tmp_path):
    projects = tmp_path / "projects"
    (projects / "-repo").mkdir(parents=True)
    (projects / "-other").mkdir()
    (projects / "stray.txt").write_text("")

    assert sorted(f.name for f in overview.project_folders(projects)) == ["-other", "-repo"]
    assert overview.project_folders(tmp_path / "missing") == []


def test_last_activity_uses_the_folders_it_is_given_instead_of_listing_them(tmp_path):
    projects = tmp_path / "projects"
    _touch(projects / "-repo" / "s1.jsonl", NOW - 50)
    folders = overview.project_folders(projects)

    assert overview.last_activity("s1", projects, folders) == pytest.approx(NOW - 50)
    # `projects_dir` is not read at all when the folders are given.
    assert overview.last_activity("s1", tmp_path / "missing", folders) == pytest.approx(NOW - 50)
    assert overview.last_activity("s1", projects, []) is None


def test_last_activity_none_without_transcript(tmp_path):
    projects = tmp_path / "projects"
    _touch(projects / "-repo" / "other.jsonl", NOW)

    assert overview.last_activity("s1", projects) is None
    assert overview.last_activity("s1", tmp_path / "missing") is None
    assert overview.last_activity("", projects) is None
    assert overview.last_activity("../s1", projects) is None


# --- activity -----------------------------------------------------------------------------


def test_activity_quiet_after_fifteen_minutes():
    assert overview.QUIET_AFTER_SECONDS == 15 * 60
    assert overview.activity("RUNNING", None, NOW - 899, NOW) is Activity.ACTIVE
    assert overview.activity("RUNNING", None, NOW - 900, NOW) is Activity.QUIET


def test_activity_stopping_run_counts_as_running():
    assert overview.activity("STOPPING", "RUNNING", NOW - 10, NOW) is Activity.ACTIVE
    assert overview.activity("STOPPING", "RUNNING", NOW - 1000, NOW) is Activity.QUIET
    assert overview.activity("STOPPING", "WAITING_ON_YOU", NOW - 1000, NOW) is Activity.NOT_RUNNING
    assert overview.activity("STOPPING", None, NOW - 1000, NOW) is Activity.NOT_RUNNING


def test_activity_not_running_for_waiting_lane():
    for state in ("WAITING_ON_YOU", "PAUSED", "STOPPED", "STARTING", "CRASHED", "OUTSIDE", "DONE"):
        assert overview.activity(state, None, NOW - 5000, NOW) is Activity.NOT_RUNNING
        assert overview.activity(state, None, None, NOW) is Activity.NOT_RUNNING


def test_activity_unread_for_running_lane_without_transcript():
    assert overview.activity("RUNNING", None, None, NOW) is Activity.UNREAD
    assert overview.activity("STOPPING", "RUNNING", None, NOW) is Activity.UNREAD


def test_activity_values_are_their_names():
    assert [(a.name, a.value) for a in Activity] == [
        ("ACTIVE", "ACTIVE"),
        ("QUIET", "QUIET"),
        ("UNREAD", "UNREAD"),
        ("NOT_RUNNING", "NOT_RUNNING"),
    ]


# --- context --------------------------------------------------------------------------------


def _context_file(state_dir, lane_id, **fields):
    path = state_dir / "context" / f"{lane_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields))


def test_context_percent_rounds_the_figure_of_the_open_session(tmp_path):
    _context_file(tmp_path, "p-plan", session_id="s1", used_percentage=33.6, at=NOW)

    assert overview.context_percent(tmp_path, "p-plan", "s1") == 34


def test_context_percent_ignores_other_session(tmp_path):
    _context_file(tmp_path, "p-plan", session_id="old", used_percentage=80.0, at=NOW)

    assert overview.context_percent(tmp_path, "p-plan", "new") is None
    assert overview.context_percent(tmp_path, "p-plan", None) is None
    assert overview.context_percent(tmp_path, "p-plan", "") is None


def test_context_percent_ignores_a_file_with_no_session_even_for_no_session(tmp_path):
    _context_file(tmp_path, "p-plan", session_id="", used_percentage=80.0, at=NOW)

    assert overview.context_percent(tmp_path, "p-plan", "") is None


def test_context_percent_none_when_unknown_or_unreadable(tmp_path):
    assert overview.context_percent(tmp_path, "p-plan", "s1") is None  # no file

    _context_file(tmp_path, "p-plan", session_id="s1", used_percentage=None, at=NOW)
    assert overview.context_percent(tmp_path, "p-plan", "s1") is None  # no figure yet

    (tmp_path / "context" / "p-plan.json").write_text("not json")
    assert overview.context_percent(tmp_path, "p-plan", "s1") is None

    (tmp_path / "context" / "p-plan.json").write_text('["s1"]')
    assert overview.context_percent(tmp_path, "p-plan", "s1") is None

    _context_file(tmp_path, "p-plan", session_id="s1", used_percentage="lots", at=NOW)
    assert overview.context_percent(tmp_path, "p-plan", "s1") is None


# --- the manager's session ----------------------------------------------------------------


def test_manager_session_is_the_one_its_status_line_wrote(tmp_path):
    _context_file(tmp_path, "manager", session_id="m1", used_percentage=10.0, at=NOW)

    assert overview.manager_session(tmp_path, NOW - 60) == "m1"
    assert overview.manager_session(tmp_path, NOW) == "m1"


def test_manager_session_ignores_file_older_than_launch(tmp_path):
    _context_file(tmp_path, "manager", session_id="m1", used_percentage=10.0, at=NOW - 60)

    assert overview.manager_session(tmp_path, NOW) is None


def test_manager_session_none_when_nothing_is_known(tmp_path):
    assert overview.manager_session(tmp_path, NOW) is None  # no file
    _context_file(tmp_path, "manager", session_id="m1", used_percentage=10.0, at=NOW)
    assert overview.manager_session(tmp_path, None) is None  # no launch time to compare with

    _context_file(tmp_path, "manager", session_id="", used_percentage=10.0, at=NOW)
    assert overview.manager_session(tmp_path, NOW - 1) is None

    _context_file(tmp_path, "manager", session_id="m1", used_percentage=10.0)
    assert overview.manager_session(tmp_path, NOW - 1) is None  # no time written


# --- session records ----------------------------------------------------------------------


def test_session_records_are_keyed_by_session_id_without_a_process_check(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "111.json").write_text(
        json.dumps({"pid": 111, "sessionId": "s1", "status": "busy", "kind": "interactive"})
    )
    (sessions / "222.json").write_text(json.dumps({"pid": 999999, "sessionId": "s2"}))
    (sessions / "333.json").write_text("not json")
    (sessions / "444.json").write_text(json.dumps({"pid": 444}))  # no session id
    (sessions / "555.json").write_text(json.dumps(["s5"]))
    (sessions / "111.abc.key").write_text("secret")

    records = overview.session_records(sessions)

    assert set(records) == {"s1", "s2"}
    assert records["s1"]["status"] == "busy"


def test_session_records_missing_folder_is_empty(tmp_path):
    assert overview.session_records(tmp_path / "nope") == {}


def test_session_records_prefers_the_newest_record_for_a_session(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    stale = sessions / "100.json"
    fresh = sessions / "050.json"  # sorts first by name, but was written last
    stale.write_text(json.dumps({"pid": 100, "sessionId": "s1", "status": "busy"}))
    fresh.write_text(json.dumps({"pid": 50, "sessionId": "s1", "status": "idle"}))
    os.utime(stale, (NOW - 500, NOW - 500))
    os.utime(fresh, (NOW, NOW))

    assert overview.session_records(sessions)["s1"]["status"] == "idle"
