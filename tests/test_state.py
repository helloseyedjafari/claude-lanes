import json

import pytest

from lanes import state as st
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
)


def _full_state() -> DaemonState:
    return DaemonState(
        lanes={
            "app-implementer": LaneRecord(
                lane_id="app-implementer",
                state=LaneState.LIMITED,
                since=1000.5,
                note="usage limit",
                until=5000.25,
                next_command="/implement-and-ship docs/plans/x.md",
                session_id="sess-1",
                last_message="line one\nline two",
                wake_pending=True,
                last_wake=900.0,
                stop_target=StopTarget.REMOVE,
                run_state=LaneState.LIMITED,
                runs=7,
            ),
            "app-paused": LaneRecord(
                lane_id="app-paused",
                state=LaneState.PAUSED,
                since=1700.0,
                turn_open=True,
            ),
            "app-reviewer": LaneRecord(
                lane_id="app-reviewer",
                state=LaneState.STARTING,
                since=1500.0,
                note="session didn't start",
                start_overdue=True,
            ),
            "app-planner": LaneRecord(
                lane_id="app-planner",
                state=LaneState.NOTHING_TO_DO,
                since=2000.0,
            ),
            "app-retrying": LaneRecord(
                lane_id="app-retrying",
                state=LaneState.RETRYING,
                since=2100.0,
                note="API error (server_error) · retry 3 in 5 min",
                until=2400.0,
                failures=3,
                retried_at=2050.5,
            ),
        },
        manager=ManagerRecord(
            state=ManagerState.BUSY,
            since=3000.0,
            last_clear_day="2026-12-08",
            last_launch=2999.0,
        ),
        heads={"app": "abc123", "site": "def456"},
        idle_notified={"app": True, "site": False},
        pending_notifications=["app is idle", "site is idle"],
    )


def test_roundtrip(tmp_path):
    store = StateStore(tmp_path / "state.json")
    original = _full_state()

    store.save(original)
    loaded = store.load()

    assert loaded == original
    record = loaded.lanes["app-implementer"]
    assert type(record.state) is LaneState
    assert type(record.stop_target) is StopTarget
    assert type(record.run_state) is LaneState
    assert record.run_state is LaneState.LIMITED
    assert type(loaded.manager.state) is ManagerState
    assert loaded.lanes["app-planner"].stop_target is None
    assert loaded.lanes["app-planner"].run_state is None
    assert loaded.lanes["app-planner"].until is None
    assert loaded.lanes["app-reviewer"].start_overdue is True
    assert loaded.lanes["app-implementer"].start_overdue is False
    assert loaded.lanes["app-paused"].turn_open is True
    assert loaded.lanes["app-implementer"].turn_open is False


def test_enums_are_stored_as_plain_strings(tmp_path):
    path = tmp_path / "state.json"
    StateStore(path).save(_full_state())

    raw = json.loads(path.read_text())

    assert raw["lanes"]["app-implementer"]["state"] == "LIMITED"
    assert raw["lanes"]["app-implementer"]["stop_target"] == "REMOVE"
    assert raw["lanes"]["app-implementer"]["run_state"] == "LIMITED"
    assert raw["lanes"]["app-reviewer"]["start_overdue"] is True
    assert raw["lanes"]["app-paused"]["turn_open"] is True
    assert raw["lanes"]["app-implementer"]["turn_open"] is False
    assert raw["manager"]["state"] == "BUSY"


def test_missing_file_is_empty_state(tmp_path):
    loaded = StateStore(tmp_path / "nope" / "state.json").load()

    assert loaded.lanes == {}
    assert loaded.heads == {}
    assert loaded.idle_notified == {}
    assert loaded.pending_notifications == []
    assert loaded.manager.state is ManagerState.STOPPED
    assert loaded.manager.last_clear_day is None
    assert loaded.manager.last_launch == 0.0


def test_save_is_atomic(tmp_path):
    path = tmp_path / "state.json"
    store = StateStore(path)

    store.save(_full_state())
    store.save(_full_state())

    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_failed_save_keeps_the_old_file_and_leaves_no_temp(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    store = StateStore(path)
    store.save(_full_state())
    before = path.read_text()

    def boom(src, dst):
        raise OSError("disk went away")

    monkeypatch.setattr(st.os, "replace", boom)
    changed = _full_state()
    changed.lanes["app-planner"].note = "changed"
    with pytest.raises(OSError):
        store.save(changed)

    assert path.read_text() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_save_creates_the_parent_directory(tmp_path):
    store = StateStore(tmp_path / "deep" / "dir" / "state.json")

    store.save(_full_state())

    assert store.load() == _full_state()


def test_state_names_match_the_spec():
    assert {s.name for s in LaneState} == {
        "STOPPED", "STARTING", "RUNNING", "WAITING_ON_YOU", "DONE",
        "NOTHING_TO_DO", "LIMITED", "RETRYING", "PAUSED", "STOPPING", "CRASHED", "OUTSIDE",
    }
    assert {s.name for s in StopTarget} == {"PAUSE", "STOP", "REMOVE"}
    # WAITING: its turn ended with background work running (it waits before it pushes a notice).
    # RETRYING: its turn ended on an API error; lanes types `try again` into it at `retry_at`.
    assert {s.name for s in ManagerState} == {
        "STOPPED", "STARTING", "IDLE", "BUSY", "WAITING", "RETRYING",
    }
    assert st.MID_RUN == frozenset(
        {
            LaneState.RUNNING,
            LaneState.WAITING_ON_YOU,
            LaneState.LIMITED,
            LaneState.RETRYING,
            LaneState.STOPPING,
        }
    )


def test_retrying_is_mid_run():
    assert LaneState.RETRYING in st.MID_RUN


def test_lane_record_defaults():
    rec = LaneRecord(lane_id="x", state=LaneState.STOPPED, since=1.0)

    assert rec.note == ""
    assert rec.until is None
    assert rec.next_command is None
    assert rec.session_id is None
    assert rec.last_message == ""
    assert rec.wake_pending is False
    assert rec.last_wake == 0.0
    assert rec.stop_target is None
    assert rec.run_state is None
    assert rec.runs == 0
    assert rec.hold is None
    assert rec.takeover is Takeover.NONE
    assert rec.takeover_id == ""
    assert rec.start_overdue is False
    assert rec.turn_open is False
    assert rec.failures == 0
    assert rec.retried_at == 0.0


def test_a_state_file_written_before_start_overdue_loads_with_it_false(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.save(_full_state())
    raw = json.loads(store.path.read_text())
    for record in raw["lanes"].values():
        del record["start_overdue"]
    store.path.write_text(json.dumps(raw))

    loaded = store.load()

    assert loaded.lanes["app-reviewer"].start_overdue is False
    assert loaded.lanes["app-reviewer"].state is LaneState.STARTING


def test_a_state_file_written_before_turn_open_loads_with_it_false(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.save(_full_state())
    raw = json.loads(store.path.read_text())
    for record in raw["lanes"].values():
        del record["turn_open"]
    store.path.write_text(json.dumps(raw))

    loaded = store.load()

    assert loaded.lanes["app-paused"].turn_open is False
    assert loaded.lanes["app-paused"].state is LaneState.PAUSED
    assert all(record.turn_open is False for record in loaded.lanes.values())


def test_retrying_record_roundtrips_the_state_store(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.save(_full_state())

    loaded = store.load()

    record = loaded.lanes["app-retrying"]
    assert record == _full_state().lanes["app-retrying"]
    assert type(record.state) is LaneState
    assert record.state is LaneState.RETRYING
    assert (record.until, record.failures, record.retried_at) == (2400.0, 3, 2050.5)
    assert json.loads(store.path.read_text())["lanes"]["app-retrying"]["state"] == "RETRYING"


def test_a_stopping_lane_whose_run_is_retrying_roundtrips_the_state_store(tmp_path):
    store = StateStore(tmp_path / "state.json")
    state = _full_state()
    state.lanes["app-retrying"] = LaneRecord(
        lane_id="app-retrying",
        state=LaneState.STOPPING,
        since=2100.0,
        until=2400.0,
        stop_target=StopTarget.PAUSE,
        run_state=LaneState.RETRYING,
        failures=2,
        retried_at=2000.0,
    )
    store.save(state)

    loaded = store.load().lanes["app-retrying"]

    assert loaded.run_state is LaneState.RETRYING
    assert loaded == state.lanes["app-retrying"]


def test_a_state_file_written_before_retrying_loads_with_no_failures(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.save(_full_state())
    raw = json.loads(store.path.read_text())
    for record in raw["lanes"].values():
        del record["failures"]
        del record["retried_at"]
    store.path.write_text(json.dumps(raw))

    loaded = store.load()

    assert all(record.failures == 0 for record in loaded.lanes.values())
    assert all(record.retried_at == 0.0 for record in loaded.lanes.values())
    assert loaded.lanes["app-implementer"].state is LaneState.LIMITED


def test_retrying_manager_roundtrips_the_state_store(tmp_path):
    store = StateStore(tmp_path / "state.json")
    state = _full_state()
    state.manager = ManagerRecord(
        state=ManagerState.RETRYING,
        since=3100.0,
        last_clear_day="2026-12-08",
        last_launch=2999.0,
        typed_at=3050.0,
        retry_at=3400.5,
        failures=2,
        retried_at=3020.25,
    )
    store.save(state)

    loaded = store.load()

    assert loaded.manager == state.manager
    assert type(loaded.manager.state) is ManagerState
    assert loaded.manager.state is ManagerState.RETRYING
    assert json.loads(store.path.read_text())["manager"]["state"] == "RETRYING"


def test_manager_record_defaults():
    m = ManagerRecord(state=ManagerState.IDLE, since=1.0)

    assert m.retry_at is None
    assert m.failures == 0
    assert m.retried_at == 0.0


def test_a_state_file_written_before_retrying_loads_a_manager_with_no_failures(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.save(_full_state())
    raw = json.loads(store.path.read_text())
    for name in ("retry_at", "failures", "retried_at"):
        del raw["manager"][name]
    store.path.write_text(json.dumps(raw))

    loaded = store.load()

    assert loaded.manager.state is ManagerState.BUSY
    assert (loaded.manager.retry_at, loaded.manager.failures, loaded.manager.retried_at) == (
        None,
        0,
        0.0,
    )


# --- an OUTSIDE lane: the developer's own session holds its place ---


def _hold(**over) -> OutsideHold:
    fields = {
        "plan": OutsidePlan.TAKE_OVER,
        "pid": 28114,
        "proc_start": "Sat Dec 5 09:23:37 2026",
        "session_id": "90c5392b-aaaa-bbbb-cccc-000000000001",
        "name": "shop implementer",
        "started_at": 1796462619.0,
    }
    return OutsideHold(**{**fields, **over})


def test_outside_is_not_mid_run():
    assert LaneState.OUTSIDE not in st.MID_RUN


def test_hold_round_trips_through_the_store(tmp_path):
    store = StateStore(tmp_path / "state.json")
    state = DaemonState.empty()
    state.lanes["shop-implementer"] = LaneRecord(
        lane_id="shop-implementer",
        state=LaneState.OUTSIDE,
        since=10.0,
        note='closing "shop implementer" to take it over',
        hold=_hold(close=ClosePhase.OVERDUE, signalled_at=1234.5),
        takeover=Takeover.REPLAY_PENDING,
        takeover_id="90c5392b-aaaa-bbbb-cccc-000000000001",
    )
    state.lanes["shop-resuming"] = LaneRecord(
        lane_id="shop-resuming",
        state=LaneState.PAUSED,
        since=12.0,
        takeover=Takeover.RESUMING,
        takeover_id="90c5392b-aaaa-bbbb-cccc-000000000002",
    )
    state.lanes["shop-waiter"] = LaneRecord(
        lane_id="shop-waiter",
        state=LaneState.OUTSIDE,
        since=11.0,
        hold=_hold(plan=OutsidePlan.WAIT, pid=28544, name="shop planner"),
    )

    store.save(state)
    loaded = store.load()

    assert loaded == state
    hold = loaded.lanes["shop-implementer"].hold
    assert type(hold) is OutsideHold
    assert type(hold.plan) is OutsidePlan
    assert type(hold.close) is ClosePhase
    assert (hold.close, hold.signalled_at, hold.started_at) == (
        ClosePhase.OVERDUE,
        1234.5,
        1796462619.0,
    )
    waiter = loaded.lanes["shop-waiter"].hold
    assert (waiter.close, waiter.signalled_at) == (ClosePhase.OPEN, 0.0)
    assert type(loaded.lanes["shop-implementer"].takeover) is Takeover
    assert loaded.lanes["shop-resuming"].takeover is Takeover.RESUMING
    assert loaded.lanes["shop-resuming"].takeover_id == "90c5392b-aaaa-bbbb-cccc-000000000002"
    raw = json.loads(store.path.read_text())
    assert raw["lanes"]["shop-implementer"]["state"] == "OUTSIDE"
    assert raw["lanes"]["shop-implementer"]["hold"]["plan"] == "TAKE_OVER"
    assert raw["lanes"]["shop-implementer"]["hold"]["close"] == "OVERDUE"
    assert raw["lanes"]["shop-implementer"]["takeover"] == "REPLAY_PENDING"


def test_hold_round_trips_kind_and_job_id(tmp_path):
    background = _hold(kind=SessionKind.BACKGROUND, job_id="90d1e6e9")
    assert [kind.value for kind in SessionKind] == ["interactive", "bg"]

    # Through the saved state, as the daemon keeps it across a restart.
    store = StateStore(tmp_path / "state.json")
    state = DaemonState.empty()
    state.lanes["shop-implementer"] = LaneRecord(
        lane_id="shop-implementer", state=LaneState.OUTSIDE, since=10.0, hold=background
    )
    store.save(state)
    loaded = store.load().lanes["shop-implementer"].hold
    assert loaded == background
    assert type(loaded.kind) is SessionKind
    raw = json.loads(store.path.read_text())["lanes"]["shop-implementer"]["hold"]
    assert (raw["kind"], raw["job_id"]) == ("bg", "90d1e6e9")

    # Through the holds the CLI hands the daemon.
    sent = json.loads(st.holds_to_json({"x": background}))["x"]
    assert (sent["kind"], sent["job_id"]) == ("bg", "90d1e6e9")
    again = st.holds_from_json(st.holds_to_json({"x": background}))["x"]
    assert again == background
    assert type(again.kind) is SessionKind


def test_holds_text_carries_kind_only_for_a_background_hold():
    # A daemon from before background sessions checks for exactly the old keys: an interactive hold
    # must still read there, so it is sent without them.
    sent = json.loads(st.holds_to_json({"x": _hold()}))["x"]
    assert "kind" not in sent and "job_id" not in sent
    assert st.holds_from_json(st.holds_to_json({"x": _hold()}))["x"] == _hold()


def test_hold_without_kind_loads_as_interactive(tmp_path):
    # A hold saved before background sessions were known has neither key.
    store = StateStore(tmp_path / "state.json")
    state = DaemonState.empty()
    state.lanes["shop-implementer"] = LaneRecord(
        lane_id="shop-implementer", state=LaneState.OUTSIDE, since=10.0, hold=_hold()
    )
    store.save(state)
    raw = json.loads(store.path.read_text())
    del raw["lanes"]["shop-implementer"]["hold"]["kind"]
    del raw["lanes"]["shop-implementer"]["hold"]["job_id"]
    store.path.write_text(json.dumps(raw))

    hold = store.load().lanes["shop-implementer"].hold

    assert (hold.kind, hold.job_id) == (SessionKind.INTERACTIVE, "")
    assert (OutsideHold(OutsidePlan.WAIT, 1, "x", "s", "n").kind) is SessionKind.INTERACTIVE
    assert OutsideHold(OutsidePlan.WAIT, 1, "x", "s", "n").job_id == ""

    # And the same for the holds text a CLI of the same age would send.
    old = {**_good_hold()}
    loaded = st.holds_from_json(json.dumps({"x": old}))["x"]
    assert (loaded.kind, loaded.job_id) == (SessionKind.INTERACTIVE, "")


def test_old_state_without_hold_loads(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.save(_full_state())
    raw = json.loads(store.path.read_text())
    for rec in raw["lanes"].values():
        for name in ("hold", "takeover", "takeover_id"):
            del rec[name]
    store.path.write_text(json.dumps(raw))

    loaded = store.load()

    assert loaded == _full_state()
    assert loaded.lanes["app-planner"].hold is None
    assert loaded.lanes["app-planner"].takeover is Takeover.NONE
    assert loaded.lanes["app-planner"].takeover_id == ""


def test_holds_json_round_trip():
    holds = {
        "shop-implementer": _hold(),
        "shop-planner": _hold(plan=OutsidePlan.WAIT, pid=28544, name="shop planner"),
    }

    text = st.holds_to_json(holds)

    assert json.loads(text)["shop-implementer"] == {
        "plan": "TAKE_OVER",
        "pid": 28114,
        "proc_start": "Sat Dec 5 09:23:37 2026",
        "session_id": "90c5392b-aaaa-bbbb-cccc-000000000001",
        "name": "shop implementer",
        "started_at": 1796462619.0,
    }
    assert st.holds_from_json(text) == holds
    assert st.holds_from_json(st.holds_to_json({})) == {}


def test_holds_json_leaves_out_what_only_the_daemon_knows():
    text = st.holds_to_json({"x": _hold(close=ClosePhase.SIGNALLED, signalled_at=5.0)})

    assert set(json.loads(text)["x"]) == {
        "plan",
        "pid",
        "proc_start",
        "session_id",
        "name",
        "started_at",
    }
    assert st.holds_from_json(text)["x"].close is ClosePhase.OPEN


def _good_hold() -> dict:
    return {
        "plan": "WAIT",
        "pid": 7,
        "proc_start": "Sat Dec 5 09:23:37 2026",
        "session_id": "s-1",
        "name": "n",
        "started_at": 1796462619.0,
    }


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '"x"',
        "null",
        json.dumps({"x": "TAKE_OVER"}),
        json.dumps({"x": {**_good_hold(), "plan": "ALONGSIDE"}}),
        json.dumps({"x": {**_good_hold(), "plan": None}}),
        json.dumps({"x": {**_good_hold(), "pid": "7"}}),
        json.dumps({"x": {**_good_hold(), "pid": True}}),
        json.dumps({"x": {**_good_hold(), "pid": 7.5}}),
        json.dumps({"x": {k: v for k, v in _good_hold().items() if k != "session_id"}}),
        json.dumps({"x": {**_good_hold(), "name": 3}}),
        json.dumps({"x": {**_good_hold(), "proc_start": None}}),
        json.dumps({"x": {**_good_hold(), "close": "SIGNALLED"}}),
        json.dumps({"x": {k: v for k, v in _good_hold().items() if k != "started_at"}}),
        json.dumps({"x": {**_good_hold(), "started_at": "1796462619"}}),
        json.dumps({"x": {**_good_hold(), "started_at": None}}),
        json.dumps({"x": {**_good_hold(), "started_at": True}}),
        json.dumps({"x": {**_good_hold(), "kind": "daemon"}}),
        json.dumps({"x": {**_good_hold(), "kind": None}}),
        json.dumps({"x": {**_good_hold(), "job_id": 7}}),
        json.dumps({"x": {**_good_hold(), "job_id": None}}),
    ],
)
def test_holds_from_json_rejects_malformed(text):
    with pytest.raises(ValueError):
        st.holds_from_json(text)


def test_the_close_phase_and_the_takeover_phase_name_every_state():
    assert [phase.value for phase in ClosePhase] == ["OPEN", "SIGNALLED", "OVERDUE"]
    assert [phase.value for phase in Takeover] == ["NONE", "RESUMING", "REPLAY_PENDING"]
    assert OutsideHold(OutsidePlan.WAIT, 1, "x", "s", "n").close is ClosePhase.OPEN
    assert OutsideHold(OutsidePlan.WAIT, 1, "x", "s", "n").started_at == 0.0


def test_holds_json_accepts_an_integer_started_at():
    hold = st.holds_from_json(json.dumps({"x": {**_good_hold(), "started_at": 1796462619}}))["x"]

    assert hold.started_at == 1796462619
