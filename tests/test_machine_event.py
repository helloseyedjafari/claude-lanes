import json

import pytest

from lanes.machine import Event, EventKind
from lanes.protocol import Verdict


def test_event_json_roundtrip_through_text():
    ev = Event(
        kind=EventKind.STOP,
        lane="app-planner",
        ts=1.5,
        session_id="abc",
        message="built it\nLANES: DONE",
        stop_hook_active=True,
        background_tasks=2,
        source="clear",
        error="rate_limit",
        prompt="go",
        notification_type="elicitation_dialog",
        verdict=Verdict.WAITING,
        transcript_path="/claude/projects/p/s.jsonl",
        taken_over=True,
    )
    back = Event.from_json(json.loads(json.dumps(ev.to_json())))
    assert back == ev
    assert back.kind is EventKind.STOP
    assert back.verdict is Verdict.WAITING


def test_event_from_json_ignores_unknown_keys():
    ev = Event.from_json({"type": "event", "kind": "session_start", "lane": "x", "ts": 2.0})
    assert ev == Event(kind=EventKind.SESSION_START, lane="x", ts=2.0)


@pytest.mark.parametrize("d", [{"lane": "x", "ts": 1.0}, {"kind": "bogus", "lane": "x", "ts": 1.0}])
def test_event_from_json_rejects_bad_kind(d):
    with pytest.raises(ValueError):
        Event.from_json(d)


def test_event_verdict_defaults_to_unjudged_and_is_written_as_its_string():
    ev = Event(kind=EventKind.STOP, lane="x", ts=1.0)

    assert ev.verdict is Verdict.UNJUDGED
    written = ev.to_json()
    assert written["verdict"] == "UNJUDGED"
    assert type(written["verdict"]) is str
    json.dumps(written)  # nothing but plain JSON types


@pytest.mark.parametrize("verdict", list(Verdict))
def test_every_verdict_roundtrips_through_text(verdict):
    ev = Event(kind=EventKind.STOP, lane="x", ts=1.0, message="m", verdict=verdict)

    back = Event.from_json(json.loads(json.dumps(ev.to_json())))

    assert back == ev
    assert back.verdict is verdict


def test_an_old_inbox_file_without_a_verdict_still_loads_as_unjudged():
    old = {
        "type": "event",
        "kind": "stop",
        "lane": "x",
        "ts": 2.0,
        "session_id": "s",
        "message": "built it\nLANES: DONE",
        "stop_hook_active": False,
        "background_tasks": 0,
        "source": None,
        "error": None,
        "prompt": None,
        "notification_type": None,
    }

    ev = Event.from_json(old)

    assert ev.verdict is Verdict.UNJUDGED
    assert ev.message == "built it\nLANES: DONE"


@pytest.mark.parametrize("raw", ["MAYBE", "done", "", None, 3, True, ["DONE"], {"a": 1}])
def test_an_unknown_verdict_loads_as_unjudged(raw):
    ev = Event.from_json({"kind": "stop", "lane": "x", "ts": 1.0, "verdict": raw})

    assert ev.verdict is Verdict.UNJUDGED
