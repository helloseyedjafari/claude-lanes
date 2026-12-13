"""The lanes state machine: pure transitions from events, ticks and commands to actions.

The daemon feeds it hook events, CLI commands and one-second ticks, and executes the actions
it returns. Nothing here reads the clock, touches I/O or mutates its arguments: every function
copies the record it is given and takes `now` (epoch seconds) as a parameter.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, assert_never

from lanes import protocol
from lanes.config import Lane, Manager, Project
from lanes.protocol import Outcome, Verdict
from lanes.state import (
    MID_RUN,
    ClosePhase,
    LaneRecord,
    LaneState,
    ManagerRecord,
    ManagerState,
    OutsideHold,
    OutsidePlan,
    OutsideStatus,
    SessionKind,
    StopTarget,
    Takeover,
)

if TYPE_CHECKING:
    # Only named in an annotation: `lanes.outside` runs commands, and the hook, which imports this
    # module, must stay quick to start.
    from lanes.outside import Watched


class EventKind(StrEnum):
    STOP = "stop"
    STOP_FAILURE = "stop_failure"
    SESSION_START = "session_start"
    PROMPT_SUBMIT = "prompt_submit"
    NOTIFICATION = "notification"


@dataclass(frozen=True)
class Event:
    kind: EventKind
    lane: str
    ts: float
    session_id: str | None = None
    message: str = ""
    stop_hook_active: bool = False
    background_tasks: int = 0
    source: str | None = None
    error: str | None = None
    prompt: str | None = None
    notification_type: str | None = None
    verdict: Verdict = Verdict.UNJUDGED  # what the judge made of a Stop; the hook sets it
    transcript_path: str | None = None  # a SessionStart's conversation file, as Claude Code names it
    # A Stop or StopFailure lanes replayed from a conversation it took over (`LANES_TAKEOVER=1`),
    # not one the session produced just now.
    taken_over: bool = False

    def to_json(self) -> dict[str, Any]:
        """A JSON-ready dict of every field; `kind` and `verdict` as their string values."""
        d = dataclasses.asdict(self)
        d["kind"] = str(self.kind)
        d["verdict"] = str(self.verdict)
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Event:
        """Build an Event from `to_json()` output. Unknown keys (such as an inbox
        file's "type") are ignored; a missing or unknown `kind` raises ValueError. A missing or
        unknown `verdict` is UNJUDGED, so an event file written before the judge existed loads."""
        names = {f.name for f in dataclasses.fields(cls)}
        fields = {k: v for k, v in d.items() if k in names}
        if "kind" not in fields:
            raise ValueError("event has no kind")
        fields["kind"] = EventKind(fields["kind"])
        fields["verdict"] = _verdict_of(fields.get("verdict"))
        return cls(**fields)


def _verdict_of(raw: object) -> Verdict:
    if isinstance(raw, str):
        try:
            return Verdict(raw)
        except ValueError:
            pass
    return Verdict.UNJUDGED


class CommandKind(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    POKE = "poke"
    NEXT = "next"
    DROP = "drop"
    RESTART = "restart"
    STOP = "stop"
    STOP_NOW = "stop_now"
    REMOVE = "remove"


@dataclass(frozen=True)
class Command:
    kind: CommandKind
    text: str | None = None
    alive: bool = True  # whether the lane's tmux session exists right now


@dataclass(frozen=True)
class Type:
    """Type one line into a session."""

    target: str
    text: str


@dataclass(frozen=True)
class SaveReport:
    lane: str
    text: str
    tag: str


@dataclass(frozen=True)
class Notify:
    text: str


@dataclass(frozen=True)
class Launch:
    target: str


@dataclass(frozen=True)
class Kill:
    target: str


@dataclass(frozen=True)
class CloseOutside:
    """End the developer's session that holds an OUTSIDE lane's place (after the daemon has checked
    that `pid` is still the process that started at `proc_start`): SIGTERM for an interactive
    session, `claude stop <job_id>` for a background one."""

    lane: str
    pid: int
    proc_start: str
    started_at: float = 0.0  # as `OutsideHold.started_at`
    kind: SessionKind = SessionKind.INTERACTIVE  # as `OutsideHold.kind`
    job_id: str = ""  # as `OutsideHold.job_id`


@dataclass(frozen=True)
class JudgeLastTurn:
    """Read how the conversation just resumed in the lane last ended, and have `lanes hook` classify
    it as if the lane's session had stopped there. `transcript_path` is "" when Claude Code gave
    none."""

    lane: str
    transcript_path: str


Action = Type | SaveReport | Notify | Launch | Kill | CloseOutside | JudgeLastTurn


@dataclass(frozen=True)
class Step:
    """What one input did: the lane's new record, what to execute, and what to tell the caller."""

    record: LaneRecord
    actions: tuple[Action, ...] = ()
    reply: str = ""
    finished_run: bool = False  # the run ended DONE: lanes that wake_after this one can wake
    remove: bool = False  # drop the record and forget the lane


@dataclass(frozen=True)
class TickContext:
    alive: bool  # the lane's tmux session exists
    head_changed: bool  # the project's branch has new commits since the last poll
    siblings_done: frozenset[str]  # lanes that finished a run since the last tick
    poll_interval: int  # seconds; a lane is woken at most once per interval
    # How the developer's session that holds an OUTSIDE lane's place is now; None when it was not
    # looked at (the lane is not OUTSIDE, or has no hold).
    outside: Watched | None = None


_CLEAR = "/clear"
_CONTINUE = "continue"
_COMPACT = "compact"  # a SessionStart source: the same session, compacted
_CLEARED = "clear"  # a SessionStart source: a /clear, which starts a new session
_MANAGER = "manager"
_RELAUNCH_COOLDOWN_SECONDS = 300
# How long lanes waits for the developer's session to exit after it sent SIGTERM, before it says
# so and leaves the closing to the developer.
CLOSE_TIMEOUT_SECONDS = 30
# How long a lane resumed from the developer's conversation waits for the replay of that
# conversation's last turn (see `JudgeLastTurn`) before it gives up on it: the judge is a model call
# that may take minutes, and a replay that never comes would leave the run open for ever.
TAKEOVER_REPLAY_TIMEOUT_SECONDS = 300
# What lanes types into a session that stopped on an API error.
RETRY_TEXT = "try again"
# The wait before each try, by how many API errors came in a row; the last one repeats, with no
# cap on the number of tries (an outage that lasts hours is still retried every half hour).
RETRY_DELAYS_SECONDS = (60, 120, 300, 600, 900, 1800)
# An error within this long of the last retry continues the streak; later, work went on normally.
RETRY_STREAK_WINDOW_SECONDS = 600
_RETRY_NOTICE_STREAK = 3  # the developer hears of a streak once, when it reaches this
_API_ERROR_PREFIX = re.compile(r"API Error:(?: |$)")  # Claude Code's own label on the message
_API_ERROR_TEXT_MAX = 80
# Manager states a StopFailure can be retried from: a turn of its own was open or had just ended.
# Not STARTING or STOPPED, where it would be a stale event for a session that has not reported in
# (`try again` could land on a trust dialog). A StopFailure in RETRYING is a repeat, and ignored.
_MANAGER_RETRIABLE = frozenset({ManagerState.BUSY, ManagerState.WAITING, ManagerState.IDLE})
# A project with a lane in one of these states is still working, so it has not run out of work.
# An OUTSIDE lane is the developer's own session still at work on the lane's job.
_PROJECT_BUSY = frozenset(
    {
        LaneState.RUNNING,
        LaneState.STARTING,
        LaneState.LIMITED,
        LaneState.RETRYING,
        LaneState.DONE,
        LaneState.STOPPING,
        LaneState.OUTSIDE,
    }
)
# Notification types that say nothing about the run needing the developer.
_QUIET_NOTIFICATIONS = frozenset({"idle_prompt", "auth_success"})


def _one_line(text: str) -> str:
    """The text on one line: every run of whitespace, newlines included, becomes one space."""
    return " ".join(text.split())


def _to(rec: LaneRecord, state: LaneState, now: float, **changes: Any) -> LaneRecord:
    """A copy of `rec` in `state`. `since` moves only when the state actually changes.

    A change of state also ends the STARTING spell's start-timeout report: `start_overdue`
    resets, and so does the note that came with it (unless the caller sets a note). It ends a
    PAUSED spell's open turn too: `turn_open` resets. Leaving OUTSIDE drops the developer's session
    that held the lane's place (`hold`) and the note about it, unless the caller sets them. A
    replay of a taken-over conversation's last turn is only expected while the lane is running, so
    leaving RUNNING or STOPPING for anything else ends it (a resume that is still to come stays).
    """
    if state is rec.state:
        return dataclasses.replace(rec, **changes)
    if rec.takeover is Takeover.REPLAY_PENDING and state not in (
        LaneState.RUNNING,
        LaneState.STOPPING,
    ):
        changes.setdefault("takeover", Takeover.NONE)
        changes.setdefault("takeover_id", "")
    if rec.start_overdue or rec.state is LaneState.OUTSIDE:
        changes.setdefault("note", "")
    if rec.state is LaneState.OUTSIDE:
        changes.setdefault("hold", None)
    return dataclasses.replace(
        rec, state=state, since=now, **{**changes, "start_overdue": False, "turn_open": False}
    )


def _due(deadline: float | None, now: float) -> bool:
    """True once `now` reaches the deadline. A missing deadline is due at once, not never."""
    return deadline is None or now >= deadline


def _error_text(ev: Event) -> str:
    return _one_line(ev.error or "") or "unknown"


def retry_streak(failures: int, retried_at: float, now: float) -> int:
    """How many API errors in a row there are, counting the one that has just come.

    The streak goes on when an error comes less than ten minutes after the last retry. After more
    work than that, or with no error before it, the count starts again at 1.
    """
    if failures > 0 and now - retried_at < RETRY_STREAK_WINDOW_SECONDS:
        return failures + 1
    return 1


def retry_delay(streak: int) -> int:
    """Seconds to wait before retrying after the `streak`-th error in a row."""
    return RETRY_DELAYS_SECONDS[min(max(streak, 1), len(RETRY_DELAYS_SECONDS)) - 1]


def retry_note(streak: int, retry_at: float) -> str:
    """When the next try comes, on the local clock: `retry 2 at 14:32`."""
    return f"retry {streak} at {datetime.datetime.fromtimestamp(retry_at):%H:%M}"


def _api_error_note(ev: Event, streak: int, retry_at: float) -> str:
    """What `lanes status` shows for a RETRYING lane: the next try first (the status table cuts a
    long note), then the error and what the API said."""
    text = _one_line(ev.message)
    if prefix := _API_ERROR_PREFIX.match(text):
        text = text[prefix.end() :]
    text = text[:_API_ERROR_TEXT_MAX].rstrip()
    error = f"API error ({_error_text(ev)})" + (f": {text}" if text else "")
    return f"{retry_note(streak, retry_at)} · {error}"


def _stop_target(rec: LaneRecord) -> StopTarget:
    """What a STOPPING lane becomes when its run ends. No target should not happen: it pauses."""
    return rec.stop_target or StopTarget.PAUSE


def _replay_over(rec: LaneRecord) -> LaneRecord:
    """The replay of a taken-over conversation's last turn is no longer expected: the lane's own
    turn is the live one. A resume that has not happened yet stays."""
    if rec.takeover is Takeover.REPLAY_PENDING:
        return dataclasses.replace(rec, takeover=Takeover.NONE, takeover_id="")
    return rec


def _replay_overdue(rec: LaneRecord, now: float) -> bool:
    """The replay of a taken-over conversation's last turn has been awaited long enough."""
    return (
        rec.takeover is Takeover.REPLAY_PENDING
        and now - rec.since >= TAKEOVER_REPLAY_TIMEOUT_SECONDS
    )


def _begin_stopping(rec: LaneRecord, now: float, target: StopTarget) -> LaneRecord:
    """STOPPING with `target`, remembering what the run itself is doing (`run_state`).

    A lane that is already STOPPING keeps the `run_state` it has; `until` is kept either way.
    """
    run_state = rec.run_state if rec.state is LaneState.STOPPING else rec.state
    return _to(rec, LaneState.STOPPING, now, stop_target=target, run_state=run_state)


def _start_run(rec: LaneRecord, lane: Lane, now: float) -> Step:
    """RUNNING, with the lane's next command typed into its fresh session.

    A new run starts: nothing of the last one, or of a wake that came meanwhile, stays. `since`
    always moves to now, also when the lane was RUNNING before the session was cleared.
    """
    command = rec.next_command or lane.command
    started = _to(
        rec,
        LaneState.RUNNING,
        now,
        next_command=None,
        runs=rec.runs + 1,
        note="",
        until=None,
        last_message="",
        wake_pending=False,
        failures=0,
        # A Stop from here on is this run's, not a replayed old turn; a conversation that was to
        # be resumed is not any more.
        takeover=Takeover.NONE,
        takeover_id="",
    )
    started = dataclasses.replace(started, since=now)
    return Step(started, (Type(lane.id, protocol.command_text(command, lane.protocol)),))


def _end_stopping_run(
    rec: LaneRecord,
    lane: Lane,
    now: float,
    *,
    note: str,
    report: tuple[Action, ...] = (),
    finished: bool = False,
) -> Step:
    """The run of a STOPPING lane is over: it becomes what its stop target says."""
    target = _stop_target(rec)
    rec = dataclasses.replace(rec, stop_target=None, run_state=None, note=note)
    match target:
        case StopTarget.PAUSE:
            return Step(_to(rec, LaneState.PAUSED, now), report, finished_run=finished)
        case StopTarget.STOP:
            return Step(
                _to(rec, LaneState.STOPPED, now), (*report, Kill(lane.id)), finished_run=finished
            )
        case StopTarget.REMOVE:
            return Step(rec, (*report, Kill(lane.id)), finished_run=finished, remove=True)
        case _:
            assert_never(target)


def _waiting_note(ev: Event, lane: Lane) -> str:
    """What `lanes status` shows for a run that waits on the developer after this Stop. A replayed
    Stop with nothing in it is a conversation lanes could not read: it says so, and where to look."""
    if ev.taken_over and not ev.message.strip():
        return f"taken over; lanes could not read its last turn (lanes attach {lane.id})"
    return protocol.summary(ev.message)


def _takeover_push(step: Step, lane: Lane) -> Step:
    """The push for a taken-over conversation that waits on the developer.

    A lane's session sends its own PushNotification before it ends a turn that waits, but the
    replayed Stop comes from a conversation that has no lanes marker in it, and `lanes hook` never
    blocks it to ask for one. So lanes sends it, unless the step already has (the judge made a DONE
    or NOTHING TO DO marker WAITING)."""
    rec = step.record
    waiting = rec.state is LaneState.WAITING_ON_YOU or (
        rec.state is LaneState.STOPPING and rec.run_state is LaneState.WAITING_ON_YOU
    )
    if not waiting or any(isinstance(action, Notify) for action in step.actions):
        return step
    text = f"{lane.name}: waiting on you"
    notice = Notify(f"{text} ({rec.note})" if rec.note else text)
    return dataclasses.replace(step, actions=(*step.actions, notice))


def _judge_says_waiting(message: str, lane: Lane, note: str) -> tuple[Action, ...]:
    """The push for a run the judge made WAITING against a DONE or NOTHING TO DO marker.

    The session itself did not think it was waiting, so it sent no PushNotification.
    """
    if protocol.last_marker(message) not in (Outcome.DONE, Outcome.NOTHING_TO_DO):
        return ()
    waiting = f"{lane.name}: waiting on you"
    return (Notify(f"{waiting} ({note})" if note else waiting),)


# --- events ------------------------------------------------------------------------------


def on_event(rec: LaneRecord, ev: Event, lane: Lane, now: float) -> Step:
    """Apply one hook event to a lane's record."""
    rec = dataclasses.replace(rec)
    if ev.kind is EventKind.PROMPT_SUBMIT:
        # A turn the developer typed into the taken-over lane is the live one: the replay of the
        # conversation's old last turn, if it comes now, is stale.
        rec = _replay_over(rec)
    elif ev.kind in (EventKind.STOP, EventKind.STOP_FAILURE):
        if ev.taken_over and rec.takeover is not Takeover.REPLAY_PENDING:
            return Step(rec)  # the replay of a turn that is over and was overtaken: no news
        rec = _replay_over(rec)
    if ev.kind is EventKind.SESSION_START:
        if ev.source == _CLEARED and ev.session_id and ev.session_id == rec.session_id:
            # A /clear always makes a new session id, so the same id again is an event applied
            # twice (saved, but the daemon died before it acknowledged the inbox file): it must
            # not start the run again. A resume (`--continue`, `/resume`) keeps its id: not this.
            return Step(rec)
        rec = dataclasses.replace(rec, session_id=ev.session_id)

    step = _apply_event(rec, ev, lane, now)
    return _takeover_push(step, lane) if ev.taken_over else step


def _apply_event(rec: LaneRecord, ev: Event, lane: Lane, now: float) -> Step:
    """The transition table for one hook event (see `on_event`)."""
    match (rec.state, ev.kind):
        case (LaneState.STARTING, EventKind.SESSION_START) if (
            rec.takeover is Takeover.RESUMING and ev.source != _COMPACT
        ):
            return _resumed(rec, ev, lane, now)

        case (LaneState.STARTING, EventKind.SESSION_START) if ev.source == _COMPACT:
            # Compacting a session is not a new session: the session id is recorded, no command.
            return Step(rec)

        case (LaneState.STARTING, EventKind.SESSION_START):
            # Also the late start: the timeout only reported it, so the run starts all the same.
            return _start_run(rec, lane, now)

        case (
            LaneState.RUNNING | LaneState.WAITING_ON_YOU | LaneState.LIMITED | LaneState.RETRYING,
            EventKind.SESSION_START,
        ) if ev.source == _CLEARED:
            # The developer typed /clear into a lane that is mid-run: the abandoned run gets no
            # report, and the next run starts as it does after lanes' own /clear.
            return _start_run(rec, lane, now)

        case (LaneState.STOPPING, EventKind.SESSION_START) if ev.source == _CLEARED:
            # A pause or stop was pending: the cleared run is the one that ends, with no report.
            return _end_stopping_run(dataclasses.replace(rec, until=None), lane, now, note="")

        case (
            (
                LaneState.WAITING_ON_YOU
                | LaneState.LIMITED
                | LaneState.NOTHING_TO_DO
                | LaneState.DONE
            ),
            EventKind.PROMPT_SUBMIT,
        ):
            # A new turn cancels a pending clear or retry: `until` goes with the old state.
            return Step(_to(rec, LaneState.RUNNING, now, note="", until=None))

        case (LaneState.RETRYING, EventKind.PROMPT_SUBMIT):
            # The same, and a retry the developer types counts as a try: the streak goes on.
            return Step(_to(rec, LaneState.RUNNING, now, note="", until=None, retried_at=now))

        case (LaneState.PAUSED, EventKind.PROMPT_SUBMIT):
            # Somebody typed into the paused session (or Claude Code resumed by itself).
            return Step(dataclasses.replace(rec, turn_open=True))

        case (LaneState.PAUSED, EventKind.STOP | EventKind.STOP_FAILURE):
            # The turn is over, unless it is only waiting on its own subagents.
            waiting_on_subagents = ev.kind is EventKind.STOP and ev.background_tasks > 0
            return Step(dataclasses.replace(rec, turn_open=waiting_on_subagents))

        case (LaneState.STOPPING, EventKind.PROMPT_SUBMIT):
            # The run carries on (the developer typed, or Claude Code resumed it): still STOPPING,
            # but the pending clear or retry is cancelled. A typed retry counts as a try.
            retried_at = now if rec.run_state is LaneState.RETRYING else rec.retried_at
            return Step(
                dataclasses.replace(
                    rec, run_state=LaneState.RUNNING, until=None, note="", retried_at=retried_at
                )
            )

        case (
            (
                LaneState.RUNNING
                | LaneState.WAITING_ON_YOU
                | LaneState.LIMITED
                | LaneState.RETRYING
                | LaneState.STOPPING
            ),
            EventKind.STOP,
        ) if ev.background_tasks > 0:
            # The run is waiting on its own subagents; it has not ended. The turn ended without an
            # error, though, so a streak of API errors is over.
            return Step(dataclasses.replace(rec, failures=0))

        case (
            LaneState.RUNNING | LaneState.WAITING_ON_YOU | LaneState.LIMITED | LaneState.RETRYING,
            EventKind.STOP,
        ):
            return _run_stopped(rec, ev, lane, now)

        case (LaneState.STOPPING, EventKind.STOP_FAILURE) if rec.run_state in (
            LaneState.LIMITED,
            LaneState.RETRYING,
        ):
            # Its turn already ended on a failure, and only a new turn (PROMPT_SUBMIT) changes
            # `run_state`: this is a repeat of that failure, as it is for a LIMITED or RETRYING lane.
            return Step(rec)

        case (
            LaneState.RUNNING | LaneState.WAITING_ON_YOU | LaneState.STOPPING,
            EventKind.STOP_FAILURE,
        ):
            return _run_failed(rec, ev, lane, now)

        case (LaneState.STOPPING, EventKind.STOP):
            return _stopping_run_stopped(rec, ev, lane, now)

        case (LaneState.RUNNING | LaneState.STOPPING, EventKind.NOTIFICATION):
            if ev.notification_type in _QUIET_NOTIFICATIONS:
                return Step(rec)
            asking = _one_line(ev.message)[:120].rstrip()
            return Step(dataclasses.replace(rec, note="asking: " + asking))

        case _:
            return Step(rec)


def _resumed(rec: LaneRecord, ev: Event, lane: Lane, now: float) -> Step:
    """A SessionStart in a STARTING lane that was launched to resume the developer's conversation.

    The conversation came back under its own id: the lane is RUNNING a new run, and nothing is
    typed. How the conversation last ended is read from its transcript and replayed as a Stop (see
    `JudgeLastTurn`), so a finished one is DONE and one that asked something is WAITING_ON_YOU,
    like any run's end. Another id means the resume did not happen: this is a fresh session, and
    the lane's command is typed into it as usual.
    """
    if ev.session_id != rec.takeover_id:
        return _start_run(rec, lane, now)
    resumed = _to(
        rec,
        LaneState.RUNNING,
        now,
        runs=rec.runs + 1,
        note="taken over from your session",
        until=None,
        last_message="",
        failures=0,
        takeover=Takeover.REPLAY_PENDING,
    )
    resumed = dataclasses.replace(resumed, since=now)
    return Step(resumed, (JudgeLastTurn(lane.id, ev.transcript_path or ""),))


def _run_stopped(rec: LaneRecord, ev: Event, lane: Lane, now: float) -> Step:
    """A Stop in RUNNING, WAITING_ON_YOU, LIMITED or RETRYING: classify how the run ended.

    A turn that ended without an error ends the streak of API errors too.
    """
    rec = dataclasses.replace(rec, last_message=ev.message, failures=0)
    match protocol.outcome_of(ev.verdict, ev.message, lane.done_pattern):
        case Outcome.DONE:
            return Step(
                _to(rec, LaneState.DONE, now, until=now + lane.clear_delay_seconds, note=""),
                (SaveReport(lane.id, ev.message, "DONE"),),
                finished_run=True,
            )
        case Outcome.NOTHING_TO_DO:
            note = protocol.reason_line(ev.message)
            return Step(_to(rec, LaneState.NOTHING_TO_DO, now, note=note))
        case _:
            note = _waiting_note(ev, lane)
            return Step(
                _to(rec, LaneState.WAITING_ON_YOU, now, note=note),
                _judge_says_waiting(ev.message, lane, note),
            )


def _run_failed(rec: LaneRecord, ev: Event, lane: Lane, now: float) -> Step:
    """A StopFailure in RUNNING, WAITING_ON_YOU or STOPPING: a usage limit, or an API error.

    An error a retry can fix makes the lane RETRYING, with the wait the streak asks for (see
    `retry_delay`), unless the lane turns that off: then it is an error like any other, and the
    lane waits for the developer. In STOPPING the lane stays STOPPING and only `run_state` follows
    what the run is doing.
    """
    rec = dataclasses.replace(rec, last_message=ev.message)
    outcome = protocol.classify_failure(ev.error)
    if outcome is Outcome.RETRY and not lane.retry_api_errors:
        outcome = Outcome.ERROR
    actions: tuple[Action, ...] = ()
    match outcome:
        case Outcome.LIMITED:
            run_state = LaneState.LIMITED
            changes: dict[str, Any] = {
                "until": now + lane.limit_retry_seconds,
                "note": "usage limit",
            }
        case Outcome.RETRY:
            streak = retry_streak(rec.failures, rec.retried_at, now)
            delay = retry_delay(streak)
            run_state = LaneState.RETRYING
            changes = {
                "until": now + delay,
                "failures": streak,
                "note": _api_error_note(ev, streak, now + delay),
            }
            if streak == _RETRY_NOTICE_STREAK:
                actions = (
                    Notify(
                        f"{lane.name}: keeps stopping on API errors ({_error_text(ev)}); "
                        f"lanes keeps retrying, next try in {delay // 60} min"
                    ),
                )
        case _:
            error = _error_text(ev)
            run_state = LaneState.WAITING_ON_YOU
            changes = {"note": f"API error: {error}"}
            actions = (Notify(f"{lane.name}: stopped on an API error ({error})"),)
    if rec.state is LaneState.STOPPING:
        return Step(dataclasses.replace(rec, run_state=run_state, **changes), actions)
    return Step(_to(rec, run_state, now, **changes), actions)


def _stopping_run_stopped(rec: LaneRecord, ev: Event, lane: Lane, now: float) -> Step:
    """A Stop in STOPPING: the run ends, or the lane keeps waiting if it is only a question."""
    rec = dataclasses.replace(rec, last_message=ev.message, failures=0)
    outcome = protocol.outcome_of(ev.verdict, ev.message, lane.done_pattern)
    if outcome not in (Outcome.DONE, Outcome.NOTHING_TO_DO):
        note = _waiting_note(ev, lane)
        return Step(
            dataclasses.replace(rec, run_state=LaneState.WAITING_ON_YOU, note=note),
            _judge_says_waiting(ev.message, lane, note),
        )

    # The run is over: its note is the one a RUNNING lane gets from the same stop.
    if outcome is Outcome.DONE:
        return _end_stopping_run(
            rec,
            lane,
            now,
            note="",
            report=(SaveReport(lane.id, ev.message, "DONE"),),
            finished=True,
        )
    return _end_stopping_run(rec, lane, now, note=protocol.reason_line(ev.message))


# --- ticks -------------------------------------------------------------------------------


def _crashed(rec: LaneRecord, lane: Lane, now: float) -> Step:
    rec = dataclasses.replace(rec, stop_target=None, run_state=None)
    return Step(
        _to(rec, LaneState.CRASHED, now),
        (
            Notify(
                f"{lane.name} stopped mid-run (session gone). "
                f"Restart it with: lanes restart {lane.id}"
            ),
        ),
    )


def outside_note(hold: OutsideHold, label: str) -> str:
    """What an OUTSIDE lane says while it waits for the developer's session: that lanes takes it
    over when its turn ends, or waits for the developer to close it. `label` is what the session is
    doing, in words; with none (lanes cannot tell, or has not looked yet) the parentheses are left
    off."""
    doing = f" ({label})" if label else ""
    match hold.plan:
        case OutsidePlan.TAKE_OVER:
            return f'taking over "{hold.name}" when its turn ends{doing}'
        case OutsidePlan.WAIT:
            return f'waiting for you to close "{hold.name}"{doing}'
        case _:
            assert_never(hold.plan)


def _outside_tick(rec: LaneRecord, lane: Lane, now: float, ctx: TickContext) -> Step:
    """A tick of an OUTSIDE lane: the developer's session that holds its place, as `ctx.outside`
    saw it.

    Once that session is gone the lane launches: resuming its conversation after a take-over,
    fresh after a wait. To take a session over, lanes closes it as soon as its turn has ended
    (IDLE), once. A session that is still open `CLOSE_TIMEOUT_SECONDS` later is reported once and
    left for the developer to close; lanes keeps waiting for it to go. Nothing else is done to a
    session that is busy, or a lane that waits: only the note follows what the session is doing.
    """
    hold, seen = rec.hold, ctx.outside
    if hold is None or seen is None:
        return Step(rec)
    if seen.session_id != hold.session_id:
        # The developer cleared the session or resumed another conversation in it: the conversation
        # that is open at the end is the one a take-over resumes.
        hold = dataclasses.replace(hold, session_id=seen.session_id)
        rec = dataclasses.replace(rec, hold=hold)

    if seen.status is OutsideStatus.GONE:
        if hold.plan is OutsidePlan.TAKE_OVER:
            carry_on = {"takeover": Takeover.RESUMING, "takeover_id": hold.session_id}
        else:
            carry_on = {"takeover": Takeover.NONE, "takeover_id": ""}
        return Step(_to(rec, LaneState.STARTING, now, **carry_on), (Launch(lane.id),))

    if seen.status is OutsideStatus.ELSEWHERE:
        # The developer reopened the conversation in another session. That one is theirs, not the
        # one they handed over: lanes does not close it, and has nothing to report as overdue.
        note = f'"{hold.name}" is open in another session; lanes takes it over once that one is closed'
        return Step(dataclasses.replace(rec, note=note))

    if hold.close is ClosePhase.OPEN:
        if hold.plan is OutsidePlan.TAKE_OVER and seen.status is OutsideStatus.IDLE:
            closing = dataclasses.replace(hold, close=ClosePhase.SIGNALLED, signalled_at=now)
            note = f'closing "{hold.name}" to take it over'
            notice = (
                f'{lane.name}: lanes is taking over your session "{hold.name}"; '
                f"it carries on in lanes (lanes attach {lane.id})"
            )
            return Step(
                dataclasses.replace(rec, hold=closing, note=note),
                (
                    CloseOutside(
                        lane.id,
                        hold.pid,
                        hold.proc_start,
                        hold.started_at,
                        hold.kind,
                        hold.job_id,
                    ),
                    Notify(notice),
                ),
            )
        return Step(dataclasses.replace(rec, note=outside_note(hold, seen.label)))

    # The session has been told to end (SIGTERM, or `claude stop`): the note stays what it is,
    # and the session has this long to exit.
    if hold.close is ClosePhase.SIGNALLED and now - hold.signalled_at >= CLOSE_TIMEOUT_SECONDS:
        # A background session has no window to close: it is stopped with `claude stop`.
        how = (
            f"stop it with `claude stop {hold.job_id}`"
            if hold.kind is SessionKind.BACKGROUND
            else "close it yourself"
        )
        note = f'could not close "{hold.name}": {how} and lanes takes it over'
        notice = f'{lane.name}: could not close your session "{hold.name}"; {how} and lanes takes it over'
        overdue = dataclasses.replace(hold, close=ClosePhase.OVERDUE)
        return Step(dataclasses.replace(rec, hold=overdue, note=note), (Notify(notice),))
    return Step(rec)


def on_tick(rec: LaneRecord, lane: Lane, now: float, ctx: TickContext) -> Step:
    """One-second tick for a lane: crashes, timeouts, delayed clears, wakes and retries.

    A wake trigger is remembered in any state (`wake_pending`), so one that arrives during a run
    is still there when the lane ends up in NOTHING_TO_DO. The cases are in the table's order
    and the first one that matches wins.
    """
    rec = dataclasses.replace(rec)
    if (ctx.head_changed and lane.wake_on_commits) or ctx.siblings_done.intersection(
        lane.wake_after
    ):
        rec = dataclasses.replace(rec, wake_pending=True)

    match rec.state:
        case LaneState.OUTSIDE:
            return _outside_tick(rec, lane, now, ctx)

        case LaneState.STOPPING if not ctx.alive:
            # The run was going to end anyway; a session that is gone ends it.
            match _stop_target(rec):
                case StopTarget.STOP:
                    ended = dataclasses.replace(rec, stop_target=None, run_state=None)
                    return Step(
                        _to(ended, LaneState.STOPPED, now, note="session ended while stopping")
                    )
                case StopTarget.REMOVE:
                    return Step(
                        dataclasses.replace(rec, stop_target=None, run_state=None), remove=True
                    )
                case _:
                    return _crashed(rec, lane, now)

        case state if state in MID_RUN and not ctx.alive:
            return _crashed(rec, lane, now)

        case LaneState.RUNNING if _replay_overdue(rec, now):
            # The conversation was resumed, but nothing came back to say how its last turn ended
            # (the judge or the hook failed): the run is not going to end by itself.
            note = (
                f"taken over; lanes could not read how its last turn ended (lanes attach {lane.id})"
            )
            return Step(
                _to(_replay_over(rec), LaneState.WAITING_ON_YOU, now, note=note),
                (Notify(f"{lane.name}: waiting on you ({note})"),),
            )

        case LaneState.STOPPING if _replay_overdue(rec, now):
            # A pause or stop waits for the run to end, and this run has no Stop coming.
            ended = dataclasses.replace(_replay_over(rec), until=None)
            return _end_stopping_run(ended, lane, now, note="")

        case LaneState.STARTING if not ctx.alive:
            return Step(
                _to(rec, LaneState.CRASHED, now),
                (Notify(f"{lane.name} didn't start. Check: lanes attach {lane.id}"),),
            )

        case LaneState.DONE | LaneState.NOTHING_TO_DO if not ctx.alive:
            return Step(_to(rec, LaneState.STARTING, now), (Launch(lane.id),))

        case LaneState.STARTING if (
            not rec.start_overdue and now - rec.since > lane.start_timeout_seconds
        ):
            # Reported once. The lane stays STARTING, so a session that comes up later still
            # types the command; nothing here types into it.
            text = (
                f"session didn't start or /clear wasn't confirmed: "
                f"lanes attach {lane.id} and accept a folder-trust prompt, or type /clear there; "
                f"the run then starts by itself"
            )
            overdue = _to(rec, LaneState.STARTING, now, start_overdue=True, note=text)
            return Step(overdue, (Notify(text),))

        case LaneState.DONE if _due(rec.until, now):
            return Step(
                _to(rec, LaneState.STARTING, now, until=None), (Type(lane.id, _CLEAR),)
            )

        case LaneState.NOTHING_TO_DO if rec.wake_pending and (
            now - rec.last_wake >= ctx.poll_interval
        ):
            return Step(
                _to(rec, LaneState.STARTING, now, last_wake=now, wake_pending=False),
                (Type(lane.id, _CLEAR),),
            )

        case LaneState.LIMITED if _due(rec.until, now):
            return Step(
                _to(rec, LaneState.RUNNING, now, until=None, note=""),
                (Type(lane.id, _CONTINUE),),
            )

        case LaneState.STOPPING if rec.run_state is LaneState.LIMITED and _due(rec.until, now):
            # The turn ended on the limit, so `continue` does not type into a turn. Without it a
            # pause or stop of a limited lane would never complete: the run has to end first.
            return Step(
                dataclasses.replace(rec, run_state=LaneState.RUNNING, until=None, note=""),
                (Type(lane.id, _CONTINUE),),
            )

        case LaneState.RETRYING if _due(rec.until, now):
            return Step(
                _to(rec, LaneState.RUNNING, now, until=None, note="", retried_at=now),
                (Type(lane.id, RETRY_TEXT),),
            )

        case LaneState.STOPPING if rec.run_state is LaneState.RETRYING and _due(rec.until, now):
            # The same for an API error: the turn ended, so the retry is not typed into a turn, and
            # a pause or stop of a retrying lane completes only once its run has ended.
            return Step(
                dataclasses.replace(
                    rec, run_state=LaneState.RUNNING, until=None, note="", retried_at=now
                ),
                (Type(lane.id, RETRY_TEXT),),
            )

        case _:
            return Step(rec)


# --- commands ----------------------------------------------------------------------------


def _signalled(rec: LaneRecord) -> OutsideHold | None:
    """The hold of an OUTSIDE lane whose session lanes has already sent SIGTERM: it is on its way
    out, and what it had open is lanes' to carry on."""
    hold = rec.hold
    return hold if hold is not None and hold.close is ClosePhase.SIGNALLED else None


def _nothing_to_do(rec: LaneRecord, lane: Lane) -> Step:
    return Step(rec, reply=f"{lane.id} is {rec.state}; nothing to do")


def on_command(rec: LaneRecord, cmd: Command, lane: Lane, now: float) -> Step:
    """Apply one CLI command to a lane's record."""
    rec = dataclasses.replace(rec)
    state = rec.state
    match (cmd.kind, state):
        case (CommandKind.PAUSE, LaneState.OUTSIDE) if (hold := _signalled(rec)) is not None:
            # lanes has already closed the session, so it is not left alone: the lane keeps its
            # conversation, and the resume that follows carries it on.
            return Step(
                _to(
                    rec,
                    LaneState.PAUSED,
                    now,
                    until=None,
                    takeover=Takeover.RESUMING,
                    takeover_id=hold.session_id,
                ),
                reply=(
                    f'{lane.id} paused; lanes had already closed your session "{hold.name}", '
                    "so resuming the lane carries its conversation on"
                ),
            )

        case (CommandKind.PAUSE, LaneState.OUTSIDE):
            # The developer's session is left alone; a later resume starts a fresh lanes session.
            return Step(
                _to(rec, LaneState.PAUSED, now, until=None),
                reply=f"{lane.id} paused; your session is left alone",
            )

        case (
            CommandKind.PAUSE,
            (
                LaneState.RUNNING
                | LaneState.WAITING_ON_YOU
                | LaneState.LIMITED
                | LaneState.RETRYING
                | LaneState.STOPPING
            ),
        ):
            return Step(
                _begin_stopping(rec, now, StopTarget.PAUSE),
                reply=f"{lane.id} will pause when this run ends",
            )

        case (
            CommandKind.PAUSE,
            (
                LaneState.STOPPED
                | LaneState.STARTING
                | LaneState.DONE
                | LaneState.NOTHING_TO_DO
                | LaneState.CRASHED
            ),
        ):
            return Step(_to(rec, LaneState.PAUSED, now, until=None), reply=f"{lane.id} paused")

        case (CommandKind.RESUME, LaneState.PAUSED) if rec.turn_open and cmd.alive:
            # `/clear` typed into a turn would be queued behind it, or lost. A session that is gone
            # has no turn, so the flag only counts while the session is alive.
            return Step(
                rec,
                reply=(
                    f"{lane.id} is busy (a turn is running in its session); "
                    "resume it when the turn ends"
                ),
            )

        case (CommandKind.RESUME, LaneState.PAUSED) if rec.takeover is Takeover.RESUMING:
            # Paused while a take-over was coming up: `/clear` would throw the developer's
            # conversation away, so the session is started again, resuming it.
            return Step(
                _to(rec, LaneState.STARTING, now),
                (Kill(lane.id), Launch(lane.id)),
                reply=f"{lane.id} resumed; carrying your conversation on",
            )

        case (CommandKind.RESUME, LaneState.PAUSED):
            action: Action = Type(lane.id, _CLEAR) if cmd.alive else Launch(lane.id)
            return Step(
                _to(rec, LaneState.STARTING, now),
                (action,),
                reply=f"{lane.id} resumed; starting its next run",
            )

        case (CommandKind.RESUME, LaneState.STOPPING) if _stop_target(rec) is StopTarget.PAUSE:
            # Back to what the run was doing (`until` is kept, so a limit or API-error retry is
            # not lost).
            resumed = rec.run_state or LaneState.RUNNING
            return Step(
                _to(rec, resumed, now, stop_target=None, run_state=None),
                reply=f"{lane.id} won't pause after all",
            )

        case (CommandKind.POKE, LaneState.NOTHING_TO_DO):
            return Step(
                _to(rec, LaneState.STARTING, now, last_wake=now),
                (Type(lane.id, _CLEAR),),
                reply=f"{lane.id} poked; starting a new run",
            )

        case (CommandKind.NEXT, LaneState.CRASHED):
            return _nothing_to_do(rec, lane)

        case (CommandKind.NEXT, _):
            text = cmd.text
            if text is None or not text.strip():
                return Step(rec, reply="error: give the command to queue")
            if "\n" in text or "\r" in text:
                return Step(rec, reply="error: one line only")
            rec = dataclasses.replace(rec, next_command=text)
            if state is LaneState.NOTHING_TO_DO:
                return Step(
                    _to(rec, LaneState.STARTING, now, last_wake=now, wake_pending=False),
                    (Type(lane.id, _CLEAR),),
                    reply=f"{lane.id}: queued for the next run, which starts now",
                )
            return Step(rec, reply=f"{lane.id}: queued for the next run")

        case (
            CommandKind.DROP,
            LaneState.WAITING_ON_YOU | LaneState.LIMITED | LaneState.RETRYING,
        ):
            # A run that never stopped has no message to save.
            report: tuple[Action, ...] = ()
            saved = "its last message is saved as DROPPED"
            if rec.last_message.strip():
                report = (SaveReport(lane.id, rec.last_message, "DROPPED"),)
            else:
                saved = "it had no message to save"
            # A session that is gone cannot take a /clear: start a new one instead.
            start: Action = Type(lane.id, _CLEAR) if cmd.alive else Launch(lane.id)
            return Step(
                _to(rec, LaneState.STARTING, now),
                (*report, start),
                reply=(
                    f"{lane.id}: dropped the run ({saved}). "
                    "It may have left a worktree or branch behind, and the next "
                    '"next plan" run may pick the same plan up again'
                ),
            )

        case (CommandKind.RESTART, LaneState.CRASHED | LaneState.STOPPED):
            actions: tuple[Action, ...] = (Kill(lane.id), Launch(lane.id))
            if not cmd.alive:
                actions = (Launch(lane.id),)
            # A restart is always fresh, also for a lane whose take-over did not come up.
            return Step(
                _to(rec, LaneState.STARTING, now, takeover=Takeover.NONE, takeover_id=""),
                actions,
                reply=f"{lane.id} restarting",
            )

        case (CommandKind.STOP | CommandKind.STOP_NOW, LaneState.OUTSIDE) if (
            hold := _signalled(rec)
        ) is not None:
            # As a pause: lanes has already closed the session, so the next start carries its
            # conversation on.
            return Step(
                _to(
                    rec,
                    LaneState.STOPPED,
                    now,
                    takeover=Takeover.RESUMING,
                    takeover_id=hold.session_id,
                ),
                (Kill(lane.id),),
                reply=(
                    f'{lane.id} stopped; lanes had already closed your session "{hold.name}": '
                    "the next start carries its conversation on"
                ),
            )

        case (CommandKind.STOP, _) if state in MID_RUN:
            return Step(
                _begin_stopping(rec, now, StopTarget.STOP),
                reply=f"{lane.id} will stop when this run ends",
            )

        case (CommandKind.STOP, LaneState.PAUSED | LaneState.CRASHED):
            return Step(rec, (Kill(lane.id),), reply=f"{lane.id} session killed; it stays {state}")

        case (CommandKind.STOP, _):
            return Step(
                _to(rec, LaneState.STOPPED, now), (Kill(lane.id),), reply=f"{lane.id} stopped"
            )

        case (CommandKind.STOP_NOW, LaneState.PAUSED):
            return Step(rec, (Kill(lane.id),), reply=f"{lane.id} session killed; it stays PAUSED")

        case (CommandKind.STOP_NOW, _):
            if state in MID_RUN:
                rec = dataclasses.replace(rec, note="killed mid-run by stop --now")
            return Step(
                _to(rec, LaneState.STOPPED, now, stop_target=None, run_state=None),
                (Kill(lane.id),),
                reply=f"{lane.id} killed",
            )

        case (CommandKind.REMOVE, _) if state in MID_RUN:
            return Step(
                _begin_stopping(rec, now, StopTarget.REMOVE),
                reply=f"{lane.id} will be removed when this run ends",
            )

        case (CommandKind.REMOVE, _):
            return Step(rec, (Kill(lane.id),), reply=f"{lane.id} removed", remove=True)

        case _:
            return _nothing_to_do(rec, lane)


# --- the manager session -----------------------------------------------------------------


def manager_on_event(
    m: ManagerRecord, ev: Event, now: float, retry_api_errors: bool = True
) -> ManagerRecord:
    """The manager is IDLE after it starts or stops a turn, and BUSY while it works on one.

    A turn that ends while a background command it started is still running is not the end of
    its work: the skill has it wait in a background `sleep` before it pushes a notice, and a new
    turn starts when that finishes. Such a Stop makes it WAITING. The daemon types nothing into a
    WAITING manager (that would reset Claude Code's activity window and lose the push) for a
    while after it last typed into it; after that it counts as idle, so a manager running a long
    background job of its own does not hold notices for ever.

    A StopFailure with an error a retry can fix makes it RETRYING, with the streak and delay a
    lane gets (see `retry_delay`); the tick types `try again` when `retry_at` comes. Any other
    error leaves it IDLE, and so does that one when `retry_api_errors` is off. A Stop or a new
    session ends the streak.
    """
    m = dataclasses.replace(m)
    match ev.kind:
        case EventKind.STOP_FAILURE if m.state is ManagerState.RETRYING:
            return m  # a repeat of the failure it is already waiting to retry, as for a lane
        case EventKind.STOP_FAILURE if (
            protocol.classify_failure(ev.error) is Outcome.RETRY
            and retry_api_errors
            and m.state in _MANAGER_RETRIABLE
        ):
            streak = retry_streak(m.failures, m.retried_at, now)
            return dataclasses.replace(
                m,
                state=ManagerState.RETRYING,
                since=now,
                retry_at=now + retry_delay(streak),
                failures=streak,
            )
        case EventKind.STOP if ev.background_tasks > 0:
            state = ManagerState.WAITING
            changes: dict[str, Any] = {"failures": 0}
        case EventKind.SESSION_START | EventKind.STOP:
            state = ManagerState.IDLE
            changes = {"failures": 0}
        case EventKind.STOP_FAILURE:
            state = ManagerState.IDLE
            changes = {}
        case EventKind.PROMPT_SUBMIT:
            state = ManagerState.BUSY
            # A retry typed into a RETRYING manager counts as a try, as it does for a lane.
            changes = {"retried_at": now} if m.state is ManagerState.RETRYING else {}
        case _:
            return m
    since = m.since if state is m.state else now
    return dataclasses.replace(m, state=state, since=since, retry_at=None, **changes)


def manager_on_tick(
    m: ManagerRecord, cfg: Manager, now: float, alive: bool, local: datetime.datetime
) -> tuple[ManagerRecord, list[Action]]:
    """Relaunch a manager that is gone (once per five minutes); `/clear` an idle one nightly.

    A RETRYING manager whose `retry_at` has come is typed `try again`. It stays RETRYING, with its
    next try already set: the daemon makes it BUSY once the typing works, and if the typing is
    given up the manager is not stranded, it tries again later. The nightly `/clear` also reaches
    a manager that has failed three times in a row, and comes before its retry: an error that
    comes from the conversation itself would otherwise be retried for ever, holding every notice.
    A manager that failed once or twice is only retried, so a passing error does not cost it its
    conversation.
    `now` is epoch seconds. `local` is the local wall-clock time the daemon read.
    """
    m = dataclasses.replace(m)
    if not alive:
        if now - m.last_launch < _RELAUNCH_COOLDOWN_SECONDS:
            return m, []
        since = m.since if m.state is ManagerState.STARTING else now
        relaunched = dataclasses.replace(
            m, state=ManagerState.STARTING, since=since, last_launch=now, retry_at=None
        )
        return relaunched, [Launch(_MANAGER)]

    today = local.date().isoformat()
    clear_due = local.time() >= cfg.clear_at and m.last_clear_day != today
    if clear_due and (
        (m.state is ManagerState.RETRYING and m.failures >= _RETRY_NOTICE_STREAK)
        or (m.state is ManagerState.IDLE and now - m.since >= cfg.idle_minutes * 60)
    ):
        return dataclasses.replace(m, last_clear_day=today), [Type(_MANAGER, _CLEAR)]

    if m.state is ManagerState.RETRYING and _due(m.retry_at, now):
        retried = dataclasses.replace(
            m, retry_at=now + retry_delay(m.failures), retried_at=now
        )
        return retried, [Type(_MANAGER, RETRY_TEXT)]
    return m, []


# --- project idle ------------------------------------------------------------------------


def project_idle(
    project: Project, recs: dict[str, LaneRecord], notified: bool
) -> tuple[bool, Notify | None]:
    """Whether a project has run out of work, and the notification for the moment it does.

    Idle means no lane is RUNNING, STARTING, LIMITED, RETRYING, DONE, STOPPING (all of them
    mid-run or about to be) or OUTSIDE (the developer's own session is still at work), and at least
    one is NOTHING_TO_DO. A lane without a note shows its state. Returns the new `notified` flag:
    it stays True while the project stays idle, so the notification goes out once per transition
    into idle, and re-arms when the project is busy.
    """
    lanes = [(lane, recs[lane.id]) for lane in project.lanes if lane.id in recs]
    states = {r.state for _, r in lanes}
    idle = LaneState.NOTHING_TO_DO in states and not states & _PROJECT_BUSY
    if not idle:
        return False, None
    if notified:
        return True, None
    notes = "; ".join(f"{lane.name}: {r.note or r.state}" for lane, r in lanes)
    return True, Notify(f"{project.id}: out of work. {notes}")
