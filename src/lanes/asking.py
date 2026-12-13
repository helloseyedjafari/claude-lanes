"""Asking the developer what `lanes start` should do about their own open Claude sessions.

For each lane whose repo has one of the developer's sessions open (`outside.pair` finds them) there
are three choices: take the session over (lanes closes it when its turn ends and carries on in the
lane), start the lane's own session alongside it, or wait until the developer has closed it. The
question is asked in the terminal, in a macOS dialog (Raycast has no terminal), or not at all when
a flag answers it. This module only asks and words the answers: `cli` decides which way to ask, and
the daemon acts on the holds that `holds_for` makes.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping
from enum import StrEnum
from pathlib import Path

from lanes.config import Config, Lane
from lanes.outside import OpenSession, status_label
from lanes.state import OutsideHold, OutsidePlan, SessionKind

TTY_PROMPT = "Take it over [t], start new alongside [n], or wait for me [w]? [T/n/w] "

# The dialog gives up after this long, which counts as "wait".
DIALOG_TIMEOUT_SECONDS = 600

# The runner waits a little longer than the dialog, so the dialog always gives up first.
_RUN_MARGIN_SECONDS = 30

_BUTTON_WAIT = "Wait for me"
_BUTTON_ALONGSIDE = "Start new"
_BUTTON_TAKE_OVER = "Take it over"

_EXPLANATIONS = (
    f"{_BUTTON_TAKE_OVER}: lanes closes it as soon as its turn ends and carries on the same "
    "conversation.\n"
    f"{_BUTTON_ALONGSIDE}: lanes starts its own session alongside yours (two agents in one repo).\n"
    f"{_BUTTON_WAIT}: lanes starts this lane after you close yours."
)

_ANSWER = re.compile(r"button returned:(.*), gave up:(true|false)")


class Choice(StrEnum):
    TAKE_OVER = "take-over"  # close the session when its turn ends; carry on its conversation
    ALONGSIDE = "alongside"  # start the lane's own session next to it
    WAIT = "wait"  # start the lane's own session once the developer has closed it


_BUTTONS = {
    _BUTTON_TAKE_OVER: Choice.TAKE_OVER,
    _BUTTON_ALONGSIDE: Choice.ALONGSIDE,
    _BUTTON_WAIT: Choice.WAIT,
}


def display_name(session: OpenSession) -> str:
    """A session's name, or `session <pid>` for one that has none."""
    return session.name or f"session {session.pid}"


def question(lane: Lane, project_path: Path, session: OpenSession) -> str:
    """The question for one lane, worded the same in the terminal and in the dialog. A background
    session is named as one: the developer may not know it is there."""
    repo = project_path.name or str(project_path)
    doing = status_label(session.status)
    where = f"{repo} ({doing})" if doing else repo
    what = "background session" if session.kind is SessionKind.BACKGROUND else "session"
    return (
        f'Your {what} "{display_name(session)}" is open in {where}. '
        f'What should the lane "{lane.name}" do?'
    )


def _in_config_order(
    pairs: Mapping[str, OpenSession], cfg: Config
) -> list[tuple[Lane, Path, OpenSession]]:
    """The paired lanes with their project's folder, in the order of the config file."""
    found = []
    for project in cfg.projects:
        for lane in project.lanes:
            if lane.id in pairs:
                found.append((lane, project.path, pairs[lane.id]))
    return found


# --- asking in the terminal ---


def ask_tty(
    pairs: Mapping[str, OpenSession],
    cfg: Config,
    read: Callable[[str], str] = input,
    write: Callable[[str], None] = print,
) -> dict[str, Choice]:
    """Ask once per paired lane. Enter or `t` takes the session over, `n` starts alongside, `w`
    waits; anything else asks again. The end of input (Ctrl-D, a closed terminal) waits: lanes
    never closes a session it was not told to."""
    chosen: dict[str, Choice] = {}
    for lane, project_path, session in _in_config_order(pairs, cfg):
        write(question(lane, project_path, session))
        chosen[lane.id] = _read_choice(read, write)
    return chosen


def _read_choice(read: Callable[[str], str], write: Callable[[str], None]) -> Choice:
    while True:
        try:
            typed = read(TTY_PROMPT).strip().lower()
        except EOFError:
            write("")  # the prompt line was left open
            return Choice.WAIT
        if typed in ("", "t"):
            return Choice.TAKE_OVER
        if typed == "n":
            return Choice.ALONGSIDE
        if typed == "w":
            return Choice.WAIT


# --- asking in a dialog ---


def run_osascript(argv: list[str]) -> str | None:
    """`osascript`'s stdout, or None when it cannot run, takes too long or exits non-zero (the
    dialog could not show, or the script failed)."""
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=DIALOG_TIMEOUT_SECONDS + _RUN_MARGIN_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def dialog_argv(text: str, give_up_seconds: int = DIALOG_TIMEOUT_SECONDS) -> list[str]:
    """The `osascript` command that shows `text` with the three buttons. The text is the script's
    argument (`item 1 of argv`), never part of the script, so no character in a lane or session
    name can become script. The script's result, which `osascript` prints, is
    `button returned:<button>, gave up:<true or false>`."""
    script = (
        "on run argv",
        "set answer to display dialog (item 1 of argv) "
        f'buttons {{"{_BUTTON_WAIT}", "{_BUTTON_ALONGSIDE}", "{_BUTTON_TAKE_OVER}"}} '
        f'default button "{_BUTTON_TAKE_OVER}" with title "lanes" '
        f"giving up after {give_up_seconds}",
        "return answer",
        "end run",
    )
    argv = ["osascript"]
    for line in script:
        argv += ["-e", line]
    return [*argv, text]


def ask_dialog(
    pairs: Mapping[str, OpenSession],
    cfg: Config,
    run: Callable[[list[str]], str | None] = run_osascript,
    write: Callable[[str], None] = print,
) -> dict[str, Choice]:
    """Ask once per paired lane in a macOS dialog, which Raycast can show and a terminal is not
    needed for. A dialog that fails to show, or that nobody answers within ten minutes, waits, and
    `write` says so."""
    chosen: dict[str, Choice] = {}
    for lane, project_path, session in _in_config_order(pairs, cfg):
        text = f"{question(lane, project_path, session)}\n\n{_EXPLANATIONS}"
        answer = _parse_answer(run(dialog_argv(text)))
        if answer is None:
            why = "the dialog failed"
        elif answer == "":
            why = "no answer in 10 minutes"
        else:
            chosen[lane.id] = _BUTTONS.get(answer, Choice.WAIT)
            continue
        write(f'{lane.name}: {why}; lanes waits for you to close "{display_name(session)}"')
        chosen[lane.id] = Choice.WAIT
    return chosen


def _parse_answer(output: str | None) -> str | None:
    """The button that was pressed; "" when the dialog gave up; None when there is no answer to
    read (it could not run, or printed something else)."""
    if output is None:
        return None
    found = _ANSWER.fullmatch(output.strip())
    if found is None:
        return None
    return "" if found[2] == "true" else found[1]


# --- what the answers become ---


def holds_for(
    pairs: Mapping[str, OpenSession], choices: Mapping[str, Choice]
) -> dict[str, OutsideHold]:
    """The holds the daemon is given: a lane that takes its session over or waits for it. A lane
    that starts alongside needs none. A lane with no answer waits, as an unanswered question does."""
    holds = {}
    for lane_id, session in pairs.items():
        choice = choices.get(lane_id, Choice.WAIT)
        if choice is Choice.ALONGSIDE:
            continue
        holds[lane_id] = OutsideHold(
            plan=OutsidePlan.TAKE_OVER if choice is Choice.TAKE_OVER else OutsidePlan.WAIT,
            pid=session.pid,
            proc_start=session.proc_start,
            session_id=session.session_id,
            name=display_name(session),
            started_at=session.started_at,
            kind=session.kind,
            job_id=session.job_id,
        )
    return holds


def summary(
    cfg: Config,
    pairs: Mapping[str, OpenSession],
    choices: Mapping[str, Choice],
    unpaired: list[OpenSession],
) -> list[str]:
    """What lanes will do, one line per paired lane, then one warning for each session that is in
    a lane's repo but belongs to no lane. Nothing when there are none."""
    lines = []
    for lane, _, session in _in_config_order(pairs, cfg):
        name = display_name(session)
        match choices.get(lane.id, Choice.WAIT):
            case Choice.TAKE_OVER:
                lines.append(f'{lane.name}: taking over your session "{name}" as soon as its turn ends')
            case Choice.ALONGSIDE:
                lines.append(f'{lane.name}: starting alongside your session "{name}"')
            case Choice.WAIT:
                lines.append(f'{lane.name}: waiting for you to close "{name}"')
    for session in unpaired:
        repo = session.cwd.name or str(session.cwd)
        lines.append(f'also open in {repo}: "{display_name(session)}"; lanes leaves it alone')
    return lines
