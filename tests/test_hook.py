import json
import shlex
import sys
import time
from datetime import datetime

import pytest

from lanes import hook, inbox
from lanes.judge import Judgement
from lanes.machine import Event, EventKind
from lanes.protocol import BLOCK_REASON, JUDGED_BLOCK_REASON, Verdict


def _env(tmp_path, **over):
    env = {
        "LANES_LANE": "alpha",
        "LANES_STATE_DIR": str(tmp_path),
        "LANES_PROTOCOL": "1",
    }
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def _stop(**fields):
    return json.dumps({"session_id": "s1", "stop_hook_active": False, "background_tasks": [], **fields})


def _events(tmp_path) -> list[Event]:
    return [Event.from_json(d) for d in inbox.drain(tmp_path)]


def _log(tmp_path) -> str:
    path = tmp_path / "hook-errors.log"
    return path.read_text() if path.exists() else ""


def _judge_log(tmp_path) -> list[str]:
    path = tmp_path / "judge.log"
    return path.read_text().splitlines() if path.exists() else []


def _inbox_files(tmp_path) -> list[str]:
    d = tmp_path / "inbox"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


# --- Stop and the block rule ---


def test_stop_with_marker_writes_event_no_output(tmp_path):
    before = time.time()
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="built it\nLANES: DONE"), _env(tmp_path)
    )
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.kind is EventKind.STOP
    assert ev.lane == "alpha"
    assert ev.session_id == "s1"
    assert ev.message == "built it\nLANES: DONE"
    assert ev.stop_hook_active is False
    assert ev.background_tasks == 0
    assert before <= ev.ts <= time.time()


def test_event_file_is_tagged_as_event(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message="LANES: DONE"), _env(tmp_path))
    (d,) = inbox.drain(tmp_path)
    assert d["type"] == "event"
    assert d["kind"] == "stop"


@pytest.mark.parametrize(
    "message",
    ["**LANES: DONE**", "`LANES: DONE`", "LANES: DONE.", "lanes: done", "all good\nLANES: DONE   \n"],
)
def test_marker_formatting_drift_still_counts_as_a_marker(tmp_path, message):
    code, out = hook.run_hook("Stop", _stop(last_assistant_message=message), _env(tmp_path))
    assert (code, out) == (0, "")
    assert len(_events(tmp_path)) == 1


@pytest.mark.parametrize("marker", ["LANES: DONE", "LANES: NOTHING TO DO", "LANES: WAITING"])
def test_every_marker_writes_the_event(tmp_path, marker):
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message=f"text\n{marker}"), _env(tmp_path)
    )
    assert (code, out) == (0, "")
    assert len(_events(tmp_path)) == 1


def test_stop_without_marker_blocks_and_writes_nothing(tmp_path):
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="should I continue?"), _env(tmp_path)
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["decision"] == "block"
    assert payload["reason"] == BLOCK_REASON
    assert set(payload) == {"decision", "reason"}
    assert _inbox_files(tmp_path) == []


def test_stop_with_missing_message_blocks(tmp_path):
    code, out = hook.run_hook("Stop", _stop(), _env(tmp_path))
    assert code == 0 and json.loads(out)["decision"] == "block"
    assert _inbox_files(tmp_path) == []


def test_stop_hook_active_never_blocks(tmp_path):
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="no marker", stop_hook_active=True), _env(tmp_path)
    )
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.stop_hook_active is True
    assert ev.message == "no marker"


def test_manager_never_blocks(tmp_path):
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="chatting"), _env(tmp_path, LANES_LANE="manager")
    )
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.lane == "manager"


def test_done_pattern_env_prevents_block(tmp_path):
    env = _env(tmp_path, LANES_DONE_PATTERN=r"^All tasks complete")
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="All tasks complete.\nbye"), env
    )
    assert (code, out) == (0, "")
    assert len(_events(tmp_path)) == 1


def test_done_pattern_is_multiline(tmp_path):
    env = _env(tmp_path, LANES_DONE_PATTERN=r"^SHIPPED$")
    code, out = hook.run_hook("Stop", _stop(last_assistant_message="a\nSHIPPED\nb"), env)
    assert (code, out) == (0, "")


def test_done_pattern_that_does_not_match_still_blocks(tmp_path):
    env = _env(tmp_path, LANES_DONE_PATTERN=r"^SHIPPED$")
    code, out = hook.run_hook("Stop", _stop(last_assistant_message="nothing"), env)
    assert json.loads(out)["decision"] == "block"


def test_invalid_done_pattern_is_logged_and_treated_as_no_pattern(tmp_path):
    env = _env(tmp_path, LANES_DONE_PATTERN="([unclosed")
    code, out = hook.run_hook("Stop", _stop(last_assistant_message="x\nLANES: DONE"), env)
    assert (code, out) == (0, "")
    assert len(_events(tmp_path)) == 1  # the Stop event is not lost
    lines = _log(tmp_path).splitlines()
    assert len(lines) == 1 and "LANES_DONE_PATTERN" in lines[0]


def test_invalid_done_pattern_without_marker_blocks(tmp_path):
    env = _env(tmp_path, LANES_DONE_PATTERN="([unclosed")
    code, out = hook.run_hook("Stop", _stop(last_assistant_message="no marker"), env)
    assert code == 0 and json.loads(out)["decision"] == "block"
    assert _inbox_files(tmp_path) == []


def test_protocol_off_never_blocks(tmp_path):
    for protocol in (None, "0", ""):
        code, out = hook.run_hook(
            "Stop",
            _stop(last_assistant_message="no marker"),
            _env(tmp_path, LANES_PROTOCOL=protocol),
        )
        assert (code, out) == (0, "")
    assert len(_events(tmp_path)) == 3


def test_background_tasks_never_blocks(tmp_path):
    code, out = hook.run_hook(
        "Stop",
        _stop(last_assistant_message="waiting on tasks", background_tasks=[{"id": 1}, {"id": 2}]),
        _env(tmp_path),
    )
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.background_tasks == 2


@pytest.mark.parametrize("tasks", [3, {}, "running", True])
def test_background_tasks_that_is_not_a_list_means_tasks_may_be_running(tmp_path, tasks):
    code, out = hook.run_hook(
        "Stop",
        _stop(last_assistant_message="no marker", background_tasks=tasks),
        _env(tmp_path, LANES_PROTOCOL="1"),
    )
    assert (code, out) == (0, "")  # not blocked
    (ev,) = _events(tmp_path)  # and the event is written
    assert ev.background_tasks == 1
    assert _log(tmp_path) == ""


def test_background_tasks_null_counts_as_none(tmp_path):
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="no marker", background_tasks=None), _env(tmp_path)
    )
    assert code == 0 and json.loads(out)["decision"] == "block"


def test_stop_tolerates_odd_field_types(tmp_path):
    payload = json.dumps(
        {
            "session_id": 7,
            "last_assistant_message": ["not", "text"],
            "stop_hook_active": "yes",
            "background_tasks": 3,
        }
    )
    code, out = hook.run_hook("Stop", payload, _env(tmp_path, LANES_PROTOCOL="0"))
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.message == ""
    assert ev.background_tasks == 1
    assert ev.session_id is None
    assert _log(tmp_path) == ""


# --- the other four events ---


@pytest.mark.parametrize(
    ("name", "stdin", "kind", "expected"),
    [
        ("Stop", {"last_assistant_message": "LANES: DONE"}, EventKind.STOP, {"message": "LANES: DONE"}),
        (
            "StopFailure",
            {"error": "rate_limit", "last_assistant_message": "limit hit"},
            EventKind.STOP_FAILURE,
            {"error": "rate_limit", "message": "limit hit"},
        ),
        ("StopFailure", {"error": "rate_limit"}, EventKind.STOP_FAILURE, {"error": "rate_limit", "message": ""}),
        ("SessionStart", {"source": "clear"}, EventKind.SESSION_START, {"source": "clear"}),
        ("UserPromptSubmit", {"prompt": "go on"}, EventKind.PROMPT_SUBMIT, {"prompt": "go on"}),
        (
            "Notification",
            {"message": "needs input", "notification_type": "elicitation_dialog"},
            EventKind.NOTIFICATION,
            {"message": "needs input", "notification_type": "elicitation_dialog"},
        ),
    ],
)
def test_each_event_name_maps(tmp_path, name, stdin, kind, expected):
    stdin = {"session_id": "sess-9", **stdin}
    code, out = hook.run_hook(name, json.dumps(stdin), _env(tmp_path))
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.kind is kind
    assert ev.lane == "alpha"
    assert ev.session_id == "sess-9"
    for field, value in expected.items():
        assert getattr(ev, field) == value
    # Fields that belong to other events stay at their defaults.
    defaults = Event(kind=kind, lane="alpha", ts=0.0)
    for field in ("source", "error", "prompt", "notification_type", "message"):
        if field not in expected:
            assert getattr(ev, field) == getattr(defaults, field)


def test_missing_optional_fields_default(tmp_path):
    hook.run_hook("SessionStart", "{}", _env(tmp_path))
    (ev,) = _events(tmp_path)
    assert ev.session_id is None
    assert ev.source is None


def test_session_start_without_marker_never_blocks(tmp_path):
    code, out = hook.run_hook("SessionStart", json.dumps({"source": "startup"}), _env(tmp_path))
    assert (code, out) == (0, "")


def test_session_start_carries_transcript_path(tmp_path):
    payload = {
        "session_id": "s9",
        "source": "resume",
        "transcript_path": "/claude/projects/p/s9.jsonl",
    }
    code, out = hook.run_hook("SessionStart", json.dumps(payload), _env(tmp_path))
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.transcript_path == "/claude/projects/p/s9.jsonl"
    assert ev.source == "resume"


def test_transcript_path_is_none_when_absent_or_not_text(tmp_path):
    hook.run_hook("SessionStart", json.dumps({"source": "startup"}), _env(tmp_path))
    hook.run_hook(
        "SessionStart", json.dumps({"source": "startup", "transcript_path": 5}), _env(tmp_path)
    )
    assert [ev.transcript_path for ev in _events(tmp_path)] == [None, None]


# --- a replayed Stop of a session lanes took over ---


def test_takeover_stop_is_never_blocked(tmp_path):
    env = _env(tmp_path, LANES_TAKEOVER="1")
    code, out = hook.run_hook("Stop", _stop(last_assistant_message="should I continue?"), env)
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.kind is EventKind.STOP
    assert ev.taken_over is True
    assert ev.verdict is Verdict.UNJUDGED
    assert ev.message == "should I continue?"
    assert not (tmp_path / "blocked").exists()  # nothing is stashed


def test_takeover_stop_failure_is_marked(tmp_path):
    env = _env(tmp_path, LANES_TAKEOVER="1")
    payload = {"session_id": "s1", "error": "server_error", "last_assistant_message": "API Error"}
    code, out = hook.run_hook("StopFailure", json.dumps(payload), env)
    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.kind is EventKind.STOP_FAILURE
    assert ev.taken_over is True
    assert ev.error == "server_error"


def test_a_stop_without_the_takeover_variable_is_not_marked(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message="LANES: DONE"), _env(tmp_path))
    hook.run_hook(
        "StopFailure", json.dumps({"error": "rate_limit"}), _env(tmp_path, LANES_TAKEOVER="0")
    )
    assert [ev.taken_over for ev in _events(tmp_path)] == [False, False]


def test_only_stops_are_marked_taken_over(tmp_path):
    env = _env(tmp_path, LANES_TAKEOVER="1")
    hook.run_hook("SessionStart", json.dumps({"source": "resume"}), env)
    hook.run_hook("UserPromptSubmit", json.dumps({"prompt": "go"}), env)
    assert [ev.taken_over for ev in _events(tmp_path)] == [False, False]


def test_unknown_event_name_is_noop(tmp_path):
    code, out = hook.run_hook("PreToolUse", _stop(), _env(tmp_path))
    assert (code, out) == (0, "")
    assert _inbox_files(tmp_path) == []
    assert _log(tmp_path) == ""


# --- never break a session ---


def test_no_lane_env_is_noop(tmp_path):
    for env in (
        {"LANES_STATE_DIR": str(tmp_path), "LANES_PROTOCOL": "1"},
        {"LANES_STATE_DIR": str(tmp_path), "LANES_LANE": ""},
    ):
        code, out = hook.run_hook("Stop", _stop(last_assistant_message="x"), env)
        assert (code, out) == (0, "")
    assert _inbox_files(tmp_path) == []
    assert not (tmp_path / "hook-errors.log").exists()
    assert list(tmp_path.iterdir()) == []  # not even a log, not even a directory


def test_no_lane_env_with_malformed_stdin_writes_nothing(tmp_path):
    code, out = hook.run_hook("Stop", "{nope", {"LANES_STATE_DIR": str(tmp_path)})
    assert (code, out) == (0, "")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("stdin", ["", "{not json", "[1, 2]", '"text"', "null", "42"])
def test_malformed_stdin_is_noop_and_logged(tmp_path, stdin):
    code, out = hook.run_hook("Stop", stdin, _env(tmp_path))
    assert (code, out) == (0, "")
    assert _inbox_files(tmp_path) == []
    lines = _log(tmp_path).splitlines()
    assert len(lines) == 1
    assert "Stop" in lines[0]


def test_unexpected_exception_is_logged_with_traceback_and_swallowed(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(hook.inbox, "write_event", boom)
    code, out = hook.run_hook("Stop", _stop(last_assistant_message="LANES: DONE"), _env(tmp_path))
    assert (code, out) == (0, "")
    log = _log(tmp_path)
    assert "Traceback" in log
    assert "RuntimeError: disk on fire" in log
    assert log.startswith("20")  # an ISO timestamp leads the entry


def test_log_failure_does_not_escape(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("first")

    monkeypatch.setattr(hook.inbox, "write_event", boom)
    # A state dir that is a file: neither the event nor the log can be written.
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="LANES: DONE"), _env(tmp_path, LANES_STATE_DIR=str(blocker))
    )
    assert (code, out) == (0, "")


def test_unwritable_state_dir_is_swallowed(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    env = _env(tmp_path, LANES_STATE_DIR=str(blocker / "state"))
    code, out = hook.run_hook("Stop", _stop(last_assistant_message="LANES: DONE"), env)
    assert (code, out) == (0, "")


def test_unset_state_dir_logs_to_the_default_location(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.delenv("LANES_STATE_DIR", raising=False)
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="LANES: DONE"), {"LANES_LANE": "alpha"}
    )
    assert (code, out) == (0, "")
    log = home / ".local" / "state" / "lanes" / "hook-errors.log"
    assert log.exists()
    assert "LANES_STATE_DIR" in log.read_text()


def test_unset_state_dir_and_malformed_stdin_logs_to_the_default_location(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.delenv("LANES_STATE_DIR", raising=False)
    code, out = hook.run_hook("Stop", "garbage", {"LANES_LANE": "alpha"})
    assert (code, out) == (0, "")
    assert (home / ".local" / "state" / "lanes" / "hook-errors.log").exists()


# --- the judge ---


class FakeJudge:
    """A stand-in for `judge.judge`: records each call and answers with one fixed Judgement."""

    def __init__(self, verdict: Verdict = Verdict.UNJUDGED, reason: str = "fake reason", raises=None):
        self.answer = Judgement(verdict, reason)
        self.raises = raises
        self.calls: list[dict] = []

    def __call__(self, message, claude, model, done_pattern, cwd, **extra):
        self.calls.append(
            {"message": message, "claude": claude, "model": model, "done_pattern": done_pattern, "cwd": cwd, **extra}
        )
        if self.raises is not None:
            raise self.raises
        return self.answer


def _judged_env(tmp_path, **over):
    return _env(tmp_path, **{"LANES_JUDGE": "1", "LANES_JUDGE_MODEL": "haiku", "LANES_CLAUDE": "claude", **over})


def _hook(tmp_path, judge, message="x", env=None, **fields):
    env = _judged_env(tmp_path) if env is None else env
    return hook.run_hook("Stop", _stop(last_assistant_message=message, **fields), env, judge_fn=judge)


def test_the_judge_is_called_with_the_message_the_env_and_the_state_dir(tmp_path):
    judge = FakeJudge(Verdict.DONE)
    env = _judged_env(
        tmp_path,
        LANES_JUDGE_MODEL="claude-haiku-9",
        LANES_CLAUDE="'/opt/my tools/claude' --verbose",
        LANES_DONE_PATTERN=r"^Queue: started",
    )

    _hook(tmp_path, judge, "Committed 1.txt; all done.", env)

    (call,) = judge.calls
    assert call["message"] == "Committed 1.txt; all done."
    assert call["claude"] == ["/opt/my tools/claude", "--verbose"]
    assert call["model"] == "claude-haiku-9"
    assert call["done_pattern"] == r"^Queue: started"
    assert call["cwd"] == tmp_path


@pytest.mark.parametrize(("protocol", "expected"), [("1", True), ("0", False), ("", False), (None, False)])
def test_the_judge_is_told_whether_the_run_was_asked_for_markers(tmp_path, protocol, expected):
    judge = FakeJudge(Verdict.DONE)

    _hook(tmp_path, judge, env=_judged_env(tmp_path, LANES_PROTOCOL=protocol))

    (call,) = judge.calls
    assert call["protocol"] is expected


def test_the_judge_defaults_to_claude_and_haiku_and_no_pattern(tmp_path):
    judge = FakeJudge(Verdict.DONE)

    _hook(tmp_path, judge, env=_env(tmp_path, LANES_JUDGE="1"))

    (call,) = judge.calls
    assert call["claude"] == ["claude"]
    assert call["model"] == "haiku"
    assert call["done_pattern"] is None


@pytest.mark.parametrize("verdict", [Verdict.DONE, Verdict.NOTHING_TO_DO])
def test_a_finished_or_idle_verdict_never_blocks_even_without_a_marker(tmp_path, verdict):
    judge = FakeJudge(verdict)

    code, out = _hook(tmp_path, judge, "Committed 1.txt; all done.")

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.verdict is verdict
    assert ev.message == "Committed 1.txt; all done."
    assert _log(tmp_path) == ""


def test_a_finished_verdict_does_not_block_a_waiting_marker_either(tmp_path):
    # The machine reads the marker (the verdict cannot override it toward DONE); the hook has
    # nothing to ask for, since the run already said it is waiting.
    code, out = _hook(tmp_path, FakeJudge(Verdict.DONE), "Which one?\nLANES: WAITING")

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.DONE


def test_a_waiting_verdict_without_a_marker_blocks_with_the_judged_reason_and_writes_nothing(tmp_path):
    code, out = _hook(tmp_path, FakeJudge(Verdict.WAITING), "should I continue?")

    assert code == 0
    payload = json.loads(out)
    assert payload == {"decision": "block", "reason": JUDGED_BLOCK_REASON}
    assert _inbox_files(tmp_path) == []


@pytest.mark.parametrize("marker", ["LANES: DONE", "LANES: NOTHING TO DO"])
def test_a_waiting_verdict_beats_a_marker_that_says_otherwise(tmp_path, marker):
    code, out = _hook(tmp_path, FakeJudge(Verdict.WAITING), f"Which one?\n{marker}")

    assert json.loads(out) == {"decision": "block", "reason": JUDGED_BLOCK_REASON}
    assert _inbox_files(tmp_path) == []


@pytest.mark.parametrize("message", ["Which one?\nLANES: WAITING", "**LANES: WAITING**", "q\nlanes: waiting.  \n"])
def test_a_waiting_verdict_with_a_waiting_marker_does_not_block(tmp_path, message):
    code, out = _hook(tmp_path, FakeJudge(Verdict.WAITING), message)

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.WAITING


def test_a_waiting_verdict_does_not_block_again_after_a_block(tmp_path):
    code, out = _hook(tmp_path, FakeJudge(Verdict.WAITING), "still unsure", stop_hook_active=True)

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.stop_hook_active is True
    assert ev.verdict is Verdict.WAITING


@pytest.mark.parametrize("protocol", [None, "0", ""])
def test_a_waiting_verdict_with_the_protocol_off_does_not_block_but_is_still_judged(tmp_path, protocol):
    judge = FakeJudge(Verdict.WAITING)

    code, out = _hook(tmp_path, judge, "what now?", env=_judged_env(tmp_path, LANES_PROTOCOL=protocol))

    assert (code, out) == (0, "")
    assert len(judge.calls) == 1
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.WAITING


def test_the_judge_also_runs_on_the_stop_after_a_block(tmp_path):
    judge = FakeJudge(Verdict.WAITING)

    _hook(tmp_path, judge, "q\nLANES: WAITING", stop_hook_active=True)

    assert len(judge.calls) == 1


# --- the judge failing falls back to the markers ---


def test_an_unjudged_stop_without_a_marker_blocks_with_the_marker_reason(tmp_path):
    judge = FakeJudge(Verdict.UNJUDGED, "the judge timed out after 60 seconds")

    code, out = _hook(tmp_path, judge, "should I continue?")

    assert json.loads(out) == {"decision": "block", "reason": BLOCK_REASON}
    assert _inbox_files(tmp_path) == []


@pytest.mark.parametrize("marker", ["LANES: DONE", "LANES: NOTHING TO DO", "LANES: WAITING"])
def test_an_unjudged_stop_with_a_marker_does_not_block_and_the_event_is_unjudged(tmp_path, marker):
    code, out = _hook(tmp_path, FakeJudge(Verdict.UNJUDGED), f"text\n{marker}")

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.UNJUDGED


def test_an_unjudged_stop_matching_the_done_pattern_does_not_block(tmp_path):
    env = _judged_env(tmp_path, LANES_DONE_PATTERN=r"^All tasks complete")

    code, out = _hook(tmp_path, FakeJudge(Verdict.UNJUDGED), "All tasks complete.\nbye", env)

    assert (code, out) == (0, "")
    assert len(_events(tmp_path)) == 1


def test_an_unjudged_stop_with_stop_hook_active_never_blocks(tmp_path):
    code, out = _hook(tmp_path, FakeJudge(Verdict.UNJUDGED), "no marker", stop_hook_active=True)

    assert (code, out) == (0, "")
    assert len(_events(tmp_path)) == 1


def test_an_unjudged_stop_with_the_protocol_off_never_blocks(tmp_path):
    env = _judged_env(tmp_path, LANES_PROTOCOL="0")

    code, out = _hook(tmp_path, FakeJudge(Verdict.UNJUDGED), "no marker", env)

    assert (code, out) == (0, "")
    assert len(_events(tmp_path)) == 1


def test_an_unjudged_result_appends_its_reason_to_the_error_log(tmp_path):
    judge = FakeJudge(Verdict.UNJUDGED, "the judge exited 1: Invalid API key")

    _hook(tmp_path, judge, "x\nLANES: DONE")

    (line,) = _log(tmp_path).splitlines()
    assert "the judge exited 1: Invalid API key" in line
    assert line.startswith("20")  # an ISO timestamp leads the entry


def test_a_judged_stop_logs_nothing(tmp_path):
    _hook(tmp_path, FakeJudge(Verdict.DONE, "finished"), "x")

    assert _log(tmp_path) == ""


def test_a_judge_that_raises_anyway_is_unjudged_and_logged_and_the_event_is_not_lost(tmp_path):
    judge = FakeJudge(raises=RuntimeError("judge exploded"))

    code, out = _hook(tmp_path, judge, "x\nLANES: DONE")

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.UNJUDGED
    assert "judge exploded" in _log(tmp_path)


def test_a_judge_that_raises_without_a_marker_falls_back_to_the_block(tmp_path):
    code, out = _hook(tmp_path, FakeJudge(raises=RuntimeError("boom")), "no marker")

    assert json.loads(out)["reason"] == BLOCK_REASON
    assert _inbox_files(tmp_path) == []


def test_an_unparsable_claude_command_is_unjudged_and_logged(tmp_path):
    judge = FakeJudge(Verdict.DONE)
    env = _judged_env(tmp_path, LANES_CLAUDE="'unclosed")

    code, out = _hook(tmp_path, judge, "x\nLANES: DONE", env)

    assert (code, out) == (0, "")
    assert judge.calls == []
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.UNJUDGED
    assert "LANES_CLAUDE" in _log(tmp_path)


# --- a blank message is never sent to the judge ---


@pytest.mark.parametrize("message", ["", " ", "\n\n", "  \t\n  "])
def test_a_blank_message_is_never_judged_and_nothing_is_logged(tmp_path, message):
    judge = FakeJudge(Verdict.DONE)

    code, out = _hook(tmp_path, judge, message, stop_hook_active=True)

    assert (code, out) == (0, "")
    assert judge.calls == []
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.UNJUDGED
    assert _log(tmp_path) == ""
    assert _judge_log(tmp_path) == []


def test_a_missing_message_is_never_judged_and_falls_back_to_the_marker_block(tmp_path):
    judge = FakeJudge(Verdict.DONE)

    code, out = hook.run_hook("Stop", _stop(), _judged_env(tmp_path), judge_fn=judge)

    assert json.loads(out)["reason"] == BLOCK_REASON  # today's rule: no marker, so ask
    assert judge.calls == []
    assert _log(tmp_path) == ""
    assert _judge_log(tmp_path) == []


def test_a_message_with_any_text_is_still_judged(tmp_path):
    judge = FakeJudge(Verdict.DONE)

    _hook(tmp_path, judge, "  ok  ")

    assert len(judge.calls) == 1


# --- judge.log: one line per judged stop ---


def _parse(line: str) -> tuple[datetime, str, str, str]:
    stamp, lane, verdict, reason = line.split(" ", 3)
    return datetime.fromisoformat(stamp), lane, verdict, reason


@pytest.mark.parametrize("verdict", [Verdict.DONE, Verdict.NOTHING_TO_DO, Verdict.WAITING])
def test_a_judged_stop_appends_one_line_with_time_lane_verdict_and_reason(tmp_path, verdict):
    before = datetime.now().astimezone().replace(microsecond=0)

    _hook(tmp_path, FakeJudge(verdict, "it said so"), "x\nLANES: WAITING")

    (line,) = _judge_log(tmp_path)
    stamp, lane, shown, reason = _parse(line)
    assert stamp.tzinfo is not None and before <= stamp <= datetime.now().astimezone()
    assert (lane, shown, reason) == ("alpha", verdict.value, "it said so")


def test_a_judged_stop_with_an_empty_reason_still_has_four_fields(tmp_path):
    _hook(tmp_path, FakeJudge(Verdict.DONE, ""), "x\nLANES: DONE")

    (line,) = _judge_log(tmp_path)
    assert _parse(line)[1:] == ("alpha", "DONE", "-")


def test_an_unjudged_stop_is_logged_too_with_the_failure_as_its_reason(tmp_path):
    _hook(tmp_path, FakeJudge(Verdict.UNJUDGED, "the judge timed out after 60 seconds"), "x\nLANES: DONE")

    (line,) = _judge_log(tmp_path)
    assert _parse(line)[1:] == ("alpha", "UNJUDGED", "the judge timed out after 60 seconds")


def test_a_blocked_stop_is_logged_because_it_was_judged(tmp_path):
    code, out = _hook(tmp_path, FakeJudge(Verdict.WAITING, "asks a question"), "should I continue?")

    assert json.loads(out)["decision"] == "block"
    (line,) = _judge_log(tmp_path)
    assert _parse(line)[1:] == ("alpha", "WAITING", "asks a question")


def test_a_judge_that_raises_is_logged_as_unjudged_with_the_exception(tmp_path):
    _hook(tmp_path, FakeJudge(raises=RuntimeError("judge exploded")), "x\nLANES: DONE")

    (line,) = _judge_log(tmp_path)
    _, lane, verdict, reason = _parse(line)
    assert (lane, verdict) == ("alpha", "UNJUDGED")
    assert "RuntimeError" in reason and "judge exploded" in reason


def test_an_unparsable_claude_command_is_logged_as_unjudged(tmp_path):
    _hook(tmp_path, FakeJudge(Verdict.DONE), "x", env=_judged_env(tmp_path, LANES_CLAUDE="'unclosed"))

    (line,) = _judge_log(tmp_path)
    assert _parse(line)[2] == "UNJUDGED" and "LANES_CLAUDE" in line


def test_every_judged_stop_adds_a_line_in_order(tmp_path):
    _hook(tmp_path, FakeJudge(Verdict.WAITING, "first"), "q")  # blocked
    _hook(tmp_path, FakeJudge(Verdict.WAITING, "second"), "q\nLANES: WAITING", stop_hook_active=True)
    _hook(tmp_path, FakeJudge(Verdict.DONE, "third"), "all done")

    lines = [_parse(line) for line in _judge_log(tmp_path)]
    assert [(v, r) for _, _, v, r in lines] == [("WAITING", "first"), ("WAITING", "second"), ("DONE", "third")]
    assert [stamp for stamp, *_ in lines] == sorted(stamp for stamp, *_ in lines)


def test_a_reason_with_line_breaks_stays_on_one_line(tmp_path):
    _hook(tmp_path, FakeJudge(Verdict.DONE, "line one\nline  two\r\n"), "x")

    (line,) = _judge_log(tmp_path)
    assert _parse(line)[3] == "line one line two"
    assert (tmp_path / "judge.log").read_text().count("\n") == 1


def test_a_lane_stop_is_logged_under_its_own_lane(tmp_path):
    _hook(tmp_path, FakeJudge(Verdict.DONE), "x", env=_judged_env(tmp_path, LANES_LANE="beta-impl"))

    (line,) = _judge_log(tmp_path)
    assert _parse(line)[1] == "beta-impl"


def test_a_judge_log_that_cannot_be_written_never_breaks_the_hook(tmp_path):
    (tmp_path / "judge.log").mkdir()  # opening it for append fails

    code, out = _hook(tmp_path, FakeJudge(Verdict.DONE), "x")

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.DONE  # the Stop is still recorded


def test_a_judge_log_that_cannot_be_written_still_lets_a_block_through(tmp_path):
    (tmp_path / "judge.log").mkdir()

    code, out = _hook(tmp_path, FakeJudge(Verdict.WAITING), "should I continue?")

    assert json.loads(out)["reason"] == JUDGED_BLOCK_REASON


# --- when the judge is not asked ---


@pytest.mark.parametrize("flag", [None, "0", "", "true", "yes"])
def test_the_judge_runs_only_when_lanes_judge_is_exactly_1(tmp_path, flag):
    judge = FakeJudge(Verdict.DONE)
    env = _env(tmp_path, LANES_JUDGE=flag, LANES_CLAUDE="claude")

    code, out = _hook(tmp_path, judge, "no marker", env)

    assert judge.calls == []
    assert json.loads(out)["reason"] == BLOCK_REASON  # today's rule, unchanged
    assert _inbox_files(tmp_path) == []
    assert _judge_log(tmp_path) == []


def test_judge_off_with_a_marker_writes_an_unjudged_event(tmp_path):
    judge = FakeJudge(Verdict.WAITING)

    code, out = _hook(tmp_path, judge, "x\nLANES: DONE", env=_env(tmp_path, LANES_JUDGE="0"))

    assert (code, out) == (0, "")
    assert judge.calls == []
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.UNJUDGED
    assert _judge_log(tmp_path) == []


def test_background_tasks_are_never_judged_and_never_blocked(tmp_path):
    judge = FakeJudge(Verdict.WAITING)

    code, out = _hook(tmp_path, judge, "waiting on tasks", background_tasks=[{"id": 1}])

    assert (code, out) == (0, "")
    assert judge.calls == []
    (ev,) = _events(tmp_path)
    assert ev.background_tasks == 1
    assert ev.verdict is Verdict.UNJUDGED
    assert _judge_log(tmp_path) == []


def test_the_manager_is_never_judged_and_never_blocked(tmp_path):
    judge = FakeJudge(Verdict.WAITING)

    code, out = _hook(tmp_path, judge, "chatting", env=_judged_env(tmp_path, LANES_LANE="manager"))

    assert (code, out) == (0, "")
    assert judge.calls == []
    (ev,) = _events(tmp_path)
    assert ev.lane == "manager"
    assert ev.verdict is Verdict.UNJUDGED
    assert _judge_log(tmp_path) == []


@pytest.mark.parametrize(
    ("name", "stdin"),
    [
        ("StopFailure", {"error": "rate_limit", "last_assistant_message": "limit"}),
        ("SessionStart", {"source": "startup"}),
        ("UserPromptSubmit", {"prompt": "go"}),
        ("Notification", {"message": "needs input", "notification_type": "elicitation_dialog"}),
    ],
)
def test_other_events_are_never_judged(tmp_path, name, stdin):
    judge = FakeJudge(Verdict.WAITING)

    code, out = hook.run_hook(name, json.dumps(stdin), _judged_env(tmp_path), judge_fn=judge)

    assert (code, out) == (0, "")
    assert judge.calls == []
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.UNJUDGED
    assert _judge_log(tmp_path) == []


def test_a_malformed_stop_is_not_judged(tmp_path):
    judge = FakeJudge(Verdict.DONE)

    code, out = hook.run_hook("Stop", "{nope", _judged_env(tmp_path), judge_fn=judge)

    assert (code, out) == (0, "")
    assert judge.calls == []


def test_a_stop_without_a_lane_is_not_judged(tmp_path):
    judge = FakeJudge(Verdict.DONE)

    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="x"), {"LANES_STATE_DIR": str(tmp_path), "LANES_JUDGE": "1"}, judge_fn=judge
    )

    assert (code, out) == (0, "")
    assert judge.calls == []
    assert list(tmp_path.iterdir()) == []


# --- the real judge, end to end through a stand-in executable ---


def _stand_in_claude(tmp_path, body: str) -> str:
    """A `claude` that reads stdin and answers the judge's call with `body`'s printout."""
    script = tmp_path / "claude-stand-in.py"
    script.write_text(f"import sys\nsys.stdin.read()\n{body}\n")
    return shlex.join([sys.executable, str(script)])


def test_the_default_judge_is_the_real_one(tmp_path):
    answer = {"is_error": False, "structured_output": {"verdict": "DONE", "reason": "finished"}}
    claude = _stand_in_claude(tmp_path, f"print({json.dumps(json.dumps(answer))})")
    env = {**_env(tmp_path), "LANES_JUDGE": "1", "LANES_CLAUDE": claude}

    code, out = hook.run_hook("Stop", _stop(last_assistant_message="all done, no marker"), env)

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.verdict is Verdict.DONE


def test_the_default_judge_failing_falls_back_to_the_markers(tmp_path):
    claude = _stand_in_claude(tmp_path, "sys.exit(3)")
    env = {**_env(tmp_path), "LANES_JUDGE": "1", "LANES_CLAUDE": claude}

    code, out = hook.run_hook("Stop", _stop(last_assistant_message="no marker"), env)

    assert json.loads(out)["reason"] == BLOCK_REASON
    assert "exit" in _log(tmp_path)


# --- the blocked message survives into the continuation ---


def _stash(tmp_path, lane="alpha"):
    return tmp_path / "blocked" / f"{lane}.md"


REPORT = "Built it.\nDecisions: kept the old API.\nQueue: started with 0 open, closed 1, opened 0"


def test_a_block_stashes_the_blocked_message_and_still_writes_no_event(tmp_path):
    code, out = hook.run_hook("Stop", _stop(last_assistant_message=REPORT), _env(tmp_path))

    assert json.loads(out)["decision"] == "block"
    assert _stash(tmp_path).read_text(encoding="utf-8") == REPORT
    assert [p.name for p in (tmp_path / "blocked").iterdir()] == ["alpha.md"]  # no .tmp left behind
    assert _inbox_files(tmp_path) == []


def test_a_judged_block_stashes_the_blocked_message_too(tmp_path):
    code, out = _hook(tmp_path, FakeJudge(Verdict.WAITING), REPORT)

    assert json.loads(out) == {"decision": "block", "reason": JUDGED_BLOCK_REASON}
    assert _stash(tmp_path).read_text(encoding="utf-8") == REPORT


def test_a_second_block_replaces_the_stash(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message="first"), _env(tmp_path))
    hook.run_hook("Stop", _stop(last_assistant_message="second"), _env(tmp_path))

    assert _stash(tmp_path).read_text(encoding="utf-8") == "second"


def test_a_blank_blocked_message_is_not_stashed(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message="  \n"), _env(tmp_path))
    hook.run_hook("Stop", _stop(), _env(tmp_path))

    assert not _stash(tmp_path).exists()


def test_a_continuation_gets_the_stash_in_front_and_the_stash_is_gone(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message=REPORT), _env(tmp_path))

    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="LANES: DONE", stop_hook_active=True), _env(tmp_path)
    )

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.message == REPORT + "\n\nLANES: DONE"
    assert ev.stop_hook_active is True
    assert not _stash(tmp_path).exists()


def test_a_continuation_without_a_stash_keeps_its_own_message(tmp_path):
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="LANES: DONE", stop_hook_active=True), _env(tmp_path)
    )

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.message == "LANES: DONE"


def test_an_empty_continuation_is_just_the_stash(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message=REPORT), _env(tmp_path))

    hook.run_hook("Stop", _stop(last_assistant_message="", stop_hook_active=True), _env(tmp_path))

    (ev,) = _events(tmp_path)
    assert ev.message == REPORT
    assert not _stash(tmp_path).exists()


def test_a_stop_that_is_not_a_continuation_drops_a_stale_stash_and_ignores_it(tmp_path):
    _stash(tmp_path).parent.mkdir()
    _stash(tmp_path).write_text("a report from a session that crashed", encoding="utf-8")

    code, out = hook.run_hook("Stop", _stop(last_assistant_message="new\nLANES: DONE"), _env(tmp_path))

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.message == "new\nLANES: DONE"
    assert not _stash(tmp_path).exists()


def test_a_stale_stash_is_dropped_even_when_the_new_stop_blocks_and_stashes_again(tmp_path):
    _stash(tmp_path).parent.mkdir()
    _stash(tmp_path).write_text("stale", encoding="utf-8")

    hook.run_hook("Stop", _stop(last_assistant_message="fresh, no marker"), _env(tmp_path))

    assert _stash(tmp_path).read_text(encoding="utf-8") == "fresh, no marker"


def test_a_stale_stash_is_dropped_by_a_stop_that_has_background_tasks(tmp_path):
    _stash(tmp_path).parent.mkdir()
    _stash(tmp_path).write_text("stale", encoding="utf-8")

    hook.run_hook("Stop", _stop(last_assistant_message="x", background_tasks=[{"id": 1}]), _env(tmp_path))

    assert not _stash(tmp_path).exists()


def test_the_judge_reads_the_combined_message(tmp_path):
    judge = FakeJudge(Verdict.DONE)
    hook.run_hook("Stop", _stop(last_assistant_message=REPORT), _judged_env(tmp_path), judge_fn=FakeJudge(Verdict.WAITING))

    _hook(tmp_path, judge, "LANES: DONE", stop_hook_active=True)

    (call,) = judge.calls
    assert call["message"] == REPORT + "\n\nLANES: DONE"
    (ev,) = _events(tmp_path)
    assert ev.message == REPORT + "\n\nLANES: DONE"
    assert ev.verdict is Verdict.DONE


def test_stashes_are_per_lane(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message="alpha's report"), _env(tmp_path))
    hook.run_hook("Stop", _stop(last_assistant_message="beta's report"), _env(tmp_path, LANES_LANE="beta"))

    hook.run_hook(
        "Stop", _stop(last_assistant_message="LANES: DONE", stop_hook_active=True), _env(tmp_path, LANES_LANE="beta")
    )

    (ev,) = _events(tmp_path)
    assert ev.lane == "beta" and ev.message == "beta's report\n\nLANES: DONE"
    assert _stash(tmp_path, "alpha").read_text(encoding="utf-8") == "alpha's report"


def test_the_manager_never_gets_a_stash_and_never_touches_one(tmp_path):
    stash = _stash(tmp_path, "manager")
    stash.parent.mkdir()
    stash.write_text("not ours", encoding="utf-8")
    env = _env(tmp_path, LANES_LANE="manager")

    hook.run_hook("Stop", _stop(last_assistant_message="chatting"), env)
    hook.run_hook("Stop", _stop(last_assistant_message="more", stop_hook_active=True), env)

    first, second = _events(tmp_path)
    assert (first.message, second.message) == ("chatting", "more")
    assert stash.read_text(encoding="utf-8") == "not ours"


def test_other_events_never_touch_the_stash(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message=REPORT), _env(tmp_path))

    hook.run_hook("Notification", json.dumps({"message": "hi"}), _env(tmp_path))
    hook.run_hook("UserPromptSubmit", json.dumps({"prompt": "go"}), _env(tmp_path))

    assert _stash(tmp_path).read_text(encoding="utf-8") == REPORT


def test_a_stash_that_cannot_be_written_is_logged_and_the_block_still_happens(tmp_path):
    (tmp_path / "blocked").write_text("a file where the folder should be")

    code, out = hook.run_hook("Stop", _stop(last_assistant_message=REPORT), _env(tmp_path))

    assert code == 0 and json.loads(out)["decision"] == "block"
    assert "blocked" in _log(tmp_path)
    assert _inbox_files(tmp_path) == []


def test_a_stash_that_cannot_be_read_is_logged_and_the_continuation_is_still_recorded(tmp_path):
    _stash(tmp_path).mkdir(parents=True)  # a directory where the file should be

    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="LANES: DONE", stop_hook_active=True), _env(tmp_path)
    )

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.message == "LANES: DONE"
    assert "blocked" in _log(tmp_path)


def test_a_stash_that_is_not_utf8_is_logged_and_the_continuation_is_still_recorded(tmp_path):
    _stash(tmp_path).parent.mkdir()
    _stash(tmp_path).write_bytes(b"\xff\xfe\x00bad")

    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="LANES: DONE", stop_hook_active=True), _env(tmp_path)
    )

    assert (code, out) == (0, "")
    (ev,) = _events(tmp_path)
    assert ev.message == "LANES: DONE"
    assert "blocked" in _log(tmp_path)
    assert not _stash(tmp_path).exists()  # a stash nobody can read does not linger


# --- session crons are not the end of a run ---


def test_session_crons_count_as_background_tasks_and_never_block_or_judge(tmp_path):
    judge = FakeJudge(Verdict.WAITING)

    code, out = _hook(tmp_path, judge, "waiting for my next wakeup", session_crons=[{"id": "c1"}])

    assert (code, out) == (0, "")
    assert judge.calls == []
    (ev,) = _events(tmp_path)
    assert ev.background_tasks == 1
    assert ev.verdict is Verdict.UNJUDGED
    assert _judge_log(tmp_path) == []
    assert not _stash(tmp_path).exists()


def test_session_crons_add_to_the_background_tasks(tmp_path):
    hook.run_hook(
        "Stop",
        _stop(last_assistant_message="x", background_tasks=[{"id": 1}, {"id": 2}], session_crons=[{"id": "c"}] * 3),
        _env(tmp_path),
    )

    (ev,) = _events(tmp_path)
    assert ev.background_tasks == 5


@pytest.mark.parametrize("crons", [3, {}, "every 5m", True])
def test_session_crons_that_is_not_a_list_counts_as_one(tmp_path, crons):
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="no marker", session_crons=crons), _env(tmp_path)
    )

    assert (code, out) == (0, "")  # not blocked
    (ev,) = _events(tmp_path)
    assert ev.background_tasks == 1
    assert _log(tmp_path) == ""


@pytest.mark.parametrize("crons", [None, []])
def test_session_crons_null_or_empty_count_as_none(tmp_path, crons):
    code, out = hook.run_hook(
        "Stop", _stop(last_assistant_message="no marker", session_crons=crons), _env(tmp_path)
    )

    assert code == 0 and json.loads(out)["decision"] == "block"  # nothing scheduled: a normal stop


def test_a_stop_without_session_crons_is_unchanged(tmp_path):
    hook.run_hook("Stop", _stop(last_assistant_message="LANES: DONE", background_tasks=[{"id": 1}]), _env(tmp_path))

    (ev,) = _events(tmp_path)
    assert ev.background_tasks == 1
