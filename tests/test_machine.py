"""The state machine: one test per row of the transition tables, plus the named scenarios."""

from __future__ import annotations

import copy
import dataclasses
import datetime
import re
from pathlib import Path

import pytest

from lanes import protocol
from lanes.protocol import Verdict
from lanes.config import Lane, Manager, Project
from lanes.machine import (
    CLOSE_TIMEOUT_SECONDS,
    RETRY_DELAYS_SECONDS,
    RETRY_STREAK_WINDOW_SECONDS,
    RETRY_TEXT,
    TAKEOVER_REPLAY_TIMEOUT_SECONDS,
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
    retry_delay,
    retry_streak,
)
from lanes.outside import OutsideStatus, Watched
from lanes.state import (
    MID_RUN,
    ClosePhase,
    LaneRecord,
    LaneState,
    ManagerRecord,
    ManagerState,
    OutsideHold,
    OutsidePlan,
    SessionKind,
    StopTarget,
    Takeover,
)

S = LaneState
NOW = 10_000.0
SINCE = 5_000.0

LANE = Lane(
    id="app-implementer",
    name="app implementer",
    project_id="app",
    cwd=Path("/work/app"),
    command="/implement-and-ship the next plan",
    wake_after=("app-planner",),
)

DONE_MSG = "Built the thing.\nLANES: DONE"
NOTHING_MSG = "Every plan is implemented.\nLANES: NOTHING TO DO"
WAITING_MSG = "Which database should I use?\n\nLANES: WAITING"

RUN_STATES = [S.RUNNING, S.WAITING_ON_YOU, S.LIMITED, S.RETRYING]  # where a Stop classifies the run
ALL_STATES = list(S)


def rec(state: S, **fields) -> LaneRecord:
    fields.setdefault("since", SINCE)
    return LaneRecord(lane_id=LANE.id, state=state, **fields)


def ev(kind: EventKind, **fields) -> Event:
    return Event(kind=kind, lane=LANE.id, ts=NOW, **fields)


def stop(message: str, **fields) -> Event:
    return ev(EventKind.STOP, message=message, **fields)


def failure(error: str | None, message: str = "", **fields) -> Event:
    return ev(EventKind.STOP_FAILURE, error=error, message=message, **fields)


def ctx(**fields) -> TickContext:
    values = dict(alive=True, head_changed=False, siblings_done=frozenset(), poll_interval=300)
    values.update(fields)
    return TickContext(**values)


def cmd(kind: CommandKind, **fields) -> Command:
    return Command(kind=kind, **fields)


def event(r: LaneRecord, e: Event, lane: Lane = LANE, now: float = NOW) -> Step:
    return on_event(r, e, lane, now)


def tick(r: LaneRecord, now: float = NOW, lane: Lane = LANE, **context) -> Step:
    return on_tick(r, lane, now, ctx(**context))


def command(r: LaneRecord, c: Command, lane: Lane = LANE, now: float = NOW) -> Step:
    return on_command(r, c, lane, now)


def types(step: Step) -> list[str]:
    return [a.text for a in step.actions if isinstance(a, Type)]


# --- events: SESSION_START ---------------------------------------------------------------


@pytest.mark.parametrize("state", ALL_STATES)
def test_any_session_start_records_session_id(state):
    step = event(rec(state, session_id="old"), ev(EventKind.SESSION_START, session_id="new"))
    assert step.record.session_id == "new"


@pytest.mark.parametrize("state", [s for s in ALL_STATES if s is not S.STARTING])
def test_any_other_state_session_start_changes_only_session_id(state):
    r = rec(state, session_id="old", note="keep", until=77.0, next_command="/queued")
    step = event(r, ev(EventKind.SESSION_START, session_id="new"))
    assert step.record == dataclasses.replace(r, session_id="new")
    assert step.actions == ()
    assert step.reply == ""
    assert step.finished_run is False and step.remove is False


def test_starting_session_start_types_command_and_runs():
    r = rec(
        S.STARTING,
        note="old note",
        runs=3,
        until=NOW + 50,
        last_message="the last run's message",
        wake_pending=True,
    )
    step = event(r, ev(EventKind.SESSION_START, session_id="s1"))
    assert step.record.state is S.RUNNING
    assert step.record.since == NOW
    assert step.record.runs == 4
    assert step.record.note == ""
    assert step.record.next_command is None
    assert step.record.until is None
    assert step.record.last_message == ""
    assert step.record.wake_pending is False
    assert step.record.session_id == "s1"
    assert step.actions == (Type(LANE.id, protocol.command_text(LANE.command, True)),)


def test_starting_session_start_uses_next_command_once():
    r = rec(S.STARTING, next_command="/implement-and-ship docs/plans/x.md")
    first = event(r, ev(EventKind.SESSION_START, session_id="s1"))
    assert first.actions == (
        Type(LANE.id, protocol.command_text("/implement-and-ship docs/plans/x.md", True)),
    )
    assert first.record.next_command is None
    # The run after that one goes back to the lane's own command.
    again = event(dataclasses.replace(first.record, state=S.STARTING), ev(EventKind.SESSION_START))
    assert again.actions == (Type(LANE.id, protocol.command_text(LANE.command, True)),)


def test_starting_session_start_without_protocol_types_the_bare_command():
    lane = dataclasses.replace(LANE, protocol=False)
    step = event(rec(S.STARTING), ev(EventKind.SESSION_START), lane)
    assert step.actions == (Type(LANE.id, LANE.command),)


def test_late_session_start_after_the_timeout_types_the_command_and_runs():
    overdue = tick(rec(S.STARTING, since=NOW - LANE.start_timeout_seconds - 1)).record
    assert overdue.start_overdue is True

    step = event(overdue, ev(EventKind.SESSION_START, session_id="s1"), now=NOW + 400)
    assert step.record.state is S.RUNNING
    assert step.record.since == NOW + 400
    assert step.record.start_overdue is False
    assert step.record.note == ""
    assert step.record.session_id == "s1"
    assert step.actions == (Type(LANE.id, protocol.command_text(LANE.command, True)),)


def test_compact_session_start_while_starting_types_nothing():
    r = rec(S.STARTING, next_command="/queued", session_id="old")
    step = event(r, ev(EventKind.SESSION_START, session_id="new", source="compact"))
    assert step.record == dataclasses.replace(r, session_id="new")
    assert step.actions == ()


def test_compact_session_start_leaves_an_overdue_lane_overdue():
    r = rec(S.STARTING, start_overdue=True, note=OVERDUE_NOTE)
    step = event(r, ev(EventKind.SESSION_START, session_id="new", source="compact"))
    assert step.record == dataclasses.replace(r, session_id="new")
    assert step.actions == ()


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "fork", None])
def test_other_session_start_sources_while_starting_type_the_command(source):
    step = event(rec(S.STARTING), ev(EventKind.SESSION_START, session_id="s1", source=source))
    assert step.record.state is S.RUNNING
    assert types(step) == [protocol.command_text(LANE.command, True)]


def test_paused_lane_ignores_session_start():
    step = event(rec(S.PAUSED), ev(EventKind.SESSION_START, session_id="s9"))
    assert step.record.state is S.PAUSED
    assert step.actions == ()
    assert types(step) == []


# A SessionStart that is applied twice (saved, then the daemon died before it acknowledged the
# inbox file, so recovery applies it again) must not start the run, or type the command, twice.


@pytest.mark.parametrize("state", ALL_STATES)
def test_a_clear_session_start_with_the_recorded_session_id_is_a_duplicate_and_changes_nothing(
    state,
):
    # A /clear always makes a new session id, so the same id again can only be a replay.
    r = rec(state, session_id="s1", note="keep", until=77.0, next_command="/queued", runs=2)
    step = event(r, ev(EventKind.SESSION_START, session_id="s1", source="clear"), now=NOW + 5)
    assert step.record == r
    assert step.actions == ()
    assert step.reply == ""
    assert step.finished_run is False and step.remove is False


def test_a_resume_start_that_keeps_the_session_id_still_starts_the_run():
    # `claude --continue` (or /resume) reopens the same conversation under the same session id.
    r = rec(S.STARTING, session_id="s1")
    step = event(r, ev(EventKind.SESSION_START, session_id="s1", source="resume"))
    assert step.record.state is S.RUNNING
    assert step.actions == (Type(LANE.id, protocol.command_text(LANE.command, LANE.protocol)),)


def test_the_second_application_of_the_event_that_started_a_run_does_nothing():
    first_start = ev(EventKind.SESSION_START, session_id="s2", source="clear")
    r = rec(S.STARTING, session_id="s1", next_command="/queued")

    first = event(r, first_start)
    assert first.record.state is S.RUNNING
    assert len(types(first)) == 1

    again = event(first.record, first_start, now=NOW + 3)

    assert again.record == first.record  # `since` and `runs` do not move
    assert again.actions == ()


def test_the_second_application_in_a_run_does_not_start_another_run():
    r = rec(S.RUNNING, session_id="s2", runs=4, since=NOW - 30, note="")
    step = event(r, manual_clear_with("s2"))
    assert step.record == r
    assert step.actions == ()


def manual_clear_with(session_id: str) -> Event:
    return ev(EventKind.SESSION_START, session_id=session_id, source="clear")


@pytest.mark.parametrize("state", [S.STARTING, S.RUNNING, S.WAITING_ON_YOU, S.LIMITED, S.RETRYING])
def test_a_genuinely_new_session_id_still_starts_the_run(state):
    r = rec(state, session_id="s1", runs=1)
    step = event(r, manual_clear_with("s2"))
    assert step.record.state is S.RUNNING
    assert step.record.session_id == "s2"
    assert step.record.runs == 2
    assert len(types(step)) == 1


@pytest.mark.parametrize("recorded", [None, ""])
@pytest.mark.parametrize("incoming", [None, ""])
def test_a_session_start_without_session_ids_is_never_a_duplicate(recorded, incoming):
    r = rec(S.STARTING, session_id=recorded)
    step = event(r, ev(EventKind.SESSION_START, session_id=incoming, source="startup"))
    assert step.record.state is S.RUNNING
    assert len(types(step)) == 1


# A manual /clear typed by the developer into a lane lanes thinks is mid-run starts the next run.


def manual_clear(**fields) -> Event:
    return ev(EventKind.SESSION_START, session_id="new", source="clear", **fields)


@pytest.mark.parametrize("state", RUN_STATES)
def test_manual_clear_in_a_run_starts_the_next_run(state):
    r = rec(
        state,
        note="asking: something",
        runs=3,
        until=NOW + 50,
        last_message="the abandoned run's message",
        wake_pending=True,
        next_command="/implement-and-ship docs/plans/x.md",
        session_id="old",
    )
    step = event(r, manual_clear())
    assert step.record.state is S.RUNNING
    assert step.record.since == NOW
    assert step.record.runs == 4
    assert step.record.note == ""
    assert step.record.next_command is None
    assert step.record.until is None
    assert step.record.last_message == ""
    assert step.record.wake_pending is False
    assert step.record.session_id == "new"
    assert step.actions == (
        Type(LANE.id, protocol.command_text("/implement-and-ship docs/plans/x.md", True)),
    )  # and no report for the abandoned run
    assert step.finished_run is False and step.remove is False


@pytest.mark.parametrize("state", RUN_STATES)
def test_manual_clear_in_a_run_does_what_a_clear_from_starting_does(state):
    fields = dict(note="old", runs=3, until=NOW + 50, last_message="m", wake_pending=True)
    manual = event(rec(state, **fields), manual_clear())
    starting = event(rec(S.STARTING, **fields), manual_clear())
    assert manual.record == starting.record
    assert manual.actions == starting.actions
    assert manual.reply == starting.reply


@pytest.mark.parametrize("state", RUN_STATES)
def test_manual_clear_in_a_run_types_the_lanes_own_command_without_a_queued_one(state):
    step = event(rec(state), manual_clear())
    assert step.actions == (Type(LANE.id, protocol.command_text(LANE.command, True)),)


def test_manual_clear_in_a_run_without_protocol_types_the_bare_command():
    lane = dataclasses.replace(LANE, protocol=False)
    step = event(rec(S.WAITING_ON_YOU), manual_clear(), lane)
    assert step.actions == (Type(LANE.id, LANE.command),)


def test_manual_clear_in_a_running_lane_moves_since_to_the_new_run():
    step = event(rec(S.RUNNING, since=SINCE), manual_clear())
    assert step.record.since == NOW


def test_manual_clear_uses_a_queued_command_once():
    first = event(rec(S.RUNNING, next_command="/queued"), manual_clear())
    assert types(first) == [protocol.command_text("/queued", True)]
    again = event(first.record, ev(EventKind.SESSION_START, session_id="newer", source="clear"))
    assert types(again) == [protocol.command_text(LANE.command, True)]
    assert again.record.runs == 2


@pytest.mark.parametrize("source", ["startup", "resume", "fork", "compact", None])
@pytest.mark.parametrize("state", RUN_STATES + [S.STOPPING])
def test_other_session_start_sources_in_a_run_change_only_the_session_id(state, source):
    r = rec(state, note="keep", until=NOW + 5, stop_target=StopTarget.PAUSE if state is S.STOPPING else None)
    step = event(r, ev(EventKind.SESSION_START, session_id="new", source=source))
    assert step.record == dataclasses.replace(r, session_id="new")
    assert step.actions == ()


@pytest.mark.parametrize("state", [S.DONE, S.NOTHING_TO_DO, S.PAUSED, S.STOPPED, S.CRASHED])
def test_manual_clear_in_a_dormant_state_changes_only_the_session_id(state):
    r = rec(state, note="keep", until=NOW + 5, next_command="/queued")
    step = event(r, manual_clear())
    assert step.record == dataclasses.replace(r, session_id="new")
    assert step.actions == ()


@pytest.mark.parametrize("run_state", [S.RUNNING, S.WAITING_ON_YOU, S.LIMITED, S.RETRYING, None])
def test_manual_clear_while_pausing_ends_the_run_and_pauses(run_state):
    r = rec(
        S.STOPPING,
        stop_target=StopTarget.PAUSE,
        run_state=run_state,
        until=NOW + 60,
        note="asking: x",
        last_message="the run's message",
        session_id="old",
    )
    step = event(r, manual_clear())
    assert step.record.state is S.PAUSED
    assert step.record.since == NOW
    assert step.record.stop_target is None
    assert step.record.run_state is None
    assert step.record.until is None
    assert step.record.note == ""
    assert step.record.session_id == "new"
    assert step.actions == ()  # nothing typed, no report
    assert step.finished_run is False and step.remove is False


@pytest.mark.parametrize("run_state", [S.RUNNING, S.WAITING_ON_YOU, S.LIMITED, S.RETRYING])
def test_manual_clear_while_stopping_ends_the_run_and_stops_and_kills(run_state):
    r = rec(S.STOPPING, stop_target=StopTarget.STOP, run_state=run_state, until=NOW + 60, note="x")
    step = event(r, manual_clear())
    assert step.record.state is S.STOPPED
    assert step.record.since == NOW
    assert step.record.stop_target is None
    assert step.record.run_state is None
    assert step.record.until is None
    assert step.record.note == ""
    assert step.actions == (Kill(LANE.id),)
    assert step.finished_run is False and step.remove is False


@pytest.mark.parametrize("run_state", [S.RUNNING, S.WAITING_ON_YOU, S.LIMITED, S.RETRYING])
def test_manual_clear_while_removing_ends_the_run_and_removes_and_kills(run_state):
    r = rec(S.STOPPING, stop_target=StopTarget.REMOVE, run_state=run_state, until=NOW + 60)
    step = event(r, manual_clear())
    assert step.remove is True
    assert step.record.stop_target is None
    assert step.record.run_state is None
    assert step.actions == (Kill(LANE.id),)
    assert step.finished_run is False


def test_manual_clear_while_stopping_without_a_target_pauses():
    step = event(rec(S.STOPPING, stop_target=None, run_state=S.RUNNING), manual_clear())
    assert step.record.state is S.PAUSED
    assert step.actions == ()


@pytest.mark.parametrize("target", [StopTarget.PAUSE, StopTarget.STOP, StopTarget.REMOVE])
def test_manual_clear_while_stopping_ends_the_run_like_a_nothing_to_do_stop(target):
    # A NOTHING TO DO stop ends the run and saves no report: so does a manual /clear.
    r = rec(S.STOPPING, stop_target=target, run_state=S.RUNNING, until=None)
    cleared = event(r, manual_clear())
    ended = event(r, stop("No plan is ready.\nLANES: NOTHING TO DO"))
    assert cleared.record.state == ended.record.state
    assert cleared.record.stop_target == ended.record.stop_target
    assert cleared.record.run_state == ended.record.run_state
    assert cleared.remove == ended.remove
    assert cleared.actions == ended.actions
    assert cleared.finished_run == ended.finished_run


# --- events: PROMPT_SUBMIT ---------------------------------------------------------------


@pytest.mark.parametrize(
    "state", [S.WAITING_ON_YOU, S.LIMITED, S.RETRYING, S.NOTHING_TO_DO, S.DONE]
)
def test_waiting_limited_retrying_nothing_to_do_done_prompt_submit_becomes_running(state):
    r = rec(state, note="old", until=NOW + 60)
    step = event(r, ev(EventKind.PROMPT_SUBMIT, prompt="hello"))
    assert step.record.state is S.RUNNING
    assert step.record.since == NOW
    assert step.record.note == ""
    assert step.record.until is None
    assert step.actions == ()


def test_typing_during_clear_delay_cancels_clear():
    done = event(rec(S.RUNNING), stop(DONE_MSG))
    assert done.record.state is S.DONE
    until = done.record.until
    assert until == NOW + LANE.clear_delay_seconds

    typed = event(done.record, ev(EventKind.PROMPT_SUBMIT, prompt="one more thing"), now=NOW + 30)
    assert typed.record.state is S.RUNNING
    assert typed.record.until is None

    later = tick(typed.record, now=until + 1)
    assert later.actions == ()
    assert later.record.state is S.RUNNING

    # And the lane is classified again at its next stop.
    again = event(later.record, stop(WAITING_MSG), now=until + 50)
    assert again.record.state is S.WAITING_ON_YOU


@pytest.mark.parametrize("state", [S.STOPPED, S.STARTING, S.RUNNING, S.CRASHED])
def test_other_states_prompt_submit_changes_nothing(state):
    r = rec(state, note="keep")
    step = event(r, ev(EventKind.PROMPT_SUBMIT, prompt="hi"))
    assert step.record == r
    assert step.actions == ()


@pytest.mark.parametrize("run_state", [S.RUNNING, S.WAITING_ON_YOU, S.LIMITED])
def test_stopping_prompt_submit_stays_stopping_and_the_run_is_running_again(run_state):
    r = rec(
        S.STOPPING,
        stop_target=StopTarget.PAUSE,
        run_state=run_state,
        until=NOW + 600,
        note="usage limit",
    )
    step = event(r, ev(EventKind.PROMPT_SUBMIT, prompt="hi"))
    assert step.record == dataclasses.replace(r, run_state=S.RUNNING, until=None, note="")
    assert step.record.state is S.STOPPING
    assert step.record.since == SINCE
    assert step.actions == ()


# --- events: a PAUSED lane tracks whether its session has a turn open ---------------------


def test_paused_prompt_submit_records_an_open_turn_and_nothing_else():
    r = rec(S.PAUSED, note="keep")
    step = event(r, ev(EventKind.PROMPT_SUBMIT, prompt="hi"))
    assert step.record == dataclasses.replace(r, turn_open=True)
    assert step.record.state is S.PAUSED
    assert step.record.since == SINCE
    assert step.actions == ()


@pytest.mark.parametrize("state", [s for s in ALL_STATES if s is not S.PAUSED])
def test_only_a_paused_lane_tracks_an_open_turn(state):
    r = rec(state, stop_target=StopTarget.PAUSE if state is S.STOPPING else None)
    for e in (ev(EventKind.PROMPT_SUBMIT, prompt="hi"), stop("Done.")):
        assert event(r, e).record.turn_open is False


@pytest.mark.parametrize("message", [DONE_MSG, WAITING_MSG, NOTHING_MSG, "plain"])
def test_paused_stop_closes_the_turn_and_changes_nothing_else(message):
    r = rec(S.PAUSED, turn_open=True, note="keep")
    step = event(r, stop(message))
    assert step.record == dataclasses.replace(r, turn_open=False)
    assert step.actions == ()
    assert step.finished_run is False


def test_paused_stop_failure_closes_the_turn():
    r = rec(S.PAUSED, turn_open=True)
    for error in ("rate_limit", "server_error", None):
        step = event(r, failure(error, message="m"))
        assert step.record == dataclasses.replace(r, turn_open=False)
        assert step.actions == ()


def test_paused_stop_with_background_tasks_leaves_the_turn_open():
    r = rec(S.PAUSED, turn_open=True)
    assert event(r, stop(DONE_MSG, background_tasks=1)).record == r


def test_paused_stop_without_an_open_turn_changes_nothing():
    r = rec(S.PAUSED)
    assert event(r, stop(DONE_MSG)).record == r
    assert event(r, failure("rate_limit")).record == r


def test_paused_stop_with_background_tasks_opens_the_turn_it_is_still_working_on():
    # The session will wake by itself when its subagents finish: a resume must not clear it.
    step = event(rec(S.PAUSED), stop(DONE_MSG, background_tasks=2))
    assert step.record.turn_open is True
    assert event(step.record, stop(DONE_MSG, background_tasks=0)).record.turn_open is False


def test_every_state_change_closes_the_turn():
    open_turn = rec(S.PAUSED, turn_open=True)
    # Resume with the session gone: PAUSED -> STARTING.
    assert command(open_turn, cmd(CommandKind.RESUME, alive=False)).record.turn_open is False
    # A run that ends while stopping: STOPPING -> PAUSED / STOPPED.
    for target, state in ((StopTarget.PAUSE, S.PAUSED), (StopTarget.STOP, S.STOPPED)):
        stopping = rec(S.STOPPING, stop_target=target, run_state=S.RUNNING, turn_open=True)
        ended = event(stopping, stop(DONE_MSG)).record
        assert ended.state is state and ended.turn_open is False


# --- events: STOP in a run ---------------------------------------------------------------


@pytest.mark.parametrize("state", RUN_STATES + [S.STOPPING])
def test_running_waiting_limited_stopping_stop_with_background_tasks_changes_nothing(state):
    r = rec(
        state,
        note="keep",
        last_message="before",
        stop_target=StopTarget.STOP if state is S.STOPPING else None,
    )
    step = event(r, stop(DONE_MSG, background_tasks=2))
    assert step.record == r
    assert step.actions == ()
    assert step.finished_run is False


@pytest.mark.parametrize("state", RUN_STATES)
def test_running_waiting_limited_stop_done_becomes_done(state):
    step = event(rec(state, note="asking: something"), stop(DONE_MSG))
    assert step.record.state is S.DONE
    assert step.record.since == NOW
    assert step.record.note == ""
    assert step.record.until == NOW + LANE.clear_delay_seconds
    assert step.record.last_message == DONE_MSG
    assert step.actions == (SaveReport(LANE.id, DONE_MSG, "DONE"),)
    assert step.finished_run is True


def test_stop_done_uses_the_lanes_clear_delay():
    lane = dataclasses.replace(LANE, clear_delay_seconds=7)
    step = event(rec(S.RUNNING), stop(DONE_MSG), lane)
    assert step.record.until == NOW + 7


def test_stop_matching_done_pattern_becomes_done():
    lane = dataclasses.replace(LANE, done_pattern=re.compile(r"^Queue: started with \d+ open", re.M))
    message = "Shipped.\nQueue: started with 0 open, closed 1, opened 0"
    step = event(rec(S.RUNNING), stop(message), lane)
    assert step.record.state is S.DONE
    assert step.actions == (SaveReport(LANE.id, message, "DONE"),)


@pytest.mark.parametrize("state", RUN_STATES)
def test_running_waiting_limited_stop_nothing_to_do_becomes_nothing_to_do(state):
    step = event(rec(state, note="old"), stop(NOTHING_MSG))
    assert step.record.state is S.NOTHING_TO_DO
    assert step.record.since == NOW
    assert step.record.note == "Every plan is implemented."
    assert step.record.last_message == NOTHING_MSG
    assert step.actions == ()
    assert step.finished_run is False


@pytest.mark.parametrize("pending", [True, False])
def test_stop_nothing_to_do_keeps_a_wake_that_came_during_the_run(pending):
    step = event(rec(S.RUNNING, wake_pending=pending), stop(NOTHING_MSG))
    assert step.record.state is S.NOTHING_TO_DO
    assert step.record.wake_pending is pending


@pytest.mark.parametrize("state", RUN_STATES)
def test_running_waiting_limited_stop_waiting_becomes_waiting_on_you(state):
    step = event(rec(state), stop(WAITING_MSG))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == "Which database should I use?"
    assert step.record.last_message == WAITING_MSG
    assert step.actions == ()
    assert step.finished_run is False


def test_running_stop_without_marker_becomes_waiting_on_you():
    step = event(rec(S.RUNNING), stop("I could not decide between the two."))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == "I could not decide between the two."


# With no marker a judged verdict decides. Against an explicit marker it can only make the run
# WAITING: a Haiku mistake must not clear a session that waits, rerun a lane forever or lose a
# report. An unjudged stop is read from the markers as before.
NO_MARKER_MSG = "Committed 1.txt; all done."


@pytest.mark.parametrize("state", RUN_STATES)
def test_a_waiting_verdict_beats_a_done_marker(state):
    step = event(rec(state), stop(DONE_MSG, verdict=Verdict.WAITING))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == "Built the thing."
    # No report: the run did not finish. The session did not think it was waiting, so it sent no
    # push; lanes does.
    assert step.actions == (Notify("app implementer: waiting on you (Built the thing.)"),)
    assert step.finished_run is False


@pytest.mark.parametrize("state", RUN_STATES)
def test_a_done_verdict_does_not_beat_a_waiting_marker(state):
    step = event(rec(state), stop(WAITING_MSG, verdict=Verdict.DONE))
    assert step.record.state is S.WAITING_ON_YOU  # no /clear on a session that waits for you
    assert step.record.note == "Which database should I use?"
    assert step.record.until is None
    assert step.actions == ()
    assert step.finished_run is False


@pytest.mark.parametrize("state", RUN_STATES)
def test_a_done_verdict_does_not_beat_a_nothing_to_do_marker(state):
    step = event(rec(state), stop(NOTHING_MSG, verdict=Verdict.DONE))
    assert step.record.state is S.NOTHING_TO_DO  # not DONE: no rerun every clear_delay
    assert step.record.note == "Every plan is implemented."
    assert step.actions == ()
    assert step.finished_run is False


@pytest.mark.parametrize("state", RUN_STATES)
def test_a_nothing_to_do_verdict_does_not_beat_a_done_marker(state):
    step = event(rec(state), stop(DONE_MSG, verdict=Verdict.NOTHING_TO_DO))
    assert step.record.state is S.DONE  # the report and the sibling wake are kept
    assert step.actions == (SaveReport(LANE.id, DONE_MSG, "DONE"),)
    assert step.finished_run is True


@pytest.mark.parametrize("state", RUN_STATES)
def test_a_nothing_to_do_verdict_does_not_beat_a_waiting_marker(state):
    step = event(rec(state), stop(WAITING_MSG, verdict=Verdict.NOTHING_TO_DO))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.actions == ()


@pytest.mark.parametrize(
    "message, verdict",
    [
        (DONE_MSG, Verdict.DONE),
        (NOTHING_MSG, Verdict.NOTHING_TO_DO),
        (WAITING_MSG, Verdict.WAITING),
    ],
)
def test_a_judged_stop_that_agrees_with_its_marker_is_the_same_as_an_unjudged_one(message, verdict):
    assert event(rec(S.RUNNING), stop(message, verdict=verdict)) == event(rec(S.RUNNING), stop(message))


@pytest.mark.parametrize("state", RUN_STATES)
def test_a_done_verdict_needs_no_marker(state):
    step = event(rec(state), stop(NO_MARKER_MSG, verdict=Verdict.DONE))
    assert step.record.state is S.DONE
    assert step.actions == (SaveReport(LANE.id, NO_MARKER_MSG, "DONE"),)
    assert step.finished_run is True


def test_a_nothing_to_do_verdict_needs_no_marker_and_the_note_is_the_last_line():
    step = event(rec(S.RUNNING), stop("Looked around.\nNo plan is ready.", verdict=Verdict.NOTHING_TO_DO))
    assert step.record.state is S.NOTHING_TO_DO
    assert step.record.note == "No plan is ready."


def test_a_waiting_verdict_without_a_marker_waits_with_the_summary_as_the_note():
    step = event(rec(S.RUNNING), stop("Which database should I use?", verdict=Verdict.WAITING))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == "Which database should I use?"


def test_a_judged_verdict_beats_the_done_pattern():
    lane = dataclasses.replace(LANE, done_pattern=re.compile(r"^Queue: started with \d+ open", re.M))
    message = "Stuck on a failing test.\nQueue: started with 0 open, closed 0, opened 0"
    step = event(rec(S.RUNNING), stop(message, verdict=Verdict.WAITING), lane)
    assert step.record.state is S.WAITING_ON_YOU


@pytest.mark.parametrize(
    "message, state",
    [
        (DONE_MSG, S.DONE),
        (NOTHING_MSG, S.NOTHING_TO_DO),
        (WAITING_MSG, S.WAITING_ON_YOU),
        (NO_MARKER_MSG, S.WAITING_ON_YOU),
    ],
)
def test_an_unjudged_stop_is_read_from_the_markers(message, state):
    step = event(rec(S.RUNNING), stop(message, verdict=Verdict.UNJUDGED))
    assert step.record.state is state
    assert step.record == event(rec(S.RUNNING), stop(message)).record  # the default is UNJUDGED


def test_an_unjudged_stop_still_honours_the_done_pattern():
    lane = dataclasses.replace(LANE, done_pattern=re.compile(r"^Queue: started with \d+ open", re.M))
    step = event(rec(S.RUNNING), stop("Shipped.\nQueue: started with 0 open", verdict=Verdict.UNJUDGED), lane)
    assert step.record.state is S.DONE


# A judge that says WAITING over a DONE or NOTHING TO DO marker: the session did not think it was
# waiting, so it sent no push. lanes sends one.


@pytest.mark.parametrize("state", RUN_STATES)
@pytest.mark.parametrize(
    "message, note",
    [
        ("Shipped it. Which branch should I open the PR from?\nLANES: DONE", "Shipped it. Which branch should I open the PR from?"),
        ("Nothing is ready; unsure why.\n**LANES: NOTHING TO DO**", "Nothing is ready; unsure why."),
        ("1. Which one?\n\n1) LANES: DONE", "1. Which one?"),
    ],
)
def test_a_judged_waiting_over_a_done_or_nothing_marker_notifies_with_the_summary(state, message, note):
    step = event(rec(state), stop(message, verdict=Verdict.WAITING))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == note
    assert step.actions == (Notify(f"app implementer: waiting on you ({note})"),)
    assert step.finished_run is False


def test_a_judged_waiting_over_a_bare_marker_notifies_without_empty_brackets():
    step = event(rec(S.RUNNING), stop("LANES: DONE", verdict=Verdict.WAITING))
    assert step.record.note == ""
    assert step.actions == (Notify("app implementer: waiting on you"),)


@pytest.mark.parametrize("state", RUN_STATES)
@pytest.mark.parametrize(
    "message, verdict",
    [
        (WAITING_MSG, Verdict.WAITING),  # the session itself said waiting: it sent its own push
        (WAITING_MSG, Verdict.DONE),
        (WAITING_MSG, Verdict.UNJUDGED),
        (WAITING_MSG, Verdict.NOTHING_TO_DO),
        ("Which database should I use?", Verdict.WAITING),  # no marker at all
        ("Which database should I use?", Verdict.UNJUDGED),
        (DONE_MSG, Verdict.DONE),  # not waiting
        (NOTHING_MSG, Verdict.NOTHING_TO_DO),
        (DONE_MSG, Verdict.UNJUDGED),
    ],
)
def test_no_notification_unless_the_judge_overrode_a_done_or_nothing_marker(state, message, verdict):
    step = event(rec(state), stop(message, verdict=verdict))
    assert not any(isinstance(a, Notify) for a in step.actions)


@pytest.mark.parametrize("message", [DONE_MSG, NOTHING_MSG])
def test_a_judged_waiting_while_stopping_notifies_and_the_run_goes_on(message):
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING)
    step = event(r, stop(message, verdict=Verdict.WAITING))
    assert step.record.state is S.STOPPING
    assert step.record.run_state is S.WAITING_ON_YOU
    note = step.record.note
    assert note in ("Built the thing.", "Every plan is implemented.")
    assert step.actions == (Notify(f"app implementer: waiting on you ({note})"),)


def test_a_waiting_marker_while_stopping_does_not_notify():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING)
    assert event(r, stop(WAITING_MSG)).actions == ()
    assert event(r, stop(WAITING_MSG, verdict=Verdict.DONE)).actions == ()


def test_waiting_on_you_stop_waiting_keeps_since():
    step = event(rec(S.WAITING_ON_YOU, since=SINCE), stop(WAITING_MSG))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.since == SINCE


def test_running_stop_waiting_sets_since():
    step = event(rec(S.RUNNING, since=SINCE), stop(WAITING_MSG))
    assert step.record.since == NOW


# --- events: STOP_FAILURE ----------------------------------------------------------------


@pytest.mark.parametrize("state", [S.RUNNING, S.WAITING_ON_YOU])
def test_running_waiting_stop_failure_rate_limit_becomes_limited(state):
    step = event(rec(state), failure("rate_limit", message="You hit your limit"))
    assert step.record.state is S.LIMITED
    assert step.record.since == NOW
    assert step.record.until == NOW + LANE.limit_retry_seconds
    assert step.record.note == "usage limit"
    assert step.record.last_message == "You hit your limit"
    assert step.actions == ()


def test_rate_limit_retry_uses_the_lanes_limit_retry_seconds():
    lane = dataclasses.replace(LANE, limit_retry_seconds=90)
    step = event(rec(S.RUNNING), failure("rate_limit"), lane)
    assert step.record.until == NOW + 90


@pytest.mark.parametrize("state", [S.RUNNING, S.WAITING_ON_YOU])
def test_running_waiting_stop_failure_other_error_becomes_waiting_on_you(state):
    step = event(rec(state), failure("authentication_failed", message="please log in"))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == "API error: authentication_failed"
    assert step.record.last_message == "please log in"
    assert step.actions == (
        Notify("app implementer: stopped on an API error (authentication_failed)"),
    )


def test_stop_failure_error_is_collapsed_to_one_line():
    step = event(rec(S.RUNNING), failure("billing_error\n  x"))
    assert step.record.note == "API error: billing_error x"
    assert step.actions == (Notify("app implementer: stopped on an API error (billing_error x)"),)


@pytest.mark.parametrize(
    "state, error",
    [
        (S.LIMITED, "rate_limit"),
        (S.RETRYING, "server_error"),
        (S.RETRYING, "rate_limit"),
        (S.LIMITED, "server_error"),
        (S.DONE, "rate_limit"),
        (S.NOTHING_TO_DO, "server_error"),
        (S.PAUSED, "server_error"),
        (S.STARTING, "server_error"),
    ],
)
def test_other_states_stop_failure_changes_nothing(state, error):
    r = rec(state, note="keep")
    step = event(r, failure(error, message="m"))
    assert step.record == r
    assert step.actions == ()


# --- events: STOP_FAILURE, an API error lanes retries ------------------------------------

STOPPED_ARRIVING = "The response stopped arriving. The response above may be incomplete."


def retry_note(error="server_error", text="", streak=1, minutes=1, now=NOW) -> str:
    at = datetime.datetime.fromtimestamp(now + minutes * 60).strftime("%H:%M")
    head = f"API error ({error}): {text}" if text else f"API error ({error})"
    return f"retry {streak} at {at} · {head}"


@pytest.mark.parametrize("state", [S.RUNNING, S.WAITING_ON_YOU])
def test_server_error_makes_the_lane_retrying(state):
    step = event(
        rec(state),
        failure("server_error", message=f"API Error: {STOPPED_ARRIVING}"),
    )
    assert step.record.state is S.RETRYING
    assert step.record.since == NOW
    assert step.record.until == NOW + 60
    assert step.record.failures == 1
    at = datetime.datetime.fromtimestamp(NOW + 60).strftime("%H:%M")
    assert step.record.note == (
        f"retry 1 at {at} · API error (server_error): The response stopped arriving. "
        "The response above may be incomplete."
    )
    assert step.record.last_message == f"API Error: {STOPPED_ARRIVING}"
    assert step.actions == ()


@pytest.mark.parametrize(
    "error", ["server_error", "unknown", "max_output_tokens", "overloaded", None, ""]
)
def test_every_retry_class_error_makes_the_lane_retrying(error):
    step = event(rec(S.RUNNING), failure(error))
    assert step.record.state is S.RETRYING
    assert step.record.until == NOW + 60
    assert step.actions == ()


def test_stop_failure_without_an_error_is_retried():
    step = event(rec(S.RUNNING), failure(None))
    assert step.record.state is S.RETRYING
    assert step.record.note == retry_note("unknown")


def test_stop_failure_with_an_empty_error_is_named_unknown_too():
    assert event(rec(S.RUNNING), failure("")).record.note == retry_note("unknown")


def test_stop_failure_with_a_blank_error_is_named_unknown_and_retried():
    step = event(rec(S.RUNNING), failure("  \n "))
    assert step.record.state is S.RETRYING
    assert step.record.note == retry_note("unknown")


@pytest.mark.parametrize(
    "message, text",
    [
        (f"API Error: {STOPPED_ARRIVING}", STOPPED_ARRIVING),
        (STOPPED_ARRIVING, STOPPED_ARRIVING),  # no prefix to strip
        ("API Error: Connection lost mid-response", "Connection lost mid-response"),
        ("API Error:   spaced \n\n out\r\n text ", "spaced out text"),
        ("API Error:\nconnection lost", "connection lost"),
        ("  API Error: leading space", "leading space"),
        ("Not an API Error: inside", "Not an API Error: inside"),  # only a leading one goes
        ("API Error: API Error: twice", "API Error: twice"),  # and only one
    ],
)
def test_the_note_carries_the_message_on_one_line_without_its_prefix(message, text):
    note = event(rec(S.RUNNING), failure("server_error", message=message)).record.note
    assert note == retry_note(text=text)


@pytest.mark.parametrize("message", ["", "   ", "API Error: ", "API Error:", " \n API Error: \n"])
def test_the_note_without_a_message_text_leaves_out_the_colon(message):
    note = event(rec(S.RUNNING), failure("server_error", message=message)).record.note
    assert note == retry_note()
    assert note.endswith(" · API error (server_error)")


def test_the_note_cuts_the_text_to_80_characters_and_drops_the_space_it_ends_on():
    long = "x" * 79 + " " + "y" * 30
    cut = event(rec(S.RUNNING), failure("server_error", message=f"API Error: {long}")).record.note
    assert cut == retry_note(text="x" * 79)

    exact = "z" * 80
    full = event(rec(S.RUNNING), failure("server_error", message=exact)).record.note
    assert full == retry_note(text=exact)

    over = event(rec(S.RUNNING), failure("server_error", message="z" * 81)).record.note
    assert over == retry_note(text=exact)


def test_the_note_names_the_try_and_when_it_comes_first():
    for failures_before, streak, minutes in [(0, 1, 1), (1, 2, 2), (2, 3, 5), (4, 5, 15), (5, 6, 30)]:
        r = rec(S.RUNNING, failures=failures_before, retried_at=NOW - 30)
        note = event(r, failure("server_error")).record.note
        assert note == retry_note(streak=streak, minutes=minutes)


@pytest.mark.parametrize("failures", range(7))
def test_failures_in_a_row_back_off(failures):
    expected = [60, 120, 300, 600, 900, 1800, 1800][failures]
    r = rec(S.RUNNING, failures=failures, retried_at=NOW - 30)
    step = event(r, failure("server_error"))
    assert step.record.until - NOW == expected
    assert step.record.failures == failures + 1


def test_the_backoff_has_no_cap_on_the_number_of_tries():
    r = rec(S.RUNNING, failures=500, retried_at=NOW - 30)
    step = event(r, failure("server_error"))
    assert step.record.until == NOW + 1800
    assert step.record.failures == 501


def test_streak_restarts_after_ten_minutes_of_work():
    restarted = event(rec(S.RUNNING, failures=4, retried_at=NOW - 600), failure("server_error"))
    assert restarted.record.failures == 1
    assert restarted.record.until == NOW + 60
    continued = event(rec(S.RUNNING, failures=4, retried_at=NOW - 599), failure("server_error"))
    assert continued.record.failures == 5
    assert continued.record.until == NOW + 900


def test_a_streak_needs_a_failure_before_it_to_continue():
    step = event(rec(S.RUNNING, failures=0, retried_at=NOW - 1), failure("server_error"))
    assert step.record.failures == 1


def test_a_first_failure_that_never_retried_starts_the_streak_at_one():
    step = event(rec(S.WAITING_ON_YOU, failures=2, retried_at=0.0), failure("server_error"))
    assert step.record.failures == 1


def test_a_failure_does_not_move_retried_at():
    r = rec(S.RUNNING, failures=1, retried_at=NOW - 30)
    assert event(r, failure("server_error")).record.retried_at == NOW - 30


@pytest.mark.parametrize(
    "failures_before, notified",
    [(0, False), (1, False), (2, True), (3, False), (4, False), (9, False)],
)
def test_third_failure_in_a_row_notifies_once(failures_before, notified):
    r = rec(S.RUNNING, failures=failures_before, retried_at=NOW - 30)
    step = event(r, failure("server_error"))
    if notified:
        assert step.actions == (
            Notify(
                "app implementer: keeps stopping on API errors (server_error); "
                "lanes keeps retrying, next try in 5 min"
            ),
        )
    else:
        assert step.actions == ()


def test_the_streak_notice_names_the_error_on_one_line():
    r = rec(S.RUNNING, failures=2, retried_at=NOW - 30)
    step = event(r, failure(None))
    assert step.actions == (
        Notify(
            "app implementer: keeps stopping on API errors (unknown); "
            "lanes keeps retrying, next try in 5 min"
        ),
    )


def test_a_streak_that_restarted_is_not_told_again_before_its_third():
    long_streak = rec(S.RUNNING, failures=7, retried_at=NOW - 5_000)
    restarted = event(long_streak, failure("server_error"))
    assert restarted.record.failures == 1
    assert restarted.actions == ()

    again = event(rec(S.RUNNING, failures=2, retried_at=NOW - 30), failure("server_error"))
    assert [type(a) for a in again.actions] == [Notify]  # its own third is told once more


@pytest.mark.parametrize("error", ["server_error", "unknown", "max_output_tokens", "overloaded", None])
def test_retry_off_keeps_the_old_behaviour(error):
    lane = dataclasses.replace(LANE, retry_api_errors=False)
    step = event(rec(S.RUNNING), failure(error, message="m"), lane)
    shown = error or "unknown"
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == f"API error: {shown}"
    assert step.record.until is None
    assert step.record.failures == 0
    assert step.actions == (Notify(f"app implementer: stopped on an API error ({shown})"),)


def test_retry_off_still_limits_on_a_rate_limit():
    lane = dataclasses.replace(LANE, retry_api_errors=False)
    step = event(rec(S.RUNNING), failure("rate_limit"), lane)
    assert step.record.state is S.LIMITED


def test_retry_off_while_stopping_keeps_the_old_behaviour():
    lane = dataclasses.replace(LANE, retry_api_errors=False)
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING)
    step = event(r, failure("server_error", message="busy"), lane)
    assert step.record == dataclasses.replace(
        r, note="API error: server_error", last_message="busy", run_state=S.WAITING_ON_YOU
    )
    assert step.actions == (Notify("app implementer: stopped on an API error (server_error)"),)


@pytest.mark.parametrize(
    "error", ["authentication_failed", "billing_error", "invalid_request", "something new"]
)
def test_an_error_a_retry_cannot_fix_is_still_waiting_on_you(error):
    step = event(rec(S.RUNNING), failure(error))
    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.until is None
    assert step.record.failures == 0
    assert step.record.note == f"API error: {error}"
    assert step.actions == (Notify(f"app implementer: stopped on an API error ({error})"),)


def test_a_retry_class_stop_failure_in_retrying_changes_nothing():
    r = rec(S.RETRYING, until=NOW + 30, failures=1, note="keep")
    step = event(r, failure("server_error", message="m"))
    assert step.record == r
    assert step.actions == ()


def test_retrying_lane_gets_try_again_when_due():
    r = rec(S.RETRYING, until=NOW, failures=2, note="API error (server_error) · retry 2 in 2 min")
    step = tick(r)
    assert step.record.state is S.RUNNING
    assert step.record.since == NOW
    assert step.record.until is None
    assert step.record.note == ""
    assert step.record.retried_at == NOW
    assert step.record.failures == 2
    assert step.actions == (Type(LANE.id, "try again"),)

    early = rec(S.RETRYING, until=NOW + 1, failures=2, note="keep")
    waiting = tick(early)
    assert waiting.record == early
    assert waiting.actions == ()


def test_a_retrying_lane_without_a_deadline_retries_rather_than_sticking():
    step = tick(rec(S.RETRYING, until=None))
    assert step.record.state is S.RUNNING
    assert types(step) == ["try again"]


def test_a_retrying_lane_with_the_session_gone_crashes_instead_of_retrying():
    step = tick(rec(S.RETRYING, until=NOW - 1), alive=False)
    assert step.record.state is S.CRASHED
    assert [type(a) for a in step.actions] == [Notify]


def test_a_retrying_lane_keeps_a_wake_that_came_meanwhile():
    step = tick(rec(S.RETRYING, until=NOW - 1), head_changed=True)
    assert types(step) == ["try again"]
    assert step.record.wake_pending is True


def test_try_again_is_typed_once():
    first = tick(rec(S.RETRYING, until=NOW - 1))
    again = tick(first.record, now=NOW + 5)
    assert types(first) == ["try again"]
    assert again.actions == ()
    assert again.record == first.record


def test_typing_into_a_retrying_lane_counts_as_a_retry():
    r = rec(S.RETRYING, until=NOW + 60, failures=2, note="API error (server_error) · retry 2 in 2 min")
    step = event(r, ev(EventKind.PROMPT_SUBMIT, prompt="try again"))
    assert step.record.state is S.RUNNING
    assert step.record.since == NOW
    assert step.record.until is None
    assert step.record.retried_at == NOW
    assert step.record.note == ""
    assert step.record.failures == 2
    assert step.actions == ()


def test_the_prompt_of_a_retry_lanes_typed_itself_changes_nothing():
    due = tick(rec(S.RETRYING, until=NOW - 1, failures=2))
    submitted = event(due.record, ev(EventKind.PROMPT_SUBMIT, prompt="try again"), now=NOW + 1)
    assert submitted.record == due.record


def test_a_failure_right_after_a_retry_continues_the_streak():
    first = event(rec(S.RUNNING), failure("server_error"))
    assert (first.record.failures, first.record.until) == (1, NOW + 60)
    retry_at = first.record.until
    retried = tick(first.record, now=retry_at)
    assert types(retried) == ["try again"] and retried.record.retried_at == retry_at

    second = event(retried.record, failure("server_error"), now=retry_at + 20)
    assert second.record.failures == 2
    assert second.record.until == retry_at + 20 + 120

    retry_at = second.record.until
    retried = tick(second.record, now=retry_at)
    third = event(retried.record, failure("server_error"), now=retry_at + 5)
    assert third.record.failures == 3
    assert third.record.until == retry_at + 5 + 300
    assert [type(a) for a in third.actions] == [Notify]


def test_a_typed_retry_also_continues_the_streak():
    first = event(rec(S.RUNNING), failure("server_error"))
    typed = event(first.record, ev(EventKind.PROMPT_SUBMIT, prompt="try again"), now=NOW + 10)
    second = event(typed.record, failure("server_error"), now=NOW + 40)
    assert second.record.failures == 2
    assert second.record.until == NOW + 40 + 120


@pytest.mark.parametrize(
    "message, state",
    [(DONE_MSG, S.DONE), (WAITING_MSG, S.WAITING_ON_YOU), (NOTHING_MSG, S.NOTHING_TO_DO)],
)
@pytest.mark.parametrize("before", RUN_STATES)
def test_a_normal_stop_resets_the_streak(before, message, state):
    step = event(rec(before, failures=3, retried_at=NOW - 5), stop(message))
    assert step.record.state is state
    assert step.record.failures == 0


@pytest.mark.parametrize("message", [DONE_MSG, WAITING_MSG, NOTHING_MSG])
def test_a_normal_stop_in_stopping_resets_the_streak(message):
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING, failures=3)
    step = event(r, stop(message))
    assert step.record.failures == 0


def test_a_stop_that_waits_on_its_subagents_ends_the_streak_and_nothing_else():
    r = rec(S.RUNNING, failures=3, retried_at=NOW - 5)
    step = event(r, stop(DONE_MSG, background_tasks=1))
    assert step.record == dataclasses.replace(r, failures=0)
    assert step.actions == ()


@pytest.mark.parametrize("run_state", [S.RETRYING, S.LIMITED])
def test_a_repeated_failure_of_a_stopping_lane_changes_nothing(run_state):
    r = rec(
        S.STOPPING,
        stop_target=StopTarget.PAUSE,
        run_state=run_state,
        until=NOW + 50,
        failures=2,
        retried_at=NOW - 100,
        note="kept",
    )
    step = event(r, failure("server_error" if run_state is S.RETRYING else "rate_limit"))
    assert step.record == r
    assert step.actions == ()


def test_a_new_run_resets_the_streak():
    r = rec(S.STARTING, failures=4, retried_at=NOW - 5)
    step = event(r, ev(EventKind.SESSION_START, session_id="s", source="startup"))
    assert step.record.state is S.RUNNING
    assert step.record.failures == 0


def test_a_stop_after_a_retry_starts_the_streak_afresh():
    failed = event(rec(S.RUNNING, failures=3, retried_at=NOW - 5), failure("server_error"))
    assert failed.record.failures == 4
    retried = tick(failed.record, now=failed.record.until)
    done = event(retried.record, stop(DONE_MSG), now=retried.record.since + 30)
    assert done.record.failures == 0
    again = event(rec(S.RUNNING, failures=0, retried_at=NOW), failure("server_error"), now=NOW + 5)
    assert again.record.failures == 1


def test_cleared_retrying_lane_starts_the_next_run():
    fields = dict(note="old", runs=3, until=NOW + 50, last_message="m", wake_pending=True, failures=3)
    retrying = event(rec(S.RETRYING, **fields), manual_clear())
    limited = event(rec(S.LIMITED, **fields), manual_clear())
    assert retrying.record == dataclasses.replace(limited.record)
    assert retrying.record.state is S.RUNNING
    assert retrying.record.failures == 0
    assert retrying.record.until is None
    assert retrying.actions == limited.actions == (
        Type(LANE.id, protocol.command_text(LANE.command, True)),
    )


def test_stopping_lane_whose_run_is_retrying_gets_its_retry_when_due():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING)
    failed = event(r, failure("server_error", message="API Error: gone"))
    assert failed.record.state is S.STOPPING
    assert failed.record.run_state is S.RETRYING
    assert failed.record.until == NOW + 60
    assert failed.record.failures == 1
    assert failed.record.note == retry_note(text="gone")
    assert failed.record.since == SINCE
    assert failed.record.stop_target is StopTarget.PAUSE
    assert failed.actions == ()

    early = tick(failed.record, now=NOW + 59)
    assert early.record == failed.record and early.actions == ()
    due = tick(failed.record, now=NOW + 60)
    assert due.actions == (Type(LANE.id, "try again"),)
    assert due.record == dataclasses.replace(
        failed.record, run_state=S.RUNNING, until=None, note="", retried_at=NOW + 60
    )
    assert due.record.state is S.STOPPING


def test_the_streak_notice_comes_in_stopping_too():
    r = rec(
        S.STOPPING,
        stop_target=StopTarget.STOP,
        run_state=S.RUNNING,
        failures=2,
        retried_at=NOW - 30,
    )
    step = event(r, failure("server_error"))
    assert step.record.run_state is S.RETRYING
    assert [type(a) for a in step.actions] == [Notify]


@pytest.mark.parametrize("target", [StopTarget.PAUSE, StopTarget.STOP, StopTarget.REMOVE, None])
def test_stopping_retrying_run_past_until_types_try_again_and_stays_stopping(target):
    r = rec(
        S.STOPPING,
        stop_target=target,
        run_state=S.RETRYING,
        until=NOW - 1,
        note=retry_note(),
        failures=2,
        last_wake=7.0,
    )
    step = tick(r)
    assert step.actions == (Type(LANE.id, "try again"),)
    assert step.record == dataclasses.replace(
        r, run_state=S.RUNNING, until=None, note="", retried_at=NOW
    )
    assert step.record.state is S.STOPPING
    assert step.record.since == SINCE
    assert step.record.stop_target is target


def test_stopping_retrying_run_without_a_deadline_retries_rather_than_sticking():
    step = tick(rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RETRYING, until=None))
    assert types(step) == ["try again"]
    assert step.record.run_state is S.RUNNING


def test_stopping_retrying_run_with_the_session_gone_crashes_instead_of_retrying():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RETRYING, until=NOW - 1)
    step = tick(r, alive=False)
    assert step.record.state is S.CRASHED
    assert [type(a) for a in step.actions] == [Notify]


def test_stopping_try_again_is_typed_once_and_keeps_a_wake_that_came_meanwhile():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RETRYING, until=NOW - 1)
    first = tick(r, head_changed=True)
    assert types(first) == ["try again"]
    assert first.record.wake_pending is True
    again = tick(first.record, now=NOW + 5)
    assert again.actions == ()
    assert again.record == first.record


def test_typing_into_a_stopping_lane_whose_run_is_retrying_counts_as_a_retry():
    r = rec(
        S.STOPPING,
        stop_target=StopTarget.PAUSE,
        run_state=S.RETRYING,
        until=NOW + 600,
        note=retry_note(),
        failures=2,
    )
    step = event(r, ev(EventKind.PROMPT_SUBMIT, prompt="hi"))
    assert step.record == dataclasses.replace(
        r, run_state=S.RUNNING, until=None, note="", retried_at=NOW
    )
    assert step.record.state is S.STOPPING
    assert step.actions == ()


def test_typing_into_a_stopping_lane_that_is_not_retrying_leaves_retried_at_alone():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.WAITING_ON_YOU, retried_at=123.0)
    step = event(r, ev(EventKind.PROMPT_SUBMIT, prompt="hi"))
    assert step.record.retried_at == 123.0


def test_a_pause_of_a_retrying_lane_completes_once_its_retry_is_done():
    retrying = event(rec(S.RUNNING), failure("server_error"))
    assert retrying.record.state is S.RETRYING
    paused = command(retrying.record, cmd(CommandKind.PAUSE), now=NOW + 10)
    assert paused.record.state is S.STOPPING and paused.record.run_state is S.RETRYING

    early = tick(paused.record, now=NOW + 20)
    assert early.actions == ()
    due_at = retrying.record.until
    due = tick(paused.record, now=due_at)
    assert types(due) == ["try again"]
    assert due.record.state is S.STOPPING and due.record.run_state is S.RUNNING

    ended = event(due.record, stop(DONE_MSG), now=due_at + 60)
    assert ended.record.state is S.PAUSED
    assert ended.record.stop_target is None and ended.record.run_state is None
    assert ended.record.failures == 0
    assert ended.actions == (SaveReport(LANE.id, DONE_MSG, "DONE"),)


def test_a_stop_of_a_retrying_lane_completes_once_its_retry_is_done():
    stopping = command(rec(S.RETRYING, until=NOW + 100), cmd(CommandKind.STOP)).record
    assert stopping.run_state is S.RETRYING
    due = tick(stopping, now=NOW + 100)
    assert types(due) == ["try again"]
    ended = event(due.record, stop(NOTHING_MSG), now=NOW + 160)
    assert ended.record.state is S.STOPPED
    assert ended.actions == (Kill(LANE.id),)


def test_a_remove_of_a_retrying_lane_completes_once_its_retry_is_done():
    removing = command(rec(S.RETRYING, until=NOW + 100), cmd(CommandKind.REMOVE)).record
    due = tick(removing, now=NOW + 100)
    assert types(due) == ["try again"]
    ended = event(due.record, stop(DONE_MSG), now=NOW + 160)
    assert ended.remove is True


def test_retrying_pause_resume_still_retries_after_the_wait():
    retrying = rec(S.RETRYING, until=NOW + 100, note=retry_note(), failures=2)
    paused = command(retrying, cmd(CommandKind.PAUSE))
    assert paused.record.state is S.STOPPING
    assert paused.record.run_state is S.RETRYING

    resumed = command(paused.record, cmd(CommandKind.RESUME), now=NOW + 10)
    assert resumed.record.state is S.RETRYING
    assert resumed.record.until == NOW + 100
    assert resumed.record.failures == 2
    assert resumed.actions == ()

    assert tick(resumed.record, now=NOW + 99).actions == ()
    due = tick(resumed.record, now=NOW + 100)
    assert due.actions == (Type(LANE.id, "try again"),)
    assert due.record.state is S.RUNNING


def test_stop_now_of_a_retrying_lane_kills_it():
    step = command(rec(S.RETRYING, until=NOW + 100, failures=2), cmd(CommandKind.STOP_NOW))
    assert step.record.state is S.STOPPED
    assert step.record.note == "killed mid-run by stop --now"
    assert step.actions == (Kill(LANE.id),)


def test_drop_of_a_retrying_lane_ends_the_run_and_the_next_one_starts_afresh():
    dropped = command(
        rec(S.RETRYING, until=NOW + 60, failures=3, last_message="It failed."),
        cmd(CommandKind.DROP),
    )
    assert dropped.record.state is S.STARTING
    assert dropped.actions == (SaveReport(LANE.id, "It failed.", "DROPPED"), Type(LANE.id, "/clear"))
    started = event(
        dropped.record, ev(EventKind.SESSION_START, session_id="n", source="clear"), now=NOW + 5
    )
    assert started.record.state is S.RUNNING
    assert started.record.failures == 0
    assert started.record.until is None


def test_retrying_lane_keeps_the_project_busy():
    assert project_idle(PROJECT, recs(S.NOTHING_TO_DO, S.RETRYING), False) == (False, None)
    assert project_idle(PROJECT, recs(S.RETRYING, S.NOTHING_TO_DO), True) == (False, None)


# --- the retry streak and its delays -----------------------------------------------------


def test_the_retry_constants():
    assert RETRY_TEXT == "try again"
    assert RETRY_DELAYS_SECONDS == (60, 120, 300, 600, 900, 1800)
    assert RETRY_STREAK_WINDOW_SECONDS == 600


@pytest.mark.parametrize(
    "streak, delay",
    [(1, 60), (2, 120), (3, 300), (4, 600), (5, 900), (6, 1800), (7, 1800), (50, 1800)],
)
def test_retry_delay_follows_the_streak(streak, delay):
    assert retry_delay(streak) == delay


@pytest.mark.parametrize(
    "failures, retried_at, streak",
    [
        (0, NOW - 30, 1),  # nothing before it
        (3, NOW - 30, 4),  # soon after a retry: the streak goes on
        (3, NOW - 599.9, 4),
        (3, NOW - 600, 1),  # ten minutes of work: it starts again
        (3, NOW - 5_000, 1),
        (3, 0.0, 1),  # never retried
        (3, NOW + 5, 4),  # a clock that stepped back is not a long gap
    ],
)
def test_retry_streak(failures, retried_at, streak):
    assert retry_streak(failures, retried_at, NOW) == streak


# --- events: STOPPING --------------------------------------------------------------------


@pytest.mark.parametrize("message", [DONE_MSG, NOTHING_MSG])
def test_stopping_stop_done_or_nothing_to_do_pause_target_becomes_paused(message):
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, note="asking: x", run_state=S.RUNNING)
    step = event(r, stop(message))
    assert step.record.state is S.PAUSED
    assert step.record.since == NOW
    assert step.record.stop_target is None
    assert step.record.run_state is None
    assert step.record.last_message == message
    expected = (SaveReport(LANE.id, DONE_MSG, "DONE"),) if message == DONE_MSG else ()
    assert step.actions == expected
    assert step.remove is False


@pytest.mark.parametrize("message", [DONE_MSG, NOTHING_MSG])
def test_stopping_stop_done_or_nothing_to_do_stop_target_becomes_stopped_and_kills(message):
    r = rec(S.STOPPING, stop_target=StopTarget.STOP, run_state=S.WAITING_ON_YOU)
    step = event(r, stop(message))
    assert step.record.state is S.STOPPED
    assert step.record.since == NOW
    assert step.record.stop_target is None
    assert step.record.run_state is None
    expected = (SaveReport(LANE.id, DONE_MSG, "DONE"),) if message == DONE_MSG else ()
    assert step.actions == expected + (Kill(LANE.id),)
    assert step.remove is False


@pytest.mark.parametrize("message", [DONE_MSG, NOTHING_MSG])
def test_stopping_stop_done_or_nothing_to_do_remove_target_removes_and_kills(message):
    r = rec(S.STOPPING, stop_target=StopTarget.REMOVE, run_state=S.LIMITED)
    step = event(r, stop(message))
    assert step.remove is True
    assert step.record.stop_target is None
    assert step.record.run_state is None
    expected = (SaveReport(LANE.id, DONE_MSG, "DONE"),) if message == DONE_MSG else ()
    assert step.actions == expected + (Kill(LANE.id),)


@pytest.mark.parametrize(
    "message, expected_note", [(DONE_MSG, ""), (NOTHING_MSG, "Every plan is implemented.")]
)
@pytest.mark.parametrize("target", [StopTarget.PAUSE, StopTarget.STOP, StopTarget.REMOVE])
def test_stopping_stop_done_or_nothing_to_do_sets_the_note_like_a_running_stop(
    target, message, expected_note
):
    r = rec(S.STOPPING, stop_target=target, run_state=S.RUNNING, note="asking: stale question")
    stopping = event(r, stop(message))
    running = event(rec(S.RUNNING, note="asking: stale question"), stop(message))
    assert stopping.record.note == expected_note
    assert stopping.record.note == running.record.note


def test_stopping_stop_without_a_target_behaves_as_pause():
    step = event(rec(S.STOPPING, stop_target=None), stop(DONE_MSG))
    assert step.record.state is S.PAUSED


def test_stopping_stop_done_counts_as_a_finished_run():
    done = event(rec(S.STOPPING, stop_target=StopTarget.PAUSE), stop(DONE_MSG))
    nothing = event(rec(S.STOPPING, stop_target=StopTarget.PAUSE), stop(NOTHING_MSG))
    assert done.finished_run is True
    assert nothing.finished_run is False


@pytest.mark.parametrize(
    "message, verdict, paused",
    [
        (DONE_MSG, Verdict.WAITING, False),  # the judge says it is waiting: the run goes on
        (NOTHING_MSG, Verdict.WAITING, False),
        (NO_MARKER_MSG, Verdict.DONE, True),  # the judge says it finished: the pause lands
        (NO_MARKER_MSG, Verdict.NOTHING_TO_DO, True),
        (WAITING_MSG, Verdict.DONE, False),  # a marker that says waiting is not overruled
        (NOTHING_MSG, Verdict.DONE, True),  # the marker says nothing to do: the pause lands
        (DONE_MSG, Verdict.NOTHING_TO_DO, True),  # the marker says done: the pause lands
        (DONE_MSG, Verdict.UNJUDGED, True),  # the markers decide, as before
        (NO_MARKER_MSG, Verdict.UNJUDGED, False),
    ],
)
def test_stopping_stop_follows_the_verdict_without_a_marker_and_waiting_over_one(message, verdict, paused):
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING)
    step = event(r, stop(message, verdict=verdict))
    if paused:
        assert step.record.state is S.PAUSED
        assert step.record.run_state is None
    else:
        assert step.record.state is S.STOPPING
        assert step.record.run_state is S.WAITING_ON_YOU
        overridden = protocol.last_marker(message) in (
            protocol.Outcome.DONE,
            protocol.Outcome.NOTHING_TO_DO,
        )
        assert [type(a) for a in step.actions] == ([Notify] if overridden else [])


def test_stopping_a_done_marker_keeps_its_report_whatever_the_verdict_says():
    r = rec(S.STOPPING, stop_target=StopTarget.STOP, run_state=S.RUNNING)
    step = event(r, stop(DONE_MSG, verdict=Verdict.NOTHING_TO_DO))
    assert step.actions == (SaveReport(LANE.id, DONE_MSG, "DONE"), Kill(LANE.id))
    assert step.finished_run is True


def test_stopping_a_nothing_to_do_marker_is_not_made_done_by_the_verdict():
    r = rec(S.STOPPING, stop_target=StopTarget.STOP, run_state=S.RUNNING)
    step = event(r, stop(NOTHING_MSG, verdict=Verdict.DONE))
    assert step.actions == (Kill(LANE.id),)  # no report
    assert step.finished_run is False


def test_stopping_done_verdict_without_a_marker_saves_the_report():
    r = rec(S.STOPPING, stop_target=StopTarget.STOP, run_state=S.RUNNING)
    step = event(r, stop(NO_MARKER_MSG, verdict=Verdict.DONE))
    assert step.record.state is S.STOPPED
    assert step.actions == (SaveReport(LANE.id, NO_MARKER_MSG, "DONE"), Kill(LANE.id))
    assert step.finished_run is True


def test_stopping_stop_waiting_stays_stopping_and_updates_note():
    r = rec(S.STOPPING, stop_target=StopTarget.REMOVE, run_state=S.RUNNING, since=SINCE)
    step = event(r, stop(WAITING_MSG))
    assert step.record == dataclasses.replace(
        r, note="Which database should I use?", last_message=WAITING_MSG, run_state=S.WAITING_ON_YOU
    )
    assert step.actions == ()


def test_stopping_stop_failure_rate_limit_stays_stopping_and_the_run_is_limited():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING)
    step = event(r, failure("rate_limit", message="limit hit"))
    assert step.record == dataclasses.replace(
        r,
        note="usage limit",
        last_message="limit hit",
        run_state=S.LIMITED,
        until=NOW + LANE.limit_retry_seconds,
    )
    assert step.record.state is S.STOPPING
    assert step.record.since == SINCE
    assert step.actions == ()


def test_stopping_stop_failure_other_error_stays_stopping_notifies_and_the_run_waits():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING)
    step = event(r, failure("billing_error", message="busy"))
    assert step.record == dataclasses.replace(
        r, note="API error: billing_error", last_message="busy", run_state=S.WAITING_ON_YOU
    )
    assert step.actions == (Notify("app implementer: stopped on an API error (billing_error)"),)


# --- events: NOTIFICATION ----------------------------------------------------------------


@pytest.mark.parametrize("state", [S.RUNNING, S.STOPPING])
def test_running_stopping_notification_sets_asking_note(state):
    r = rec(state, stop_target=StopTarget.PAUSE if state is S.STOPPING else None)
    step = event(r, ev(EventKind.NOTIFICATION, message="Claude needs your permission to use Bash"))
    assert step.record == dataclasses.replace(
        r, note="asking: Claude needs your permission to use Bash"
    )
    assert step.actions == ()


def test_notification_note_is_collapsed_and_cut_to_120_characters():
    message = "line one\n\n   line   two\r\n" + "x" * 200
    step = event(rec(S.RUNNING), ev(EventKind.NOTIFICATION, message=message))
    collapsed = " ".join(message.split())
    assert step.record.note == "asking: " + collapsed[:120]
    assert "\n" not in step.record.note and "\r" not in step.record.note
    assert len(step.record.note) == len("asking: ") + 120


@pytest.mark.parametrize("state", [S.RUNNING, S.STOPPING])
@pytest.mark.parametrize("notification_type", ["idle_prompt", "auth_success"])
def test_notification_of_a_quiet_type_leaves_the_note_alone(state, notification_type):
    r = rec(state, note="keep", stop_target=StopTarget.PAUSE if state is S.STOPPING else None)
    e = ev(EventKind.NOTIFICATION, message="Claude is waiting", notification_type=notification_type)
    step = event(r, e)
    assert step.record == r
    assert step.actions == ()


@pytest.mark.parametrize(
    "notification_type", [None, "permission_prompt", "elicitation_dialog", "something_new"]
)
def test_notification_of_any_other_type_sets_the_asking_note(notification_type):
    e = ev(EventKind.NOTIFICATION, message="Approve?", notification_type=notification_type)
    step = event(rec(S.RUNNING), e)
    assert step.record.note == "asking: Approve?"


@pytest.mark.parametrize(
    "state", [S.WAITING_ON_YOU, S.LIMITED, S.RETRYING, S.DONE, S.NOTHING_TO_DO, S.PAUSED]
)
def test_other_states_notification_changes_nothing(state):
    r = rec(state, note="keep")
    step = event(r, ev(EventKind.NOTIFICATION, message="hello"))
    assert step.record == r


# --- events: last_message ----------------------------------------------------------------


@pytest.mark.parametrize(
    "state, e",
    [
        (S.RUNNING, stop(DONE_MSG)),
        (S.WAITING_ON_YOU, stop(NOTHING_MSG)),
        (S.LIMITED, stop(WAITING_MSG)),
        (S.RETRYING, stop(WAITING_MSG)),
        (S.RUNNING, failure("rate_limit", message=DONE_MSG)),
        (S.RUNNING, failure("server_error", message=DONE_MSG)),
        (S.RUNNING, failure("billing_error", message=DONE_MSG)),
        (S.STOPPING, failure("server_error", message=DONE_MSG)),
        (S.WAITING_ON_YOU, failure("server_error", message=DONE_MSG)),
        (S.STOPPING, stop(DONE_MSG)),
        (S.STOPPING, stop(WAITING_MSG)),
        (S.STOPPING, failure("rate_limit", message=DONE_MSG)),
    ],
)
def test_every_processed_stop_and_stop_failure_sets_last_message(state, e):
    r = rec(state, last_message="old", stop_target=StopTarget.PAUSE if state is S.STOPPING else None)
    assert event(r, e).record.last_message == e.message


# --- ticks -------------------------------------------------------------------------------


@pytest.mark.parametrize("state", sorted(MID_RUN, key=str))
def test_mid_run_tick_session_gone_becomes_crashed(state):
    r = rec(state, stop_target=StopTarget.PAUSE if state is S.STOPPING else None)
    step = tick(r, alive=False)
    assert step.record.state is S.CRASHED
    assert step.record.since == NOW
    assert step.actions == (
        Notify(
            "app implementer stopped mid-run (session gone). "
            "Restart it with: lanes restart app-implementer"
        ),
    )


def test_starting_tick_session_gone_becomes_crashed():
    step = tick(rec(S.STARTING), alive=False)
    assert step.record.state is S.CRASHED
    assert step.record.since == NOW
    assert step.actions == (
        Notify("app implementer didn't start. Check: lanes attach app-implementer"),
    )


def _overdue() -> LaneRecord:
    return tick(rec(S.STARTING, since=NOW - LANE.start_timeout_seconds - 1)).record


@pytest.mark.parametrize(
    ("kind", "target"),
    [
        (CommandKind.PAUSE, S.PAUSED),
        (CommandKind.STOP, S.STOPPED),
        (CommandKind.STOP_NOW, S.STOPPED),
    ],
)
def test_leaving_an_overdue_starting_by_command_resets_the_flag_and_its_note(kind, target):
    step = command(_overdue(), cmd(kind))
    assert step.record.state is target
    assert step.record.start_overdue is False
    assert step.record.note == ""


def test_an_overdue_lane_whose_session_is_gone_crashes_with_the_flag_reset():
    step = tick(_overdue(), alive=False)
    assert step.record.state is S.CRASHED
    assert step.record.start_overdue is False
    assert step.record.note == ""
    assert step.actions == (
        Notify("app implementer didn't start. Check: lanes attach app-implementer"),
    )


def test_an_overdue_lane_has_a_fresh_flag_in_its_next_starting_spell():
    crashed = tick(_overdue(), alive=False).record
    restarted = command(crashed, cmd(CommandKind.RESTART)).record
    assert restarted.state is S.STARTING
    assert restarted.start_overdue is False

    # ... so the new spell's own timeout is reported again.
    later = tick(restarted, now=restarted.since + LANE.start_timeout_seconds + 1)
    assert later.record.start_overdue is True
    assert later.actions == (Notify(OVERDUE_NOTE),)


def test_the_flag_stays_while_the_state_does_not_change():
    r = _overdue()
    again = tick(r, now=NOW + 5, head_changed=True)  # a wake trigger changes nothing else
    assert again.record.state is S.STARTING
    assert again.record.start_overdue is True
    assert again.record.since == r.since


@pytest.mark.parametrize("state", [S.DONE, S.NOTHING_TO_DO])
def test_done_nothing_to_do_tick_session_gone_relaunches(state):
    step = tick(rec(state, until=NOW + 500), alive=False)
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.actions == (Launch(LANE.id),)


OVERDUE_NOTE = (
    "session didn't start or /clear wasn't confirmed: "
    "lanes attach app-implementer and accept a folder-trust prompt, or type /clear there; "
    "the run then starts by itself"
)


def test_starting_tick_past_start_timeout_stays_starting_and_flags_it_overdue():
    r = rec(S.STARTING, since=NOW - LANE.start_timeout_seconds - 1, last_message="last run's end")
    step = tick(r)
    assert step.record == dataclasses.replace(r, start_overdue=True, note=OVERDUE_NOTE)
    assert step.record.since == r.since  # still the same STARTING spell
    assert step.actions == (Notify(OVERDUE_NOTE),)


def test_starting_tick_past_start_timeout_notifies_once():
    first = tick(rec(S.STARTING, since=NOW - LANE.start_timeout_seconds - 1))
    assert first.record.start_overdue is True

    later = tick(first.record, now=NOW + 600)
    assert later.record == first.record
    assert later.actions == ()


def test_starting_tick_at_exactly_the_start_timeout_waits():
    r = rec(S.STARTING, since=NOW - LANE.start_timeout_seconds)
    step = tick(r)
    assert step.record == r
    assert step.actions == ()


def test_done_tick_past_until_clears():
    step = tick(rec(S.DONE, until=NOW - 1))
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.record.until is None
    assert step.actions == (Type(LANE.id, "/clear"),)


def test_done_tick_at_until_clears_and_before_it_waits():
    assert tick(rec(S.DONE, until=NOW)).actions == (Type(LANE.id, "/clear"),)
    waiting = tick(rec(S.DONE, until=NOW + 1))
    assert waiting.actions == ()
    assert waiting.record.state is S.DONE


def test_done_tick_without_a_deadline_clears_rather_than_sticking():
    step = tick(rec(S.DONE, until=None))
    assert step.record.state is S.STARTING
    assert step.actions == (Type(LANE.id, "/clear"),)


def test_nothing_to_do_tick_head_changed_sets_wake_pending():
    r = rec(S.NOTHING_TO_DO, last_wake=NOW - 10)  # inside the throttle window
    step = tick(r, head_changed=True)
    assert step.record == dataclasses.replace(r, wake_pending=True)
    assert step.actions == ()


def test_nothing_to_do_tick_sibling_done_sets_wake_pending():
    r = rec(S.NOTHING_TO_DO, last_wake=NOW - 10)
    step = tick(r, siblings_done=frozenset({"app-planner"}))
    assert step.record.wake_pending is True
    assert step.record.state is S.NOTHING_TO_DO


def test_nothing_to_do_tick_head_changed_ignored_when_lane_does_not_wake_on_commits():
    lane = dataclasses.replace(LANE, wake_on_commits=False)
    r = rec(S.NOTHING_TO_DO)
    step = tick(r, lane=lane, head_changed=True)
    assert step.record == r
    assert step.actions == ()


def test_nothing_to_do_tick_unrelated_sibling_done_is_ignored():
    r = rec(S.NOTHING_TO_DO)
    step = tick(r, siblings_done=frozenset({"someone-else"}))
    assert step.record == r
    assert step.actions == ()


def test_nothing_to_do_tick_trigger_wakes_in_the_same_tick_when_throttle_is_open():
    r = rec(S.NOTHING_TO_DO, last_wake=NOW - 300)
    step = tick(r, head_changed=True)
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.record.last_wake == NOW
    assert step.record.wake_pending is False
    assert step.actions == (Type(LANE.id, "/clear"),)


def test_nothing_to_do_tick_pending_wake_starts_after_poll_interval():
    r = rec(S.NOTHING_TO_DO, wake_pending=True, last_wake=NOW - 300)
    step = tick(r)
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.record.last_wake == NOW
    assert step.record.wake_pending is False
    assert step.actions == (Type(LANE.id, "/clear"),)


def test_nothing_to_do_tick_pending_wake_inside_poll_interval_waits():
    r = rec(S.NOTHING_TO_DO, wake_pending=True, last_wake=NOW - 299)
    step = tick(r)
    assert step.record == r
    assert step.actions == ()


def test_wake_throttled_by_poll_interval():
    lane_ctx = dict(siblings_done=frozenset({"app-planner"}), poll_interval=300)
    first = tick(rec(S.NOTHING_TO_DO, last_wake=0.0), now=1_000.0, **lane_ctx)
    assert first.actions == (Type(LANE.id, "/clear"),)
    assert first.record.state is S.STARTING

    # The wake runs: the new session starts and the lane has nothing to do again.
    started = event(first.record, ev(EventKind.SESSION_START, session_id="s2"), now=1_002.0)
    again = event(started.record, stop(NOTHING_MSG), now=1_005.0)
    assert again.record.state is S.NOTHING_TO_DO

    second = tick(again.record, now=1_010.0, **lane_ctx)
    assert second.actions == ()
    assert types(first) + types(second) == ["/clear"]


def test_pending_wake_survives_throttle():
    lane_ctx = dict(poll_interval=300)
    r = rec(S.NOTHING_TO_DO, last_wake=1_000.0)

    inside = tick(r, now=1_010.0, head_changed=True, **lane_ctx)
    assert inside.actions == ()
    assert inside.record.wake_pending is True

    # Nothing new happens in the following ticks, but the pending wake is still there.
    waiting = tick(inside.record, now=1_299.0, **lane_ctx)
    assert waiting.actions == ()
    assert waiting.record.wake_pending is True

    fired = tick(waiting.record, now=1_300.0, **lane_ctx)
    assert fired.actions == (Type(LANE.id, "/clear"),)
    assert fired.record.state is S.STARTING
    assert fired.record.wake_pending is False
    assert fired.record.last_wake == 1_300.0


def test_limited_tick_past_until_continues():
    step = tick(rec(S.LIMITED, until=NOW - 1, note="usage limit"))
    assert step.record.state is S.RUNNING
    assert step.record.since == NOW
    assert step.record.until is None
    assert step.record.note == ""
    assert step.actions == (Type(LANE.id, "continue"),)


def test_limited_tick_before_until_waits():
    r = rec(S.LIMITED, until=NOW + 1, note="usage limit")
    step = tick(r)
    assert step.record == r
    assert step.actions == ()


def test_limited_tick_session_gone_crashes_instead_of_continuing():
    step = tick(rec(S.LIMITED, until=NOW - 1), alive=False)
    assert step.record.state is S.CRASHED
    assert [type(a) for a in step.actions] == [Notify]


def test_done_tick_session_gone_relaunches_instead_of_clearing():
    step = tick(rec(S.DONE, until=NOW - 1), alive=False)
    assert step.actions == (Launch(LANE.id),)


def test_starting_tick_session_gone_crashes_instead_of_timing_out():
    step = tick(rec(S.STARTING, since=NOW - 1_000), alive=False)
    assert step.record.state is S.CRASHED
    assert step.actions == (
        Notify("app implementer didn't start. Check: lanes attach app-implementer"),
    )


@pytest.mark.parametrize(
    "state", [S.STOPPED, S.RUNNING, S.WAITING_ON_YOU, S.PAUSED, S.STOPPING, S.CRASHED]
)
def test_quiet_states_tick_alive_changes_nothing(state):
    r = rec(state, until=NOW - 10, last_wake=0.0)
    step = tick(r)
    assert step.record == r
    assert step.actions == ()


@pytest.mark.parametrize("state", ALL_STATES)
@pytest.mark.parametrize(
    "trigger",
    [dict(head_changed=True), dict(siblings_done=frozenset({"app-planner", "other"}))],
    ids=["head-changed", "sibling-done"],
)
def test_any_state_tick_trigger_sets_wake_pending_and_nothing_else(state, trigger):
    # Nothing else is due: the deadlines are ahead and the wake throttle is closed.
    r = rec(
        state,
        since=NOW - 1,
        until=NOW + 1_000,
        last_wake=NOW - 1,
        stop_target=StopTarget.PAUSE if state is S.STOPPING else None,
        run_state=S.RUNNING if state is S.STOPPING else None,
    )
    step = tick(r, **trigger)
    assert step.record == dataclasses.replace(r, wake_pending=True)
    assert step.actions == ()


@pytest.mark.parametrize("state", [S.RUNNING, S.PAUSED, S.NOTHING_TO_DO])
def test_tick_without_a_matching_trigger_leaves_wake_pending_alone(state):
    lane = dataclasses.replace(LANE, wake_on_commits=False)
    r = rec(state, last_wake=NOW - 1)
    step = tick(r, lane=lane, head_changed=True, siblings_done=frozenset({"someone-else"}))
    assert step.record == r


def test_wake_during_a_run_survives_into_nothing_to_do():
    running = rec(S.RUNNING, last_wake=NOW - 1_000)
    during = tick(running, siblings_done=frozenset({"app-planner"}))
    assert during.actions == ()
    assert during.record.wake_pending is True

    ended = event(during.record, stop(NOTHING_MSG), now=NOW + 10)
    assert ended.record.state is S.NOTHING_TO_DO
    assert ended.record.wake_pending is True

    later = tick(ended.record, now=NOW + 11)
    assert later.actions == (Type(LANE.id, "/clear"),)
    assert later.record.state is S.STARTING
    assert later.record.wake_pending is False
    assert later.record.last_wake == NOW + 11


def test_wake_during_a_run_still_respects_the_poll_interval():
    running = rec(S.RUNNING, last_wake=NOW - 100)
    during = tick(running, head_changed=True)
    ended = event(during.record, stop(NOTHING_MSG), now=NOW + 10)

    early = tick(ended.record, now=NOW + 199)
    assert early.actions == ()
    assert early.record.wake_pending is True

    fires = tick(early.record, now=NOW + 200)
    assert fires.actions == (Type(LANE.id, "/clear"),)


def test_wake_trigger_while_starting_is_cleared_by_the_runs_session_start():
    starting = rec(S.STARTING, since=NOW - 1, last_wake=0.0)
    triggered = tick(starting, head_changed=True)
    assert triggered.record.wake_pending is True

    started = event(triggered.record, ev(EventKind.SESSION_START, session_id="s2"), now=NOW + 2)
    assert started.record.wake_pending is False

    ended = event(started.record, stop(NOTHING_MSG), now=NOW + 5)
    assert ended.record.state is S.NOTHING_TO_DO
    assert tick(ended.record, now=NOW + 6).actions == ()


def test_stopping_tick_session_gone_with_a_pause_target_crashes():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.LIMITED)
    step = tick(r, alive=False)
    assert step.record.state is S.CRASHED
    assert step.record.stop_target is None
    assert step.record.run_state is None
    assert [type(a) for a in step.actions] == [Notify]


def test_stopping_tick_session_gone_without_a_target_crashes():
    step = tick(rec(S.STOPPING, stop_target=None), alive=False)
    assert step.record.state is S.CRASHED


def test_stopping_tick_session_gone_with_a_stop_target_becomes_stopped_quietly():
    r = rec(S.STOPPING, stop_target=StopTarget.STOP, run_state=S.RUNNING)
    step = tick(r, alive=False)
    assert step.record.state is S.STOPPED
    assert step.record.since == NOW
    assert step.record.note == "session ended while stopping"
    assert step.record.stop_target is None
    assert step.record.run_state is None
    assert step.actions == ()
    assert step.remove is False


def test_stopping_tick_session_gone_with_a_remove_target_removes_quietly():
    r = rec(S.STOPPING, stop_target=StopTarget.REMOVE, run_state=S.WAITING_ON_YOU)
    step = tick(r, alive=False)
    assert step.remove is True
    assert step.actions == ()
    assert step.record.stop_target is None
    assert step.record.run_state is None


# A pausing or stopping lane whose run ended on a usage limit gets its `continue`: the turn is over,
# so this is not typing mid-turn, and without it the pause would never complete.


@pytest.mark.parametrize("target", [StopTarget.PAUSE, StopTarget.STOP, StopTarget.REMOVE, None])
def test_stopping_limited_run_past_until_types_continue_and_stays_stopping(target):
    r = rec(
        S.STOPPING,
        stop_target=target,
        run_state=S.LIMITED,
        until=NOW - 1,
        note="usage limit",
        last_wake=7.0,
    )
    step = tick(r)
    assert step.actions == (Type(LANE.id, "continue"),)
    assert step.record == dataclasses.replace(r, run_state=S.RUNNING, until=None, note="")
    assert step.record.state is S.STOPPING
    assert step.record.since == SINCE
    assert step.record.stop_target is target


def test_stopping_limited_run_at_until_continues_and_before_it_waits():
    due = tick(rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.LIMITED, until=NOW))
    assert types(due) == ["continue"]
    early = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.LIMITED, until=NOW + 1)
    waiting = tick(early)
    assert waiting.record == early
    assert waiting.actions == ()


def test_stopping_limited_run_without_a_deadline_continues_rather_than_sticking():
    step = tick(rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.LIMITED, until=None))
    assert types(step) == ["continue"]
    assert step.record.run_state is S.RUNNING


@pytest.mark.parametrize("run_state", [S.RUNNING, S.WAITING_ON_YOU, None])
def test_stopping_run_that_is_not_limited_is_never_continued(run_state):
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=run_state, until=NOW - 1)
    step = tick(r)
    assert step.actions == ()
    assert step.record == r


def test_stopping_limited_run_with_the_session_gone_crashes_instead_of_continuing():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.LIMITED, until=NOW - 1)
    step = tick(r, alive=False)
    assert step.record.state is S.CRASHED
    assert [type(a) for a in step.actions] == [Notify]


def test_stopping_continue_is_typed_once():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.LIMITED, until=NOW - 1)
    first = tick(r)
    again = tick(first.record, now=NOW + 5)
    assert types(first) == ["continue"]
    assert again.actions == ()
    assert again.record == first.record


def test_stopping_continue_keeps_a_wake_that_came_meanwhile():
    r = rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.LIMITED, until=NOW - 1)
    step = tick(r, head_changed=True)
    assert types(step) == ["continue"]
    assert step.record.wake_pending is True


def test_a_pause_of_a_limited_lane_completes_once_the_limit_is_over():
    limited = event(rec(S.RUNNING), failure("rate_limit", message="limit"))
    assert limited.record.state is S.LIMITED
    paused = command(limited.record, cmd(CommandKind.PAUSE), now=NOW + 10)
    assert paused.record.state is S.STOPPING and paused.record.run_state is S.LIMITED

    early = tick(paused.record, now=NOW + 20)
    assert early.actions == ()
    due_at = limited.record.until
    due = tick(paused.record, now=due_at)
    assert types(due) == ["continue"]
    assert due.record.state is S.STOPPING and due.record.run_state is S.RUNNING

    ended = event(due.record, stop(DONE_MSG), now=due_at + 60)
    assert ended.record.state is S.PAUSED
    assert ended.record.stop_target is None and ended.record.run_state is None
    assert ended.actions == (SaveReport(LANE.id, DONE_MSG, "DONE"),)


def test_a_stop_of_a_limited_lane_completes_once_the_limit_is_over():
    stopping = command(rec(S.LIMITED, until=NOW + 100), cmd(CommandKind.STOP)).record
    due = tick(stopping, now=NOW + 100)
    assert types(due) == ["continue"]
    ended = event(due.record, stop(NOTHING_MSG), now=NOW + 160)
    assert ended.record.state is S.STOPPED
    assert ended.actions == (Kill(LANE.id),)


@pytest.mark.parametrize("state", [S.STOPPED, S.PAUSED, S.CRASHED])
def test_dormant_states_tick_session_gone_changes_nothing(state):
    r = rec(state)
    step = tick(r, alive=False)
    assert step.record == r
    assert step.actions == ()


# --- commands: PAUSE ---------------------------------------------------------------------


@pytest.mark.parametrize("state", RUN_STATES)
def test_running_waiting_limited_retrying_pause_becomes_stopping(state):
    step = command(rec(state, until=NOW + 60), cmd(CommandKind.PAUSE))
    assert step.record.state is S.STOPPING
    assert step.record.since == NOW
    assert step.record.stop_target is StopTarget.PAUSE
    assert step.record.run_state is state
    assert step.record.until == NOW + 60
    assert step.actions == ()
    assert "will pause when this run ends" in step.reply


@pytest.mark.parametrize("target", [StopTarget.STOP, StopTarget.REMOVE, StopTarget.PAUSE, None])
@pytest.mark.parametrize("run_state", [S.RUNNING, S.WAITING_ON_YOU, S.LIMITED, S.RETRYING])
def test_stopping_pause_sets_the_pause_target_and_keeps_the_run_state(target, run_state):
    r = rec(S.STOPPING, stop_target=target, run_state=run_state, until=NOW + 60)
    step = command(r, cmd(CommandKind.PAUSE))
    assert step.record == dataclasses.replace(r, stop_target=StopTarget.PAUSE)
    assert step.record.since == SINCE
    assert "will pause when this run ends" in step.reply


@pytest.mark.parametrize("state", [S.STOPPED, S.STARTING, S.DONE, S.NOTHING_TO_DO, S.CRASHED])
def test_idle_states_pause_becomes_paused(state):
    step = command(rec(state, until=NOW + 60), cmd(CommandKind.PAUSE))
    assert step.record.state is S.PAUSED
    assert step.record.since == NOW
    assert step.record.until is None
    assert step.actions == ()
    assert "paused" in step.reply


# --- commands: RESUME --------------------------------------------------------------------


def test_paused_resume_with_live_session_clears():
    step = command(rec(S.PAUSED), cmd(CommandKind.RESUME, alive=True))
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.actions == (Type(LANE.id, "/clear"),)
    assert step.reply


def test_paused_resume_without_a_session_launches():
    step = command(rec(S.PAUSED), cmd(CommandKind.RESUME, alive=False))
    assert step.record.state is S.STARTING
    assert step.actions == (Launch(LANE.id),)


@pytest.mark.parametrize("target", [StopTarget.PAUSE, None])
@pytest.mark.parametrize(
    "run_state, expected",
    [
        (S.RUNNING, S.RUNNING),
        (S.WAITING_ON_YOU, S.WAITING_ON_YOU),
        (S.LIMITED, S.LIMITED),
        (S.RETRYING, S.RETRYING),
        (None, S.RUNNING),
    ],
)
def test_stopping_pause_target_resume_goes_back_to_what_the_run_was_doing(
    target, run_state, expected
):
    r = rec(S.STOPPING, stop_target=target, run_state=run_state, until=NOW + 60, note="keep")
    step = command(r, cmd(CommandKind.RESUME))
    assert step.record.state is expected
    assert step.record.since == NOW
    assert step.record.stop_target is None
    assert step.record.run_state is None
    assert step.record.until == NOW + 60
    assert step.record.note == "keep"
    assert step.actions == ()
    assert "won't pause after all" in step.reply


def test_limited_pause_resume_still_continues_after_the_limit():
    limited = rec(S.LIMITED, until=NOW + 100, note="usage limit")
    paused = command(limited, cmd(CommandKind.PAUSE))
    assert paused.record.state is S.STOPPING
    assert paused.record.run_state is S.LIMITED

    resumed = command(paused.record, cmd(CommandKind.RESUME), now=NOW + 10)
    assert resumed.record.state is S.LIMITED
    assert resumed.record.until == NOW + 100
    assert resumed.actions == ()

    early = tick(resumed.record, now=NOW + 99)
    assert early.actions == ()
    due = tick(resumed.record, now=NOW + 100)
    assert due.actions == (Type(LANE.id, "continue"),)
    assert due.record.state is S.RUNNING


def test_waiting_on_you_pause_resume_goes_back_to_waiting_on_you():
    waiting = rec(S.WAITING_ON_YOU, note="Which database?")
    paused = command(waiting, cmd(CommandKind.PAUSE))
    assert paused.record.state is S.STOPPING

    resumed = command(paused.record, cmd(CommandKind.RESUME))
    assert resumed.record.state is S.WAITING_ON_YOU
    assert resumed.record.note == "Which database?"
    assert resumed.record.run_state is None
    assert resumed.actions == ()


def test_running_pause_then_a_rate_limit_then_resume_is_limited_with_the_new_until():
    paused = command(rec(S.RUNNING), cmd(CommandKind.PAUSE))
    assert paused.record.run_state is S.RUNNING

    typed = event(paused.record, ev(EventKind.PROMPT_SUBMIT, prompt="go on"), now=NOW + 5)
    assert typed.record.state is S.STOPPING
    assert typed.record.run_state is S.RUNNING

    limited = event(typed.record, failure("rate_limit", message="limit"), now=NOW + 20)
    assert limited.record.state is S.STOPPING
    assert limited.record.run_state is S.LIMITED
    assert limited.record.until == NOW + 20 + LANE.limit_retry_seconds

    resumed = command(limited.record, cmd(CommandKind.RESUME), now=NOW + 30)
    assert resumed.record.state is S.LIMITED
    assert resumed.record.until == NOW + 20 + LANE.limit_retry_seconds
    assert resumed.record.note == "usage limit"

    due = tick(resumed.record, now=NOW + 20 + LANE.limit_retry_seconds)
    assert due.actions == (Type(LANE.id, "continue"),)


@pytest.mark.parametrize("run_state", [S.RUNNING, S.WAITING_ON_YOU, S.LIMITED, S.RETRYING, None])
@pytest.mark.parametrize("until", [None, NOW - 1, NOW + 1])
@pytest.mark.parametrize("target", [StopTarget.PAUSE, StopTarget.STOP, StopTarget.REMOVE, None])
def test_stopping_never_types_except_continue_or_try_again_into_a_due_run(run_state, until, target):
    r = rec(S.STOPPING, run_state=run_state, until=until, stop_target=target, last_wake=0.0)
    typed = {S.LIMITED: "continue", S.RETRYING: RETRY_TEXT}
    for at in (NOW, NOW + 10_000):
        step = tick(r, now=at, head_changed=True, siblings_done=frozenset({"app-planner"}))
        due = run_state in typed and (until is None or until <= at)
        assert types(step) == ([typed[run_state]] if due else []), (at, step)
    steps = [
        event(r, ev(EventKind.SESSION_START, session_id="s")),
        event(r, ev(EventKind.PROMPT_SUBMIT, prompt="p")),
        event(r, stop(WAITING_MSG)),
        event(r, stop(DONE_MSG, background_tasks=1)),
        event(r, failure("rate_limit")),
        event(r, failure("overloaded")),
        event(r, failure(None)),
        event(r, failure("billing_error")),
        event(r, ev(EventKind.NOTIFICATION, message="hi")),
    ]
    steps += [
        command(r, cmd(kind, text="/x", alive=alive))
        for kind in CommandKind
        for alive in (True, False)
    ]
    for step in steps:
        assert types(step) == [], step


@pytest.mark.parametrize("target", [StopTarget.STOP, StopTarget.REMOVE])
def test_stopping_other_target_resume_has_nothing_to_do(target):
    r = rec(S.STOPPING, stop_target=target)
    step = command(r, cmd(CommandKind.RESUME))
    assert step.record == r
    assert step.reply == "app-implementer is STOPPING; nothing to do"


# A PAUSED lane's session may have a turn open (the developer typed into it, or Claude Code resumed
# on its own). RESUME types `/clear`, so it must wait for the turn to end.

BUSY_REPLY = (
    "app-implementer is busy (a turn is running in its session); resume it when the turn ends"
)


def test_paused_resume_with_an_open_turn_changes_nothing_and_says_busy():
    r = rec(S.PAUSED, turn_open=True, note="keep", until=None)
    step = command(r, cmd(CommandKind.RESUME, alive=True))
    assert step.record == r
    assert step.actions == ()
    assert step.reply == BUSY_REPLY
    assert step.finished_run is False and step.remove is False


def test_paused_resume_with_an_open_turn_and_the_session_gone_launches():
    # The flag is stale: a session that is gone has no turn.
    step = command(rec(S.PAUSED, turn_open=True), cmd(CommandKind.RESUME, alive=False))
    assert step.record.state is S.STARTING
    assert step.record.turn_open is False
    assert step.actions == (Launch(LANE.id),)


def test_paused_resume_with_no_open_turn_still_clears():
    step = command(rec(S.PAUSED, turn_open=False), cmd(CommandKind.RESUME, alive=True))
    assert step.record.state is S.STARTING
    assert step.actions == (Type(LANE.id, "/clear"),)


def test_a_turn_in_a_paused_session_blocks_resume_until_it_ends():
    paused = rec(S.PAUSED)
    typed = event(paused, ev(EventKind.PROMPT_SUBMIT, prompt="while paused"))
    assert typed.record.turn_open is True

    refused = command(typed.record, cmd(CommandKind.RESUME), now=NOW + 5)
    assert refused.reply == BUSY_REPLY
    assert refused.actions == ()
    assert refused.record == typed.record

    ended = event(refused.record, stop("Done with that."), now=NOW + 10)
    assert ended.record.turn_open is False

    resumed = command(ended.record, cmd(CommandKind.RESUME), now=NOW + 11)
    assert resumed.record.state is S.STARTING
    assert resumed.record.turn_open is False
    assert resumed.actions == (Type(LANE.id, "/clear"),)


# --- commands: POKE ----------------------------------------------------------------------


def test_nothing_to_do_poke_clears():
    step = command(rec(S.NOTHING_TO_DO, last_wake=1.0), cmd(CommandKind.POKE))
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.record.last_wake == NOW
    assert step.actions == (Type(LANE.id, "/clear"),)
    assert step.reply


# --- commands: NEXT ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "state", [s for s in ALL_STATES if s not in (S.CRASHED, S.NOTHING_TO_DO)]
)
def test_any_state_but_crashed_and_nothing_to_do_next_queues_the_command(state):
    r = rec(state, next_command="/old", stop_target=StopTarget.STOP if state is S.STOPPING else None)
    step = command(r, cmd(CommandKind.NEXT, text="/implement-and-ship docs/plans/x.md"))
    assert step.record == dataclasses.replace(r, next_command="/implement-and-ship docs/plans/x.md")
    assert step.actions == ()
    assert "queued for the next run" in step.reply


def test_nothing_to_do_next_queues_the_command_and_starts_a_run():
    r = rec(S.NOTHING_TO_DO, wake_pending=True, last_wake=1.0)
    step = command(r, cmd(CommandKind.NEXT, text="/implement-and-ship docs/plans/x.md"))
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.record.next_command == "/implement-and-ship docs/plans/x.md"
    assert step.record.last_wake == NOW
    assert step.record.wake_pending is False
    assert step.actions == (Type(LANE.id, "/clear"),)
    assert "queued for the next run" in step.reply


@pytest.mark.parametrize("state", [S.RUNNING, S.NOTHING_TO_DO, S.PAUSED])
@pytest.mark.parametrize("text", ["line one\nline two", "line one\r\nline two", "a\rb"])
def test_next_with_a_newline_is_rejected_without_change(state, text):
    r = rec(state, next_command="/keep")
    step = command(r, cmd(CommandKind.NEXT, text=text))
    assert step.record == r
    assert step.actions == ()
    assert step.reply == "error: one line only"


@pytest.mark.parametrize("text", [None, "", "   "])
def test_next_without_a_command_is_rejected_without_change(text):
    r = rec(S.NOTHING_TO_DO, next_command="/keep")
    step = command(r, cmd(CommandKind.NEXT, text=text))
    assert step.record == r
    assert step.actions == ()
    assert step.reply.startswith("error:")


def test_crashed_next_has_nothing_to_do():
    r = rec(S.CRASHED, next_command="/keep")
    step = command(r, cmd(CommandKind.NEXT, text="/x"))
    assert step.record == r
    assert step.reply == "app-implementer is CRASHED; nothing to do"


# --- commands: DROP ----------------------------------------------------------------------


@pytest.mark.parametrize("state", [S.WAITING_ON_YOU, S.LIMITED, S.RETRYING])
def test_waiting_limited_retrying_drop_saves_a_report_and_clears(state):
    r = rec(state, last_message="Which database should I use?", until=NOW + 60)
    step = command(r, cmd(CommandKind.DROP))
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.actions == (
        SaveReport(LANE.id, "Which database should I use?", "DROPPED"),
        Type(LANE.id, "/clear"),
    )
    assert "\n" not in step.reply
    assert "its last message is saved as DROPPED" in step.reply
    assert "worktree" in step.reply and "branch" in step.reply
    assert "next plan" in step.reply and "same plan" in step.reply


@pytest.mark.parametrize("state", [S.WAITING_ON_YOU, S.LIMITED, S.RETRYING])
@pytest.mark.parametrize("last_message", ["", "  \n "])
def test_waiting_limited_retrying_drop_without_a_message_saves_no_report(state, last_message):
    step = command(rec(state, last_message=last_message), cmd(CommandKind.DROP))
    assert step.record.state is S.STARTING
    assert step.actions == (Type(LANE.id, "/clear"),)
    assert "saved as DROPPED" not in step.reply
    assert "\n" not in step.reply
    assert "worktree" in step.reply and "branch" in step.reply
    assert "next plan" in step.reply and "same plan" in step.reply


def test_drop_is_not_available_in_an_overdue_starting():
    overdue = tick(
        rec(S.STARTING, since=NOW - LANE.start_timeout_seconds - 1, last_message="last run")
    ).record
    assert overdue.state is S.STARTING

    dropped = command(overdue, cmd(CommandKind.DROP))
    assert dropped.record == overdue
    assert dropped.actions == ()
    assert dropped.reply == f"{LANE.id} is STARTING; nothing to do"


@pytest.mark.parametrize("state", [S.WAITING_ON_YOU, S.LIMITED, S.RETRYING])
def test_waiting_limited_retrying_drop_with_session_gone_launches(state):
    r = rec(state, last_message="Which database should I use?")
    step = command(r, cmd(CommandKind.DROP, alive=False))
    assert step.record.state is S.STARTING
    assert step.actions == (
        SaveReport(LANE.id, "Which database should I use?", "DROPPED"),
        Launch(LANE.id),
    )


# --- commands: RESTART -------------------------------------------------------------------


@pytest.mark.parametrize("state", [S.CRASHED, S.STOPPED])
def test_crashed_stopped_restart_kills_then_launches_when_a_session_is_alive(state):
    step = command(rec(state), cmd(CommandKind.RESTART, alive=True))
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.actions == (Kill(LANE.id), Launch(LANE.id))
    assert step.reply


@pytest.mark.parametrize("state", [S.CRASHED, S.STOPPED])
def test_crashed_stopped_restart_only_launches_when_no_session_is_alive(state):
    step = command(rec(state), cmd(CommandKind.RESTART, alive=False))
    assert step.record.state is S.STARTING
    assert step.actions == (Launch(LANE.id),)


# --- commands: STOP ----------------------------------------------------------------------


@pytest.mark.parametrize("state", sorted(MID_RUN, key=str))
def test_mid_run_stop_becomes_stopping_with_a_stop_target(state):
    stopping = state is S.STOPPING
    r = rec(
        state,
        until=NOW + 60,
        stop_target=StopTarget.PAUSE if stopping else None,
        run_state=S.LIMITED if stopping else None,
    )
    step = command(r, cmd(CommandKind.STOP))
    assert step.record.state is S.STOPPING
    assert step.record.stop_target is StopTarget.STOP
    assert step.record.run_state is (S.LIMITED if stopping else state)
    assert step.record.until == NOW + 60
    assert step.actions == ()
    assert "stop" in step.reply


@pytest.mark.parametrize("state", [S.STOPPED, S.STARTING, S.DONE, S.NOTHING_TO_DO])
def test_idle_states_stop_becomes_stopped_and_kills(state):
    step = command(rec(state), cmd(CommandKind.STOP))
    assert step.record.state is S.STOPPED
    assert step.actions == (Kill(LANE.id),)
    assert step.reply


def test_stopped_stop_keeps_since():
    step = command(rec(S.STOPPED, since=SINCE), cmd(CommandKind.STOP))
    assert step.record.since == SINCE


@pytest.mark.parametrize("state", [S.PAUSED, S.CRASHED])
def test_paused_crashed_stop_kills_and_keeps_the_state(state):
    r = rec(state)
    step = command(r, cmd(CommandKind.STOP))
    assert step.record == r
    assert step.actions == (Kill(LANE.id),)
    assert state.value in step.reply


# --- commands: STOP_NOW ------------------------------------------------------------------


@pytest.mark.parametrize("state", sorted(MID_RUN, key=str))
def test_mid_run_stop_now_kills_and_notes_it(state):
    stopping = state is S.STOPPING
    r = rec(
        state,
        note="asking: x",
        stop_target=StopTarget.PAUSE if stopping else None,
        run_state=S.RUNNING if stopping else None,
    )
    step = command(r, cmd(CommandKind.STOP_NOW))
    assert step.record.state is S.STOPPED
    assert step.record.since == NOW
    assert step.record.note == "killed mid-run by stop --now"
    assert step.record.stop_target is None
    assert step.record.run_state is None
    assert step.actions == (Kill(LANE.id),)
    assert step.reply


@pytest.mark.parametrize("state", [S.STOPPED, S.STARTING, S.DONE, S.NOTHING_TO_DO, S.CRASHED])
def test_idle_states_stop_now_becomes_stopped_and_kills(state):
    step = command(rec(state, note="keep"), cmd(CommandKind.STOP_NOW))
    assert step.record.state is S.STOPPED
    assert step.record.note == "keep"
    assert step.actions == (Kill(LANE.id),)


def test_paused_stop_now_stays_paused_and_kills():
    r = rec(S.PAUSED, note="keep")
    step = command(r, cmd(CommandKind.STOP_NOW))
    assert step.record == r
    assert step.actions == (Kill(LANE.id),)


# --- commands: REMOVE --------------------------------------------------------------------


@pytest.mark.parametrize("state", sorted(MID_RUN, key=str))
def test_mid_run_remove_becomes_stopping_with_a_remove_target(state):
    stopping = state is S.STOPPING
    r = rec(
        state,
        until=NOW + 60,
        stop_target=StopTarget.PAUSE if stopping else None,
        run_state=S.WAITING_ON_YOU if stopping else None,
    )
    step = command(r, cmd(CommandKind.REMOVE))
    assert step.record.state is S.STOPPING
    assert step.record.stop_target is StopTarget.REMOVE
    assert step.record.run_state is (S.WAITING_ON_YOU if stopping else state)
    assert step.record.until == NOW + 60
    assert step.remove is False
    assert step.actions == ()
    assert "removed when this run ends" in step.reply


@pytest.mark.parametrize(
    "state", [S.STOPPED, S.STARTING, S.DONE, S.NOTHING_TO_DO, S.PAUSED, S.CRASHED]
)
def test_other_states_remove_removes_and_kills(state):
    r = rec(state)
    step = command(r, cmd(CommandKind.REMOVE))
    assert step.record.state is state
    assert step.remove is True
    assert step.actions == (Kill(LANE.id),)
    assert step.reply


# --- commands: any other pairing ---------------------------------------------------------

NOT_HANDLED = [
    (CommandKind.PAUSE, [S.PAUSED]),
    (CommandKind.RESUME, [s for s in S if s not in (S.PAUSED, S.STOPPING)]),
    (CommandKind.POKE, [s for s in S if s is not S.NOTHING_TO_DO]),
    (CommandKind.NEXT, [S.CRASHED]),
    (CommandKind.DROP, [s for s in S if s not in (S.WAITING_ON_YOU, S.LIMITED, S.RETRYING)]),
    (CommandKind.RESTART, [s for s in S if s not in (S.CRASHED, S.STOPPED)]),
]


@pytest.mark.parametrize(
    "kind, state", [(kind, state) for kind, states in NOT_HANDLED for state in states]
)
def test_other_pairings_reply_nothing_to_do_and_change_nothing(kind, state):
    r = rec(state, note="keep", until=NOW + 5, next_command="/queued")
    step = command(r, cmd(kind, text="/x"))
    assert step.record == r
    assert step.actions == ()
    assert step.finished_run is False and step.remove is False
    assert step.reply == f"app-implementer is {state}; nothing to do"


@pytest.mark.parametrize("kind", list(CommandKind))
@pytest.mark.parametrize("state", ALL_STATES)
def test_every_command_in_every_state_gives_a_one_line_reply(kind, state):
    r = rec(state, stop_target=StopTarget.PAUSE if state is S.STOPPING else None)
    step = command(r, cmd(kind, text="/x"))
    assert step.reply.strip() == step.reply
    assert step.reply and "\n" not in step.reply and "\r" not in step.reply


# --- manager -----------------------------------------------------------------------------

MANAGER_CFG = Manager(
    name="session manager",
    cwd=Path("/work"),
    clear_at=datetime.time(4, 0),
    idle_minutes=30,
    claude_args=(),
)
DAY = datetime.datetime(2026, 12, 9, 4, 5, 0)
EPOCH = 1_800_000_000.0


def mrec(state: ManagerState, **fields) -> ManagerRecord:
    fields.setdefault("since", EPOCH - 7_200)
    return ManagerRecord(state=state, **fields)


@pytest.mark.parametrize(
    "kind, fields, expected",
    [
        (EventKind.SESSION_START, {}, ManagerState.IDLE),
        (EventKind.PROMPT_SUBMIT, {}, ManagerState.BUSY),
        (EventKind.STOP, {}, ManagerState.IDLE),
        (EventKind.STOP_FAILURE, {"error": "authentication_failed"}, ManagerState.IDLE),
        (EventKind.STOP_FAILURE, {"error": "rate_limit"}, ManagerState.IDLE),
        (EventKind.STOP_FAILURE, {"error": "server_error"}, ManagerState.RETRYING),
        (EventKind.STOP_FAILURE, {}, ManagerState.RETRYING),  # no error named: retried
    ],
)
def test_manager_event_sets_state(kind, fields, expected):
    m = mrec(ManagerState.STARTING if expected is ManagerState.IDLE else ManagerState.IDLE)
    out = manager_on_event(m, Event(kind=kind, lane="manager", ts=EPOCH, **fields), EPOCH)
    assert out.state is expected
    assert out.since == EPOCH


def test_manager_event_that_keeps_the_state_keeps_since():
    m = mrec(ManagerState.IDLE)
    out = manager_on_event(m, Event(kind=EventKind.STOP, lane="manager", ts=EPOCH), EPOCH)
    assert out == m


def test_manager_notification_changes_nothing():
    m = mrec(ManagerState.BUSY)
    out = manager_on_event(m, Event(kind=EventKind.NOTIFICATION, lane="manager", ts=EPOCH), EPOCH)
    assert out == m


# --- the manager and API errors: it is retried like a lane ------------------------------


def manager_failure(error: str | None = "server_error", **fields) -> Event:
    return Event(kind=EventKind.STOP_FAILURE, lane="manager", ts=EPOCH, error=error, **fields)


@pytest.mark.parametrize(
    "before",
    [ManagerState.BUSY, ManagerState.IDLE, ManagerState.WAITING],
)
def test_manager_server_error_makes_it_retrying(before):
    out = manager_on_event(mrec(before), manager_failure(), EPOCH)
    assert out.state is ManagerState.RETRYING
    assert out.since == EPOCH
    assert out.retry_at == EPOCH + 60
    assert out.failures == 1


def test_manager_failures_in_a_row_back_off_like_a_lanes():
    waits = []
    for failures in range(7):
        m = mrec(ManagerState.BUSY, failures=failures, retried_at=EPOCH - 30)
        out = manager_on_event(m, manager_failure(), EPOCH)
        assert out.failures == failures + 1
        waits.append(out.retry_at - EPOCH)
    assert waits == [60, 120, 300, 600, 900, 1800, 1800]


def test_manager_streak_restarts_after_ten_minutes_of_work():
    m = mrec(ManagerState.BUSY, failures=1, retried_at=EPOCH - 30)
    assert manager_on_event(m, manager_failure(), EPOCH).retry_at == EPOCH + 120
    long_ago = mrec(ManagerState.BUSY, failures=4, retried_at=EPOCH - 600)
    out = manager_on_event(long_ago, manager_failure(), EPOCH)
    assert (out.failures, out.retry_at) == (1, EPOCH + 60)
    just_in = mrec(ManagerState.BUSY, failures=4, retried_at=EPOCH - 599)
    assert manager_on_event(just_in, manager_failure(), EPOCH).failures == 5


def test_manager_failure_keeps_what_else_the_record_holds():
    m = mrec(ManagerState.BUSY, last_clear_day="2026-12-09", last_launch=EPOCH - 9, typed_at=EPOCH - 5)
    out = manager_on_event(m, manager_failure(), EPOCH)
    assert (out.last_clear_day, out.last_launch, out.typed_at) == ("2026-12-09", EPOCH - 9, EPOCH - 5)


@pytest.mark.parametrize(
    "error, retry",
    [
        ("authentication_failed", True),
        ("billing_error", True),
        ("something new", True),
        ("rate_limit", True),
        ("server_error", False),
        (None, False),
    ],
)
def test_manager_other_errors_leave_it_idle(error, retry):
    m = mrec(ManagerState.BUSY, retry_at=EPOCH + 5)
    out = manager_on_event(m, manager_failure(error), EPOCH, retry_api_errors=retry)
    assert out.state is ManagerState.IDLE
    assert out.since == EPOCH
    assert out.retry_at is None
    assert out.failures == 0


def test_manager_retry_off_does_not_start_a_streak():
    out = manager_on_event(mrec(ManagerState.BUSY), manager_failure(), EPOCH, retry_api_errors=False)
    assert (out.state, out.retry_at, out.failures) == (ManagerState.IDLE, None, 0)


@pytest.mark.parametrize("before", [ManagerState.BUSY, ManagerState.RETRYING, ManagerState.IDLE])
def test_manager_normal_stop_resets_its_streak(before):
    m = mrec(before, failures=3, retried_at=EPOCH - 5, retry_at=EPOCH + 100)
    stopped = manager_on_event(m, Event(kind=EventKind.STOP, lane="manager", ts=EPOCH), EPOCH)
    assert stopped.state is ManagerState.IDLE
    assert stopped.failures == 0
    assert stopped.retry_at is None

    waiting = manager_on_event(
        m, Event(kind=EventKind.STOP, lane="manager", ts=EPOCH, background_tasks=1), EPOCH
    )
    assert waiting.state is ManagerState.WAITING
    assert waiting.failures == 0
    assert waiting.retry_at is None


@pytest.mark.parametrize("before", [ManagerState.STARTING, ManagerState.RETRYING, ManagerState.IDLE])
def test_manager_session_start_resets_its_streak(before):
    m = mrec(before, failures=3, retried_at=EPOCH - 5, retry_at=EPOCH + 100)
    out = manager_on_event(m, Event(kind=EventKind.SESSION_START, lane="manager", ts=EPOCH), EPOCH)
    assert out.state is ManagerState.IDLE
    assert out.failures == 0
    assert out.retry_at is None


def test_typing_into_a_retrying_manager_counts_as_a_retry():
    m = mrec(ManagerState.RETRYING, failures=2, retry_at=EPOCH + 100)
    out = manager_on_event(m, Event(kind=EventKind.PROMPT_SUBMIT, lane="manager", ts=EPOCH), EPOCH)
    assert out.state is ManagerState.BUSY
    assert out.retry_at is None
    assert out.retried_at == EPOCH
    assert out.failures == 2


def test_a_prompt_submit_in_any_other_state_leaves_the_streak_alone():
    m = mrec(ManagerState.IDLE, failures=2, retried_at=EPOCH - 50)
    out = manager_on_event(m, Event(kind=EventKind.PROMPT_SUBMIT, lane="manager", ts=EPOCH), EPOCH)
    assert (out.state, out.failures, out.retried_at) == (ManagerState.BUSY, 2, EPOCH - 50)


@pytest.mark.parametrize("before", [ManagerState.STARTING, ManagerState.STOPPED])
def test_a_stale_failure_before_the_manager_reports_in_is_not_retried(before):
    # `try again` typed at a trust dialog would answer it; the old behaviour stands.
    out = manager_on_event(mrec(before), manager_failure(), EPOCH)
    assert out.state is ManagerState.IDLE
    assert out.retry_at is None
    assert out.failures == 0


def test_a_failure_while_retrying_changes_nothing():
    m = mrec(ManagerState.RETRYING, failures=1, retry_at=EPOCH + 100)
    assert manager_on_event(m, manager_failure(), EPOCH + 10) == m


def test_a_manager_failure_right_after_a_retry_continues_the_streak():
    first = manager_on_event(mrec(ManagerState.BUSY), manager_failure(), EPOCH)
    retried, actions = manager_on_tick(first, MANAGER_CFG, first.retry_at, True, DAY)
    assert actions == [Type("manager", "try again")]
    # The daemon makes it BUSY once the typing works (`_manager_is_busy`).
    typed = dataclasses.replace(retried, state=ManagerState.BUSY, since=first.retry_at)
    second = manager_on_event(typed, manager_failure(), first.retry_at + 20)
    assert second.failures == 2
    assert second.retry_at == first.retry_at + 20 + 120


def test_retrying_manager_gets_try_again_when_due():
    m = mrec(ManagerState.RETRYING, retry_at=EPOCH, failures=2, last_clear_day="2026-12-08")
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, True, DAY)
    assert actions == [Type("manager", "try again")]
    # Still RETRYING, with the next try set: the daemon makes it BUSY once the typing works, and
    # a typing that is given up is tried again then, rather than leaving it stranded.
    assert out.state is ManagerState.RETRYING
    assert out.since == m.since
    assert out.retry_at == EPOCH + 120
    assert out.retried_at == EPOCH
    assert out.failures == 2
    assert out.last_clear_day == "2026-12-08"

    early = mrec(ManagerState.RETRYING, retry_at=EPOCH + 1, failures=2)
    assert manager_on_tick(early, MANAGER_CFG, EPOCH, True, DAY) == (early, [])


def test_a_retrying_manager_without_a_deadline_retries_rather_than_sticking():
    out, actions = manager_on_tick(mrec(ManagerState.RETRYING), MANAGER_CFG, EPOCH, True, DAY)
    assert actions == [Type("manager", "try again")]
    assert out.state is ManagerState.RETRYING
    assert out.retry_at == EPOCH + 60


def test_a_retrying_manager_that_is_gone_is_relaunched_and_the_retry_dropped():
    m = mrec(ManagerState.RETRYING, retry_at=EPOCH - 1, failures=2, last_launch=EPOCH - 300)
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, False, DAY)
    assert actions == [Launch("manager")]
    assert out.state is ManagerState.STARTING
    assert out.retry_at is None


def test_a_retrying_manager_that_is_gone_inside_the_cooldown_waits_without_typing():
    m = mrec(ManagerState.RETRYING, retry_at=EPOCH - 1, last_launch=EPOCH - 10)
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, False, DAY)
    assert actions == []
    assert out.state is ManagerState.RETRYING


@pytest.mark.parametrize("failures", [1, 2])
def test_a_manager_that_failed_once_or_twice_is_not_cleared_at_night(failures):
    m = mrec(ManagerState.RETRYING, since=EPOCH - 60, retry_at=EPOCH + 600, failures=failures)
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, True, DAY)  # past clear_at
    assert actions == []
    assert out == m


@pytest.mark.parametrize("retry_at", [EPOCH + 600, EPOCH])
def test_a_manager_that_keeps_failing_gets_the_nightly_clear_before_its_retry(retry_at):
    m = mrec(ManagerState.RETRYING, since=EPOCH - 60, retry_at=retry_at, failures=3)
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, True, DAY)
    assert actions == [Type("manager", "/clear")]
    assert out.last_clear_day == "2026-12-09"
    assert out.state is ManagerState.RETRYING  # the daemon makes it BUSY once the typing works


def test_a_manager_that_keeps_failing_is_cleared_once_a_day():
    m = mrec(ManagerState.RETRYING, retry_at=EPOCH, failures=5, last_clear_day="2026-12-09")
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, True, DAY)
    assert actions == [Type("manager", "try again")]


def test_manager_tick_not_alive_relaunches():
    m = mrec(ManagerState.IDLE, last_launch=EPOCH - 300)
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, False, DAY)
    assert actions == [Launch("manager")]
    assert out.state is ManagerState.STARTING
    assert out.since == EPOCH
    assert out.last_launch == EPOCH


def test_manager_tick_not_alive_waits_five_minutes_between_launches():
    m = mrec(ManagerState.STARTING, last_launch=EPOCH - 299)
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, False, DAY)
    assert actions == []
    assert out == m


def test_manager_tick_not_alive_never_clears_even_when_idle_and_due():
    m = mrec(ManagerState.IDLE, last_launch=EPOCH - 10)
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, False, DAY)
    assert actions == []
    assert out == m


def test_manager_nightly_clear_once_per_day():
    m = mrec(ManagerState.IDLE, last_launch=EPOCH - 99_999)
    first, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, True, DAY)
    assert actions == [Type("manager", "/clear")]
    assert first.last_clear_day == "2026-12-09"

    later = DAY + datetime.timedelta(minutes=1)
    second, actions = manager_on_tick(first, MANAGER_CFG, EPOCH + 60, True, later)
    assert actions == []
    assert second == first

    next_day = DAY + datetime.timedelta(days=1)
    third, actions = manager_on_tick(second, MANAGER_CFG, EPOCH + 86_400, True, next_day)
    assert actions == [Type("manager", "/clear")]
    assert third.last_clear_day == "2026-12-10"


def test_manager_clear_waits_for_the_clear_at_time():
    m = mrec(ManagerState.IDLE)
    early = datetime.datetime(2026, 12, 9, 3, 59, 59)
    assert manager_on_tick(m, MANAGER_CFG, EPOCH, True, early) == (m, [])
    exact = datetime.datetime(2026, 12, 9, 4, 0, 0)
    assert manager_on_tick(m, MANAGER_CFG, EPOCH, True, exact)[1] == [Type("manager", "/clear")]


@pytest.mark.parametrize(
    "m",
    [
        mrec(ManagerState.BUSY),
        mrec(ManagerState.STARTING),
        mrec(ManagerState.STOPPED),
        mrec(ManagerState.IDLE, since=EPOCH - 30 * 60 + 1),
    ],
    ids=["busy", "starting", "stopped", "idle-for-under-30-minutes"],
)
def test_manager_not_cleared_when_busy_or_recently_active(m):
    out, actions = manager_on_tick(m, MANAGER_CFG, EPOCH, True, DAY)
    assert actions == []
    assert out == m


def test_manager_cleared_after_exactly_idle_minutes():
    m = mrec(ManagerState.IDLE, since=EPOCH - 30 * 60)
    assert manager_on_tick(m, MANAGER_CFG, EPOCH, True, DAY)[1] == [Type("manager", "/clear")]


# --- project idle ------------------------------------------------------------------------

PLANNER = dataclasses.replace(LANE, id="app-planner", name="app planner", wake_after=())
PROJECT = Project(id="app", path=Path("/work/app"), branch=None, lanes=(PLANNER, LANE))


def recs(planner_state: S, implementer_state: S, **notes: str) -> dict[str, LaneRecord]:
    return {
        PLANNER.id: LaneRecord(PLANNER.id, planner_state, SINCE, note=notes.get("planner", "")),
        LANE.id: LaneRecord(LANE.id, implementer_state, SINCE, note=notes.get("implementer", "")),
    }


def test_project_idle_notifies_on_the_transition_into_idle():
    idle, notify = project_idle(
        PROJECT,
        recs(S.NOTHING_TO_DO, S.NOTHING_TO_DO, planner="waiting on access", implementer="nothing ready"),
        False,
    )
    assert idle is True
    assert notify == Notify(
        "app: out of work. app planner: waiting on access; app implementer: nothing ready"
    )


def test_project_idle_notifies_once_and_rearms():
    quiet = recs(S.NOTHING_TO_DO, S.NOTHING_TO_DO, planner="a", implementer="b")
    busy = recs(S.NOTHING_TO_DO, S.RUNNING, planner="a")

    notified, first = project_idle(PROJECT, quiet, False)
    assert notified is True and first is not None

    notified, again = project_idle(PROJECT, quiet, notified)
    assert (notified, again) == (True, None)

    notified, none = project_idle(PROJECT, busy, notified)
    assert (notified, none) == (False, None)

    notified, second = project_idle(PROJECT, quiet, notified)
    assert notified is True
    assert second == first


@pytest.mark.parametrize(
    "busy", [S.RUNNING, S.STARTING, S.LIMITED, S.RETRYING, S.DONE, S.STOPPING, S.OUTSIDE]
)
def test_project_not_idle_while_a_lane_is_busy(busy):
    assert project_idle(PROJECT, recs(S.NOTHING_TO_DO, busy), False) == (False, None)
    assert project_idle(PROJECT, recs(busy, S.NOTHING_TO_DO), True) == (False, None)


@pytest.mark.parametrize("other", [S.WAITING_ON_YOU, S.PAUSED, S.STOPPED, S.CRASHED])
def test_project_idle_with_one_lane_nothing_to_do_and_the_other_not_busy(other):
    idle, notify = project_idle(PROJECT, recs(S.NOTHING_TO_DO, other, implementer="why"), False)
    assert idle is True
    assert notify is not None


def test_project_idle_text_shows_the_state_of_a_lane_without_a_note():
    idle, notify = project_idle(
        PROJECT, recs(S.NOTHING_TO_DO, S.PAUSED, planner="every plan is written"), False
    )
    assert idle is True
    assert notify == Notify(
        "app: out of work. app planner: every plan is written; app implementer: PAUSED"
    )


def test_project_not_idle_without_a_nothing_to_do_lane():
    assert project_idle(PROJECT, recs(S.PAUSED, S.WAITING_ON_YOU), False) == (False, None)


def test_project_without_lanes_is_not_idle():
    empty = Project(id="app", path=Path("/work/app"), branch=None, lanes=())
    assert project_idle(empty, {}, False) == (False, None)


def test_project_with_outside_lane_is_busy():
    # The developer's own session is still working on what the lane is for.
    assert project_idle(PROJECT, recs(S.NOTHING_TO_DO, S.OUTSIDE), False) == (False, None)
    assert project_idle(PROJECT, recs(S.OUTSIDE, S.NOTHING_TO_DO), True) == (False, None)


# --- OUTSIDE: the developer's own session holds the lane's place ---------------------------

HOLD = OutsideHold(
    plan=OutsidePlan.TAKE_OVER,
    pid=4242,
    proc_start="Sat Dec 12 10:00:00 2026",
    session_id="sess-1",
    name="my session",
)
WAIT_HOLD = dataclasses.replace(HOLD, plan=OutsidePlan.WAIT)
# lanes sent SIGTERM three seconds ago.
SIGNALLED_HOLD = dataclasses.replace(HOLD, close=ClosePhase.SIGNALLED, signalled_at=NOW - 3)
TAKING_OVER = 'taking over "my session" when its turn ends'
WAITING_FOR_YOU = 'waiting for you to close "my session"'
CLOSING = 'closing "my session" to take it over'
COULD_NOT_CLOSE = 'could not close "my session": close it yourself and lanes takes it over'
TAKING_OVER_NOTICE = (
    'app implementer: lanes is taking over your session "my session"; '
    "it carries on in lanes (lanes attach app-implementer)"
)
COULD_NOT_CLOSE_NOTICE = (
    'app implementer: could not close your session "my session"; '
    "close it yourself and lanes takes it over"
)
TRANSCRIPT = "/work/transcripts/app/sess-1.jsonl"


def outside_rec(hold: OutsideHold = HOLD, **fields) -> LaneRecord:
    fields.setdefault("note", outside_note(hold, ""))
    return rec(S.OUTSIDE, hold=hold, **fields)


def watched(status: OutsideStatus, label: str = "", session_id: str = "sess-1") -> Watched:
    return Watched(status, label, session_id)


def test_outside_note_names_the_session_and_what_it_is_doing():
    assert outside_note(HOLD, "working") == f"{TAKING_OVER} (working)"
    assert outside_note(WAIT_HOLD, "running a background command") == (
        f"{WAITING_FOR_YOU} (running a background command)"
    )


def test_outside_note_leaves_the_parentheses_off_when_lanes_cannot_tell():
    assert outside_note(HOLD, "") == TAKING_OVER
    assert outside_note(WAIT_HOLD, "") == WAITING_FOR_YOU


def test_outside_gone_take_over_launches_resume():
    step = tick(outside_rec(), outside=watched(OutsideStatus.GONE), alive=False)
    assert step.record.state is S.STARTING
    assert step.record.since == NOW
    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"
    assert step.record.hold is None
    assert step.record.note == ""
    assert step.actions == (Launch(LANE.id),)


def test_outside_gone_wait_launches_fresh():
    step = tick(outside_rec(WAIT_HOLD), outside=watched(OutsideStatus.GONE), alive=False)
    assert step.record.state is S.STARTING
    assert step.record.takeover is Takeover.NONE
    assert step.record.takeover_id == ""
    assert step.record.hold is None
    assert step.record.note == ""
    assert step.actions == (Launch(LANE.id),)


def test_outside_gone_after_closing_launches_the_resume_too():
    closing = outside_rec(SIGNALLED_HOLD, note=CLOSING)
    step = tick(closing, outside=watched(OutsideStatus.GONE), alive=False)
    assert step.record.state is S.STARTING
    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"
    assert step.record.hold is None
    assert step.actions == (Launch(LANE.id),)


def test_outside_idle_take_over_closes_once():
    step = tick(outside_rec(), outside=watched(OutsideStatus.IDLE, "idle"), alive=False)
    assert step.record.state is S.OUTSIDE
    assert step.record.hold == dataclasses.replace(
        HOLD, close=ClosePhase.SIGNALLED, signalled_at=NOW
    )
    assert step.record.note == CLOSING
    assert step.actions == (
        CloseOutside(LANE.id, 4242, "Sat Dec 12 10:00:00 2026"),
        Notify(TAKING_OVER_NOTICE),
    )

    again = tick(step.record, now=NOW + 1, outside=watched(OutsideStatus.IDLE, "idle"))
    assert again.actions == ()
    assert again.record == step.record  # the closing note stays: it is what is happening


def test_outside_idle_background_hold_closes_with_kind_and_job_id():
    background = dataclasses.replace(HOLD, kind=SessionKind.BACKGROUND, job_id="90d1e6e9")

    step = tick(outside_rec(background), outside=watched(OutsideStatus.IDLE, "idle"), alive=False)

    assert step.record.hold == dataclasses.replace(
        background, close=ClosePhase.SIGNALLED, signalled_at=NOW
    )
    assert step.actions == (
        CloseOutside(
            LANE.id,
            4242,
            "Sat Dec 12 10:00:00 2026",
            kind=SessionKind.BACKGROUND,
            job_id="90d1e6e9",
        ),
        Notify(TAKING_OVER_NOTICE),
    )
    # An interactive hold still carries the defaults: SIGTERM is how it is ended.
    plain = tick(outside_rec(), outside=watched(OutsideStatus.IDLE, "idle"), alive=False)
    assert plain.actions[0].kind is SessionKind.INTERACTIVE
    assert plain.actions[0].job_id == ""


def test_outside_close_overdue_notifies_once():
    closing = outside_rec(
        dataclasses.replace(HOLD, close=ClosePhase.SIGNALLED, signalled_at=NOW), note=CLOSING
    )
    still_open = watched(OutsideStatus.IDLE, "idle")

    early = tick(closing, now=NOW + CLOSE_TIMEOUT_SECONDS - 1, outside=still_open)
    assert early.actions == ()
    assert early.record == closing

    late = tick(closing, now=NOW + CLOSE_TIMEOUT_SECONDS, outside=still_open)
    assert late.record.hold == dataclasses.replace(
        HOLD, close=ClosePhase.OVERDUE, signalled_at=NOW
    )
    assert late.record.note == COULD_NOT_CLOSE
    assert late.record.state is S.OUTSIDE
    assert late.actions == (Notify(COULD_NOT_CLOSE_NOTICE),)

    after = tick(late.record, now=NOW + CLOSE_TIMEOUT_SECONDS + 5, outside=still_open)
    assert after.actions == ()
    assert after.record == late.record  # lanes keeps waiting, and does not signal again


def test_outside_close_overdue_for_a_background_session_names_claude_stop():
    # A background session has no window to close: the notice says how to stop it.
    hold = dataclasses.replace(
        HOLD, kind=SessionKind.BACKGROUND, job_id="90d1e6e9", close=ClosePhase.SIGNALLED,
        signalled_at=NOW,
    )
    late = tick(
        outside_rec(hold, note=CLOSING),
        now=NOW + CLOSE_TIMEOUT_SECONDS,
        outside=watched(OutsideStatus.IDLE, "idle"),
    )
    how = "stop it with `claude stop 90d1e6e9` and lanes takes it over"
    assert late.record.note == f'could not close "my session": {how}'
    assert late.actions == (
        Notify(f'app implementer: could not close your session "my session"; {how}'),
    )


def test_outside_close_timeout_is_thirty_seconds():
    assert CLOSE_TIMEOUT_SECONDS == 30


def test_outside_busy_updates_note():
    take = tick(outside_rec(), outside=watched(OutsideStatus.BUSY, "working"))
    assert take.record.state is S.OUTSIDE
    assert take.record.note == 'taking over "my session" when its turn ends (working)'
    assert take.actions == ()

    wait = tick(
        outside_rec(WAIT_HOLD), outside=watched(OutsideStatus.BUSY, "running a background command")
    )
    assert wait.record.note == (
        'waiting for you to close "my session" (running a background command)'
    )
    assert wait.actions == ()

    unsure = tick(outside_rec(), outside=watched(OutsideStatus.BUSY, ""))
    assert unsure.record.note == TAKING_OVER


def test_outside_wait_never_closes():
    step = tick(outside_rec(WAIT_HOLD), outside=watched(OutsideStatus.IDLE, "idle"))
    assert step.actions == ()
    assert step.record.hold == WAIT_HOLD
    assert step.record.note == f"{WAITING_FOR_YOU} (idle)"


def test_outside_without_view_is_unchanged():
    r = outside_rec()
    for alive in (True, False):
        step = tick(r, alive=alive)
        assert step.record == r
        assert step.actions == ()


def test_outside_with_no_hold_is_unchanged():
    r = rec(S.OUTSIDE, note="odd")
    step = tick(r, outside=watched(OutsideStatus.GONE))
    assert step.record == r
    assert step.actions == ()


def test_outside_follows_the_open_conversation():
    # The developer cleared or resumed another conversation in the session: that is the one a
    # take-over resumes.
    other = watched(OutsideStatus.BUSY, "working", session_id="sess-2")
    step = tick(outside_rec(), outside=other)
    assert step.record.hold == dataclasses.replace(HOLD, session_id="sess-2")

    gone = tick(step.record, now=NOW + 1, outside=watched(OutsideStatus.GONE, "", "sess-2"))
    assert gone.record.takeover is Takeover.RESUMING
    assert gone.record.takeover_id == "sess-2"
    assert gone.actions == (Launch(LANE.id),)


def test_outside_remembers_a_wake_that_comes_meanwhile():
    step = tick(
        outside_rec(), outside=watched(OutsideStatus.BUSY, "working"), head_changed=True
    )
    assert step.record.wake_pending is True


def resuming(state: S = S.STARTING, **fields) -> LaneRecord:
    """A lane whose next launch resumes the developer's conversation `sess-1`."""
    return rec(state, takeover=Takeover.RESUMING, takeover_id="sess-1", **fields)


def test_resume_session_start_runs_and_judges_last_turn():
    r = rec(
        S.STARTING,
        takeover=Takeover.RESUMING,
        takeover_id="sess-1",
        runs=2,
        note="old note",
        last_message="the last run's message",
        failures=3,
        until=NOW + 50,
        next_command="/queued",
    )
    step = event(
        r,
        ev(EventKind.SESSION_START, session_id="sess-1", source="resume", transcript_path=TRANSCRIPT),
    )
    assert step.record.state is S.RUNNING
    assert step.record.since == NOW
    assert step.record.runs == 3
    assert step.record.note == "taken over from your session"
    assert step.record.last_message == ""
    assert step.record.failures == 0
    assert step.record.until is None
    assert step.record.takeover is Takeover.REPLAY_PENDING
    assert step.record.takeover_id == "sess-1"
    assert step.record.session_id == "sess-1"
    assert step.record.next_command == "/queued"  # it is for the next run, not this one
    assert step.actions == (JudgeLastTurn(LANE.id, TRANSCRIPT),)


def test_resume_session_start_without_a_transcript_judges_an_empty_path():
    r = resuming()
    step = event(r, ev(EventKind.SESSION_START, session_id="sess-1", source="resume"))
    assert step.actions == (JudgeLastTurn(LANE.id, ""),)


def test_resume_with_other_session_id_starts_command():
    r = resuming(runs=2)
    step = event(r, ev(EventKind.SESSION_START, session_id="other", source="startup"))
    assert step.record.state is S.RUNNING
    assert step.record.takeover is Takeover.NONE
    assert step.record.takeover_id == ""
    assert step.record.runs == 3
    assert step.record.note == ""
    assert step.actions == (Type(LANE.id, protocol.command_text(LANE.command, True)),)


def test_compact_does_not_end_a_pending_resume():
    r = resuming()
    step = event(r, ev(EventKind.SESSION_START, session_id="sess-1", source="compact"))
    assert step.record.state is S.STARTING
    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"
    assert step.actions == ()


def test_session_start_without_a_pending_resume_starts_the_command_as_usual():
    step = event(rec(S.STARTING), ev(EventKind.SESSION_START, session_id="s", source="resume"))
    assert step.record.state is S.RUNNING
    assert step.actions == (Type(LANE.id, protocol.command_text(LANE.command, True)),)


def taken_over(r: LaneRecord) -> LaneRecord:
    return dataclasses.replace(r, takeover=Takeover.REPLAY_PENDING, takeover_id="sess-1")


def test_takeover_stop_classified_like_any_stop():
    done = event(taken_over(rec(S.RUNNING)), stop(DONE_MSG, taken_over=True))
    assert done.record.state is S.DONE
    assert done.record.takeover is Takeover.NONE
    assert done.finished_run is True
    assert done.actions == (SaveReport(LANE.id, DONE_MSG, "DONE"),)

    api_error = event(
        taken_over(rec(S.RUNNING)),
        failure("server_error", "API Error: 500", taken_over=True),
    )
    assert api_error.record.state is S.RETRYING
    assert api_error.record.takeover is Takeover.NONE
    assert api_error.record.failures == 1

    asking = event(taken_over(rec(S.RUNNING)), stop(WAITING_MSG, taken_over=True))
    assert asking.record.state is S.WAITING_ON_YOU
    assert asking.record.takeover is Takeover.NONE
    assert asking.actions == (waiting_push("Which database should I use?"),)


def test_takeover_stop_with_a_usage_limit_becomes_limited():
    step = event(taken_over(rec(S.RUNNING)), failure("rate_limit", taken_over=True))
    assert step.record.state is S.LIMITED
    assert step.record.takeover is Takeover.NONE


def test_prompt_before_takeover_stop_wins():
    # The developer typed into the taken-over lane before the replay landed: that turn is the
    # live one, and the replayed Stop must not end it.
    r = taken_over(rec(S.RUNNING))
    typed = event(r, ev(EventKind.PROMPT_SUBMIT, prompt="carry on"))
    assert typed.record.state is S.RUNNING
    assert typed.record.takeover is Takeover.NONE

    replayed = event(typed.record, stop(DONE_MSG, taken_over=True))
    assert replayed.record == typed.record
    assert replayed.record.state is S.RUNNING
    assert replayed.actions == ()
    assert replayed.finished_run is False


def test_stale_takeover_stop_ignored():
    r = rec(S.RUNNING)
    for stale in (stop(DONE_MSG, taken_over=True), failure("server_error", taken_over=True)):
        step = event(r, stale)
        assert step.record == r
        assert step.actions == ()


@pytest.mark.parametrize("state", [S.PAUSED, S.WAITING_ON_YOU, S.RETRYING, S.DONE])
def test_stale_takeover_stop_changes_nothing_in_any_state(state):
    r = rec(state, turn_open=state is S.PAUSED)
    step = event(r, stop(DONE_MSG, taken_over=True))
    assert step.record == r
    assert step.actions == ()


def test_a_cleared_session_ends_the_pending_takeover():
    # The developer typed /clear into the taken-over lane: the run that starts is a new one, and a
    # replay that lands now is not its Stop.
    cleared = event(
        taken_over(rec(S.RUNNING, session_id="sess-1")),
        ev(EventKind.SESSION_START, session_id="sess-2", source="clear"),
    )
    assert cleared.record.takeover is Takeover.NONE
    stale = event(cleared.record, stop(DONE_MSG, taken_over=True))
    assert stale.record == cleared.record


def test_an_ordinary_stop_ends_the_pending_takeover():
    # A real Stop (the developer's prompt ran) means the replay is stale.
    r = taken_over(rec(S.RUNNING))
    step = event(r, stop(WAITING_MSG))
    assert step.record.takeover is Takeover.NONE
    stale = event(step.record, stop(DONE_MSG, taken_over=True))
    assert stale.record == step.record


def test_an_ordinary_stop_failure_ends_the_pending_takeover():
    step = event(taken_over(rec(S.RUNNING)), failure("server_error"))
    assert step.record.takeover is Takeover.NONE


def test_pause_outside():
    step = command(outside_rec(), cmd(CommandKind.PAUSE, alive=False))
    assert step.record.state is S.PAUSED
    assert step.record.hold is None
    assert step.record.note == ""
    assert step.actions == ()
    assert step.reply == f"{LANE.id} paused; your session is left alone"


@pytest.mark.parametrize("kind", [CommandKind.STOP, CommandKind.STOP_NOW])
def test_stop_outside(kind):
    step = command(outside_rec(), cmd(kind, alive=False))
    assert step.record.state is S.STOPPED
    assert step.record.hold is None
    assert step.record.note == ""
    assert step.actions == (Kill(LANE.id),)  # there is no lanes session; the kill is harmless


@pytest.mark.parametrize(
    "kind", [CommandKind.RESUME, CommandKind.POKE, CommandKind.DROP, CommandKind.RESTART]
)
def test_other_commands_do_nothing_for_an_outside_lane(kind):
    r = outside_rec()
    step = command(r, cmd(kind, alive=False))
    assert step.record == r
    assert step.actions == ()
    assert step.reply == f"{LANE.id} is OUTSIDE; nothing to do"


def test_next_is_queued_for_an_outside_lane():
    step = command(outside_rec(), cmd(CommandKind.NEXT, text="/other"))
    assert step.record.state is S.OUTSIDE
    assert step.record.next_command == "/other"


def test_remove_outside_forgets_the_lane():
    step = command(outside_rec(), cmd(CommandKind.REMOVE, alive=False))
    assert step.remove is True


@pytest.mark.parametrize("state", [S.CRASHED, S.STOPPED])
def test_restart_clears_a_pending_resume(state):
    # The take-over did not work out; a restart starts a fresh conversation.
    step = command(rec(state, takeover=Takeover.RESUMING, takeover_id="sess-1"), cmd(CommandKind.RESTART, alive=False))
    assert step.record.state is S.STARTING
    assert step.record.takeover is Takeover.NONE
    assert step.record.takeover_id == ""
    assert step.actions == (Launch(LANE.id),)


def test_leaving_outside_drops_hold():
    outside = outside_rec(dataclasses.replace(HOLD, close=ClosePhase.OVERDUE, signalled_at=NOW - 5))
    for step in (
        command(outside, cmd(CommandKind.PAUSE)),
        command(outside, cmd(CommandKind.STOP)),
        command(outside, cmd(CommandKind.STOP_NOW)),
        tick(outside, outside=watched(OutsideStatus.GONE)),
    ):
        assert step.record.state is not S.OUTSIDE
        assert step.record.hold is None
        assert step.record.note == ""


def test_staying_outside_keeps_hold():
    step = tick(outside_rec(), outside=watched(OutsideStatus.BUSY, "working"))
    assert step.record.hold == HOLD


# --- a taken-over turn that waits on the developer pushes -------------------------------------


def waiting_push(note: str) -> Notify:
    return Notify(f"{LANE.name}: waiting on you ({note})")


def test_takeover_stop_that_asks_something_pushes():
    step = event(taken_over(rec(S.RUNNING)), stop(WAITING_MSG, taken_over=True))

    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == "Which database should I use?"
    assert step.actions == (waiting_push("Which database should I use?"),)


def test_takeover_stop_the_judge_says_waiting_without_a_marker_pushes():
    message = "I changed X. Should I also update Y?"

    judged = event(
        taken_over(rec(S.RUNNING)), stop(message, taken_over=True, verdict=Verdict.WAITING)
    )
    unjudged = event(taken_over(rec(S.RUNNING)), stop(message, taken_over=True))

    for step in (judged, unjudged):
        assert step.record.state is S.WAITING_ON_YOU
        assert step.actions == (waiting_push(message),)


def test_takeover_stop_the_judge_overrides_a_done_marker_pushes_once():
    # The judge's own push (`_judge_says_waiting`) is the one: no second one on top.
    step = event(
        taken_over(rec(S.RUNNING)),
        stop(DONE_MSG, taken_over=True, verdict=Verdict.WAITING),
    )

    assert step.record.state is S.WAITING_ON_YOU
    assert step.actions == (waiting_push(protocol.summary(DONE_MSG)),)


@pytest.mark.parametrize("message", ["", "  \n "])
def test_takeover_stop_with_nothing_to_read_says_so_and_pushes(message):
    note = f"taken over; lanes could not read its last turn (lanes attach {LANE.id})"

    step = event(taken_over(rec(S.RUNNING)), stop(message, taken_over=True))

    assert step.record.state is S.WAITING_ON_YOU
    assert step.record.note == note
    assert step.actions == (waiting_push(note),)


def test_takeover_stop_that_waits_while_stopping_pushes():
    stopping = taken_over(
        rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING)
    )

    step = event(stopping, stop(WAITING_MSG, taken_over=True))

    assert step.record.state is S.STOPPING
    assert step.record.run_state is S.WAITING_ON_YOU
    assert step.actions == (waiting_push("Which database should I use?"),)


def test_takeover_stop_with_nothing_to_read_while_stopping_pushes():
    note = f"taken over; lanes could not read its last turn (lanes attach {LANE.id})"
    stopping = taken_over(rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RUNNING))

    step = event(stopping, stop("", taken_over=True))

    assert step.record.run_state is S.WAITING_ON_YOU
    assert step.record.note == note
    assert step.actions == (waiting_push(note),)


def test_takeover_api_error_that_waits_notifies_once():
    step = event(
        taken_over(rec(S.RUNNING)),
        failure("billing_error", "API Error: payment", taken_over=True),
    )

    assert step.record.state is S.WAITING_ON_YOU
    assert step.actions == (Notify(f"{LANE.name}: stopped on an API error (billing_error)"),)


def test_takeover_stop_that_does_not_wait_does_not_push():
    assert event(taken_over(rec(S.RUNNING)), stop(DONE_MSG, taken_over=True)).actions == (
        SaveReport(LANE.id, DONE_MSG, "DONE"),
    )
    assert event(taken_over(rec(S.RUNNING)), stop(NOTHING_MSG, taken_over=True)).actions == ()
    assert event(taken_over(rec(S.RUNNING)), failure("rate_limit", taken_over=True)).actions == ()


def test_an_ordinary_stop_that_waits_does_not_push():
    # The session sends its own PushNotification before it ends such a Stop.
    step = event(rec(S.RUNNING), stop(WAITING_MSG))

    assert step.record.state is S.WAITING_ON_YOU
    assert step.actions == ()


# --- a replay that never comes ----------------------------------------------------------------


def test_takeover_replay_timeout_is_five_minutes():
    assert TAKEOVER_REPLAY_TIMEOUT_SECONDS == 300


def test_a_replay_that_never_comes_ends_the_run_waiting_on_the_developer():
    note = f"taken over; lanes could not read how its last turn ended (lanes attach {LANE.id})"
    waiting = taken_over(rec(S.RUNNING, since=NOW - TAKEOVER_REPLAY_TIMEOUT_SECONDS))

    early = tick(waiting, now=NOW - 1)
    assert early.record == waiting
    assert early.actions == ()

    late = tick(waiting)
    assert late.record.state is S.WAITING_ON_YOU
    assert late.record.since == NOW
    assert late.record.note == note
    assert late.record.takeover is Takeover.NONE
    assert late.record.takeover_id == ""
    assert late.actions == (waiting_push(note),)


def test_a_run_that_is_not_a_takeover_is_never_timed_out_by_the_replay_rule():
    step = tick(rec(S.RUNNING, since=NOW - 10_000))

    assert step.record.state is S.RUNNING
    assert step.actions == ()


def test_a_replay_that_comes_after_the_timeout_is_stale():
    waiting_since = NOW - 400
    r = taken_over(rec(S.RUNNING, since=waiting_since))
    timed_out = tick(r)

    late_replay = event(timed_out.record, stop(DONE_MSG, taken_over=True))

    assert late_replay.record == timed_out.record  # the run is over; the replay is stale


@pytest.mark.parametrize(
    ("target", "state", "kills"),
    [
        (StopTarget.PAUSE, S.PAUSED, ()),
        (StopTarget.STOP, S.STOPPED, (Kill(LANE.id),)),
    ],
)
def test_a_stopping_run_whose_replay_never_comes_ends(target, state, kills):
    stopping = taken_over(
        rec(
            S.STOPPING,
            stop_target=target,
            run_state=S.RUNNING,
            since=NOW - TAKEOVER_REPLAY_TIMEOUT_SECONDS,
        )
    )

    assert tick(stopping, now=NOW - 1).record == stopping

    step = tick(stopping)
    assert step.record.state is state
    assert step.record.takeover is Takeover.NONE
    assert step.record.takeover_id == ""
    assert step.record.stop_target is None and step.record.run_state is None
    assert step.record.note == ""
    assert step.actions == kills


def test_a_stopping_run_that_is_to_be_removed_ends_when_its_replay_never_comes():
    stopping = taken_over(
        rec(
            S.STOPPING,
            stop_target=StopTarget.REMOVE,
            run_state=S.RUNNING,
            since=NOW - TAKEOVER_REPLAY_TIMEOUT_SECONDS,
        )
    )

    step = tick(stopping)

    assert step.remove is True
    assert step.actions == (Kill(LANE.id),)


def test_a_replay_that_never_comes_to_a_lane_whose_session_died_is_a_crash():
    step = tick(taken_over(rec(S.RUNNING, since=NOW - 1000)), alive=False)

    assert step.record.state is S.CRASHED
    assert step.record.takeover is Takeover.NONE  # nothing is replayed into a crashed lane


# --- a pending resume survives pause and stop; a restart is fresh ---------------------------


@pytest.mark.parametrize("kind", [CommandKind.PAUSE, CommandKind.STOP, CommandKind.STOP_NOW])
def test_pause_and_stop_in_a_starting_take_over_keep_the_resume(kind):
    step = command(resuming(), cmd(kind, alive=False))

    assert step.record.state is (S.PAUSED if kind is CommandKind.PAUSE else S.STOPPED)
    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"


def test_resume_of_a_paused_take_over_launches_the_resume():
    paused = command(resuming(), cmd(CommandKind.PAUSE, alive=False)).record

    step = command(paused, cmd(CommandKind.RESUME, alive=False))

    assert step.record.state is S.STARTING
    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"
    assert step.actions == (Kill(LANE.id), Launch(LANE.id))
    assert step.reply == f"{LANE.id} resumed; carrying your conversation on"


def test_resume_of_a_paused_take_over_whose_session_is_alive_relaunches_it():
    # Paused before the resumed session reported in: `/clear` would drop the conversation, so the
    # session is started again, resuming it.
    paused = command(resuming(), cmd(CommandKind.PAUSE, alive=True)).record

    step = command(paused, cmd(CommandKind.RESUME, alive=True))

    assert step.record.state is S.STARTING
    assert step.record.takeover is Takeover.RESUMING
    assert step.actions == (Kill(LANE.id), Launch(LANE.id))


def test_a_session_that_never_started_the_take_over_is_a_crash_that_keeps_the_resume():
    step = tick(resuming(), alive=False)

    assert step.record.state is S.CRASHED
    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"


@pytest.mark.parametrize("kind", [CommandKind.STOP_NOW])
def test_killing_a_run_that_awaits_its_replay_ends_the_replay(kind):
    step = command(taken_over(rec(S.RUNNING)), cmd(kind))

    assert step.record.state is S.STOPPED
    assert step.record.takeover is Takeover.NONE
    assert step.record.takeover_id == ""


@pytest.mark.parametrize("kind", [EventKind.STOP, EventKind.STOP_FAILURE, EventKind.PROMPT_SUBMIT])
def test_a_stray_event_does_not_end_a_pending_resume(kind):
    # The previous session's Stop, or a prompt, lands in the lane before the resume came up.
    step = event(resuming(), ev(kind, message="x", error="server_error"))

    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"


# --- pause or stop while lanes is closing the session ---------------------------------------


SIGNALLED_NAME = '"my session"'
PAUSED_AFTER_CLOSE = (
    f"{LANE.id} paused; lanes had already closed your session {SIGNALLED_NAME}, "
    "so resuming the lane carries its conversation on"
)
STOPPED_AFTER_CLOSE = (
    f"{LANE.id} stopped; lanes had already closed your session {SIGNALLED_NAME}: "
    "the next start carries its conversation on"
)


def test_pause_after_the_session_was_signalled_keeps_the_conversation():
    step = command(outside_rec(SIGNALLED_HOLD, note=CLOSING), cmd(CommandKind.PAUSE, alive=False))

    assert step.record.state is S.PAUSED
    assert step.record.hold is None
    assert step.record.note == ""
    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"
    assert step.actions == ()
    assert step.reply == PAUSED_AFTER_CLOSE


@pytest.mark.parametrize("kind", [CommandKind.STOP, CommandKind.STOP_NOW])
def test_stop_after_the_session_was_signalled_keeps_the_conversation(kind):
    step = command(outside_rec(SIGNALLED_HOLD, note=CLOSING), cmd(kind, alive=False))

    assert step.record.state is S.STOPPED
    assert step.record.hold is None
    assert step.record.note == ""
    assert step.record.takeover is Takeover.RESUMING
    assert step.record.takeover_id == "sess-1"
    assert step.actions == (Kill(LANE.id),)
    assert step.reply == STOPPED_AFTER_CLOSE


def test_the_conversation_kept_follows_the_session_the_hold_has_open_now():
    other = dataclasses.replace(SIGNALLED_HOLD, session_id="sess-2")

    step = command(outside_rec(other), cmd(CommandKind.PAUSE, alive=False))

    assert step.record.takeover_id == "sess-2"


def test_resume_after_a_pause_that_followed_the_signal_launches_the_resume():
    paused = command(outside_rec(SIGNALLED_HOLD), cmd(CommandKind.PAUSE, alive=False)).record

    step = command(paused, cmd(CommandKind.RESUME, alive=False))

    assert step.record.state is S.STARTING
    assert step.record.takeover_id == "sess-1"
    assert step.actions == (Kill(LANE.id), Launch(LANE.id))


@pytest.mark.parametrize("phase", [ClosePhase.OPEN, ClosePhase.OVERDUE])
def test_pause_and_stop_while_the_session_is_open_leave_it_alone(phase):
    held = outside_rec(dataclasses.replace(HOLD, close=phase, signalled_at=NOW - 40))

    paused = command(held, cmd(CommandKind.PAUSE, alive=False))
    stopped = command(held, cmd(CommandKind.STOP, alive=False))
    killed = command(held, cmd(CommandKind.STOP_NOW, alive=False))

    assert paused.reply == f"{LANE.id} paused; your session is left alone"
    assert stopped.reply == f"{LANE.id} stopped"
    assert killed.reply == f"{LANE.id} killed"
    for step in (paused, stopped, killed):
        assert step.record.hold is None
        assert step.record.takeover is Takeover.NONE
        assert step.record.takeover_id == ""


def test_pause_of_a_wait_hold_never_carries_a_conversation_on():
    step = command(outside_rec(WAIT_HOLD), cmd(CommandKind.PAUSE, alive=False))

    assert step.record.takeover is Takeover.NONE


# --- purity ------------------------------------------------------------------------------


def test_functions_do_not_mutate_input():
    lane_recs = [
        rec(S.STARTING, next_command="/q", until=1.0),
        rec(S.RUNNING),
        rec(S.WAITING_ON_YOU, last_message="m"),
        rec(S.LIMITED, until=NOW - 1),
        rec(S.RETRYING, until=NOW - 1, failures=2, retried_at=NOW - 60),
        rec(S.DONE, until=NOW - 1),
        rec(S.NOTHING_TO_DO, wake_pending=True, last_wake=0.0),
        rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.LIMITED, until=NOW + 5),
        rec(S.STOPPING, stop_target=StopTarget.STOP, run_state=S.LIMITED, until=NOW - 5),
        rec(S.STOPPING, stop_target=StopTarget.PAUSE, run_state=S.RETRYING, until=NOW - 5),
        rec(S.PAUSED),
        rec(S.PAUSED, turn_open=True),
        rec(S.CRASHED),
        rec(S.STOPPED),
        rec(S.OUTSIDE, hold=HOLD, note="held"),
        rec(S.OUTSIDE, hold=dataclasses.replace(HOLD, close=ClosePhase.SIGNALLED, signalled_at=NOW - 40)),
        rec(S.STARTING, takeover=Takeover.RESUMING, takeover_id="sess-1"),
        rec(S.RUNNING, takeover=Takeover.REPLAY_PENDING, takeover_id="sess-1"),
        rec(S.RUNNING, takeover=Takeover.REPLAY_PENDING, takeover_id="sess-1", since=NOW - 400),
        rec(
            S.STOPPING,
            stop_target=StopTarget.PAUSE,
            run_state=S.RUNNING,
            takeover=Takeover.REPLAY_PENDING,
            takeover_id="sess-1",
            since=NOW - 400,
        ),
        rec(S.OUTSIDE, hold=dataclasses.replace(HOLD, close=ClosePhase.SIGNALLED, signalled_at=NOW - 3)),
    ]
    events = [
        ev(EventKind.SESSION_START, session_id="s"),
        ev(EventKind.PROMPT_SUBMIT, prompt="p"),
        stop(DONE_MSG),
        stop(NOTHING_MSG),
        stop(WAITING_MSG),
        stop(DONE_MSG, background_tasks=1),
        stop(DONE_MSG, verdict=Verdict.WAITING),
        failure("rate_limit"),
        failure("server_error"),
        failure(None),
        failure("billing_error"),
        ev(EventKind.NOTIFICATION, message="hi"),
        ev(EventKind.SESSION_START, session_id="s", source="clear"),
        ev(EventKind.SESSION_START, session_id="sess-1", source="resume", transcript_path="/t"),
        stop(DONE_MSG, taken_over=True),
        failure("server_error", taken_over=True),
    ]
    views = [
        None,
        watched(OutsideStatus.GONE),
        watched(OutsideStatus.IDLE, "idle"),
        watched(OutsideStatus.BUSY, "working", "sess-2"),
    ]
    for r in lane_recs:
        before = copy.deepcopy(r)
        for e in events:
            assert event(r, e).record is not r
            assert r == before
        for alive in (True, False):
            for view in views:
                step = tick(
                    r,
                    alive=alive,
                    head_changed=True,
                    siblings_done=frozenset({"app-planner"}),
                    outside=view,
                )
                assert step.record is not r
                assert r == before
        for kind in CommandKind:
            assert command(r, cmd(kind, text="/x")).record is not r
            assert r == before

    m = mrec(ManagerState.IDLE)
    m_before = copy.deepcopy(m)
    for kind in EventKind:
        assert manager_on_event(m, Event(kind=kind, lane="manager", ts=EPOCH), EPOCH) is not m
    manager_on_event(m, manager_failure(), EPOCH)
    manager_on_tick(m, MANAGER_CFG, EPOCH, True, DAY)
    manager_on_tick(m, MANAGER_CFG, EPOCH, False, DAY)
    retrying = mrec(ManagerState.RETRYING, retry_at=EPOCH - 1, failures=2)
    retrying_before = copy.deepcopy(retrying)
    manager_on_tick(retrying, MANAGER_CFG, EPOCH, True, DAY)
    manager_on_tick(retrying, MANAGER_CFG, EPOCH, False, DAY)
    manager_on_event(retrying, Event(kind=EventKind.PROMPT_SUBMIT, lane="manager", ts=EPOCH), EPOCH)
    assert m == m_before
    assert retrying == retrying_before

    project_recs = recs(S.NOTHING_TO_DO, S.NOTHING_TO_DO, planner="a", implementer="b")
    recs_before = copy.deepcopy(project_recs)
    project_idle(PROJECT, project_recs, False)
    assert project_recs == recs_before


def test_machine_never_reads_the_clock():
    source = (Path(__file__).parent.parent / "src" / "lanes" / "machine.py").read_text()
    assert "import time" not in source
    assert "time.time" not in source
    assert "datetime.now" not in source and ".now(" not in source
    assert "utcnow" not in source


def test_a_manager_stop_with_a_background_command_running_makes_it_waiting():
    # It waits in a background `sleep` before pushing a notice; a new turn comes when that ends.
    ev = Event(kind=EventKind.STOP, lane="manager", ts=EPOCH, background_tasks=1)
    for before in (ManagerState.BUSY, ManagerState.IDLE):
        out = manager_on_event(mrec(before), ev, EPOCH + 5)
        assert out.state is ManagerState.WAITING and out.since == EPOCH + 5


def test_a_waiting_managers_next_turn_makes_it_busy():
    ev = Event(kind=EventKind.PROMPT_SUBMIT, lane="manager", ts=EPOCH)
    assert manager_on_event(mrec(ManagerState.WAITING), ev, EPOCH).state is ManagerState.BUSY


def test_the_managers_last_stop_with_nothing_running_makes_it_idle():
    m = mrec(ManagerState.BUSY)
    ev = Event(kind=EventKind.STOP, lane="manager", ts=EPOCH, background_tasks=0)
    assert manager_on_event(m, ev, EPOCH + 95).state is ManagerState.IDLE


def test_a_conversation_reopened_elsewhere_is_waited_for_with_its_own_note():
    # lanes had signalled the session; the developer reopened the conversation in another window.
    # The note says what lanes waits for, and no "could not close" notice goes out for a session
    # that did close.
    seen = Watched(OutsideStatus.ELSEWHERE, "", "sess-1")
    held = outside_rec(SIGNALLED_HOLD)

    step = tick(held, outside=seen, now=SIGNALLED_HOLD.signalled_at + 60)

    assert step.record.state is S.OUTSIDE
    assert step.record.note == (
        '"my session" is open in another session; lanes takes it over once that one is closed'
    )
    assert step.actions == ()
