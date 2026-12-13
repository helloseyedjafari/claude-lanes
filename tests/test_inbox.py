import itertools
import json
import os
import threading
import time
from pathlib import Path

import pytest

from lanes import inbox
from lanes.machine import Event, EventKind


def _ev(ts: float, lane: str = "alpha", kind: EventKind = EventKind.STOP) -> Event:
    return Event(kind=kind, lane=lane, ts=ts, message=f"m{ts}")


@pytest.fixture
def ticking_clock(monkeypatch):
    """time.time_ns() that strictly increases, so file names sort in write order."""
    counter = itertools.count(1_000_000_000_000_000_000)
    monkeypatch.setattr(inbox.time, "time_ns", lambda: next(counter))


@pytest.fixture
def countdown_clock(monkeypatch):
    """time.time_ns() that strictly decreases, so the file written first sorts last."""
    counter = itertools.count(2_000_000_000_000_000_000, -1)
    monkeypatch.setattr(inbox.time, "time_ns", lambda: next(counter))


def test_drain_order_and_delete(tmp_path, countdown_clock):
    # Event timestamps 3, 1, 2 are written in that order, but the names count down, so the
    # last write has the smallest name. Drain must return file-name order: 2, 1, 3.
    written = [inbox.write_event(tmp_path, _ev(ts)) for ts in (3.0, 1.0, 2.0)]
    assert [p.name for p in written] != sorted(p.name for p in written)  # the order is a real test
    got = inbox.drain(tmp_path)
    by_name = {p.name: ts for p, ts in zip(written, (3.0, 1.0, 2.0))}
    assert [d["ts"] for d in got] == [by_name[n] for n in sorted(by_name)]
    assert [d["ts"] for d in got] == [2.0, 1.0, 3.0]
    assert list((tmp_path / "inbox").glob("*.json")) == []  # moved to processing/, not deleted
    assert inbox.drain(tmp_path) == []


def test_write_event_body_and_name(tmp_path):
    ev = _ev(5.0)
    path = inbox.write_event(tmp_path, ev)
    assert path.parent == tmp_path / "inbox"
    assert path.suffix == ".json"
    stem_parts = path.stem.split("-")
    assert len(stem_parts) == 3
    assert len(stem_parts[0]) == 20 and stem_parts[0].isdigit()
    assert stem_parts[1].isdigit()
    assert len(stem_parts[2]) == 6
    body = json.loads(path.read_text())
    assert body == {"type": "event", **ev.to_json()}
    assert Event.from_json(body) == ev
    assert [p.name for p in path.parent.iterdir()] == [path.name]  # no .tmp left behind


def test_write_command_body(tmp_path):
    before = time.time()
    cid = inbox.write_command(tmp_path, "stop", "alpha", None)
    (d,) = inbox.drain(tmp_path)
    assert d["type"] == "command"
    assert d["id"] == cid
    assert len(cid) == 32 and int(cid, 16) >= 0
    assert d["command"] == "stop"
    assert d["target"] == "alpha"
    assert d["text"] is None
    assert before <= d["ts"] <= time.time()
    assert set(d) == {"type", "id", "command", "target", "text", "ts"}


def test_write_body_puts_a_drained_item_back_as_its_own_file(tmp_path, ticking_clock):
    command = {"type": "command", "id": "abc123", "command": "resume", "target": "a", "text": None}
    event = {"type": "event", **_ev(5.0).to_json()}

    paths = [inbox.write_body(tmp_path, body) for body in (command, event)]

    assert all(path.parent == tmp_path / "inbox" and path.suffix == ".json" for path in paths)
    assert [p.name for p in paths] == sorted(p.name for p in paths)  # written order is name order
    on_disk = sorted(p.name for p in (tmp_path / "inbox").iterdir())  # and no .tmp left behind
    assert on_disk == [p.name for p in paths]
    stem_parts = paths[0].stem.split("-")  # named like the other writers' files
    assert len(stem_parts) == 3 and len(stem_parts[0]) == 20 and len(stem_parts[2]) == 6
    assert inbox.drain(tmp_path) == [command, event]  # the same bodies, the same order, ids intact


def test_write_body_leaves_no_tmp_file_when_the_rename_fails(tmp_path, monkeypatch):
    def refuse(src, dst):
        raise OSError("cannot rename")

    monkeypatch.setattr(inbox.os, "replace", refuse)

    with pytest.raises(OSError, match="cannot rename"):
        inbox.write_body(tmp_path, {"type": "command", "id": "x", "command": "reload"})

    assert list((tmp_path / "inbox").iterdir()) == []


def test_events_and_commands_share_one_stream_in_name_order(tmp_path, countdown_clock):
    inbox.write_event(tmp_path, _ev(1.0))
    cid = inbox.write_command(tmp_path, "say", "alpha", "hello")
    inbox.write_event(tmp_path, _ev(2.0))
    got = inbox.drain(tmp_path)
    # Names count down, so the stream comes back last-written first.
    assert [d["type"] for d in got] == ["event", "command", "event"]
    assert got[0]["ts"] == 2.0
    assert got[1]["id"] == cid and got[1]["text"] == "hello"
    assert got[2]["ts"] == 1.0


def test_drain_skips_tmp(tmp_path):
    (tmp_path / "inbox").mkdir()
    partial = tmp_path / "inbox" / "00000000000000000001-1-aaaaaa.json.tmp"
    partial.write_text('{"type": "event", "kind"')
    inbox.write_event(tmp_path, _ev(1.0))
    got = inbox.drain(tmp_path)
    assert len(got) == 1
    assert partial.exists()  # an in-flight write is left alone


def test_drain_quarantines_unparseable_and_non_object_files(tmp_path, ticking_clock):
    inbox.write_event(tmp_path, _ev(1.0))
    inbox_dir = tmp_path / "inbox"
    garbage = inbox_dir / "00000000000000000002-1-bbbbbb.json"
    garbage.write_text("{not json")
    array = inbox_dir / "00000000000000000003-1-cccccc.json"
    array.write_text("[1, 2]")
    binary = inbox_dir / "00000000000000000004-1-dddddd.json"
    binary.write_bytes(b"\xff\xfe\x00bad")
    inbox.write_event(tmp_path, _ev(2.0))

    got = inbox.drain(tmp_path)
    assert [d["ts"] for d in got] == [1.0, 2.0]
    assert sorted(p.name for p in inbox_dir.iterdir() if p.name != "processing") == [
        "00000000000000000002-1-bbbbbb.json.bad",
        "00000000000000000003-1-cccccc.json.bad",
        "00000000000000000004-1-dddddd.json.bad",
    ]
    # Quarantined files are never re-read.
    assert inbox.drain(tmp_path) == []
    assert (inbox_dir / "00000000000000000002-1-bbbbbb.json.bad").read_text() == "{not json"


def test_drain_skips_entries_it_cannot_read(tmp_path, ticking_clock):
    inbox.write_event(tmp_path, _ev(1.0))
    (tmp_path / "inbox" / "00000000000000000009-1-ffffff.json").mkdir()  # not a file
    assert [d["ts"] for d in inbox.drain(tmp_path)] == [1.0]


def test_drain_returns_a_body_whose_file_cannot_be_moved_to_processing(
    tmp_path, ticking_clock, monkeypatch
):
    first = inbox.write_event(tmp_path, _ev(1.0))
    inbox.write_event(tmp_path, _ev(2.0))
    inbox.write_event(tmp_path, _ev(3.0))
    real_replace = os.replace

    def replace(src, dst):
        if Path(src).name == first.name and Path(dst).parent.name == "processing":
            raise PermissionError("read-only")
        return real_replace(src, dst)

    monkeypatch.setattr(inbox.os, "replace", replace)
    got = inbox.drain(tmp_path)
    assert [d["ts"] for d in got] == [1.0, 2.0, 3.0]  # nothing lost, nothing raised
    # The file that could not be moved is renamed out of the way, so it is not read twice.
    leftovers = sorted(p.name for p in (tmp_path / "inbox").iterdir() if p.name != "processing")
    assert leftovers == [first.name + ".bad"]
    assert inbox.drain(tmp_path) == []


def test_drain_returns_a_body_whose_file_can_be_neither_moved_nor_renamed(
    tmp_path, ticking_clock, monkeypatch
):
    first = inbox.write_event(tmp_path, _ev(1.0))
    inbox.write_event(tmp_path, _ev(2.0))
    real_replace = os.replace

    def replace(src, dst):
        if Path(src).name == first.name:
            raise PermissionError("read-only")
        return real_replace(src, dst)

    monkeypatch.setattr(inbox.os, "replace", replace)
    got = inbox.drain(tmp_path)
    assert [d["ts"] for d in got] == [1.0, 2.0]
    leftovers = [p.name for p in (tmp_path / "inbox").iterdir() if p.name != "processing"]
    assert leftovers == [first.name]  # left as it was


def _processing(tmp_path) -> list[str]:
    folder = tmp_path / "inbox" / "processing"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def test_drain_moves_each_file_into_processing_instead_of_deleting_it(tmp_path, ticking_clock):
    written = [inbox.write_event(tmp_path, _ev(ts)) for ts in (1.0, 2.0)]

    got = inbox.drain(tmp_path)

    assert [d["ts"] for d in got] == [1.0, 2.0]
    assert list((tmp_path / "inbox").glob("*.json")) == []
    assert _processing(tmp_path) == [p.name for p in written]  # same names, so the order survives
    body = json.loads((tmp_path / "inbox" / "processing" / written[0].name).read_text())
    assert body == {"type": "event", **_ev(1.0).to_json()}


def test_ack_deletes_everything_in_processing_and_nothing_else(tmp_path, ticking_clock):
    inbox.write_event(tmp_path, _ev(1.0))
    inbox.write_event(tmp_path, _ev(2.0))
    inbox.drain(tmp_path)
    waiting = inbox.write_event(tmp_path, _ev(3.0))  # arrived after the drain: not acknowledged

    inbox.ack(tmp_path)

    assert _processing(tmp_path) == []
    assert waiting.exists()
    assert [d["ts"] for d in inbox.drain(tmp_path)] == [3.0]


def test_ack_with_nothing_in_processing_is_fine(tmp_path):
    inbox.ack(tmp_path)  # no inbox folder at all
    (tmp_path / "inbox").mkdir()
    inbox.ack(tmp_path)  # no processing folder yet
    assert list((tmp_path / "inbox").iterdir()) == []


def test_ack_survives_a_file_it_cannot_delete(tmp_path, ticking_clock, monkeypatch):
    inbox.write_event(tmp_path, _ev(1.0))
    inbox.write_event(tmp_path, _ev(2.0))
    inbox.drain(tmp_path)
    stuck = _processing(tmp_path)[0]
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == stuck:
            raise PermissionError("read-only")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    inbox.ack(tmp_path)  # does not raise

    assert _processing(tmp_path) == [stuck]


def test_drain_does_not_return_what_is_in_processing_again(tmp_path, ticking_clock):
    inbox.write_event(tmp_path, _ev(1.0))
    inbox.drain(tmp_path)  # no ack: the daemon is still working on it
    inbox.write_event(tmp_path, _ev(2.0))

    assert [d["ts"] for d in inbox.drain(tmp_path)] == [2.0]


def test_recover_returns_what_a_crashed_daemon_left_in_processing_in_name_order(
    tmp_path, ticking_clock
):
    for ts in (1.0, 2.0, 3.0):
        inbox.write_event(tmp_path, _ev(ts))
    inbox.drain(tmp_path)  # the daemon read them, then died before it saved

    got = inbox.recover(tmp_path)

    assert [d["ts"] for d in got] == [1.0, 2.0, 3.0]
    assert len(_processing(tmp_path)) == 3  # still there until the new daemon has saved
    assert inbox.recover(tmp_path) == got  # reading it does not consume it
    inbox.ack(tmp_path)
    assert inbox.recover(tmp_path) == []


def test_recover_quarantines_a_processing_file_that_is_not_an_object(tmp_path, ticking_clock):
    inbox.write_event(tmp_path, _ev(1.0))
    inbox.drain(tmp_path)
    folder = tmp_path / "inbox" / "processing"
    (folder / "00000000000000000009-1-eeeeee.json").write_text("{torn")

    got = inbox.recover(tmp_path)

    assert [d["ts"] for d in got] == [1.0]
    assert (folder / "00000000000000000009-1-eeeeee.json.bad").read_text() == "{torn"
    assert inbox.recover(tmp_path) == got


def test_recover_with_no_processing_folder(tmp_path):
    assert inbox.recover(tmp_path / "nowhere") == []
    (tmp_path / "inbox").mkdir()
    assert inbox.recover(tmp_path) == []


def test_failed_write_leaves_no_tmp_file(tmp_path, monkeypatch):
    def write_text(self, data, *args, **kwargs):
        self.write_bytes(data.encode()[:5])  # a partial file, then the failure
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", write_text)
    with pytest.raises(OSError, match="disk full"):
        inbox.write_event(tmp_path, _ev(1.0))
    assert list((tmp_path / "inbox").iterdir()) == []
    with pytest.raises(OSError, match="disk full"):
        inbox.write_reply(tmp_path, "r1", True, "x")
    assert list((tmp_path / "replies").iterdir()) == []


def test_failed_rename_leaves_no_tmp_file(tmp_path, monkeypatch):
    def replace(src, dst):
        raise OSError("cross-device")

    monkeypatch.setattr(inbox.os, "replace", replace)
    with pytest.raises(OSError, match="cross-device"):
        inbox.write_command(tmp_path, "stop", "alpha", None)
    assert list((tmp_path / "inbox").iterdir()) == []


def test_drain_with_no_inbox_dir(tmp_path):
    assert inbox.drain(tmp_path / "nowhere") == []


def test_reply_roundtrip(tmp_path):
    inbox.write_reply(tmp_path, "abc123", True, "stopped alpha")
    path = tmp_path / "replies" / "abc123.json"
    assert path.exists()
    got = inbox.wait_reply(tmp_path, "abc123", timeout=1.0)
    assert got is not None
    assert got["ok"] is True
    assert got["message"] == "stopped alpha"
    assert got["id"] == "abc123"
    assert not path.exists()  # the reader deletes it
    assert [p.name for p in (tmp_path / "replies").iterdir()] == []


def test_reply_not_ok_roundtrip(tmp_path):
    inbox.write_reply(tmp_path, "id2", False, "no such lane")
    got = inbox.wait_reply(tmp_path, "id2", timeout=1.0)
    assert got is not None and got["ok"] is False and got["message"] == "no such lane"


def test_wait_reply_times_out_none(tmp_path):
    start = time.monotonic()
    assert inbox.wait_reply(tmp_path, "never", timeout=0.2) is None
    assert 0.15 <= time.monotonic() - start < 2.0


def test_wait_reply_zero_timeout_still_checks_once(tmp_path):
    inbox.write_reply(tmp_path, "now", True, "ok")
    assert inbox.wait_reply(tmp_path, "now", timeout=0) is not None


def test_wait_reply_sees_a_reply_written_while_waiting(tmp_path):
    threading.Timer(0.15, inbox.write_reply, args=(tmp_path, "late", True, "done")).start()
    got = inbox.wait_reply(tmp_path, "late", timeout=5.0)
    assert got is not None and got["message"] == "done"
